"""Unit tests for the MDComputers parser.

These run entirely offline against a saved HTML fixture, so they exercise the
extraction logic without hitting the live site.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import parse_qs, urlparse

import pytest
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mdcomputers_scraper import (  # noqa: E402
    clean_text,
    find_next_page,
    find_product_cards,
    parse_percent,
    parse_price,
    parse_result_count,
    parse_search_page,
    search_url,
    slug_from_url,
    strip_image_resize,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "search_sample.html")


@pytest.fixture(scope="module")
def html() -> str:
    with open(FIXTURE, encoding="utf-8") as handle:
        return handle.read()


@pytest.fixture(scope="module")
def parsed(html: str):
    return parse_search_page(html, search_term="external harddrive", page=1)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text,expected",
    [
        ("₹9,140", 9140.0),
        ("Rs. 1,299.50", 1299.5),
        ("INR 470", 470.0),
        ("₹1,23,456", 123456.0),
        ("", None),
        ("no digits here", None),
    ],
)
def test_parse_price(text, expected):
    assert parse_price(text) == expected


@pytest.mark.parametrize("text,expected", [("-41%", 41.0), ("Save 9 %", 9.0), ("abc", None)])
def test_parse_percent(text, expected):
    assert parse_percent(text) == expected


def test_clean_text_collapses_whitespace():
    assert clean_text("  a\n\t b\xa0c  ") == "a b c"


def test_search_url_shape():
    url = search_url("external harddrive", page=2, limit=100)
    query = parse_qs(urlparse(url).query)
    assert urlparse(url).netloc == "mdcomputers.in"
    assert query["route"] == ["product/search"]
    assert query["search"] == ["external harddrive"]
    assert query["page"] == ["2"]
    assert query["limit"] == ["100"]


def test_search_url_omits_page_one():
    assert "page=" not in search_url("ssd", page=1)


def test_slug_and_image_helpers():
    assert slug_from_url("https://mdcomputers.in/product/pioneer-xs03-480gb") == "pioneer-xs03-480gb"
    assert (
        strip_image_resize("https://mdcomputers.in/image/cache/catalog/a/b-228x228.jpg")
        == "https://mdcomputers.in/image/catalog/a/b.jpg"
    )


# --------------------------------------------------------------------------- #
# page-level parsing
# --------------------------------------------------------------------------- #
def test_finds_all_cards(html):
    assert len(find_product_cards(BeautifulSoup(html, "html.parser"))) == 4


def test_parses_expected_number_of_products(parsed):
    products, _, _ = parsed
    assert len(products) == 4


def test_result_count_and_pages(parsed, html):
    _, total, pages = parsed
    assert (total, pages) == (40, 2)
    assert parse_result_count(BeautifulSoup("<p>no footer</p>", "html.parser")) == (None, None)


def test_next_page_detection(html):
    soup = BeautifulSoup(html, "html.parser")
    assert find_next_page(soup, 1) == 2
    assert find_next_page(soup, 2) is None


# --------------------------------------------------------------------------- #
# field-level extraction
# --------------------------------------------------------------------------- #
def test_first_product_fields(parsed):
    product = parsed[0][0]
    assert product.name == "Seagate Expansion 1TB External Hard Drive (STKM1000400)"
    assert product.url.endswith("/product/seagate-expansion-1tb-external-hard-drive-stkm1000400")
    assert product.price == 9140.0
    assert product.old_price == 10000.0
    assert product.discount_percent == 9.0
    assert product.availability == "In Stock"
    assert product.rating == 4.0
    assert product.currency == "INR"
    assert product.search_term == "external harddrive"
    assert product.page == 1
    assert product.slug == "seagate-expansion-1tb-external-hard-drive-stkm1000400"
    assert product.image.endswith("/image/catalog/seagate/expansion-1tb.jpg")


def test_relative_urls_are_absolutised(parsed):
    product = parsed[0][1]
    assert product.url.startswith("https://mdcomputers.in/product/")
    assert product.availability == "Out Of Stock"
    assert product.discount_percent == 34.0


def test_lazy_loaded_image_prefers_data_src(parsed):
    product = parsed[0][1]
    assert not product.image.startswith("data:")
    assert product.image.endswith("/image/catalog/wd/elements-1tb.jpg")


def test_product_without_discount(parsed):
    product = parsed[0][2]
    assert product.name == "Pioneer XS03 External SSD 480GB"
    assert product.price == 5999.0
    assert product.old_price is None
    assert product.discount_percent is None


def test_bare_price_text_variant(parsed):
    """A theme that prints '₹12,000 ₹9,700' with no price-new/price-old spans."""
    product = parsed[0][3]
    assert product.price == 9700.0
    assert product.old_price == 12000.0
    assert product.discount_percent == pytest.approx(19.17, abs=0.01)


def test_empty_page_yields_nothing():
    products, total, pages = parse_search_page("<html><body><p>Nothing.</p></body></html>")
    assert products == [] and total is None and pages is None


def test_products_are_json_serialisable(parsed):
    import json

    json.dumps([p.as_dict() for p in parsed[0]])
