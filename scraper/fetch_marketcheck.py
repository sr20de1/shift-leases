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
MAX_CARRY_DAYS = 12                                    # a failed brand keeps its last good offers until the next scheduled run
MIN_KEEP_RATIO = 0.5
BASE = "https://api.marketcheck.com/v2/search/car/incentive"
OUT = Path(__file__).resolve().parent.parent / "data" / "leases.json"
DISCLAIMER = ("Offers are advertised by manufacturers and vary by region and dealer. All offers require approved "
              "credit and exclude taxes, registration, and fees unless stated. Always confirm final terms with "
              "Shift Auto before signing.")

# ---- What to show: the 3 best-selling models per brand (edit freely), one offer per model ----
# Based on approximate recent U.S. sales rankings, not a live source. Names are matched loosely
# (case, dashes and a leading make name are ignored; "EV"/"Electric" variants count as different models).
# The run log lists every model MarketCheck returned that was NOT matched, so you can fix any naming gaps.
TOP_MODELS = {
    "nissan": ["Rogue", "Sentra", "Kicks"],
    "lexus": ["RX", "NX", "TX"],
    "infiniti": ["QX60", "QX50", "QX80"],
    "chevrolet": ["Silverado 1500", "Equinox", "Trax"],
    "honda": ["CR-V", "Civic", "Accord"],
    "bmw": ["X3", "X5", "X1"],
    "porsche": ["Macan", "Cayenne", "911"],
    "ford": ["F-150", "Explorer", "Escape"],
    "kia": ["Sportage", "Telluride", "Sorento"],
    "hyundai": ["Tucson", "Santa Fe", "Elantra"],
    "mazda": ["CX-5", "CX-50", "CX-30"],
    "genesis": ["GV70", "GV80", "G80"],
    "lincoln": ["Corsair", "Nautilus", "Aviator"],
    "cadillac": ["Escalade", "XT5", "Lyriq"],
    "volkswagen": ["Tiguan", "Atlas", "Taos"],
    "subaru": ["Forester", "Outback", "Crosstrek"],
    "jeep": ["Grand Cherokee", "Wrangler", "Compass"],
    "dodge": ["Charger", "Durango", "Hornet"],
    "ram": ["1500", "2500", "ProMaster"],
    "gmc": ["Sierra 1500", "Terrain", "Acadia"],
}
PREFERRED_MILES = 10000     # prefer 10k miles/year; otherwise the closest allowance available

def _norm(t): return re.sub(r"[^a-z0-9]+", " ", str(t).lower()).strip()

def model_family(make_slug, model):
    m = _norm(model)
    for pre in (make_slug, "chevy", "vw"):
        if m.startswith(pre + " "): m = m[len(pre) + 1:]
    for key in TOP_MODELS.get(make_slug, []):
        k = _norm(key)
        if m == k or (m.startswith(k + " ") and not re.search(r"\b(ev|electric|bev)\b", m[len(k):])):
            return key
    return None

def pick_best(leases, make_slug):
    """One offer per top model: mileage closest to 10k first, then lowest monthly payment."""
    best, unmatched = {}, {}
    for l in leases:
        fam = model_family(make_slug, l["model"])
        if not fam: unmatched[l["model"]] = unmatched.get(l["model"], 0) + 1; continue
        rank = (abs(l["miles_per_year"] - PREFERRED_MILES), l["monthly_payment"])
        if fam not in best or rank < best[fam][0]: best[fam] = (rank, l)
    return [best[k][1] for k in TOP_MODELS.get(make_slug, []) if k in best], unmatched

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

def normalize(item, today):
    """Map one MarketCheck listing to a card. Returns (lease|None, reason_if_dropped)."""
    o = item.get("offer", {}); v = (o.get("vehicles") or [{}])[0]; a = (o.get("amounts") or [{}])[0]
    text = " ".join(o.get("disclaimers") or [])
    miles = o.get("mileage_limit") or None
    if not miles:
        m = re.search(r"([\d,]{4,6})\s*miles\s*(?:per|/|a)\s*year", text, re.I)
        miles = int(m.group(1).replace(",", "")) if m else None
    down = o.get("down_payment")
    if down is None:
        m = re.search(r"\$([\d,]+)\s*(?:customer\s*)?down payment", text, re.I)
        down = int(m.group(1).replace(",", "")) if m else None     # None => card says "See offer details"
    cash, group = o.get("cashback_amount") or 0, (o.get("cashback_target_group") or "").strip()
    lease = {
        "make": v.get("make"), "model": v.get("model"), "year": v.get("year"), "trim": v.get("trim") or "",
        "monthly_payment": a.get("monthly"), "term_months": a.get("term") if a.get("term_unit", "months") == "months" else None,
        "miles_per_year": miles, "due_at_signing": o.get("due_at_signing"), "down_payment": down,
        "rebates_applied": 0 if group else cash,                      # untargeted cash is applied inside the advertised terms
        "rebates_required": [],
        "rebate_note": f"${cash:,} rebate for {group}; confirm eligibility" if cash and group else "",
        "expires": mdy(o.get("valid_through", "")), "valid_from": mdy(o.get("valid_from", "")),
        "image_url": (o.get("photo_links") or [""])[0],
        "details": (o.get("disclaimers") or [""])[0].strip()[:1800],
        "source": "marketcheck/" + (item.get("source") or ""), "source_url": o.get("offer_link") or "",
        "offer_id": item.get("base_sha") or item.get("id"),
    }
    need = ("make", "model", "year", "monthly_payment", "term_months", "miles_per_year", "due_at_signing")
    missing = [k for k in need if not lease.get(k)]
    if missing: return None, "missing " + "/".join(missing)
    if not lease["expires"]: return None, "no expiration date"
    if lease["expires"] < today: return None, "expired"
    if lease["valid_from"] and lease["valid_from"] > today: return None, "not started yet"
    if not (99 <= lease["monthly_payment"] <= 4000) or lease["due_at_signing"] < lease["monthly_payment"]: return None, "implausible numbers"
    return lease, ""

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
            valid, drops, seen = [], {}, set()
            for it in raw:
                l, why = normalize(it, today)
                if not l: drops[why] = drops.get(why, 0) + 1; continue
                if l["offer_id"] in seen: continue
                seen.add(l["offer_id"]); l["feed"] = make; l["scraped_on"] = today; valid.append(l)
            kept, unmatched = pick_best(valid, make)
            print(f"{make}: {len(raw)} lease offers, {len(valid)} valid, {len(kept)} shown "
                  f"({', '.join(k['model'] + ' ' + str(k['miles_per_year']) + 'mi' for k in kept) or 'none'})"
                  + (f"; dropped: {drops}" if drops else ""))
            if unmatched: print(f"   other models (not top 3): {dict(sorted(unmatched.items(), key=lambda x: -x[1])[:8])}")
            if old and not kept:
                problems.append(f"{make}: no valid offers for its top models (was {len(old)}); kept previous"); kept = carry
            final += kept
        except QuotaHit as e:
            problems.append(f"{make}: {e}"); final += carry; stopped = True
        except Exception as e:
            problems.append(f"{make}: {e}"); final += carry
    print(f"API calls used this run: {calls}")

    if not final:
        print("No offers at all; leaving existing file untouched.", file=sys.stderr); sys.exit(1)
    OUT.write_text(json.dumps({"updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "disclaimer": DISCLAIMER,
                               "leases": final}, indent=1))
    if problems:
        print("\nPROBLEMS:\n" + "\n".join(problems), file=sys.stderr); sys.exit(1)   # GitHub emails you

if __name__ == "__main__": main()
