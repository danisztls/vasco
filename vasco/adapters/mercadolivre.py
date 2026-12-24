# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""MercadoLivre marketplace adapter (Brazil).

MercadoLivre is Brazil's dominant marketplace. Like the other structured-data
adapters, the useful payload — prices, ratings, seller, condition, attributes —
is rendered into JS-heavy pages that the default trafilatura pipeline flattens to
lossy prose. MercadoLivre exposes it cleanly via **schema.org JSON-LD**, which is
the robust spine here (it survives the constant CSS class rotation that makes
scraping ``poly-card`` markup brittle):

- **Search/listing pages** (``lista.mercadolivre.com.br/<q>``, ``/ofertas``,
  category pages) embed a ``<script type="application/ld+json">`` with an
  ``@graph`` of ``Product`` objects (name, image, brand, aggregateRating,
  offers.price/priceCurrency/url). On keyword searches (``lista.`` host) results
  are then relevance-sorted against the query recovered from the URL so
  MercadoLivre's premium-ad placement (off-keyword products injected into the
  native order) sinks to the bottom; off-keyword items are demoted by default and
  dropped only when ``mercadolivre.drop_off_query`` is set. Each result takes
  the seller name and official-store cockade from its rendered card (JSON-LD has
  no seller). The page's own quality filters (MercadoLíderes, lojas oficiais,
  Full, frete grátis, condição, origem, parcelamento, desconto) are listed in
  ``quality.filters`` with the URL that applies each one — seller reputation is
  absent from search results, so ML's "Melhores vendedores" filter is how a
  search is narrowed by it.
- **Product/detail pages** (``.../p/MLB<id>``, the ``.../up/MLBU<id>`` "unified
  product" form, ``produto.mercadolivre.com.br/MLB-<id>-...``) embed a single
  rich ``Product`` (offers with shippingDetails,
  itemCondition, aggregateRating, brand, sku, color, description). A few
  display-only extras JSON-LD omits — seller and their reputation
  (``seller_info``: sales, MercadoLíder medal, thermometer), sold-count,
  installments, struck-through original price, the spec table — are lifted
  best-effort from the rendered ``ui-pdp-*`` / ``ui-seller-data-status`` HTML
  (never fatal if the markup moves).

Public surface:
- ``is_mercadolivre_url(url)`` — match a mercadolivre.com.br URL.
- ``fetch_mercadolivre(url, *, deadline, cfg=None, fetch_html=None)`` — return a
  v0.1 envelope (``mode_used="mercadolivre"``,
  ``content_type="application/x-mercadolivre"``); never raises — returns a
  failure envelope on any fetch/parse failure.

MercadoLivre serves a bot-challenge shell on the plain http tier across every
surface, so ``vasco/strategy.py`` seeds ``mercadolivre.com.br`` to the **browser**
tier (like Google Shopping / OLX). HTML is still obtained through the shared
escalation chain via the injected ``fetch_html`` — the seed only picks the
*starting* tier; learning can still flip it.

Scope is Brazil only (``mercadolivre.com.br``); Spanish-country MercadoLibre
domains fall through to the normal fetch path.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

from .. import envelope
from ..errors import AdapterParseError, FailureReason
from . import _common
from ._common import (
    HtmlFetcher,
)
from ._common import (
    brand_name as _brand_name,
)
from ._common import (
    brl_to_num as _brl_to_num,
)
from ._common import (
    compact as _compact,
)
from ._common import (
    condition as _condition,
)
from ._common import (
    dedup as _dedup,
)
from ._common import (
    fmt_price_brl as _fmt_price,
)
from ._common import (
    host as _host,
)
from ._common import (
    num as _num,
)
from ._common import (
    rating as _rating,
)
from ._common import (
    soup as _soup,
)
from ._common import (
    text as _text,
)

if TYPE_CHECKING:
    from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

_GALLERY_CAP: int = 6
# MLB<digits> item ids plus the MLBU<digits> "unified product" family id (the
# /up/ form). The optional letter is captured so MLBU1490047005 stays distinct
# from a hypothetical MLB1490047005 — it is never collapsed away.
_AD_CLICK_HOST = "click1.mercadolivre.com.br"
_LISTING_HOST = "lista.mercadolivre.com.br"
_MLB_RE = re.compile(r"MLB-?([A-Z]?\d+)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# URL detection / routing
# ---------------------------------------------------------------------------


def is_mercadolivre_url(url: str) -> bool:
    host = _host(url)
    return bool(url) and (
        host == "mercadolivre.com.br" or host.endswith(".mercadolivre.com.br")
    )


def _page_type(url: str) -> str:
    """Classify a URL as a 'search' (listing) or 'product' (detail) page.

    Product surfaces: the ``produto.`` host, the catalog ``/p/MLB<id>`` form, the
    ``/up/MLBU<id>`` "unified product" form, and bare item URLs ending in an
    ``MLB-<id>`` slug. Everything else (``lista.``, ``/ofertas``, category browse,
    homepage) is a search/listing page.
    """
    host = _host(url)
    path = (urlsplit(url).path or "/").lower()
    if host.startswith("produto."):
        return "product"
    if "/p/mlb" in path or "/up/mlb" in path:  # /p/MLB… catalog, /up/MLBU… unified
        return "product"
    if re.search(r"/mlb-?\d+", path):
        return "product"
    return "search"


def _search_query(url: str) -> str | None:
    """Recover the keyword query from a MercadoLivre search URL.

    Keyword searches live on the ``lista.`` subdomain, with the query in the first
    path segment as a hyphen-joined slug followed by ML's filters after
    underscores (``lista.mercadolivre.com.br/notebook-gamer_Desde_49`` → ``notebook
    gamer``). Returns None for category/deal browse (served from ``www.`` with
    category slugs that are *not* a user query) and any URL with no usable
    keyword — those have nothing to match against and must not be filtered. Falls
    back to the ``?q=`` / ``as_word`` query param on any host.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.startswith("lista."):
        segs = [s for s in (parts.path or "").split("/") if s]
        if segs:
            slug = segs[0].split("_", 1)[0]  # drop _Desde_/_NoIndex_/_PriceRange_
            query = unquote(slug).replace("-", " ").replace("+", " ").strip()
            if query:
                return query
    qs = parse_qs(parts.query)
    for key in ("q", "as_word"):
        vals = qs.get(key)
        if vals and vals[0].strip():
            return vals[0].strip()
    return None


# ---------------------------------------------------------------------------
# Normalized product + small parsing helpers
# ---------------------------------------------------------------------------


def _product_id(*candidates: Any) -> str | None:
    """First ``MLB<id>`` found across the candidate strings (url, sku, …)."""
    for c in candidates:
        if not isinstance(c, str):
            continue
        m = _MLB_RE.search(c)
        if m:
            return f"MLB{m.group(1)}"
    return None


def _jsonld_products(html: str) -> list[dict[str, Any]]:
    """All schema.org ``Product`` objects in the page, flattening ``@graph``.

    Search pages wrap many Products in one ``@graph``; product pages have a
    single top-level (or listed) Product. Order is preserved.
    """
    soup = _soup(html)
    out: list[dict[str, Any]] = []
    for tag in soup.find_all("script", type="application/ld+json"):
        if not tag.string:
            continue
        try:
            data = json.loads(tag.string)
        except json.JSONDecodeError:
            continue
        candidates: list[Any] = []
        for obj in data if isinstance(data, list) else [data]:
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("@graph"), list):
                candidates.extend(obj["@graph"])
            else:
                candidates.append(obj)
        out.extend(
            c for c in candidates if isinstance(c, dict) and c.get("@type") == "Product"
        )
    return out


# ---------------------------------------------------------------------------
# Search (JSON-LD @graph)
# ---------------------------------------------------------------------------


def _search_product(item: dict[str, Any], position: int) -> dict[str, Any] | None:
    offers = item.get("offers") if isinstance(item.get("offers"), dict) else {}
    name = item.get("name")
    url = offers.get("url")
    if not (name and url):
        return None
    rating, review_count = _rating(item)
    availability = offers.get("availability")
    return _compact(
        {
            "position": position,
            "title": name.strip() if isinstance(name, str) else None,
            "url": url,
            "product_id": _product_id(url, item.get("sku"), item.get("productID")),
            "price": _num(offers.get("price")),
            "currency": offers.get("priceCurrency") or None,
            "brand": _brand_name(item.get("brand")),
            "rating": rating,
            "review_count": review_count,
            "image": item.get("image") if isinstance(item.get("image"), str) else None,
            "in_stock": ("instock" in availability.lower())
            if isinstance(availability, str)
            else None,
        }
    )


def _card_price(card: Any, selector: str) -> int | float | None:
    amount = card.select_one(selector)
    fraction = amount.select_one(".andes-money-amount__fraction") if amount else None
    if fraction is None:
        return None
    cents = amount.select_one(".andes-money-amount__cents")
    return _brl_to_num(f"{fraction.get_text()},{cents.get_text() if cents else 0}")


def _card_seller(card: Any) -> tuple[str | None, bool | None]:
    """A search card names its seller, and badges an official store with a
    cockade. Cards of ordinary sellers mostly name nobody, so ``False`` is never
    claimed: an unbadged card is unknown, not "not official"."""
    el = card.select_one(".poly-component__seller")
    if el is None:
        return None, None
    name = re.sub(r"^por\s+", "", el.get_text(" ", strip=True), flags=re.IGNORECASE)
    official = el.select_one('[aria-label="Loja oficial"], use[href="#poly_cockade"]')
    return name or None, True if official is not None else None


def _card_url_key(url: str) -> str | None:
    """Join a card to its JSON-LD product: the catalog id from the path, so the
    card's ``pdp_filters`` (which names one seller's listing) doesn't decide."""
    return _product_id(urlsplit(url).path) or _product_id(url)


def _merge_card_sellers(products: list[dict[str, Any]], html: str) -> None:
    """JSON-LD carries no seller; the rendered cards of the same page do."""
    sellers: dict[str, tuple[str | None, bool | None]] = {}
    for card in _soup(html).select("div.poly-card"):
        link = card.select_one("a.poly-component__title")
        href = link.get("href") if link else None
        if not isinstance(href, str) or urlsplit(href).hostname == _AD_CLICK_HOST:
            continue
        key = _card_url_key(href)
        seller = _card_seller(card)
        if key and any(seller) and key not in sellers:
            sellers[key] = seller
    for p in products:
        key = _card_url_key(p.get("url") or "")
        if key in sellers:
            name, official = sellers[key]
            p.update(_compact({"seller": name, "official_store": official}))


def _card_product(card: Any, position: int) -> dict[str, Any] | None:
    link = card.select_one("a.poly-component__title")
    href = link.get("href") if link else None
    if not href or not link.get_text(strip=True):
        return None
    url = urlsplit(href)._replace(fragment="").geturl()
    # Paid placements link through a click tracker rather than to the product.
    if urlsplit(url).hostname == _AD_CLICK_HOST:
        return None
    picture = card.select_one("img.poly-component__picture")
    image = picture.get("src") if picture else None
    seller, official_store = _card_seller(card)
    shipping = card.select_one(".poly-component__shipping-v2")
    return _compact(
        {
            "position": position,
            "title": link.get_text(" ", strip=True),
            "url": url,
            "product_id": _product_id(url),
            "price": _card_price(card, ".poly-price__current .andes-money-amount"),
            "original_price": _card_price(card, ".andes-money-amount--previous"),
            "currency": "BRL",
            "seller": seller,
            "official_store": official_store,
            "free_shipping": True
            if shipping and "grátis" in shipping.get_text().lower()
            else None,
            "image": image
            if isinstance(image, str) and image.startswith("http")
            else None,
        }
    )


def _parse_cards(html: str) -> list[dict[str, Any]]:
    """Offers and seller listings ship no ``Product`` JSON-LD, only rendered cards."""
    cards = _soup(html).select("div.poly-card")
    if not cards:
        raise AdapterParseError(
            "search page: no schema.org Product JSON-LD or product cards found — "
            "site structure may have changed"
        )
    parsed = (_card_product(card, 0) for card in cards)
    return [
        {**product, "position": position}
        for position, product in enumerate(filter(None, parsed), start=1)
    ]


def _parse_search(html: str) -> list[dict[str, Any]]:
    items = _jsonld_products(html)
    if not items:
        return _parse_cards(html)
    out: list[dict[str, Any]] = []
    for position, item in enumerate(items, start=1):
        parsed = _search_product(item, position)
        if parsed is not None:
            out.append(parsed)
    try:
        _merge_card_sellers(out, html)
    except Exception as exc:  # pragma: no cover - defensive, cards are extras
        log.debug("mercadolivre card sellers failed: %s", exc)
    return out


# ---------------------------------------------------------------------------
# Search filters (MercadoLivre's own, applied through the URL)
# ---------------------------------------------------------------------------

# The sidebar filters that say something about the seller or the offer rather
# than the product's own attributes (brand, colour, waterproof, …). Each comes
# with the URL that applies it, so a caller narrows a search by fetching that URL.
_QUALITY_FILTERS: frozenset[str] = frozenset(
    {
        "power_seller",  # Melhores vendedores = MercadoLíderes only
        "official_store",
        "shipping",  # Full (shipped from ML's own warehouses)
        "shipping_cost",
        "ITEM_CONDITION",
        "SHIPPING_ORIGIN",
        "installments",
        "discount",
    }
)


def _search_filters(html: str) -> tuple[list[dict[str, Any]], list[str]]:
    """``(available, applied)`` quality filters of a search page.

    Every sidebar link carries its filter in the fragment
    (``#applied_filter_id=…&applied_value_name=…&applied_value_results=…``),
    which is steadier than the sidebar's markup. ``applied`` are the labels of the
    filter chips above the results; a filter already applied isn't offered again.
    """
    soup = _soup(html)
    applied = [
        t
        for el in soup.select(".ui-search-applied-filters__tag .andes-tag__label")
        if (t := el.get_text(" ", strip=True))
    ]
    applied_lower = {a.lower() for a in applied}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for a in soup.select('a[href*="applied_filter_id"]'):
        href = a.get("href")
        if not isinstance(href, str) or "#" not in href:
            continue
        base, frag = href.split("#", 1)
        fields = {k: v[0] for k, v in parse_qs(unquote(frag)).items() if v}
        filter_id = fields.get("applied_filter_id")
        value = fields.get("applied_value_name") or a.get_text(" ", strip=True)
        if filter_id not in _QUALITY_FILTERS or not value:
            continue
        if value.lower() in applied_lower or (filter_id, value) in seen:
            continue
        seen.add((filter_id, value))
        # The on/off switches (Full, frete grátis) all claim "1" result.
        results = fields.get("applied_value_results")
        results = results if results and results.isdigit() and results != "1" else None
        out.append(
            _compact(
                {
                    "filter": filter_id,
                    "name": fields.get("applied_filter_name"),
                    "value": value,
                    "results": int(results) if results else None,
                    "url": base,
                }
            )
        )
    return out, applied


# ---------------------------------------------------------------------------
# Relevance filter (fight ML's premium-ad placement on keyword searches)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _fold(text: str) -> list[str]:
    """Accent-fold, lowercase, and split into alphanumeric tokens.

    Accent folding is load-bearing for PT-BR: the ASCII URL slug ``colchao`` must
    match the accented title ``Colchão``.
    """
    if not text:
        return []
    ascii_text = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    )
    return _TOKEN_RE.findall(ascii_text.lower())


def _apply_relevance(
    products: list[dict[str, Any]], query: str, *, drop: bool, min_coverage: int
) -> tuple[list[dict[str, Any]], int]:
    """Relevance-sort search results, sinking off-keyword (ad-placement) items.

    ``coverage`` — the count of distinct query tokens present in a product's
    title+brand — is the primary, robust signal: product titles are short, so raw
    BM25 alone is weak (and can go negative on a tiny corpus). BM25 only refines
    ordering among matches, with MercadoLivre's native order as the stable
    tiebreaker. Off-keyword items (coverage < ``min_coverage``) are sorted to the
    bottom by default and **dropped** only when ``drop`` is set — strict dropping
    also loses legitimate synonym matches (a MacBook/laptop on a "notebook"
    search). Returns ``(ordered, off_query_count)``; a blank/untokenizable query
    is a no-op.
    """
    query_tokens = list(dict.fromkeys(_fold(query)))  # distinct, order-preserving
    if not query_tokens:
        return products, 0

    docs: list[list[str]] = []
    coverages: list[int] = []
    for p in products:
        toks = _fold(p.get("title") or "")
        brand = p.get("brand")
        if isinstance(brand, str):
            toks = toks + _fold(brand)
        docs.append(toks)
        present = set(toks)
        coverages.append(sum(1 for q in query_tokens if q in present))

    from ..extract import bm25_scores

    scores = bm25_scores(docs, query_tokens)

    order = sorted(
        range(len(products)),
        key=lambda i: (coverages[i], scores[i], -i),
        reverse=True,
    )
    off_query = sum(1 for c in coverages if c < min_coverage)
    ordered: list[dict[str, Any]] = []
    for i in order:
        if drop and coverages[i] < min_coverage:
            continue
        p = products[i]
        p["position"] = len(ordered) + 1  # renumber to the new relevance rank
        ordered.append(p)

    return ordered, off_query


# ---------------------------------------------------------------------------
# Product detail (JSON-LD spine + best-effort PDP HTML extras)
# ---------------------------------------------------------------------------


_COUNT_RE = r"([\d.,]+)\s*(mil|mi)?\b"


def _count(text: str, suffix: str = "") -> int | None:
    """Parse ML's rounded counts ("+10 mil", "+73,3 mil", "+1.500", "1") into
    the lower bound they state. ``suffix`` is a regex the count must precede."""
    m = re.search(_COUNT_RE + r"\s*" + suffix, text, re.IGNORECASE)
    if not m:
        return None
    base = _brl_to_num(m.group(1))
    if base is None:
        return None
    factor = {"mil": 1000, "mi": 1_000_000}.get((m.group(2) or "").lower(), 1)
    return int(base * factor)


def _sold_quantity(subtitle: str | None) -> int | None:
    """Parse ML's "+5 mil vendidos" / "+100 vendidos" → 5000 / 100."""
    return _count(subtitle, "vendido") if subtitle else None


_MELIDATA_EVENT_RE = re.compile(r'melidata\(\s*"add"\s*,\s*"event_data"\s*,\s*')


def _melidata_event(html: str) -> dict[str, Any]:
    """The PDP's analytics payload, which carries the seller's id and reputation
    level next to the item id."""
    for m in _MELIDATA_EVENT_RE.finditer(html):
        try:
            data, _ = json.JSONDecoder().raw_decode(html, m.end())
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("seller_id"):
            return data
    return {}


def _seller_info(soup: BeautifulSoup, html: str) -> dict[str, Any]:
    """The seller box of a PDP: who sells it, how much they have sold, their
    MercadoLíder medal and reputation thermometer.

    The rendered box is the source of truth. The analytics payload only fills in
    the seller id and the reputation colour: its ``power_seller_status`` says
    "silver" even for a seller with a single sale, so the medal is read from the
    page instead.
    """
    event = _melidata_event(html)
    link = soup.select_one(".ui-pdp-seller-summary__link, .ui-pdp-seller__link")
    name = link.get_text(" ", strip=True) if link else None
    label = _text(
        soup, "[class*=seller-summary__label-sold], [class*=seller__label-sold]"
    )
    href = link.get("href") if link else None

    sales_text = _text(soup, ".ui-pdp-seller-summary__header__subtitle")
    sales_text = (sales_text or "").split("|")[-1].strip() or None
    sales = _count(sales_text, r"vendas?\b") if sales_text else None
    notes: list[str] = []
    for item in soup.select(".ui-seller-data-status__info"):
        title = _text(item, ".ui-seller-data-status__info-title")
        subtitle = _text(item, ".ui-seller-data-status__info-subtitle")
        if title and subtitle and subtitle.lower().startswith("venda"):
            if sales is None:
                sales = _count(title)
                sales_text = sales_text or f"{title} vendas"
        elif subtitle:
            notes.append(subtitle)

    thermometer = soup.select_one("ul.ui-seller-data-status__thermometer[value]")
    try:
        reputation = int(thermometer["value"]) if thermometer else None
    except (TypeError, ValueError):
        reputation = None
    level = event.get("reputation_level")

    return _compact(
        {
            "name": name or event.get("seller_name") or None,
            "id": event.get("seller_id"),
            "profile_url": urlsplit(href)._replace(query="", fragment="").geturl()
            if isinstance(href, str) and href.startswith("http")
            else None,
            "official_store": True
            if (label and "loja oficial" in label.lower())
            or event.get("official_store_id")
            else None,
            "sales": sales,
            "sales_text": sales_text,
            "mercadolider": _text(soup, ".ui-seller-data-status__title"),
            "reputation": reputation if reputation and 1 <= reputation <= 5 else None,
            "reputation_level": level if isinstance(level, str) else None,
            "reputation_notes": notes,
        }
    )


def _spec_attributes(soup: BeautifulSoup) -> dict[str, str]:
    """Lift the PDP technical-specs table (``andes-table`` rows) into a dict."""
    out: dict[str, str] = {}
    for row in soup.select(".andes-table__row"):
        header = row.select_one(".andes-table__header__container") or row.find("th")
        value = row.select_one(".andes-table__column") or row.find("td")
        if not (header and value):
            continue
        key = header.get_text(" ", strip=True)
        val = value.get_text(" ", strip=True)
        if key and val and key not in out:
            out[key] = val
    return out


def _pdp_extras(html: str) -> dict[str, Any]:
    """Best-effort display fields the PDP JSON-LD omits. Resilient by design:
    any missing/moved selector simply yields nothing rather than failing."""
    soup = _soup(html)
    extras: dict[str, Any] = {}

    subtitle = _text(soup, ".ui-pdp-subtitle")
    sold = _sold_quantity(subtitle)
    if sold is not None:
        extras["sold_quantity"] = sold

    installments = _text(soup, ".ui-pdp-price__subtitles")
    if installments:
        extras["installments"] = installments

    seller_info = _seller_info(soup, html)
    if seller_info:
        extras["seller_info"] = seller_info
    seller = seller_info.get("name")
    if seller:
        extras["seller"] = seller

    # Struck-through previous price inside the main price block only (avoids
    # picking up prices from related-product carousels elsewhere on the page).
    prev = soup.select_one(".ui-pdp-price s .andes-money-amount__fraction")
    original = _brl_to_num(prev.get_text(strip=True)) if prev else None
    if original is not None:
        extras["original_price"] = original

    attributes = _spec_attributes(soup)
    if attributes:
        extras["attributes"] = attributes

    return extras


def _free_shipping(offers: dict[str, Any]) -> bool | None:
    shipping = offers.get("shippingDetails")
    if isinstance(shipping, list):
        shipping = shipping[0] if shipping else None
    if not isinstance(shipping, dict):
        return None
    rate = shipping.get("shippingRate")
    if not isinstance(rate, dict) or rate.get("value") is None:
        return None
    try:
        return float(rate["value"]) == 0.0
    except (TypeError, ValueError):
        return None


class _AdEnded(AdapterParseError):
    """An item URL answered with a category listing instead of the item."""


def _canonical_is_a_listing(html: str) -> bool:
    link = _soup(html).find("link", rel="canonical")
    href = link.get("href") if link else None
    return isinstance(href, str) and urlsplit(href).hostname == _LISTING_HOST


def _group_variants(html: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """A product sold in several colors or sizes has a ``ProductGroup`` instead of
    a top-level ``Product``: its ``Product`` objects are in ``hasVariant``, with the
    brand and rating left on the group. Returns ``(group, variants)``."""
    for obj in _common.jsonld_objects(html):
        if obj.get("@type") != "ProductGroup":
            continue
        variants = obj.get("hasVariant")
        variants = [v for v in variants if isinstance(v, dict)] if variants else []
        if variants:
            return obj, variants
    return None


def _variant_summary(variant: dict[str, Any]) -> dict[str, Any]:
    offers = variant.get("offers") if isinstance(variant.get("offers"), dict) else {}
    variant_url = offers.get("url") or variant.get("url")
    return _compact(
        {
            "title": (variant.get("name") or "").strip() or None,
            "url": variant_url,
            "product_id": _product_id(variant.get("productID"), variant_url),
            "color": variant.get("color"),
            "price": _num(offers.get("price")),
            "in_stock": _in_stock(offers),
        }
    )


def _in_stock(offers: dict[str, Any]) -> bool | None:
    availability = offers.get("availability")
    if not isinstance(availability, str):
        return None
    return "instock" in availability.lower()


def _parse_product(html: str, url: str) -> list[dict[str, Any]]:
    products = _jsonld_products(html)
    variants: list[dict[str, Any]] = []
    if products:
        item = products[0]
    else:
        grouped = _group_variants(html)
        if grouped is None:
            if _canonical_is_a_listing(html):
                raise _AdEnded(
                    "item page: this ad now leads to a category listing, so it has "
                    "probably ended"
                )
            raise AdapterParseError(
                "product page: no schema.org Product JSON-LD found — site structure "
                "may have changed"
            )
        group, variants = grouped
        wanted = _product_id(url)
        requested = next(
            (
                v
                for v in variants
                if wanted
                and wanted
                in (
                    _product_id(v.get("productID")),
                    _product_id(v.get("url")),
                    _product_id(v.get("sku")),
                )
            ),
            variants[0],
        )
        item = {
            "brand": group.get("brand"),
            "aggregateRating": group.get("aggregateRating"),
            **requested,
        }
        # The sku is one seller's listing; the URL and `variants` use the catalog id.
        item.pop("sku", None)
    offers = item.get("offers") if isinstance(item.get("offers"), dict) else {}
    rating, review_count = _rating(item)
    agg = item.get("aggregateRating") or {}
    review_count = (
        agg.get("reviewCount")
        if isinstance(agg, dict) and isinstance(agg.get("reviewCount"), (int, float))
        else review_count
    )
    final_url = offers.get("url") or url

    product = {
        "title": (item.get("name") or "").strip() or None,
        "url": final_url,
        "product_id": _product_id(item.get("sku"), item.get("productID"), final_url),
        "price": _num(offers.get("price")),
        "currency": offers.get("priceCurrency") or None,
        "condition": _condition(item.get("itemCondition")),
        "brand": _brand_name(item.get("brand")),
        "color": item.get("color") if isinstance(item.get("color"), str) else None,
        "rating": rating,
        "review_count": int(review_count)
        if isinstance(review_count, (int, float))
        else None,
        "free_shipping": _free_shipping(offers),
        "in_stock": _in_stock(offers),
        "description": (item.get("description") or "").strip() or None,
        "images": _dedup(item.get("image"), _GALLERY_CAP),
    }

    # Best-effort HTML extras (seller, sold count, installments, original price,
    # spec table). Never fatal — a markup change just drops the extra fields.
    try:
        extras = _pdp_extras(html)
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("mercadolivre PDP extras failed: %s", exc)
        extras = {}
    # Prefer JSON-LD condition; fall back to nothing (subtitle label is noisy).
    product.update({k: v for k, v in extras.items() if v not in (None, "", [], {})})

    compact = _compact(product)
    if compact.get("images") and not compact.get("image"):
        compact["image"] = compact["images"][0]
    if len(variants) > 1:
        compact["variants"] = [_variant_summary(v) for v in variants]
    return [compact]


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


def _render_markdown(
    products: list[dict[str, Any]],
    *,
    page_type: str,
    currency: str,
    filters: list[dict[str, Any]] | None = None,
    applied_filters: list[str] | None = None,
) -> str:
    if not products:
        return "# MercadoLivre\n\nNenhum produto encontrado."
    parts: list[str] = []
    if page_type == "search":
        parts.append(f"{len(products)} produtos")
        parts.append("")
    for i, p in enumerate(products, 1):
        head = f"{i}. **{p.get('title', '?')}** — {_fmt_price(p.get('price'), p.get('currency') or currency)}"
        extras: list[str] = []
        if p.get("original_price"):
            extras.append(
                f"de {_fmt_price(p['original_price'], p.get('currency') or currency)}"
            )
        if p.get("rating") is not None:
            rb = f"{p['rating']}/5"
            if p.get("review_count"):
                rb += f" ({p['review_count']})"
            extras.append(rb)
        if p.get("brand") and p.get("brand") != p.get("seller"):
            extras.append(p["brand"])
        if p.get("seller"):
            seller = p["seller"]
            if p.get("official_store") or (p.get("seller_info") or {}).get(
                "official_store"
            ):
                seller += " (loja oficial)"
            extras.append(seller)
        if p.get("sold_quantity"):
            extras.append(f"{p['sold_quantity']} vendidos")
        if p.get("free_shipping"):
            extras.append("frete grátis")
        if extras:
            head += " — " + " · ".join(extras)
        parts.append(head)
        if line := _seller_line(p.get("seller_info") or {}):
            parts.append(f"   Vendedor: {line}")
        for v in p.get("variants") or []:
            price = _fmt_price(v.get("price"), p.get("currency") or currency)
            parts.append(f"   - {v.get('color') or v.get('title', '?')}: {price}")
    if filters:
        parts += ["", "Filtros de qualidade (aplique buscando a URL):"]
        for f in filters:
            count = f" ({f['results']})" if f.get("results") else ""
            label = f"{f.get('name')}: {f['value']}" if f.get("name") else f["value"]
            parts.append(f"- {label}{count} — {f['url']}")
    if applied_filters:
        parts += ["", "Filtros aplicados: " + ", ".join(applied_filters)]
    return "\n".join(parts)


def _seller_line(info: dict[str, Any]) -> str:
    bits = [
        info.get("name"),
        info.get("mercadolider"),
        info.get("sales_text"),
        f"reputação {info['reputation']}/5" if info.get("reputation") else None,
        *(info.get("reputation_notes") or []),
    ]
    return " · ".join(b for b in bits if b)


# ---------------------------------------------------------------------------
# Fetch + envelope
# ---------------------------------------------------------------------------

_base_envelope, _failure_envelope = _common.envelope_builders(
    "mercadolivre", "application/x-mercadolivre"
)


async def fetch_mercadolivre(
    url: str,
    *,
    deadline: float = 30.0,
    cfg: Any | None = None,
    fetch_html: HtmlFetcher | None = None,
) -> dict[str, Any]:
    """Fetch a MercadoLivre search/product page and return a structured envelope.

    HTML is obtained via ``fetch_html`` — the main flow injects the shared
    ``http → browser → mobile`` escalation chain — no wayback tail, since an
    archived product page would be stale (MercadoLivre is seeded to the browser
    tier in ``vasco/strategy.py``). Without an injected fetcher it falls back to
    a browser-only fetch.
    """
    page_type = _page_type(url)

    got = await _common.acquire_html(
        url,
        fetch_html=fetch_html,
        deadline=deadline,
        cfg=cfg,
        fail=partial(_failure_envelope, url),
    )
    if isinstance(got, dict):
        return got
    html_src, status, _mode_used = got

    try:
        if page_type == "product":
            products = _parse_product(html_src, url)
        else:
            products = _parse_search(html_src)
    except _AdEnded as exc:
        return _failure_envelope(
            url, FailureReason.NOT_FOUND, f"mercadolivre {exc}", http_status=status
        )
    except AdapterParseError as exc:
        log.warning("mercadolivre parse anchor missing (%s): %s", page_type, exc)
        return _failure_envelope(
            url, FailureReason.PARSE_FAILED, f"mercadolivre {exc}", http_status=status
        )
    except Exception as exc:
        log.warning("mercadolivre parse failed (%s): %s", page_type, exc)
        return _failure_envelope(
            url,
            FailureReason.PARSE_FAILED,
            f"mercadolivre parse failed: {type(exc).__name__}: {exc}",
            http_status=status,
        )

    from .. import io as io_mod

    # Relevance pass: MercadoLivre's premium-ad placement injects off-query
    # products into keyword search results, in ML's native order. Relevance-sort
    # so keyword matches rise and off-keyword items sink; drop them only when
    # configured. Product/detail and category-browse pages have no user query and
    # are left untouched.
    filtered: dict[str, int] = {}
    demoted = 0
    if page_type == "search" and products:
        ml_cfg = getattr(getattr(cfg, "adapters", None), "mercadolivre", None)
        if getattr(ml_cfg, "relevance_filter", True):
            query = _search_query(url)
            if query:
                drop = bool(getattr(ml_cfg, "drop_off_query", False))
                min_cov = max(
                    1, int(getattr(ml_cfg, "min_query_token_coverage", 1) or 1)
                )
                products, off_query = _apply_relevance(
                    products, query, drop=drop, min_coverage=min_cov
                )
                if off_query:
                    if drop:
                        filtered = {"off_query": off_query}
                    else:
                        demoted = off_query

    # Distinguish a genuinely empty parse ("no_results", the rot case raised
    # above) from a search where dropping removed every off-query item
    # ("all_off_query"). Demoting never empties the list.
    if page_type == "search" and not products:
        warnings = ["all_off_query"] if filtered else ["no_results"]
    else:
        warnings = []

    shopping = getattr(getattr(cfg, "adapters", None), "shopping", None)
    currency = next(
        (p["currency"] for p in products if p.get("currency")),
        getattr(shopping, "currency", None) or "BRL",
    )
    language = getattr(shopping, "language", None) or "pt-BR"
    filters: list[dict[str, Any]] = []
    applied_filters: list[str] = []
    if page_type == "search":
        try:
            filters, applied_filters = _search_filters(html_src)
        except Exception as exc:  # pragma: no cover - defensive, filters are extras
            log.debug("mercadolivre search filters failed: %s", exc)
    markdown = _render_markdown(
        products,
        page_type=page_type,
        currency=currency,
        filters=filters,
        applied_filters=applied_filters,
    )
    title = (
        products[0].get("title")
        if page_type == "product" and products
        else f"MercadoLivre: {len(products)} produtos"
    )
    return envelope.success_envelope(
        base=_base_envelope(url, http_status=status or 200),
        markdown=markdown,
        metadata={
            "title": title,
            "byline": None,
            "published": None,
            "modified": None,
            "language": language,
            "site_name": "MercadoLivre",
            "image": products[0].get("image") if products else None,
            "word_count": len(markdown.split()),
            "quality": {
                "provider": "mercadolivre",
                "page_type": page_type,
                "currency": currency,
                "result_count": len(products),
                "products": products,
                **({"filters": filters} if filters else {}),
                **({"applied_filters": applied_filters} if applied_filters else {}),
                **({"filtered": filtered} if filtered else {}),
                **({"demoted": demoted} if demoted else {}),
            },
            "warnings": warnings,
        },
        token_count_estimate=io_mod.estimate_tokens(markdown),
    )
