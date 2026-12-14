#!/usr/bin/env python3
"""
Scrapes lease specials, validates them, and writes data/leases.json.

Safety rules (so bad scrapes never reach your site):
  * A lease is dropped unless it has payment, term, miles/yr, and due-at-signing.
  * Expired or implausible offers are dropped.
  * If a source returns far fewer offers than last run, its previous offers are kept
    (up to MAX_CARRY_DAYS) and the run is flagged so you get an email from GitHub.
  * If everything fails, the old file is left untouched, and the page hides itself
    once the data is older than 48 hours.
"""
import argparse, json, re, sys, datetime as dt
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
from sources import SOURCES, ZIP

OUT = Path(__file__).resolve().parent.parent / "data" / "leases.json"
MAX_CARRY_DAYS = 3
MIN_KEEP_RATIO = 0.5
DISCLAIMER = ("Offers are advertised by manufacturers and dealers, vary by region, and require approved "
              "credit. Payments exclude tax, registration, and fees unless stated. Always confirm final "
              "terms with Shift Auto before signing.")

def num(s):  return int(s.replace(",", "")) if s else None

def parse_offer(text: str):
    """Pull lease terms out of free text like '$329/mo for 36 months, 10,000 miles/year, $3,299 due at signing'."""
    t = " ".join(text.split())
    out = {}
    m = re.search(r"\$\s?([\d,]+)\s*(?:/|per|a)\s*(?:mo|month)", t, re.I);                out["monthly_payment"] = num(m.group(1)) if m else None
    m = re.search(r"(\d{2})\s*[- ]?\s*(?:mo|month)s?\b", t, re.I);                       out["term_months"] = int(m.group(1)) if m else None
    m = re.search(r"([\d,]{4,6})\s*(?:miles|mi)\s*(?:/|per|a)\s*(?:yr|year)", t, re.I);  out["miles_per_year"] = num(m.group(1)) if m else None
    m = re.search(r"\$\s?([\d,]+)\s*(?:due at (?:lease )?signing|total due|due at inception)", t, re.I)
    out["due_at_signing"] = num(m.group(1)) if m else None
    m = re.search(r"\$\s?([\d,]+)\s*(?:down|cap cost reduction)", t, re.I);              out["down_payment"] = num(m.group(1)) if m else 0
    m = re.search(r"\$\s?([\d,]+)\s*(?:[a-z]+\s+){0,2}(?:cash|rebate|bonus)", t, re.I); out["rebates_applied"] = num(m.group(1)) if m else 0
    out["rebates_required"] = [lbl for pat, lbl in [
        (r"loyal", "Loyalty"), (r"conquest", "Conquest"), (r"college|graduate", "College grad"),
        (r"military", "Military"), (r"first responder", "First responder"), (r"current lessee|lease loyalty", "Current lessee")]
        if re.search(pat, t, re.I)]
    m = re.search(r"(?:ends?|expires?|through|thru|until)\s*:?\s*(\d{1,2})/(\d{1,2})/(\d{2,4})", t, re.I)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3)); y += 2000 if y < 100 else 0
        out["expires"] = f"{y:04d}-{mo:02d}-{d:02d}"
    else:
        out["expires"] = None
    return out

def parse_title(title: str, make: str, card_text: str = ""):
    """Year from the title, else the first 20xx in the card. Model = title minus year/make words."""
    ym = re.search(r"\b(20\d{2})\b", title) or re.search(r"\b(20\d{2})\b", card_text)
    if not ym: return None
    first_line = title.strip().splitlines()[0] if title.strip() else ""
    rest = re.sub(r"\b20\d{2}\b", "", first_line)
    rest = re.sub(re.escape(make) + r"|Chevy|Volkswagen|VW", "", rest, flags=re.I)
    rest = re.sub(r"\b(lease|offer|special|deal)s?\b", "", rest, flags=re.I).strip(" -:|")
    parts = rest.split()
    if not parts or len(rest) > 40: return None   # empty or clearly not a model name
    return {"year": int(ym.group(1)), "model": parts[0], "trim": " ".join(parts[1:])}

def valid(l, today):
    need = ("monthly_payment", "term_months", "miles_per_year", "due_at_signing", "year", "model")
    if any(l.get(k) in (None, "") for k in need): return False
    if not (99 <= l["monthly_payment"] <= 3000): return False
    if l["term_months"] not in range(12, 61): return False
    if not (5000 <= l["miles_per_year"] <= 20000): return False
    if l["due_at_signing"] < l["down_payment"]: return False
    if l["expires"] and l["expires"] < today: return False
    return True

def scrape_source(page, src, debug=False):
    page.goto(src["url"], wait_until="domcontentloaded", timeout=45000)
    try: page.wait_for_selector(src["wait_for"], timeout=20000)
    except PWTimeout: raise RuntimeError("offer cards never appeared (site changed or blocked us)")
    if src.get("zip_input"):
        try:
            page.fill(src["zip_input"], ZIP); page.keyboard.press("Enter"); page.wait_for_timeout(2500)
        except Exception: pass
    page.wait_for_timeout(1500)
    leases = []
    for card in page.query_selector_all(src["card"]):
        title_el = card.query_selector(src["fields"]["title"])
        title = (title_el.inner_text() if title_el else "").strip()
        sel = src["fields"].get("details")
        det = card.query_selector(sel) if sel else None
        text = (det or card).inner_text()
        meta = parse_title(title, src["make"], text)
        if not meta: continue
        img = card.query_selector(src["image"]); img_url = img.get_attribute("src") if img else ""
        if img_url and img_url.startswith("//"): img_url = "https:" + img_url
        lease = {"make": src["make"], **meta, **parse_offer(text), "image_url": img_url or "",
                 "source": src["key"], "source_url": src["url"]}
        if debug: print(json.dumps(lease, indent=1))
        leases.append(lease)
    return dedupe(leases)

def dedupe(rows):
    seen, out = set(), []
    for l in rows:
        k = (l["make"], l["year"], l["model"], l["trim"], l.get("monthly_payment"), l.get("term_months"),
             l.get("miles_per_year"), l.get("due_at_signing"))
        if k not in seen: seen.add(k); out.append(l)
    return out

def probe():
    """Load every source once; report status, how many cards matched, how many parsed into valid leases."""
    today = dt.date.today().isoformat(); out = Path("probe"); out.mkdir(exist_ok=True)
    print(f"{'source':10} {'http':5} {'cards':6} {'valid':6} note")
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1400, "height": 900}, locale="en-US")
        for src in SOURCES:
            page = ctx.new_page(); status, cards, ok, note = "-", 0, 0, ""
            try:
                r = page.goto(src["url"], wait_until="domcontentloaded", timeout=45000); status = r.status if r else "-"
                page.wait_for_timeout(5000)
                cards = len(page.query_selector_all(src["card"]))
                try: ok = len([l for l in scrape_source(page, src) if valid(l, today)])
                except Exception as e: note = str(e)[:60]
                page.screenshot(path=str(out / f"{src['key']}.png")); (out / f"{src['key']}.html").write_text(page.content())
            except Exception as e: note = str(e)[:60]
            print(f"{src['key']:10} {status!s:5} {cards:<6} {ok:<6} {note}"); page.close()
        b.close()
    print("\nValid = 0 with cards > 0: fix title/details selectors. Cards = 0: fix card selector, URL, or you are blocked (open the screenshot).")

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--only"); ap.add_argument("--debug", action="store_true"); ap.add_argument("--probe", action="store_true")
    args = ap.parse_args()
    if args.probe: return probe()
    now = dt.datetime.now(dt.timezone.utc); today = now.date().isoformat()
    prev = json.loads(OUT.read_text()) if OUT.exists() else {"leases": []}
    prev_by_src = {}
    for l in prev["leases"]: prev_by_src.setdefault(l.get("source"), []).append(l)

    final, problems = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(user_agent="Mozilla/5.0 (compatible; ShiftAutoLeaseBot/1.0; +https://www.shift-auto.com)",
                                  viewport={"width": 1400, "height": 900}, locale="en-US", timezone_id="America/New_York")
        for src in SOURCES:
            if args.only and src["key"] != args.only: continue
            page = ctx.new_page()
            try:
                got = [l for l in scrape_source(page, src, args.debug) if valid(l, today)]
                old = prev_by_src.get(src["key"], [])
                if old and len(got) < len(old) * MIN_KEEP_RATIO:
                    problems.append(f"{src['key']}: only {len(got)} valid offers (was {len(old)}); kept previous")
                    got = [l for l in old if (not l["expires"] or l["expires"] >= today)]
                for l in got: l.setdefault("scraped_on", today)
                final += got
                print(f"{src['key']}: {len(got)} offers")
            except Exception as e:
                problems.append(f"{src['key']}: {e}")
                old = [l for l in prev_by_src.get(src["key"], [])
                       if (not l["expires"] or l["expires"] >= today)
                       and (now.date() - dt.date.fromisoformat(l.get("scraped_on", today))).days <= MAX_CARRY_DAYS]
                final += old
            finally:
                page.close()
        browser.close()

    if not final:
        print("No offers at all; leaving existing file untouched.", file=sys.stderr); sys.exit(1)
    for l in final: l.setdefault("scraped_on", today)
    OUT.write_text(json.dumps({"updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                               "disclaimer": DISCLAIMER, "leases": final}, indent=1))
    if problems:
        print("\nPROBLEMS:\n" + "\n".join(problems), file=sys.stderr); sys.exit(1)  # triggers GitHub failure email

if __name__ == "__main__":
    main()
