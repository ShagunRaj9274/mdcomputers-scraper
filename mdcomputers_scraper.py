#!/usr/bin/env python3
"""
MDComputers product scraper.

Scrapes product details from https://mdcomputers.in for a given search term,
walking every page of results, and writes the output to CSV and/or JSON.

Example
-------
    python mdcomputers_scraper.py "external harddrive"
    python mdcomputers_scraper.py "nvme ssd" --max-items 50 --out-dir data
    python mdcomputers_scraper.py "rtx 4070" --browser always   # JS fallback

The static (requests + BeautifulSoup) path is tried first because it is fast
and dependency-light.  If the store ever moves the result grid behind
JavaScript, pass --browser auto (the default) and the scraper transparently
retries the page with a headless Chromium via Playwright.

Author: generated for Shagun Raj
License: MIT
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

try:  # urllib3 v1 and v2 keep Retry in different places
    from urllib3.util.retry import Retry
except ImportError:  # pragma: no cover
    from requests.packages.urllib3.util.retry import Retry  # type: ignore

__version__ = "1.0.0"

BASE_URL = "https://mdcomputers.in/"
SEARCH_ROUTE = "product/search"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
    "image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}

log = logging.getLogger("mdcomputers")


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Product:
    """A single product card from the search results grid."""

    name: str = ""
    url: str = ""
    price: float | None = None          # current / selling price in INR
    price_text: str = ""                # price exactly as printed on the page
    old_price: float | None = None      # struck-through MRP, if any
    old_price_text: str = ""
    discount_percent: float | None = None
    currency: str = "INR"
    availability: str = ""              # "In Stock" / "Out Of Stock" / "Pre-Order" / ""
    rating: float | None = None         # 0-5 stars, when the theme renders them
    reviews: int | None = None
    brand: str = ""
    model: str = ""
    image: str = ""
    slug: str = ""
    search_term: str = ""
    page: int | None = None
    scraped_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


CSV_COLUMNS = [f.name for f in fields(Product)]


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
_PRICE_RE = re.compile(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)", re.I)
_BARE_NUMBER_RE = re.compile(r"([\d,]+(?:\.\d{1,2})?)")
_PERCENT_RE = re.compile(r"-?\s*(\d{1,3}(?:\.\d+)?)\s*%")
_SHOWING_RE = re.compile(
    r"Showing\s+(\d[\d,]*)\s+to\s+(\d[\d,]*)\s+of\s+(\d[\d,]*)\s*\((\d+)\s*Pages?\)",
    re.I,
)


def clean_text(value: Any) -> str:
    """Collapse whitespace (including non-breaking spaces) into single spaces."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else value.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def parse_price(text: str) -> float | None:
    """Pull the first rupee amount out of a blob of text."""
    if not text:
        return None
    match = _PRICE_RE.search(text) or _BARE_NUMBER_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def parse_percent(text: str) -> float | None:
    if not text:
        return None
    match = _PERCENT_RE.search(text)
    return float(match.group(1)) if match else None


def first_match(node, selectors: Iterable[str]):
    """Return the first element matching any selector in *selectors*."""
    for selector in selectors:
        found = node.select_one(selector)
        if found is not None:
            return found
    return None


def search_url(term: str, page: int = 1, limit: int | None = None, **extra: Any) -> str:
    """Build an MDComputers search URL (OpenCart `product/search` route)."""
    params: dict[str, Any] = {"route": SEARCH_ROUTE, "search": term}
    if limit:
        params["limit"] = limit
    if page and page > 1:
        params["page"] = page
    params.update({k: v for k, v in extra.items() if v not in (None, "")})
    # safe="/" keeps `route=product/search` readable instead of `product%2Fsearch`
    return f"{BASE_URL}?{urlencode(params, safe='/', quote_via=quote_plus)}"


def absolutize(href: str | None, base: str = BASE_URL) -> str:
    return urljoin(base, href.strip()) if href else ""


def slug_from_url(url: str) -> str:
    if not url:
        return ""
    path = urlparse(url).path.rstrip("/")
    return path.rsplit("/", 1)[-1] if path else ""


def strip_image_resize(url: str) -> str:
    """OpenCart serves `image/cache/foo-228x228.jpg`; recover the full-size path."""
    if not url:
        return ""
    cleaned = re.sub(r"-\d{2,4}x\d{2,4}(?=\.[a-z]{3,4}(?:$|\?))", "", url)
    return cleaned.replace("/image/cache/", "/image/")


# --------------------------------------------------------------------------- #
# HTML parsing
# --------------------------------------------------------------------------- #
CARD_SELECTORS = [
    "div.product-layout",
    "div.product-grid div.product-thumb",
    "div.product-list div.product-thumb",
    "div.product-thumb",
    "div.product-item",
    "li.product-layout",
    "[class*='product-layout']",
]

NAME_SELECTORS = [
    "div.caption h4 a",
    "div.caption h4",
    "div.caption .name a",
    ".name a",
    "h4 a",
    "h4",
    ".product-name a",
    ".product-title a",
    "a.product-name",
]

PRICE_BLOCK_SELECTORS = ["div.price", "p.price", ".price", ".product-price"]
NEW_PRICE_SELECTORS = [
    ".price-new",
    ".price .price-new",
    "span.price-new",
    ".special-price",
    ".price-normal",
]
OLD_PRICE_SELECTORS = [".price-old", "span.price-old", ".old-price", "del", "s"]
DISCOUNT_SELECTORS = [
    ".saving",
    ".sale",
    ".discount",
    "[class*='saving']",
    "[class*='discount']",
    "[class*='percent']",
    ".product-label",
    ".label-sale",
]
IMAGE_SELECTORS = [".image img", "img.img-responsive", "img"]
STOCK_SELECTORS = [
    ".stock",
    ".stock-status",
    ".availability",
    "[class*='stock']",
    "[class*='availability']",
]

_STOCK_WORDS_RE = re.compile(
    r"(out\s*of\s*stock|in\s*stock|pre[-\s]?order|available|sold\s*out|"
    r"back\s*order|2-3\s*days|coming\s*soon)",
    re.I,
)


def _extract_name(card) -> tuple[str, str]:
    """Return (name, url) for a product card, with several fallbacks."""
    node = first_match(card, NAME_SELECTORS)
    name = clean_text(node) if node is not None else ""
    url = ""
    if node is not None:
        url = node.get("href", "") if node.name == "a" else ""
        if not url:
            inner = node.find("a", href=True)
            if inner:
                url = inner["href"]

    if not url or not name:
        # Fall back to any anchor that looks like a product link.
        for anchor in card.find_all("a", href=True):
            href = anchor["href"]
            if "/product/" in href or "product_id=" in href:
                url = url or href
                candidate = clean_text(anchor) or clean_text(anchor.get("title", ""))
                if not name and candidate:
                    name = candidate
                if name and url:
                    break

    if not name:
        img = card.find("img", alt=True)
        if img:
            name = clean_text(img["alt"])

    return name, absolutize(url)


def _extract_prices(card) -> tuple[float | None, str, float | None, str]:
    block = first_match(card, PRICE_BLOCK_SELECTORS) or card

    new_node = first_match(block, NEW_PRICE_SELECTORS)
    old_node = first_match(block, OLD_PRICE_SELECTORS)

    new_text = clean_text(new_node) if new_node is not None else ""
    old_text = clean_text(old_node) if old_node is not None else ""

    if not new_text:
        # No explicit `.price-new`: take rupee amounts in document order and
        # treat the smallest as the selling price when two are present.
        amounts = _PRICE_RE.findall(clean_text(block))
        values = [float(a.replace(",", "")) for a in amounts]
        if len(values) >= 2 and not old_text:
            selling, mrp = min(values[:2]), max(values[:2])
            return selling, f"₹{selling:,.0f}", mrp, f"₹{mrp:,.0f}"
        if values:
            return values[0], f"₹{values[0]:,.0f}", None, ""
        return None, "", None, ""

    return parse_price(new_text), new_text, parse_price(old_text), old_text


def _extract_discount(card, price: float | None, old_price: float | None) -> float | None:
    for node in card.select(", ".join(DISCOUNT_SELECTORS)):
        pct = parse_percent(clean_text(node))
        if pct:
            return round(pct, 2)
    # Some themes only print the badge as loose text such as "-41%".
    pct = parse_percent(clean_text(card))
    if pct:
        return round(pct, 2)
    if price and old_price and old_price > price:
        return round((old_price - price) / old_price * 100, 2)
    return None


def _extract_rating(card) -> tuple[float | None, int | None]:
    stars = card.select(".rating .fa-star, .rating span.fa-star, .fa-star")
    empty = card.select(".fa-star-o, .fa-star.empty")
    rating: float | None = None
    if stars:
        filled = len([s for s in stars if "fa-star-o" not in " ".join(s.get("class", []))])
        if filled or empty:
            rating = float(min(filled, 5))

    node = first_match(card, ["[class*='rating'] [class*='count']", ".rating-count", ".reviews"])
    reviews = None
    if node is not None:
        m = re.search(r"(\d+)", clean_text(node))
        if m:
            reviews = int(m.group(1))
    return rating, reviews


def _extract_availability(card) -> str:
    node = first_match(card, STOCK_SELECTORS)
    if node is not None:
        text = clean_text(node)
        if text:
            return text
    match = _STOCK_WORDS_RE.search(clean_text(card))
    return match.group(0).strip() if match else ""


def _extract_brand_model(card) -> tuple[str, str]:
    text = clean_text(card)
    brand = model = ""
    b = re.search(r"Brand\s*:\s*([^|\n]{1,60}?)(?:\s{2,}|Model\s*:|$)", text, re.I)
    m = re.search(r"(?:Model|Part\s*No\.?|SKU)\s*:\s*([^\s|]{2,40})", text, re.I)
    if b:
        brand = b.group(1).strip()
    if m:
        model = m.group(1).strip()
    return brand, model


def _extract_image(card) -> str:
    node = first_match(card, IMAGE_SELECTORS)
    if node is None:
        return ""
    for attr in ("data-src", "data-original", "data-lazy", "src"):
        value = node.get(attr)
        if value and not value.startswith("data:"):
            return strip_image_resize(absolutize(value))
    return ""


def parse_product_card(card, search_term: str = "", page: int | None = None) -> Product | None:
    """Turn one product card element into a :class:`Product` (or None if empty)."""
    name, url = _extract_name(card)
    if not name and not url:
        return None

    price, price_text, old_price, old_price_text = _extract_prices(card)
    rating, reviews = _extract_rating(card)
    brand, model = _extract_brand_model(card)

    return Product(
        name=name,
        url=url,
        price=price,
        price_text=price_text,
        old_price=old_price,
        old_price_text=old_price_text,
        discount_percent=_extract_discount(card, price, old_price),
        availability=_extract_availability(card),
        rating=rating,
        reviews=reviews,
        brand=brand,
        model=model,
        image=_extract_image(card),
        slug=slug_from_url(url),
        search_term=search_term,
        page=page,
    )


def find_product_cards(soup: BeautifulSoup) -> list:
    """Locate product cards, trying known selectors then a generic fallback."""
    for selector in CARD_SELECTORS:
        cards = soup.select(selector)
        if len(cards) >= 2:
            log.debug("matched %d cards with selector %r", len(cards), selector)
            return cards

    # Generic fallback: group product anchors by their nearest sensible ancestor.
    seen: dict[int, Any] = {}
    for anchor in soup.select("a[href*='/product/'], a[href*='product_id=']"):
        parent = anchor
        for _ in range(4):
            parent = parent.parent
            if parent is None:
                break
            classes = " ".join(parent.get("class", []))
            if parent.name in {"div", "li", "article"} and (
                "product" in classes or "item" in classes or "col-" in classes
            ):
                seen.setdefault(id(parent), parent)
                break
    log.debug("generic fallback matched %d cards", len(seen))
    return list(seen.values())


def parse_result_count(soup: BeautifulSoup) -> tuple[int | None, int | None]:
    """Read OpenCart's 'Showing 1 to 20 of 40 (2 Pages)' footer."""
    match = _SHOWING_RE.search(soup.get_text(" ", strip=True))
    if not match:
        return None, None
    total = int(match.group(3).replace(",", ""))
    pages = int(match.group(4))
    return total, pages


def find_next_page(soup: BeautifulSoup, current_page: int) -> int | None:
    """Return the next page number advertised by the pagination widget."""
    numbers: set[int] = set()
    for anchor in soup.select("ul.pagination a[href], .pagination a[href], a[href*='page=']"):
        query = dict(parse_qsl(urlparse(anchor["href"]).query))
        value = query.get("page")
        if value and value.isdigit():
            numbers.add(int(value))
    later = sorted(n for n in numbers if n > current_page)
    return later[0] if later else None


def parse_search_page(
    html: str, search_term: str = "", page: int | None = None
) -> tuple[list[Product], int | None, int | None]:
    """Parse a search results page -> (products, total_results, total_pages)."""
    soup = BeautifulSoup(html, "html.parser")
    products: list[Product] = []
    for card in find_product_cards(soup):
        product = parse_product_card(card, search_term=search_term, page=page)
        if product and (product.name or product.url):
            products.append(product)
    total, pages = parse_result_count(soup)
    return products, total, pages


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
class Fetcher:
    """HTTP client with retries, plus an optional headless-browser fallback."""

    def __init__(
        self,
        *,
        timeout: int = 30,
        retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
        browser: str = "auto",
        proxy: str | None = None,
    ) -> None:
        self.timeout = timeout
        self.browser_mode = browser
        self.session = requests.Session()
        headers = dict(DEFAULT_HEADERS, **{"User-Agent": user_agent})
        self.session.headers.update(headers)
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

        retry = Retry(
            total=retries,
            connect=retries,
            read=retries,
            status=retries,
            backoff_factor=1.5,
            status_forcelist=(408, 429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self._playwright = None
        self._browser = None

    # -- static ---------------------------------------------------------- #
    def get(self, url: str) -> str:
        log.debug("GET %s", url)
        response = self.session.get(url, timeout=self.timeout)
        response.raise_for_status()
        response.encoding = response.encoding or "utf-8"
        return response.text

    # -- rendered -------------------------------------------------------- #
    def _ensure_browser(self):
        if self._browser is not None:
            return self._browser
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Playwright is not installed. Run:\n"
                "  pip install playwright && playwright install chromium"
            ) from exc
        self._playwright = sync_playwright().start()
        launch_kwargs: dict[str, Any] = {"headless": True}
        exe = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        if exe:
            launch_kwargs["executable_path"] = exe
        self._browser = self._playwright.chromium.launch(**launch_kwargs)
        return self._browser

    def get_rendered(self, url: str) -> str:  # pragma: no cover - needs a browser
        browser = self._ensure_browser()
        context = browser.new_context(
            user_agent=self.session.headers.get("User-Agent", DEFAULT_USER_AGENT),
            locale="en-IN",
        )
        page = context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            try:
                page.wait_for_selector(
                    ", ".join(CARD_SELECTORS[:4]), timeout=min(self.timeout, 15) * 1000
                )
            except Exception:
                page.wait_for_timeout(2500)
            return page.content()
        finally:
            context.close()

    def fetch_page(self, url: str) -> tuple[str, str]:
        """Return (html, how) where *how* is 'static' or 'browser'."""
        if self.browser_mode == "always":
            return self.get_rendered(url), "browser"
        return self.get(url), "static"

    def close(self) -> None:
        self.session.close()
        if self._browser is not None:  # pragma: no cover
            try:
                self._browser.close()
            finally:
                if self._playwright is not None:
                    self._playwright.stop()


# --------------------------------------------------------------------------- #
# Scraper
# --------------------------------------------------------------------------- #
class MDComputersScraper:
    def __init__(
        self,
        fetcher: Fetcher,
        *,
        per_page: int = 100,
        delay: float = 1.0,
        jitter: float = 0.4,
        max_pages: int | None = None,
        max_items: int | None = None,
        save_html_dir: str | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.per_page = per_page
        self.delay = delay
        self.jitter = jitter
        self.max_pages = max_pages
        self.max_items = max_items
        self.save_html_dir = save_html_dir
        self.total_results: int | None = None

    def _sleep(self) -> None:
        if self.delay > 0:
            time.sleep(self.delay + random.uniform(0, self.jitter))

    def _dump(self, html: str, term: str, page: int) -> None:
        if not self.save_html_dir:
            return
        os.makedirs(self.save_html_dir, exist_ok=True)
        safe = re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-") or "search"
        path = os.path.join(self.save_html_dir, f"{safe}-page{page}.html")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(html)
        log.info("saved raw HTML -> %s", path)

    def scrape(self, term: str) -> Iterator[Product]:
        page = 1
        seen: set[str] = set()
        emitted = 0
        total_pages: int | None = None

        while True:
            url = search_url(term, page=page, limit=self.per_page)
            log.info("Fetching page %s: %s", page, url)
            html, how = self.fetcher.fetch_page(url)
            products, total, pages = parse_search_page(html, search_term=term, page=page)

            # If nothing parsed statically, the grid may be JS-rendered.
            if not products and how == "static" and self.fetcher.browser_mode == "auto":
                log.warning("No products parsed statically; retrying page %s with a browser", page)
                try:
                    html = self.fetcher.get_rendered(url)
                    how = "browser"
                    products, total, pages = parse_search_page(
                        html, search_term=term, page=page
                    )
                except RuntimeError as exc:
                    log.error("%s", exc)

            self._dump(html, term, page)

            if total is not None:
                self.total_results = total
            if pages is not None:
                total_pages = pages

            log.info("Page %s (%s): %d product(s)", page, how, len(products))
            if not products:
                if page == 1:
                    log.warning(
                        "No products found for %r. Re-run with --save-html debug/ "
                        "and inspect the markup, or try --browser always.",
                        term,
                    )
                break

            new_on_page = 0
            for product in products:
                key = product.url or f"{product.name}|{product.price}"
                if key in seen:
                    continue
                seen.add(key)
                new_on_page += 1
                emitted += 1
                yield product
                if self.max_items and emitted >= self.max_items:
                    log.info("Reached --max-items limit (%d)", self.max_items)
                    return

            if new_on_page == 0:
                log.info("Page %s repeated earlier results; stopping.", page)
                break
            if self.max_pages and page >= self.max_pages:
                log.info("Reached --max-pages limit (%d)", self.max_pages)
                break
            if total_pages is not None and page >= total_pages:
                break
            if self.total_results is not None and emitted >= self.total_results:
                break

            soup = BeautifulSoup(html, "html.parser")
            next_page = find_next_page(soup, page)
            if next_page is None:
                if total_pages is None and len(products) >= self.per_page:
                    next_page = page + 1  # pagination widget missing but page was full
                else:
                    break
            page = next_page
            self._sleep()


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def write_csv(products: list[Product], path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for product in products:
            writer.writerow(product.as_dict())


def write_json(products: list[Product], path: str, meta: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    payload = {"meta": meta, "products": [p.as_dict() for p in products]}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)


def print_table(products: list[Product], limit: int = 20) -> None:
    if not products:
        return
    width = min(60, max((len(p.name) for p in products[:limit]), default=20))
    print(f"\n{'#':>3}  {'PRODUCT'.ljust(width)}  {'PRICE':>10}  {'MRP':>10}  {'OFF':>6}")
    print("-" * (width + 38))
    for index, product in enumerate(products[:limit], start=1):
        name = (product.name[: width - 1] + "…") if len(product.name) > width else product.name
        price = f"₹{product.price:,.0f}" if product.price is not None else "-"
        mrp = f"₹{product.old_price:,.0f}" if product.old_price is not None else "-"
        off = f"{product.discount_percent:.0f}%" if product.discount_percent else "-"
        print(f"{index:>3}  {name.ljust(width)}  {price:>10}  {mrp:>10}  {off:>6}")
    if len(products) > limit:
        print(f"... and {len(products) - limit} more")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mdcomputers_scraper",
        description="Scrape product details from mdcomputers.in for a search term.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            '  python mdcomputers_scraper.py "external harddrive"\n'
            '  python mdcomputers_scraper.py "nvme ssd" --max-items 40 --out-dir data\n'
            '  python mdcomputers_scraper.py "rtx 4070" --browser always -v\n'
        ),
    )
    parser.add_argument("search", nargs="+", help="search term, e.g. external harddrive")
    parser.add_argument("--out-dir", default="output", help="output directory (default: output)")
    parser.add_argument("--basename", default=None, help="output file basename (default: slug of the search term)")
    parser.add_argument("--format", choices=["csv", "json", "both"], default="both",
                        help="what to write (default: both)")
    parser.add_argument("--limit", type=int, default=100, dest="per_page",
                        help="products requested per page (default: 100)")
    parser.add_argument("--max-pages", type=int, default=None, help="stop after N pages")
    parser.add_argument("--max-items", type=int, default=None, help="stop after N products")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="seconds to wait between pages (default: 1.0) — please be polite")
    parser.add_argument("--timeout", type=int, default=30, help="per-request timeout in seconds")
    parser.add_argument("--retries", type=int, default=3, help="retry attempts per request")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="override the User-Agent")
    parser.add_argument("--proxy", default=None, help="http(s) proxy URL")
    parser.add_argument("--browser", choices=["auto", "never", "always"], default="auto",
                        help="headless-browser fallback for JS-rendered results (default: auto)")
    parser.add_argument("--save-html", metavar="DIR", default=None,
                        help="dump each fetched page's HTML here (for debugging selectors)")
    parser.add_argument("--no-table", action="store_true", help="do not print the preview table")
    parser.add_argument("-q", "--quiet", action="store_true", help="only log warnings and errors")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    level = logging.DEBUG if args.verbose else logging.WARNING if args.quiet else logging.INFO
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")

    term = " ".join(args.search).strip()
    if not term:
        print("error: empty search term", file=sys.stderr)
        return 2

    basename = args.basename or (re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-") or "search")

    fetcher = Fetcher(
        timeout=args.timeout,
        retries=args.retries,
        user_agent=args.user_agent,
        browser=args.browser,
        proxy=args.proxy,
    )
    scraper = MDComputersScraper(
        fetcher,
        per_page=args.per_page,
        delay=args.delay,
        max_pages=args.max_pages,
        max_items=args.max_items,
        save_html_dir=args.save_html,
    )

    started = time.time()
    products: list[Product] = []
    try:
        for product in scraper.scrape(term):
            products.append(product)
    except KeyboardInterrupt:
        log.warning("Interrupted — writing what was collected so far.")
    except requests.RequestException as exc:
        log.error("Network error: %s", exc)
        if not products:
            return 1
    finally:
        fetcher.close()

    if not products:
        log.error("No products scraped for %r.", term)
        return 1

    meta = {
        "search_term": term,
        "source": search_url(term, limit=args.per_page),
        "product_count": len(products),
        "total_results_reported": scraper.total_results,
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scraper_version": __version__,
        "elapsed_seconds": round(time.time() - started, 2),
    }

    written: list[str] = []
    if args.format in ("csv", "both"):
        path = os.path.join(args.out_dir, f"{basename}.csv")
        write_csv(products, path)
        written.append(path)
    if args.format in ("json", "both"):
        path = os.path.join(args.out_dir, f"{basename}.json")
        write_json(products, path, meta)
        written.append(path)

    if not args.no_table and not args.quiet:
        print_table(products)

    print(f"\nScraped {len(products)} product(s) for '{term}' in {meta['elapsed_seconds']}s")
    for path in written:
        print(f"  -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
