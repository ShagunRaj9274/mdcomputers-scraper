# MDComputers Scraper

A small, dependency-light Python scraper that pulls product details from
[mdcomputers.in](https://mdcomputers.in) for any search term and saves them to
**CSV** and **JSON**.

```
python mdcomputers_scraper.py "external harddrive"
```

The store runs OpenCart, so search results live at
`https://mdcomputers.in/?route=product/search&search=<term>` — the scraper builds
that URL for you, walks every page of results, and de-duplicates as it goes.

---

## Features

- **One command per search term** — `python mdcomputers_scraper.py "nvme ssd"`
- **Full pagination** — reads `Showing 1 to 20 of 40 (2 Pages)` and follows the
  pager until it runs out (bounded by `--max-pages` / `--max-items`)
- **CSV + JSON output**, JSON wrapped with run metadata
- **Resilient extraction** — layered CSS selectors with regex fallbacks, so a
  theme tweak on the store doesn't immediately break everything
- **Headless-browser fallback** — if the grid ever moves behind JavaScript, the
  scraper auto-retries the page with Playwright (`--browser auto`, the default)
- **Polite by default** — retry/backoff on 429 & 5xx, 1s delay + jitter between
  pages, real browser headers
- **Offline test suite** — parser tests run against a saved HTML fixture

## Fields collected

| Field | Description |
|---|---|
| `name` | Product title |
| `url` | Absolute product page URL |
| `price` / `price_text` | Selling price as a number, and as printed (`₹9,140`) |
| `old_price` / `old_price_text` | Struck-through MRP, when shown |
| `discount_percent` | From the badge if present, otherwise computed |
| `currency` | Always `INR` |
| `availability` | `In Stock` / `Out Of Stock` / `Pre-Order` / `""` |
| `rating`, `reviews` | Star rating and review count, when the theme renders them |
| `brand`, `model` | Parsed from the card when labelled |
| `image` | Full-size image URL (OpenCart resize suffix stripped) |
| `slug` | URL slug, handy as a stable-ish key |
| `search_term`, `page`, `scraped_at` | Provenance for each row |

---

## Install

Requires Python 3.10+.

```bash
git clone https://github.com/<your-username>/mdcomputers-scraper.git
cd mdcomputers-scraper

python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Optional, only for the JavaScript fallback:

```bash
pip install playwright && playwright install chromium
```

## Usage

```bash
# basic — writes output/external-harddrive.csv and .json
python mdcomputers_scraper.py "external harddrive"

# cap the work and choose where output lands
python mdcomputers_scraper.py "nvme ssd" --max-items 50 --out-dir data --format csv

# force the headless browser (useful if the static parse returns nothing)
python mdcomputers_scraper.py "rtx 4070" --browser always -v

# save the raw HTML so you can inspect selectors when something breaks
python mdcomputers_scraper.py "ddr5 ram" --max-pages 1 --save-html debug/
```

### Options

```
positional:
  search                 search term, e.g. external harddrive

options:
  --out-dir DIR          output directory (default: output)
  --basename NAME        output file basename (default: slug of the search term)
  --format {csv,json,both}
  --limit N              products requested per page (default: 100)
  --max-pages N          stop after N pages
  --max-items N          stop after N products
  --delay SECONDS        wait between pages (default: 1.0)
  --timeout SECONDS      per-request timeout (default: 30)
  --retries N            retry attempts per request (default: 3)
  --user-agent UA        override the User-Agent
  --proxy URL            http(s) proxy
  --browser {auto,never,always}
                         headless-browser fallback (default: auto)
  --save-html DIR        dump fetched HTML for debugging
  --no-table             skip the preview table
  -q / -v                quieter / debug logging
```

### Sample output

```
  #  PRODUCT                                                    PRICE       MRP     OFF
------------------------------------------------------------------------------------------
  1  Seagate Expansion 1TB External Hard Drive (STKM1000400)   ₹9,140   ₹10,000      9%
  2  Western Digital Elements 1TB Portable Hard Disk           ₹9,299   ₹14,000     34%
  3  Pioneer XS03 External SSD 480GB                           ₹5,999         -       -

Scraped 40 product(s) for 'external harddrive' in 6.31s
  -> output/external-harddrive.csv
  -> output/external-harddrive.json
```

`output/external-harddrive.json`:

```json
{
  "meta": {
    "search_term": "external harddrive",
    "source": "https://mdcomputers.in/?route=product/search&search=external+harddrive&limit=100",
    "product_count": 40,
    "total_results_reported": 40,
    "scraped_at": "2026-08-18T15:20:59+00:00",
    "scraper_version": "1.0.0"
  },
  "products": [
    {
      "name": "Seagate Expansion 1TB External Hard Drive (STKM1000400)",
      "url": "https://mdcomputers.in/product/seagate-expansion-1tb-external-hard-drive-stkm1000400",
      "price": 9140.0,
      "price_text": "₹9,140",
      "old_price": 10000.0,
      "discount_percent": 9.0,
      "currency": "INR",
      "availability": "In Stock",
      "rating": 4.0,
      "image": "https://mdcomputers.in/image/catalog/seagate/expansion-1tb.jpg",
      "slug": "seagate-expansion-1tb-external-hard-drive-stkm1000400",
      "search_term": "external harddrive",
      "page": 1,
      "scraped_at": "2026-08-18T15:20:59+00:00"
    }
  ]
}
```

## Use it as a library

```python
from mdcomputers_scraper import Fetcher, MDComputersScraper, write_csv

fetcher = Fetcher()
scraper = MDComputersScraper(fetcher, per_page=100, delay=1.0, max_items=25)
products = list(scraper.scrape("external harddrive"))
fetcher.close()

write_csv(products, "hdds.csv")
print(products[0].name, products[0].price)
```

`scraper.scrape()` is a generator, so you can stream rows straight into a
database or a queue instead of buffering them.

## Tests

```bash
pip install pytest
pytest -q
```

The suite parses `tests/fixtures/search_sample.html` — no network calls — and
covers price/percent parsing, relative-URL handling, lazy-loaded images,
discount computation, pagination discovery and the result-count footer.

## When the store changes its markup

Scrapers rot; this one is built to be repaired quickly.

1. `python mdcomputers_scraper.py "ssd" --max-pages 1 --save-html debug/ -v`
2. Open `debug/ssd-page1.html` and find the real class names.
3. Add them to the relevant selector list near the top of
   `mdcomputers_scraper.py` (`CARD_SELECTORS`, `NAME_SELECTORS`,
   `NEW_PRICE_SELECTORS`, …). They are tried in order, so new entries can go
   first without removing the old ones.
4. Drop the new markup into `tests/fixtures/` and add a test.

If page 1 parses zero products, that usually means the grid is being rendered
client-side — try `--browser always`.

## Notes on responsible use

This is intended for personal price research and learning. Please:

- keep `--delay` at 1s or more and avoid running it in a tight loop,
- check `https://mdcomputers.in/robots.txt` and the site's terms before any
  large or automated run,
- don't republish scraped data as your own, and cache results rather than
  re-fetching the same pages.

Prices and availability are whatever the page showed at `scraped_at` — treat
the output as a snapshot, not a live feed.

## License

MIT — see [LICENSE](LICENSE).
