"""
One entry per brand. Offers pages are for the NY / Long Island zip (ZIP below).

IMPORTANT: the URLs and selectors below are best-effort starting points. I could not
test them against the live sites. Run the probe first:

    python scrape.py --probe            # checks every source, saves screenshots + HTML to probe/
    python scrape.py --only kia --debug # prints exactly what one source extracts

Then fix whichever sources report 0 cards or bad data (inspect the page in Chrome,
right click a deal > Inspect, and put the right selectors in that entry).
"""
ZIP = "11801"

# Broad default selectors. They catch many offer layouts but can be noisy; the
# validator discards anything without full lease terms, and duplicates are removed.
CARD = "[data-testid*='offer' i], [class*='offer-card' i], [class*='offerCard' i], [class*='OfferCard'], [class*='deal-card' i], article[class*='offer' i], li[class*='offer' i]"
TITLE = "h1, h2, h3, h4, [class*='title' i], [class*='model' i]"

def src(key, make, url, card=CARD, title=TITLE, details="", image="img", zip_input=None):
    return {"key": key, "make": make, "url": url, "wait_for": card, "card": card,
            "fields": {"title": title, "details": details}, "image": image,
            "zip_input": zip_input}   # optional CSS selector of a zip box to fill with ZIP

SOURCES = [
    src("nissan",   "Nissan",    f"https://www.nissanusa.com/shopping-tools/current-offers.html?zip={ZIP}"),
    src("lexus",    "Lexus",     f"https://www.lexus.com/offers?zip={ZIP}"),
    src("infiniti", "Infiniti",  f"https://www.infinitiusa.com/offers.html?zip={ZIP}"),
    src("chevy",    "Chevrolet", f"https://www.chevrolet.com/offers?zipcode={ZIP}"),
    src("honda",    "Honda",     f"https://www.honda.com/special-offers?zip={ZIP}"),
    src("bmw",      "BMW",       f"https://www.bmwusa.com/special-offers.html?zip={ZIP}"),
    src("porsche",  "Porsche",   f"https://www.porscheusa.com/offers?zip={ZIP}"),   # Porsche leases are often dealer-level; may need a dealer source
    src("ford",     "Ford",      f"https://www.ford.com/finance/current-offers/?zipcode={ZIP}"),
    src("kia",      "Kia",       f"https://www.kia.com/us/en/offers?zip={ZIP}"),
    src("hyundai",  "Hyundai",   f"https://www.hyundaiusa.com/us/en/offers?zip={ZIP}"),
    src("mazda",    "Mazda",     f"https://www.mazdausa.com/shopping-tools/current-offers?zip={ZIP}"),
    src("genesis",  "Genesis",   f"https://www.genesis.com/us/en/offers.html?zip={ZIP}"),
    src("lincoln",  "Lincoln",   f"https://www.lincoln.com/offers/?zipcode={ZIP}"),
    src("cadillac", "Cadillac",  f"https://www.cadillac.com/offers?zipcode={ZIP}"),
    src("vw",       "Volkswagen",f"https://www.vw.com/en/offers.html?zip={ZIP}"),
    src("subaru",   "Subaru",    f"https://www.subaru.com/current-offers.html?zip={ZIP}"),
    src("jeep",     "Jeep",      f"https://www.jeep.com/offers.html?zip={ZIP}"),
    src("dodge",    "Dodge",     f"https://www.dodge.com/offers.html?zip={ZIP}"),
    src("ram",      "Ram",       f"https://www.ramtrucks.com/offers.html?zip={ZIP}"),
    src("gmc",      "GMC",       f"https://www.gmc.com/offers?zipcode={ZIP}"),
]
