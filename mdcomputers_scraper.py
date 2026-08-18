#!/usr/bin/env python3
"""
MDComputers Product Scraper

Scrapes product details from:
https://mdcomputers.in/

Example:
    python mdcomputers_scraper.py "external harddrive"

    python mdcomputers_scraper.py "external harddrive" --max-pages 1

    python mdcomputers_scraper.py "external harddrive" --max-items 20

    python mdcomputers_scraper.py "external harddrive" --save-html debug/ -v

    python mdcomputers_scraper.py "rtx 4070" --browser always

Outputs:
    CSV
    JSON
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
from typing import Any

from urllib.parse import (
    parse_qsl,
    quote_plus,
    urlencode,
    urljoin,
    urlparse,
)

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

try:
    from urllib3.util.retry import Retry
except ImportError:
    from requests.packages.urllib3.util.retry import Retry


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

__version__ = "2.0.0"

BASE_URL = "https://mdcomputers.in/"
SEARCH_ROUTE = "product/search"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}


log = logging.getLogger("mdcomputers")


# ---------------------------------------------------------------------------
# Product model
# ---------------------------------------------------------------------------

@dataclass
class Product:

    name: str = ""

    url: str = ""

    price: float | None = None

    price_text: str = ""

    old_price: float | None = None

    old_price_text: str = ""

    discount_percent: float | None = None

    currency: str = "INR"

    availability: str = ""

    rating: float | None = None

    reviews: int | None = None

    brand: str = ""

    model: str = ""

    image: str = ""

    slug: str = ""

    search_term: str = ""

    page: int | None = None

    scraped_at: str = field(
        default_factory=lambda:
        datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


CSV_COLUMNS = [
    f.name
    for f in fields(Product)
]


# ---------------------------------------------------------------------------
# Regex helpers
# ---------------------------------------------------------------------------

RUPEE_RE = re.compile(
    r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)",
    re.I
)

NUMBER_RE = re.compile(
    r"([\d,]+(?:\.\d{1,2})?)"
)

PERCENT_RE = re.compile(
    r"-?\s*(\d{1,3}(?:\.\d+)?)\s*%"
)

SHOWING_RE = re.compile(
    r"Showing\s+"
    r"(\d[\d,]*)\s+to\s+"
    r"(\d[\d,]*)\s+of\s+"
    r"(\d[\d,]*)"
    r"\s*\((\d+)\s*Pages?\)",
    re.I
)


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def clean_text(value: Any) -> str:

    if value is None:
        return ""

    if isinstance(value, str):
        text = value
    else:
        text = value.get_text(" ", strip=True)

    text = text.replace("\xa0", " ")

    return re.sub(r"\s+", " ", text).strip()


def parse_price(text: str) -> float | None:

    if not text:
        return None

    match = RUPEE_RE.search(text)

    if not match:
        return None

    try:
        return float(
            match.group(1).replace(",", "")
        )
    except ValueError:
        return None


def parse_percent(text: str) -> float | None:

    if not text:
        return None

    match = PERCENT_RE.search(text)

    if not match:
        return None

    try:
        return float(match.group(1))
    except ValueError:
        return None


def absolutize(
    href: str | None,
    base: str = BASE_URL
) -> str:

    if not href:
        return ""

    return urljoin(
        base,
        href.strip()
    )


def slug_from_url(url: str) -> str:

    if not url:
        return ""

    path = urlparse(url).path.rstrip("/")

    if not path:
        return ""

    return path.rsplit("/", 1)[-1]


def strip_image_resize(url: str) -> str:

    if not url:
        return ""

    url = re.sub(
        r"-\d{2,4}x\d{2,4}(?=\.[a-zA-Z]{3,5}(?:$|\?))",
        "",
        url
    )

    return url.replace(
        "/image/cache/",
        "/image/"
    )


# ---------------------------------------------------------------------------
# Search URL
# ---------------------------------------------------------------------------

def search_url(
    term: str,
    page: int = 1,
    limit: int = 100
) -> str:

    params = {
        "route": SEARCH_ROUTE,
        "search": term,
        "limit": limit,
    }

    if page > 1:
        params["page"] = page

    return (
        f"{BASE_URL}?"
        f"{urlencode(params, safe='/', quote_via=quote_plus)}"
    )


# ---------------------------------------------------------------------------
# IMPORTANT:
# MDComputers current HTML structure
# ---------------------------------------------------------------------------

CARD_SELECTORS = [

    # Current MDComputers structure
    "div.product-grid-item",

    "div.product-grid-item.product-hover-icons",

    # Generic fallbacks
    "div.product-layout",

    "div.product-thumb",

    "div.product-item",

    "li.product-layout",

    "[class*='product-layout']",
]


# Current product title structure:
#
# <h3 class="product-entities-title">
#     <a href="...">
#         EK-Loop Connect External USB Cable
#     </a>
# </h3>

NAME_SELECTORS = [

    "h3.product-entities-title a",

    "h3.product-entities-title",

    "h3 a",

    ".product-entities-title a",

    ".product-entities-title",

    ".caption h4 a",

    ".caption h4",

    ".caption .name a",

    ".name a",

    ".product-name a",

    ".product-title a",

    "h4 a",

    "h4",
]


# Current MDComputers price structure:
#
# <div class="price">
#     <ins>
#         <span class="amount">₹...</span>
#     </ins>
#     <del>
#         <span class="amount">₹...</span>
#     </del>
# </div>

PRICE_BLOCK_SELECTORS = [

    "div.price",

    ".price",

    ".product-price",

    "p.price",
]


NEW_PRICE_SELECTORS = [

    ".price ins .amount",

    ".price ins",

    "ins .amount",

    "ins",

    ".price-new",

    ".special-price",

    ".price-normal",
]


OLD_PRICE_SELECTORS = [

    ".price del .amount",

    ".price del",

    "del .amount",

    "del",

    ".price-old",

    ".old-price",

    "s",
]


IMAGE_SELECTORS = [

    ".product-element-top img",

    ".product-image-link img",

    ".product-wrapper img",

    ".image img",

    "img",
]


STOCK_SELECTORS = [

    ".stock",

    ".stock-status",

    ".availability",

    "[class*='stock']",

    "[class*='availability']",
]


# ---------------------------------------------------------------------------
# Product name extraction
# ---------------------------------------------------------------------------

def extract_name(card) -> tuple[str, str]:

    name = ""
    url = ""

    # Try known selectors first
    for selector in NAME_SELECTORS:

        node = card.select_one(selector)

        if node is None:
            continue

        candidate_name = clean_text(node)

        if candidate_name:

            name = candidate_name

            if node.name == "a":

                url = node.get("href", "")

            else:

                link = node.find(
                    "a",
                    href=True
                )

                if link:
                    url = link["href"]

            break

    # Fallback: product URL
    if not url:

        for anchor in card.find_all(
            "a",
            href=True
        ):

            href = anchor.get("href", "")

            if "/product/" in href:

                url = href

                if not name:

                    name = (
                        clean_text(anchor)
                        or clean_text(
                            anchor.get("title", "")
                        )
                    )

                break

    # Fallback: image alt
    if not name:

        image = card.find(
            "img",
            alt=True
        )

        if image:

            name = clean_text(
                image.get("alt", "")
            )

    return (
        name,
        absolutize(url)
    )


# ---------------------------------------------------------------------------
# Price extraction
# ---------------------------------------------------------------------------

def extract_prices(
    card
) -> tuple[
    float | None,
    str,
    float | None,
    str
]:

    price_block = None

    for selector in PRICE_BLOCK_SELECTORS:

        node = card.select_one(selector)

        if node is not None:

            price_block = node

            break

    if price_block is None:

        price_block = card

    # Current price
    new_node = None

    for selector in NEW_PRICE_SELECTORS:

        node = price_block.select_one(
            selector
        )

        if node is not None:

            new_node = node

            break

    # Old price / MRP
    old_node = None

    for selector in OLD_PRICE_SELECTORS:

        node = price_block.select_one(
            selector
        )

        if node is not None:

            old_node = node

            break

    new_text = (
        clean_text(new_node)
        if new_node is not None
        else ""
    )

    old_text = (
        clean_text(old_node)
        if old_node is not None
        else ""
    )

    price = parse_price(new_text)

    old_price = parse_price(old_text)

    # If selectors fail, inspect every rupee amount
    if price is None:

        all_text = clean_text(
            price_block
        )

        amounts = RUPEE_RE.findall(
            all_text
        )

        values = []

        for amount in amounts:

            try:

                values.append(
                    float(
                        amount.replace(
                            ",",
                            ""
                        )
                    )
                )

            except ValueError:
                pass

        if len(values) >= 2:

            # Normally:
            # selling price < MRP

            price = min(
                values
            )

            old_price = max(
                values
            )

            new_text = (
                f"₹{price:,.0f}"
            )

            old_text = (
                f"₹{old_price:,.0f}"
            )

        elif len(values) == 1:

            price = values[0]

            new_text = (
                f"₹{price:,.0f}"
            )

    return (
        price,
        new_text,
        old_price,
        old_text
    )


# ---------------------------------------------------------------------------
# Discount
# ---------------------------------------------------------------------------

def extract_discount(
    card,
    price: float | None,
    old_price: float | None
) -> float | None:

    # Look for visible discount badge
    for node in card.select(
        ".product-label, "
        ".onsale, "
        ".discount, "
        ".saving, "
        "[class*='discount'], "
        "[class*='percent']"
    ):

        percentage = parse_percent(
            clean_text(node)
        )

        if percentage is not None:

            return round(
                percentage,
                2
            )

    # Fallback: inspect entire card
    percentage = parse_percent(
        clean_text(card)
    )

    if percentage is not None:

        return round(
            percentage,
            2
        )

    # Calculate ourselves
    if (
        price is not None
        and old_price is not None
        and old_price > price
    ):

        return round(
            (
                (old_price - price)
                / old_price
            ) * 100,
            2
        )

    return None


# ---------------------------------------------------------------------------
# Image extraction
# ---------------------------------------------------------------------------

def extract_image(card) -> str:

    node = None

    for selector in IMAGE_SELECTORS:

        candidate = card.select_one(
            selector
        )

        if candidate is not None:

            node = candidate

            break

    if node is None:
        return ""

    for attribute in (
        "data-src",
        "data-original",
        "data-lazy",
        "src",
    ):

        value = node.get(
            attribute
        )

        if (
            value
            and not value.startswith("data:")
        ):

            return strip_image_resize(
                absolutize(value)
            )

    return ""


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------

def extract_availability(card) -> str:

    for selector in STOCK_SELECTORS:

        node = card.select_one(
            selector
        )

        if node is not None:

            text = clean_text(node)

            if text:

                return text

    text = clean_text(card)

    patterns = [
        r"Out\s*Of\s*Stock",
        r"In\s*Stock",
        r"Pre[-\s]?Order",
        r"Sold\s*Out",
        r"Coming\s*Soon",
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            text,
            re.I
        )

        if match:

            return match.group(0)

    return ""


# ---------------------------------------------------------------------------
# Rating
# ---------------------------------------------------------------------------

def extract_rating(
    card
) -> tuple[
    float | None,
    int | None
]:

    rating = None

    # Try data-rating attributes
    for node in card.select(
        "[data-rating]"
    ):

        value = node.get(
            "data-rating"
        )

        try:

            rating = float(value)

            break

        except (
            TypeError,
            ValueError
        ):

            pass

    # Count filled stars
    if rating is None:

        stars = card.select(
            ".fa-star"
        )

        if stars:

            rating = float(
                min(
                    len(stars),
                    5
                )
            )

    # Reviews
    reviews = None

    for selector in (
        ".rating-count",
        ".reviews",
        "[class*='review']",
    ):

        node = card.select_one(
            selector
        )

        if node is None:
            continue

        match = re.search(
            r"(\d+)",
            clean_text(node)
        )

        if match:

            reviews = int(
                match.group(1)
            )

            break

    return (
        rating,
        reviews
    )


# ---------------------------------------------------------------------------
# Brand/model
# ---------------------------------------------------------------------------

def extract_brand_model(
    card
) -> tuple[str, str]:

    text = clean_text(card)

    brand = ""
    model = ""

    brand_match = re.search(
        r"Brand\s*:\s*([^|]+)",
        text,
        re.I
    )

    if brand_match:

        brand = clean_text(
            brand_match.group(1)
        )

    model_match = re.search(
        r"(?:Model|Part\s*No\.?|SKU)"
        r"\s*:\s*([^|]+)",
        text,
        re.I
    )

    if model_match:

        model = clean_text(
            model_match.group(1)
        )

    return (
        brand,
        model
    )


# ---------------------------------------------------------------------------
# Parse single card
# ---------------------------------------------------------------------------

def parse_product_card(
    card,
    search_term: str = "",
    page: int | None = None
) -> Product | None:

    name, url = extract_name(
        card
    )

    # Ignore non-product cards
    if not name and not url:
        return None

    (
        price,
        price_text,
        old_price,
        old_price_text
    ) = extract_prices(
        card
    )

    discount = extract_discount(
        card,
        price,
        old_price
    )

    availability = extract_availability(
        card
    )

    rating, reviews = extract_rating(
        card
    )

    brand, model = extract_brand_model(
        card
    )

    image = extract_image(
        card
    )

    slug = slug_from_url(
        url
    )

    return Product(
        name=name,
        url=url,
        price=price,
        price_text=price_text,
        old_price=old_price,
        old_price_text=old_price_text,
        discount_percent=discount,
        currency="INR",
        availability=availability,
        rating=rating,
        reviews=reviews,
        brand=brand,
        model=model,
        image=image,
        slug=slug,
        search_term=search_term,
        page=page,
    )


# ---------------------------------------------------------------------------
# Find product cards
# ---------------------------------------------------------------------------

def find_product_cards(
    soup: BeautifulSoup
) -> list:

    for selector in CARD_SELECTORS:

        cards = soup.select(
            selector
        )

        if len(cards) >= 2:

            log.debug(
                "Matched %d cards using selector: %s",
                len(cards),
                selector
            )

            return cards

    # Generic fallback
    seen = {}

    for anchor in soup.select(
        "a[href*='/product/']"
    ):

        parent = anchor

        for _ in range(6):

            parent = parent.parent

            if parent is None:
                break

            if parent.name not in {
                "div",
                "li",
                "article"
            }:
                continue

            classes = " ".join(
                parent.get(
                    "class",
                    []
                )
            )

            if (
                "product" in classes
                or "item" in classes
                or "col-" in classes
            ):

                seen[id(parent)] = parent

                break

    log.debug(
        "Generic fallback matched %d cards",
        len(seen)
    )

    return list(
        seen.values()
    )


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------

def parse_result_count(
    soup: BeautifulSoup
) -> tuple[
    int | None,
    int | None
]:

    text = soup.get_text(
        " ",
        strip=True
    )

    match = SHOWING_RE.search(
        text
    )

    if not match:

        return (
            None,
            None
        )

    total = int(
        match.group(3).replace(
            ",",
            ""
        )
    )

    pages = int(
        match.group(4)
    )

    return (
        total,
        pages
    )


def find_next_page(
    soup: BeautifulSoup,
    current_page: int
) -> int | None:

    numbers = set()

    for anchor in soup.select(
        "a[href*='page=']"
    ):

        href = anchor.get(
            "href",
            ""
        )

        query = dict(
            parse_qsl(
                urlparse(
                    href
                ).query
            )
        )

        value = query.get(
            "page"
        )

        if value and value.isdigit():

            number = int(
                value
            )

            if number > current_page:

                numbers.add(
                    number
                )

    later = sorted(
        numbers
    )

    if later:

        return later[0]

    return None


# ---------------------------------------------------------------------------
# Parse search page
# ---------------------------------------------------------------------------

def parse_search_page(
    html: str,
    search_term: str = "",
    page: int | None = None
) -> tuple[
    list[Product],
    int | None,
    int | None
]:

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    cards = find_product_cards(
        soup
    )

    products = []

    log.debug(
        "Found %d possible product cards",
        len(cards)
    )

    for card in cards:

        product = parse_product_card(
            card,
            search_term=search_term,
            page=page
        )

        if product:

            products.append(
                product
            )

    total, pages = parse_result_count(
        soup
    )

    return (
        products,
        total,
        pages
    )


# ---------------------------------------------------------------------------
# HTTP Fetcher
# ---------------------------------------------------------------------------

class Fetcher:

    def __init__(
        self,
        timeout: int = 30,
        retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
        browser: str = "auto",
        proxy: str | None = None,
    ):

        self.timeout = timeout

        self.browser_mode = browser

        self.session = requests.Session()

        headers = dict(
            DEFAULT_HEADERS
        )

        headers["User-Agent"] = (
            user_agent
        )

        self.session.headers.update(
            headers
        )

        if proxy:

            self.session.proxies.update(
                {
                    "http": proxy,
                    "https": proxy
                }
            )

        retry = Retry(
            total=retries,
            connect=retries,
            read=retries,
            status=retries,
            backoff_factor=1.5,
            status_forcelist=(
                408,
                429,
                500,
                502,
                503,
                504
            ),
            allowed_methods=frozenset(
                {
                    "GET",
                    "HEAD"
                }
            ),
            raise_on_status=False,
        )

        adapter = HTTPAdapter(
            max_retries=retry
        )

        self.session.mount(
            "https://",
            adapter
        )

        self.session.mount(
            "http://",
            adapter
        )

        self._playwright = None
        self._browser = None

    # ------------------------------------------------------------------

    def get(
        self,
        url: str
    ) -> str:

        log.debug(
            "GET %s",
            url
        )

        response = self.session.get(
            url,
            timeout=self.timeout
        )

        response.raise_for_status()

        response.encoding = (
            response.encoding
            or "utf-8"
        )

        return response.text

    # ------------------------------------------------------------------

    def _ensure_browser(self):

        if self._browser is not None:

            return self._browser

        try:

            from playwright.sync_api import (
                sync_playwright
            )

        except ImportError as exc:

            raise RuntimeError(
                "\nPlaywright is not installed.\n"
                "Run:\n"
                "pip install playwright\n"
                "playwright install chromium\n"
            ) from exc

        self._playwright = (
            sync_playwright()
            .start()
        )

        self._browser = (
            self._playwright
            .chromium
            .launch(
                headless=True
            )
        )

        return self._browser

    # ------------------------------------------------------------------

    def get_rendered(
        self,
        url: str
    ) -> str:

        browser = (
            self._ensure_browser()
        )

        context = browser.new_context(
            user_agent=self.session.headers.get(
                "User-Agent",
                DEFAULT_USER_AGENT
            ),
            locale="en-IN"
        )

        page = context.new_page()

        try:

            page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout * 1000
            )

            try:

                page.wait_for_selector(
                    "div.product-grid-item",
                    timeout=min(
                        self.timeout,
                        15
                    ) * 1000
                )

            except Exception:

                page.wait_for_timeout(
                    2500
                )

            return page.content()

        finally:

            context.close()

    # ------------------------------------------------------------------

    def fetch_page(
        self,
        url: str
    ) -> tuple[str, str]:

        if self.browser_mode == "always":

            return (
                self.get_rendered(url),
                "browser"
            )

        html = self.get(url)

        return (
            html,
            "static"
        )

    # ------------------------------------------------------------------

    def close(self):

        self.session.close()

        if self._browser is not None:

            try:

                self._browser.close()

            finally:

                if self._playwright is not None:

                    self._playwright.stop()


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------

class MDComputersScraper:

    def __init__(
        self,
        fetcher: Fetcher,
        per_page: int = 100,
        delay: float = 1.0,
        jitter: float = 0.4,
        max_pages: int | None = None,
        max_items: int | None = None,
        save_html_dir: str | None = None,
    ):

        self.fetcher = fetcher

        self.per_page = per_page

        self.delay = delay

        self.jitter = jitter

        self.max_pages = max_pages

        self.max_items = max_items

        self.save_html_dir = (
            save_html_dir
        )

        self.total_results = None

    def _sleep(self):

        if self.delay > 0:

            time.sleep(
                self.delay
                + random.uniform(
                    0,
                    self.jitter
                )
            )

    def _dump(
        self,
        html: str,
        term: str,
        page: int
    ):

        if not self.save_html_dir:
            return

        os.makedirs(
            self.save_html_dir,
            exist_ok=True
        )

        safe = re.sub(
            r"[^a-z0-9]+",
            "-",
            term.lower()
        ).strip("-")

        if not safe:
            safe = "search"

        path = os.path.join(
            self.save_html_dir,
            f"{safe}-page{page}.html"
        )

        with open(
            path,
            "w",
            encoding="utf-8"
        ) as handle:

            handle.write(
                html
            )

        log.info(
            "Saved raw HTML -> %s",
            path
        )

    def scrape(
        self,
        term: str
    ):

        page = 1

        seen = set()

        emitted = 0

        total_pages = None

        while True:

            url = search_url(
                term,
                page=page,
                limit=self.per_page
            )

            log.info(
                "Fetching page %s: %s",
                page,
                url
            )

            html, method = (
                self.fetcher.fetch_page(
                    url
                )
            )

            (
                products,
                total,
                pages
            ) = parse_search_page(
                html,
                search_term=term,
                page=page
            )

            # Automatic browser fallback
            if (
                not products
                and method == "static"
                and self.fetcher.browser_mode
                == "auto"
            ):

                log.warning(
                    "Static parsing returned no products. "
                    "Trying browser..."
                )

                try:

                    html = (
                        self.fetcher
                        .get_rendered(
                            url
                        )
                    )

                    method = "browser"

                    (
                        products,
                        total,
                        pages
                    ) = parse_search_page(
                        html,
                        search_term=term,
                        page=page
                    )

                except RuntimeError as exc:

                    log.error(
                        "%s",
                        exc
                    )

            self._dump(
                html,
                term,
                page
            )

            if total is not None:

                self.total_results = (
                    total
                )

            if pages is not None:

                total_pages = pages

            log.info(
                "Page %s (%s): %d product(s)",
                page,
                method,
                len(products)
            )

            if not products:

                if page == 1:

                    log.warning(
                        "No products found."
                    )

                break

            new_products = 0

            for product in products:

                key = (
                    product.url
                    or f"{product.name}|"
                    f"{product.price}"
                )

                if key in seen:
                    continue

                seen.add(
                    key
                )

                emitted += 1

                new_products += 1

                yield product

                if (
                    self.max_items
                    and emitted
                    >= self.max_items
                ):

                    log.info(
                        "Reached --max-items limit (%d)",
                        self.max_items
                    )

                    return

            if new_products == 0:

                log.info(
                    "Page repeated earlier results."
                )

                break

            if (
                self.max_pages
                and page
                >= self.max_pages
            ):

                log.info(
                    "Reached --max-pages limit (%d)",
                    self.max_pages
                )

                break

            if (
                total_pages is not None
                and page >= total_pages
            ):

                break

            soup = BeautifulSoup(
                html,
                "html.parser"
            )

            next_page = find_next_page(
                soup,
                page
            )

            if next_page is None:

                if (
                    total_pages is None
                    and len(products)
                    >= self.per_page
                ):

                    next_page = (
                        page + 1
                    )

                else:

                    break

            page = next_page

            self._sleep()


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def write_csv(
    products: list[Product],
    path: str
):

    os.makedirs(
        os.path.dirname(
            os.path.abspath(path)
        ) or ".",
        exist_ok=True
    )

    with open(
        path,
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as handle:

        writer = csv.DictWriter(
            handle,
            fieldnames=CSV_COLUMNS
        )

        writer.writeheader()

        for product in products:

            writer.writerow(
                product.as_dict()
            )


def write_json(
    products: list[Product],
    path: str,
    meta: dict[str, Any]
):

    os.makedirs(
        os.path.dirname(
            os.path.abspath(path)
        ) or ".",
        exist_ok=True
    )

    payload = {
        "meta": meta,
        "products": [
            p.as_dict()
            for p in products
        ]
    }

    with open(
        path,
        "w",
        encoding="utf-8"
    ) as handle:

        json.dump(
            payload,
            handle,
            indent=2,
            ensure_ascii=False
        )


# ---------------------------------------------------------------------------
# Preview table
# ---------------------------------------------------------------------------

def print_table(
    products: list[Product],
    limit: int = 20
):

    if not products:
        return

    shown = products[:limit]

    width = min(
        60,
        max(
            [
                len(p.name)
                for p in shown
            ],
            default=20
        )
    )

    print()

    print(
        f"{'#':>3}  "
        f"{'PRODUCT'.ljust(width)}  "
        f"{'PRICE':>10}  "
        f"{'MRP':>10}  "
        f"{'OFF':>6}"
    )

    print(
        "-" * (
            width + 38
        )
    )

    for index, product in enumerate(
        shown,
        start=1
    ):

        name = product.name

        if len(name) > width:

            name = (
                name[:width - 1]
                + "…"
            )

        price = (
            f"₹{product.price:,.0f}"
            if product.price is not None
            else "-"
        )

        mrp = (
            f"₹{product.old_price:,.0f}"
            if product.old_price is not None
            else "-"
        )

        off = (
            f"{product.discount_percent:.0f}%"
            if product.discount_percent
            is not None
            else "-"
        )

        print(
            f"{index:>3}  "
            f"{name.ljust(width)}  "
            f"{price:>10}  "
            f"{mrp:>10}  "
            f"{off:>6}"
        )

    if len(products) > limit:

        print(
            f"... and "
            f"{len(products) - limit} more"
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser():

    parser = argparse.ArgumentParser(
        description=(
            "Scrape product details from "
            "mdcomputers.in"
        )
    )

    parser.add_argument(
        "search",
        nargs="+",
        help="Search term"
    )

    parser.add_argument(
        "--out-dir",
        default="output",
        help="Output directory"
    )

    parser.add_argument(
        "--basename",
        default=None,
        help="Output filename"
    )

    parser.add_argument(
        "--format",
        choices=[
            "csv",
            "json",
            "both"
        ],
        default="both"
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        dest="per_page",
        help="Products per page"
    )

    parser.add_argument(
        "--max-pages",
        type=int,
        default=None
    )

    parser.add_argument(
        "--max-items",
        type=int,
        default=None
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=1.0
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=30
    )

    parser.add_argument(
        "--retries",
        type=int,
        default=3
    )

    parser.add_argument(
        "--user-agent",
        default=DEFAULT_USER_AGENT
    )

    parser.add_argument(
        "--proxy",
        default=None
    )

    parser.add_argument(
        "--browser",
        choices=[
            "auto",
            "never",
            "always"
        ],
        default="auto"
    )

    parser.add_argument(
        "--save-html",
        metavar="DIR",
        default=None
    )

    parser.add_argument(
        "--no-table",
        action="store_true"
    )

    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true"
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true"
    )

    parser.add_argument(
        "--version",
        action="version",
        version=__version__
    )

    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(
    argv: list[str] | None = None
) -> int:

    args = build_arg_parser().parse_args(
        argv
    )

    level = (
        logging.DEBUG
        if args.verbose
        else logging.WARNING
        if args.quiet
        else logging.INFO
    )

    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s"
    )

    term = " ".join(
        args.search
    ).strip()

    if not term:

        print(
            "Error: empty search term",
            file=sys.stderr
        )

        return 2

    basename = (
        args.basename
        or re.sub(
            r"[^a-z0-9]+",
            "-",
            term.lower()
        ).strip("-")
        or "search"
    )

    fetcher = Fetcher(
        timeout=args.timeout,
        retries=args.retries,
        user_agent=args.user_agent,
        browser=args.browser,
        proxy=args.proxy
    )

    scraper = MDComputersScraper(
        fetcher,
        per_page=args.per_page,
        delay=args.delay,
        max_pages=args.max_pages,
        max_items=args.max_items,
        save_html_dir=args.save_html
    )

    started = time.time()

    products = []

    try:

        for product in scraper.scrape(
            term
        ):

            products.append(
                product
            )

    except KeyboardInterrupt:

        log.warning(
            "Interrupted."
        )

    except requests.RequestException as exc:

        log.error(
            "Network error: %s",
            exc
        )

        if not products:

            return 1

    finally:

        fetcher.close()

    if not products:

        log.error(
            "No products scraped."
        )

        return 1

    elapsed = round(
        time.time()
        - started,
        2
    )

    meta = {

        "search_term": term,

        "source": search_url(
            term,
            limit=args.per_page
        ),

        "product_count": len(
            products
        ),

        "total_results_reported":
            scraper.total_results,

        "scraped_at":
            datetime.now(
                timezone.utc
            ).isoformat(
                timespec="seconds"
            ),

        "scraper_version":
            __version__,

        "elapsed_seconds":
            elapsed
    }

    written = []

    if args.format in (
        "csv",
        "both"
    ):

        path = os.path.join(
            args.out_dir,
            f"{basename}.csv"
        )

        write_csv(
            products,
            path
        )

        written.append(
            path
        )

    if args.format in (
        "json",
        "both"
    ):

        path = os.path.join(
            args.out_dir,
            f"{basename}.json"
        )

        write_json(
            products,
            path,
            meta
        )

        written.append(
            path
        )

    if (
        not args.no_table
        and not args.quiet
    ):

        print_table(
            products
        )

    print()

    print(
        f"Scraped {len(products)} "
        f"product(s) for "
        f"'{term}' in {elapsed}s"
    )

    for path in written:

        print(
            f"  -> {path}"
        )

    return 0


if __name__ == "__main__":

    raise SystemExit(
        main()
    )