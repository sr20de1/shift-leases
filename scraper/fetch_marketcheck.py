#!/usr/bin/env python3
"""
Pulls lease offers for Long Island (zip 11801) from the MarketCheck OEM Incentive API
and writes data/leases.json for the Squarespace page. Standard library only.

Safety rules:
  * An offer is dropped unless it has monthly payment, term, miles per year, due at signing,
    year/make/model, and has not expired. Nothing is ever guessed (no default mileage).
  * If a brand fails or returns far fewer offers than last run, its previous offers are kept
    for up to MAX_CARRY_DAYS and the run is flagged (GitHub emails you).
  * A per-run call cap protects your monthly quota; a 429 stops the run and keeps old data.
"""
import json, os, re, sys, time, datetime as dt, urllib.request, urllib.error, urllib.parse
from pathlib import Path

ZIP = "11801"
# MarketCheck path slugs. A 404 means MarketCheck doesn't support that make; it will be reported.
MAKES = ["nissan", "lexus", "infiniti", "chevrolet", "honda", "bmw", "porsche", "ford", "kia", "hyundai",
         "mazda", "genesis", "lincoln", "cadillac", "volkswagen", "subaru", "jeep", "dodge", "ram", "gmc"]
                                                       # add "toyota" etc. here if you want more brands
ROWS = 50
MAX_CALLS = int(os.environ.get("MAX_CALLS", "70"))       # per run safety cap (each brand takes ~1-4 calls)
MAX_CARRY_DAYS = 35                                    # a failed brand keeps its last good offers until the next monthly run
MIN_KEEP_RATIO = 0.5
BASE = "https://api.marketcheck.com/v2/search/car/incentive"
OUT = Path(__file__).resolve().parent.parent / "data" / "leases.json"
DISCLAIMER = ("For general reference only; these are not offers from Shift Auto. Figures come from manufacturer-advertised "
              "programs, vary by region and dealer, and may have changed or ended. Actual terms require approved credit. "
              "Money down of $0 means nothing down on the lease itself; taxes, registration/DMV fees, and other charges may still be due. \"Est. money down\" is calculated as the amount due at signing minus the first monthly payment and may differ from the actual cap cost reduction. Contact Shift Auto to confirm current terms.")

# ---- What to show: the 5 best-selling models per brand (edit freely), one offer per model ----
# Based on approximate recent U.S. sales rankings, not a live source. Names are matched loosely
# (case, dashes and a leading make name are ignored; "EV"/"Electric" variants count as different models).
# The run log lists every model MarketCheck returned that was NOT matched, so you can fix any naming gaps.
TOP_MODELS = {
    "nissan": ["Rogue", "Sentra", "Kicks", "Altima", "Pathfinder"],
    "lexus": ["RX", "NX", "TX", "GX", "ES"],
    "infiniti": ["QX60", "QX50", "QX80", "QX55"],
    "chevrolet": ["Silverado 1500", "Equinox", "Trax", "Traverse", "Tahoe"],
    "honda": ["CR-V", "Civic", "Accord", "Pilot", "HR-V"],
    "bmw": ["X3", "X5", "X1", "3 Series", "5 Series"],
    "porsche": ["Macan", "Cayenne", "911", "Taycan", "Panamera"],
    "ford": ["F-150", "Explorer", "Escape", "Bronco Sport", "Maverick"],
    "kia": ["Sportage", "Telluride", "Sorento", "Seltos", "K4"],
    "hyundai": ["Tucson", "Santa Fe", "Elantra", "Palisade", "Kona"],
    "mazda": ["CX-5", "CX-50", "CX-30", "CX-90", "Mazda3"],
    "genesis": ["GV70", "GV80", "G80", "G70", "GV60"],
    "lincoln": ["Corsair", "Nautilus", "Aviator", "Navigator"],
    "cadillac": ["Escalade", "XT5", "Lyriq", "Optiq", "Vistiq"],
    "volkswagen": ["Tiguan", "Atlas", "Taos", "Atlas Cross Sport", "ID.4"],
    "subaru": ["Forester", "Outback", "Crosstrek", "Ascent", "Impreza"],
    "jeep": ["Grand Cherokee", "Wrangler", "Compass", "Gladiator", "Wagoneer"],
    "dodge": ["Charger", "Durango", "Hornet"],
    "ram": ["1500", "2500", "3500", "ProMaster"],
    "gmc": ["Sierra 1500", "Terrain", "Acadia", "Yukon", "Canyon"],
}
MAX_PER_BRAND = 5
# Some brands (Chevrolet, GMC, Ford, Lincoln, Mazda) state only the cash due at signing, never a down payment.
# When True, those cards show an ESTIMATE labeled "Est. money down" = due at signing minus the first monthly payment.
# It can overstate real cap cost reduction by upfront fees (e.g. acquisition fee, often $650-$1,000). Set False for "See details".
ESTIMATE_MISSING_DOWN = True
MANUAL = Path(__file__).resolve().parent.parent / "data" / "manual_offers.json"
PREFERRED_MILES = 10000     # then prefer 10k miles/year; otherwise the closest allowance available (AWD/4WD offers are preferred before this)

def _norm(t): return re.sub(r"[^a-z0-9]+", " ", str(t).lower()).strip()

AWD_WORDS = re.compile(r"\b(awd|4wd|4x4|xdrive|4matic|quattro|4motion|sh-awd|e-4orce|all[- ]wheel drive|four[- ]wheel drive)\b", re.I)
TWO_WD_WORDS = re.compile(r"\b(2wd|fwd|rwd|front[- ]wheel drive|rear[- ]wheel drive)\b", re.I)
AWD_STANDARD = {"subaru": {"forester", "outback", "crosstrek", "ascent", "impreza", "wrx", "solterra", "legacy"}}   # Subaru AWD is standard on these

def is_awd(make_slug, model, trim, details):
    """AWD/4WD if the model, trim or the vehicle description in the disclosure says so (and doesn't say 2WD/FWD/RWD)."""
    blob = f"{model} {trim} {(details or '')[:300]}"
    if TWO_WD_WORDS.search(blob) and not AWD_WORDS.search(blob): return False
    if AWD_WORDS.search(blob): return True
    return _norm(model) in AWD_STANDARD.get(make_slug, set())

def _rank(l):
    """Lower is better: AWD first, then closest to 10k miles/year, then lowest payment."""
    return (0 if l.get("awd") else 1, abs(l["miles_per_year"] - PREFERRED_MILES), l["monthly_payment"])

def model_family(make_slug, model):
    m = _norm(model)
    for pre in (make_slug, "chevy", "vw"):
        if m.startswith(pre + " "): m = m[len(pre) + 1:]
    for key in sorted(TOP_MODELS.get(make_slug, []), key=lambda x: -len(x)):   # longest name first
        k = _norm(key)
        if m == k or (m.startswith(k + " ") and not re.search(r"\b(ev|electric|bev)\b", m[len(k):])):
            return key
    return None

def pick_best(leases, make_slug):
    """One offer per top model (up to 5 per brand): mileage closest to 10k first, then lowest monthly payment."""
    best, unmatched, others = {}, {}, {}
    for l in leases:
        fam = model_family(make_slug, l["model"])
        if not fam:
            unmatched[l["model"]] = unmatched.get(l["model"], 0) + 1
            rk = _rank(l)
            if l["model"] not in others or rk < others[l["model"]][0]: others[l["model"]] = (rk, l)
            continue
        rank = _rank(l)
        if fam not in best or rank < best[fam][0]: best[fam] = (rank, l)
    picked = [best[k][1] for k in TOP_MODELS.get(make_slug, []) if k in best]
    if not picked:   # none of the usual top models has a lease right now: show the brand's best available models instead
        picked = [v[1] for v in sorted(others.values(), key=lambda x: x[0])][:MAX_PER_BRAND]
    return picked, unmatched

class QuotaHit(Exception): pass

def api(make, start, key):
    q = urllib.parse.urlencode({"api_key": key, "offer_type": "lease", "rows": ROWS, "start": start})
    req = urllib.request.Request(f"{BASE}/{make}/{ZIP}?{q}", headers={"Accept": "application/json"})
    for attempt in range(4):
        time.sleep(0.5)                                   # stay under the 5-calls-per-second limit
        try:
            with urllib.request.urlopen(req, timeout=60) as r: return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404: return {"num_found": 0, "listings": [], "unsupported": True}
            if e.code == 429:
                h = {k: v for k, v in e.headers.items() if any(w in k.lower() for w in ("limit", "quota", "retry"))}
                print(f"  429 for {make}; rate/quota headers: {h}")
                quota_left = [v for k, v in h.items() if "quota" in k.lower() and "remain" in k.lower()]
                if quota_left and str(quota_left[0]).strip() == "0":
                    raise QuotaHit("MarketCheck monthly quota used up (HTTP 429)")
                if attempt < 3:                           # looks like a per-second limit: wait and retry
                    wait = h.get("Retry-After") or h.get("retry-after") or 3
                    time.sleep(min(int(wait) if str(wait).isdigit() else 3, 30)); continue
                raise QuotaHit("MarketCheck rate or quota limit (HTTP 429) after retries")
            if e.code >= 500 and attempt < 3: time.sleep(3 * (attempt + 1)); continue
            raise RuntimeError(f"HTTP {e.code}")
        except urllib.error.URLError:
            if attempt < 3: time.sleep(3); continue
            raise RuntimeError("network error")

def mdy(s):
    try: return dt.datetime.strptime(s, "%m/%d/%Y").date().isoformat()
    except Exception: return None

def term_in_months(a):
    t, unit = a.get("term"), str(a.get("term_unit") or "months").lower()
    if not t: return None
    if unit.startswith("year"): return int(t * 12)
    if unit.startswith("mo") or unit in ("m", "mos"): return int(t)
    return None

def annual_miles(limit, text, term_months):
    """Mileage PER YEAR. MarketCheck's mileage_limit is sometimes per year (10,000) and sometimes the
    total over the term (e.g. 30,000 on a 36-month lease). We use: explicit 'X miles per year' wording in the
    disclosure; a limit of 15,000 or less as per-year; a larger limit only if it converts cleanly to a normal
    yearly allowance (a multiple of 500, e.g. 32,500 over 39 months = 10,000/yr). Anything unclear or
    contradictory is dropped, never guessed."""
    said = {int(x.replace(",", "")) for x in re.findall(r"([\d,]{4,6})\s*(?:miles|mi)\s*(?:per|/|a|each)\s*(?:year|yr)\b", text, re.I)}
    derived = None
    if limit:
        if limit <= 15000: derived = int(limit)
        elif term_months:
            per_year = limit * 12 / term_months; r = round(per_year / 500) * 500
            if 5000 <= r <= 15000 and abs(per_year - r) <= r * 0.005: derived = int(r)
    if said and derived: return (derived, "") if derived in said else (None, "mileage conflict")
    if said: return (next(iter(said)), "") if len(said) == 1 else (None, "mileage unclear")
    return (derived, "") if derived else (None, "mileage unclear")

def due_from_text(text):
    """Only used when the data has no due_at_signing field: accept an amount the disclosure explicitly labels
    'due at signing'. If the text gives conflicting amounts, return None (never guess)."""
    found = set(re.findall(r"\$\s?([\d,]+(?:\.\d\d)?)\s*(?:total\s*)?(?:due at (?:lease )?(?:signing|inception)|due at lease signing)", text, re.I))
    found |= set(re.findall(r"due at (?:lease )?(?:signing|inception)[^$\d]{0,25}\$\s?([\d,]+(?:\.\d\d)?)", text, re.I))
    vals = {int(float(x.replace(",", ""))) for x in found}
    return vals.pop() if len(vals) == 1 else None

def display_make(make):
    m = (make or "").strip()
    fixed = {"infiniti": "Infiniti", "kia": "Kia", "ram": "Ram", "bmw": "BMW", "gmc": "GMC", "vw": "Volkswagen",
             "chevy": "Chevrolet", "mercedes-benz": "Mercedes-Benz", "land rover": "Land Rover"}
    return fixed.get(m.lower(), m.title() if m.isupper() else m)

def make_slug_of(make):
    m = _norm(make or "")
    return {"chevy": "chevrolet", "vw": "volkswagen", "mercedes benz": "mercedes"}.get(m, m.replace(" ", ""))

DOWN_PATTERNS = (r"\$\s?([\d,]+)\s*(?:customer\s*)?(?:cash\s*)?down\s*payment",
                 r"down\s*payment\s*(?:of)?\s*\$\s?([\d,]+)",
                 r"\$\s?([\d,]+)\s*(?:cap(?:italized)? cost reduction|customer cash down)")

def money_down(field, due, text):
    """Money down, in order of trust:
    1) an amount the offer's own disclosure states as a down payment (e.g. 'includes $0 down payment');
       if the text states several different amounts, we don't guess;
    2) $0 when nothing is due at signing;
    3) the data field, but ONLY if it differs from due-at-signing. Some brands' feeds simply repeat the
       due-at-signing amount in the down-payment field (seen with Nissan and Lexus), which would overstate it."""
    vals = {int(x.replace(",", "")) for p in DOWN_PATTERNS for x in re.findall(p, text, re.I)}
    if len(vals) == 1: return vals.pop()
    if len(vals) > 1: return None
    if due == 0: return 0
    if field is None: return None
    if due is not None and field == due: return None
    return field

def term_from_totals(o, a, text):
    """Some offers (seen with Volkswagen) leave the term blank. Recover it from the stated total of monthly payments
    (total / monthly payment, only if it divides evenly into a normal 12-60 month lease), or from wording like
    'for 36 months' if the disclosure gives exactly one such number. Otherwise None (the offer is then dropped)."""
    pay, total = a.get("monthly"), o.get("total_monthly_payments")
    if pay and total:
        n = total / pay
        if abs(n - round(n)) < 0.02 and 12 <= round(n) <= 60: return int(round(n))
    said = {int(x) for x in re.findall(r"(?:for|term of)\s*(\d{2})\s*months", text, re.I)}
    return said.pop() if len(said) == 1 and 12 <= next(iter(said)) <= 60 else None

def normalize(item, today):
    """Map one MarketCheck listing to a card. Returns (lease|None, reason_if_dropped)."""
    o = item.get("offer", {}); v = (o.get("vehicles") or [{}])[0]; a = (o.get("amounts") or [{}])[0]
    text = " ".join(o.get("disclaimers") or [])
    # Lease offers only: skip finance/cash offers even if the API returns them
    if str(o.get("offer_type") or "lease").lower() != "lease": return None, "not a lease offer"
    term_months = term_in_months(a) or term_from_totals(o, a, text)
    miles, miles_why = annual_miles(o.get("mileage_limit"), text, term_months)
    due = o.get("due_at_signing")
    if due is None: due = due_from_text(text)      # note: $0 is a real value, not "missing"
    down = money_down(o.get("down_payment"), due, text)           # None => card says "See details"
    down_is_estimate = False
    pay = a.get("monthly")
    if down is None and ESTIMATE_MISSING_DOWN and due and pay and due > 0:
        down, down_is_estimate = max(0, int(due) - int(pay)), True
    cash, group = o.get("cashback_amount") or 0, (o.get("cashback_target_group") or "").strip()
    lease = {
        "make": display_make(v.get("make")), "model": v.get("model"), "year": v.get("year"), "trim": v.get("trim") or "",
        "monthly_payment": a.get("monthly"), "term_months": term_months,
        "miles_per_year": miles, "due_at_signing": due, "down_payment": down, "down_is_estimate": down_is_estimate,
        "rebates_applied": 0 if group else cash,                      # untargeted cash is applied inside the advertised terms
        "rebates_required": [],
        "rebate_note": f"${cash:,} rebate for {group}; confirm eligibility" if cash and group else "",
        "expires": mdy(o.get("valid_through", "")), "valid_from": mdy(o.get("valid_from", "")),
        "image_url": (o.get("photo_links") or [""])[0],
        "details": (o.get("disclaimers") or [""])[0].strip()[:1800],
        "awd": is_awd(make_slug_of(v.get("make")), v.get("model") or "", v.get("trim") or "", (o.get("disclaimers") or [""])[0]),
        "source": "marketcheck/" + (item.get("source") or ""), "source_url": o.get("offer_link") or "",
        "offer_id": item.get("base_sha") or item.get("id"),
    }
    need = ("make", "model", "year", "monthly_payment", "term_months", "miles_per_year")
    if lease["down_payment"] is None and lease["due_at_signing"] == 0: lease["down_payment"] = 0   # nothing due at signing means nothing down
    if not miles and miles_why: return None, miles_why
    missing = [k for k in need if not lease.get(k)]
    if missing: return None, "missing " + "/".join(missing)
    if not lease["expires"]: return None, "no expiration date"
    if lease["expires"] < today: return None, "expired"
    if lease["valid_from"] and lease["valid_from"] > today: return None, "not started yet"
    if not (99 <= lease["monthly_payment"] <= 4000) or (lease["due_at_signing"] and 0 < lease["due_at_signing"] < lease["monthly_payment"]): return None, "implausible numbers"
    return lease, ""

def load_manual(today, now):
    """Offers you type in yourself (data/manual_offers.json). A manual offer REPLACES every feed offer for the same
    make + model (e.g. a manual 'QX60 Luxe AWD' replaces the feed's 'QX60 Pure'). Incomplete or expired entries are skipped."""
    if not MANUAL.exists(): return [], []
    try: raw = json.loads(MANUAL.read_text()).get("offers", [])
    except Exception as e: return [], [f"manual_offers.json could not be read: {e}"]
    out, notes = [], []
    for m in raw:
        name = f"{m.get('make')} {m.get('model')} {m.get('trim') or ''}".strip()
        need = ("make", "model", "year", "monthly_payment", "term_months", "miles_per_year", "expires")
        if any(m.get(k) in (None, "") for k in need): notes.append(f"manual offer '{name}' is incomplete; ignored"); continue
        if m["expires"] < today: notes.append(f"manual offer '{name}' expired {m['expires']}; ignored"); continue
        l = {"trim": "", "due_at_signing": None, "down_payment": None, "down_is_estimate": False, "rebates_applied": 0,
             "rebates_required": [], "rebate_note": "", "image_url": "", "details": "", "source_url": "", **m}
        l["make"] = display_make(l["make"]); l["awd"] = bool(m.get("awd", is_awd(make_slug_of(l["make"]), l["model"], l["trim"], l["details"])))
        l["source"] = "manual"; l["feed"] = "manual"; l["scraped_on"] = today; l["offer_id"] = "manual-" + _norm(name)
        out.append(l)
    return out, notes

def main():
    key = os.environ.get("MARKETCHECK_API_KEY")
    if not key: sys.exit("MARKETCHECK_API_KEY is not set")
    now = dt.datetime.now(dt.timezone.utc); today = now.date().isoformat()
    prev = json.loads(OUT.read_text()) if OUT.exists() else {"leases": []}
    prev_by = {}
    for l in prev["leases"]: prev_by.setdefault(l.get("feed"), []).append(l)

    final, problems, calls, stopped = [], [], 0, False
    for make in MAKES:
        old = prev_by.get(make, [])
        carry = [l for l in old if l.get("expires", "") >= today and
                 (now.date() - dt.date.fromisoformat(l.get("scraped_on", today))).days <= MAX_CARRY_DAYS]
        if stopped or calls >= MAX_CALLS:
            if not stopped: problems.append(f"{make}: skipped (per-run call cap of {MAX_CALLS} reached)"); stopped = True
            final += carry; continue
        try:
            raw, start, unsupported = [], 0, False
            while calls < MAX_CALLS:
                d = api(make, start, key); calls += 1
                if d.get("unsupported"): unsupported = True; break
                raw += d.get("listings", [])
                start += len(d.get("listings", []))
                if not d.get("listings") or start >= d.get("num_found", 0): break
            if unsupported: problems.append(f"{make}: not supported by MarketCheck (404)"); final += carry; continue
            valid, drops, seen, samples = [], {}, set(), {}
            for it in raw:
                l, why = normalize(it, today)
                if not l:
                    drops[why] = drops.get(why, 0) + 1
                    if why not in samples and len(samples) < 3:
                        ofr = it.get("offer", {}); samples[why] = json.dumps({k: v for k, v in ofr.items() if k not in ("photo_links",)})[:1400]
                    continue
                if l["offer_id"] in seen: continue
                seen.add(l["offer_id"]); l["feed"] = make; l["scraped_on"] = today; valid.append(l)
            kept, unmatched = pick_best(valid, make)
            print(f"{make}: {len(raw)} lease offers, {len(valid)} valid, {len(kept)} shown "
                  f"({', '.join(k['model'] + ' ' + str(k['miles_per_year']) + 'mi' for k in kept) or 'none'})"
                  + (f"; dropped: {drops}" if drops else ""))
            for why, ex in samples.items(): print(f"   example of '{why}': {ex}")
            if not raw: print("   note: MarketCheck returned no lease offers for this brand")
            if unmatched: print(f"   other models (not top 3): {dict(sorted(unmatched.items(), key=lambda x: -x[1])[:8])}")
            if old and not kept:
                problems.append(f"{make}: no valid offers for its top models (was {len(old)}); kept previous"); kept = carry
            final += kept
        except QuotaHit as e:
            problems.append(f"{make}: {e}"); final += carry; stopped = True
        except Exception as e:
            problems.append(f"{make}: {e}"); final += carry
    man, man_notes = load_manual(today, now)
    if man:
        replaced = {(l["make"].lower(), _norm(l["model"])) for l in man}
        final = [l for l in final if (l["make"].lower(), _norm(l["model"])) not in replaced]
        final += man
        print(f"manual offers added: {[l['make'] + ' ' + l['model'] + ' ' + l['trim'] for l in man]}")
    for n in man_notes: print(f"note: {n}")
    problems += [n for n in man_notes if "could not be read" in n]
    print(f"API calls used this run: {calls}")

    if not final:
        print("No offers at all; leaving existing file untouched.", file=sys.stderr); sys.exit(1)
    OUT.write_text(json.dumps({"updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "disclaimer": DISCLAIMER,
                               "leases": final}, indent=1))
    if problems:
        print("\nPROBLEMS:\n" + "\n".join(problems), file=sys.stderr); sys.exit(1)   # GitHub emails you

if __name__ == "__main__": main()
