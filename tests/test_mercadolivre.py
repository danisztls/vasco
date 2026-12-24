# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vasco.adapters import mercadolivre as M
from vasco.config import AdaptersCfg, Config, MercadolivreCfg
from vasco.errors import AdapterParseError

FX = Path(__file__).parent / "fixtures" / "mercadolivre"


def _fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


# --- routing ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.mercadolivre.com.br/x/p/MLB43417665", True),
        ("https://lista.mercadolivre.com.br/notebook", True),
        ("https://produto.mercadolivre.com.br/MLB-123-foo", True),
        ("https://www.mercadolivre.com.br/ofertas", True),
        # Spanish-country MercadoLibre is out of scope → not matched
        ("https://www.mercadolibre.com.ar/x", False),
        ("https://www.mercadolibre.com.mx/x", False),
        ("https://example.com/", False),
        ("", False),
    ],
)
def test_is_mercadolivre_url(url: str, expected: bool) -> None:
    assert M.is_mercadolivre_url(url) is expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.mercadolivre.com.br/notebook-asus/p/MLB43417665", "product"),
        # /up/MLBU<id> "unified product" detail page (not a search/listing).
        (
            "https://www.mercadolivre.com.br/almofada-lombar/up/MLBU1490047005",
            "product",
        ),
        ("https://produto.mercadolivre.com.br/MLB-123-foo", "product"),
        ("https://articulo.mercadolivre.com.br/MLB-456", "product"),
        ("https://lista.mercadolivre.com.br/notebook", "search"),
        ("https://www.mercadolivre.com.br/ofertas", "search"),
        ("https://www.mercadolivre.com.br/c/informatica", "search"),
    ],
)
def test_page_type(url: str, expected: str) -> None:
    assert M._page_type(url) == expected


# --- numeric / text helpers ------------------------------------------------


def test_brl_to_num() -> None:
    assert M._brl_to_num("R$ 3.899") == 3899
    assert M._brl_to_num("3.185,31") == 3185.31
    assert M._brl_to_num("357,90") == 357.9
    assert M._brl_to_num("Sob consulta") is None


def test_num_passthrough() -> None:
    assert M._num(3579) == 3579  # int stays int
    assert M._num(3185.31) == 3185.31  # fractional float stays float
    assert M._num(3185.0) == 3185  # whole float collapses to int
    assert M._num(None) is None
    assert M._num(True) is None  # bool is not a price


def test_product_id() -> None:
    assert M._product_id("https://x/p/MLB43417665") == "MLB43417665"
    assert M._product_id("MLB-123-foo") == "MLB123"
    assert M._product_id(None, "MLB99") == "MLB99"
    assert M._product_id("no-id-here") is None
    # /up/ "unified product" id keeps its MLBU prefix (not collapsed to MLB…).
    assert M._product_id("https://x/up/MLBU1490047005") == "MLBU1490047005"


def test_brand_name_handles_str_and_object() -> None:
    assert M._brand_name("Asus") == "Asus"
    assert M._brand_name({"@type": "Brand", "name": "Asus"}) == "Asus"
    assert M._brand_name({}) is None


def test_condition() -> None:
    assert M._condition("https://schema.org/NewCondition") == "new"
    assert M._condition("https://schema.org/UsedCondition") == "used"
    assert M._condition("https://schema.org/RefurbishedCondition") == "refurbished"
    assert M._condition(None) is None


def test_sold_quantity() -> None:
    assert M._sold_quantity("Novo | +5 mil vendidos") == 5000
    assert M._sold_quantity("+100 vendidos") == 100
    assert M._sold_quantity("Novo") is None


# --- search parse (JSON-LD @graph) -----------------------------------------


def test_parse_search_from_jsonld_graph() -> None:
    products = M._parse_search(_fx("search.html"))
    assert len(products) == 48  # JSON-LD Product count in the @graph
    first = products[0]
    assert first["position"] == 1
    assert first["title"].startswith("Notebook Asus Vivobook Go 15")
    assert first["price"] == 3579
    assert first["currency"] == "BRL"
    assert first["rating"] == 4.9
    assert first["review_count"] == 2152
    assert first["product_id"] == "MLB43417665"
    assert first["brand"] == "Asus"
    assert first["url"].endswith("/p/MLB43417665")


# --- product parse (JSON-LD spine + best-effort PDP HTML extras) -----------


def test_parse_product_spine_and_extras() -> None:
    [p] = M._parse_product(
        _fx("product.html"),
        "https://www.mercadolivre.com.br/x/p/MLB43417665",
    )
    # JSON-LD spine
    assert p["title"].startswith("Notebook Asus Vivobook Go 15")
    assert p["product_id"] == "MLB43417665"
    assert p["price"] == 3185.31
    assert p["currency"] == "BRL"
    assert p["condition"] == "new"
    assert p["brand"] == "Asus"
    assert p["color"] == "Preto"
    assert p["rating"] == 4.9
    assert p["review_count"] == 997  # prefers reviewCount over ratingCount
    assert p["free_shipping"] is True
    assert p["in_stock"] is True
    assert p["images"] and p["image"] == p["images"][0]
    # best-effort PDP HTML extras
    assert p["sold_quantity"] == 5000
    assert p["seller"] == "Asus"
    assert p["seller_info"]["official_store"] is True
    assert (
        p["seller_info"]["profile_url"] == "https://www.mercadolivre.com.br/loja/asus"
    )
    assert p["original_price"] == 3899
    assert "10x" in p["installments"]
    assert p["attributes"]  # spec table lifted to a dict


def test_parse_product_raises_without_jsonld() -> None:
    # No Product JSON-LD = MercadoLivre's spine is gone = scraper-rot, not empty.
    with pytest.raises(AdapterParseError):
        M._parse_product("<html><body>no jsonld</body></html>", "https://x")


# --- markdown rendering ----------------------------------------------------


def test_render_markdown_product() -> None:
    products = M._parse_product(
        _fx("product.html"), "https://www.mercadolivre.com.br/x/p/MLB43417665"
    )
    md = M._render_markdown(products, page_type="product", currency="BRL")
    assert "Notebook Asus Vivobook Go 15" in md
    assert "R$ 3.185,31" in md
    assert "frete grátis" in md


def test_render_markdown_search_lists_count() -> None:
    products = M._parse_search(_fx("search.html"))
    md = M._render_markdown(products, page_type="search", currency="BRL")
    assert "48 produtos" in md
    assert "Notebook Asus Vivobook Go 15" in md


# --- fetch via injected escalating fetcher ---------------------------------

SEARCH_URL = "https://lista.mercadolivre.com.br/notebook"
PRODUCT_URL = "https://www.mercadolivre.com.br/notebook-asus/p/MLB43417665"


async def test_fetch_search_uses_injected_fetcher_and_envelope() -> None:
    html = _fx("search.html")
    calls: list[str] = []

    async def fake_fetch_html(url: str):
        calls.append(url)
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html)

    assert calls == [SEARCH_URL]
    assert env["mode_used"] == "mercadolivre"
    assert env["content_type"] == "application/x-mercadolivre"
    assert env["http_status"] == 200
    assert "failure" not in env
    assert env["quality"]["provider"] == "mercadolivre"
    assert env["quality"]["page_type"] == "search"
    assert env["quality"]["currency"] == "BRL"
    assert env["quality"]["result_count"] == 48


async def test_fetch_product_reports_single_product() -> None:
    html = _fx("product.html")

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(PRODUCT_URL, fetch_html=fake_fetch_html)

    assert env["quality"]["page_type"] == "product"
    assert env["quality"]["result_count"] == 1
    assert env["quality"]["products"][0]["product_id"] == "MLB43417665"
    assert env["quality"]["products"][0]["seller"] == "Asus"


async def test_fetch_up_product_routes_to_product_parser() -> None:
    """The /up/MLBU<id> "unified product" form is a detail page — it must route to
    the product parser (rich PDP fields), not the search/listing parser."""
    html = _fx("product.html")
    up_url = "https://www.mercadolivre.com.br/almofada-lombar/up/MLBU1490047005"

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(up_url, fetch_html=fake_fetch_html)

    assert env["quality"]["page_type"] == "product"
    assert env["quality"]["result_count"] == 1
    # PDP-only field the search shape never produces, proving the product path ran.
    assert env["quality"]["products"][0]["seller"] == "Asus"


async def test_fetch_passes_through_escalation_failure() -> None:
    async def failing_fetch_html(_url: str):
        return "", 0, {}, M.FailureReason.BLOCKED_BOT, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=failing_fetch_html)

    assert env["failure"]["reason"] == M.FailureReason.BLOCKED_BOT.value
    assert "browser" in env["failure"]["message"]


async def test_fetch_surfaces_login_wall_cleanly() -> None:
    """When the browser server's cookie-clear recovery can't clear ML's account
    wall, the chain returns LOGIN_REQUIRED — the adapter must surface that reason
    honestly (not the misleading PARSE_FAILED its JSON-LD parser would emit)."""

    async def walled_fetch_html(_url: str):
        return "", 403, {}, M.FailureReason.LOGIN_REQUIRED, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=walled_fetch_html)

    assert env["failure"]["reason"] == M.FailureReason.LOGIN_REQUIRED.value


async def test_fetch_search_rot_returns_parse_failed() -> None:
    """200 OK but no Product JSON-LD (ML's spine) → PARSE_FAILED, not empty."""

    async def fake_fetch_html(_url: str):
        return (
            "<html><body>no jsonld here</body></html>",
            200,
            {},
            M.FailureReason.OK,
            "browser",
        )

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html)

    assert "failure" in env
    assert env["failure"]["reason"] == M.FailureReason.PARSE_FAILED.value
    assert "JSON-LD" in env["failure"]["message"]


async def test_fetch_search_genuine_empty_warns_no_results() -> None:
    """Product JSON-LD present (anchor intact) but missing name/url so nothing
    parses → success with a `no_results` warning, not a rot failure."""
    html = (
        '<html><body><script type="application/ld+json">'
        '{"@graph":[{"@type":"Product"}]}</script></body></html>'
    )

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html)

    assert "failure" not in env
    assert env["quality"]["result_count"] == 0
    assert "no_results" in env["warnings"]


# --- relevance: query recovery --------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://lista.mercadolivre.com.br/notebook", "notebook"),
        ("https://lista.mercadolivre.com.br/notebook-gamer", "notebook gamer"),
        # ML appends filters after underscores — strip them to the bare keyword.
        ("https://lista.mercadolivre.com.br/colchao-queen_Desde_49", "colchao queen"),
        ("https://lista.mercadolivre.com.br/cafe%20expresso", "cafe expresso"),
        # category/deal browse (www host) has no user query → not filtered
        ("https://www.mercadolivre.com.br/c/celulares-e-telefones", None),
        ("https://www.mercadolivre.com.br/ofertas", None),
        # product page → no query
        ("https://www.mercadolivre.com.br/notebook-asus/p/MLB43417665", None),
        # ?q= fallback works on any host
        ("https://www.mercadolivre.com.br/search?q=fone+bluetooth", "fone bluetooth"),
        ("https://lista.mercadolivre.com.br/", None),
    ],
)
def test_search_query(url: str, expected: str | None) -> None:
    assert M._search_query(url) == expected


# --- relevance: fold tokenizer --------------------------------------------


def test_fold_accent_and_alnum() -> None:
    # accent-folded, lowercased, alphanumeric tokens (units stay whole)
    assert M._fold("Colchão Queen 16GB!") == ["colchao", "queen", "16gb"]
    assert M._fold("") == []


# --- relevance: filter/sort -----------------------------------------------


def _p(title: str, brand: str | None = None) -> dict:
    d: dict = {"title": title}
    if brand is not None:
        d["brand"] = brand
    return d


def test_apply_relevance_demotes_off_query_by_default() -> None:
    prods = [
        _p("Caderno de Lantejoulas A5"),  # off-query (paper notebook)
        _p("Notebook Lenovo Ideapad"),  # coverage 1
        _p("Notebook Dell Inspiron"),  # coverage 1 (native order tiebreak)
    ]
    ordered, off = M._apply_relevance(
        prods, "notebook dell", drop=False, min_coverage=1
    )
    # nothing dropped; off-query sinks; "dell" lifts the Dell above the Lenovo
    assert [p["title"] for p in ordered] == [
        "Notebook Dell Inspiron",
        "Notebook Lenovo Ideapad",
        "Caderno de Lantejoulas A5",
    ]
    assert off == 1
    assert [p["position"] for p in ordered] == [1, 2, 3]


def test_apply_relevance_drops_when_requested() -> None:
    prods = [_p("Caderno de Lantejoulas A5"), _p("Notebook Lenovo")]
    ordered, off = M._apply_relevance(prods, "notebook", drop=True, min_coverage=1)
    assert [p["title"] for p in ordered] == ["Notebook Lenovo"]
    assert off == 1


def test_apply_relevance_accent_fold_matches() -> None:
    # ASCII slug query must match the accented title
    prods = [_p("Mesa de Jantar"), _p("Colchão Queen Size")]
    ordered, off = M._apply_relevance(prods, "colchao", drop=True, min_coverage=1)
    assert [p["title"] for p in ordered] == ["Colchão Queen Size"]
    assert off == 1


def test_apply_relevance_brand_match_survives() -> None:
    # query hits the brand field even when the title omits it
    prods = [_p("iPhone 15", brand="Apple"), _p("Galaxy S24", brand="Samsung")]
    ordered, off = M._apply_relevance(prods, "samsung", drop=True, min_coverage=1)
    assert [p["title"] for p in ordered] == ["Galaxy S24"]
    assert off == 1


def test_apply_relevance_blank_query_is_noop() -> None:
    prods = [_p("B"), _p("A")]
    ordered, off = M._apply_relevance(prods, "   ", drop=True, min_coverage=1)
    assert ordered == prods  # untouched
    assert off == 0


# --- relevance: end-to-end through fetch -----------------------------------


_GROUP_PAGE = (
    '<html><body><script type="application/ld+json">'
    + json.dumps(
        {
            "@type": "ProductGroup",
            "name": "Rolo - todas as opções de Cor",
            "brand": {"@type": "Brand", "name": "Alanca"},
            "aggregateRating": {"ratingValue": 4.7, "reviewCount": 39},
            "hasVariant": [
                {
                    "@type": "Product",
                    "name": f"Rolo {color}",
                    "sku": f"MLB{sku}",
                    "productID": f"MLB{product_id}",
                    "color": color,
                    "offers": {
                        "price": price,
                        "priceCurrency": "BRL",
                        "availability": "https://schema.org/InStock",
                        "url": f"https://www.mercadolivre.com.br/rolo/p/MLB{product_id}",
                    },
                }
                for color, sku, product_id, price in [
                    ("Branco", 111, 52966082, 71),
                    ("Azul", 222, 59391573, 72.5),
                ]
            ],
        }
    )
    + "</script></body></html>"
)


def test_product_group_picks_the_variant_in_the_url() -> None:
    [product] = M._parse_product(
        _GROUP_PAGE, "https://www.mercadolivre.com.br/rolo/p/MLB59391573"
    )
    assert product["title"] == "Rolo Azul"
    assert product["product_id"] == "MLB59391573"
    assert product["price"] == 72.5
    assert product["color"] == "Azul"
    assert product["in_stock"] is True
    # On the group, not the variant.
    assert product["brand"] == "Alanca"
    assert product["rating"] == 4.7
    assert product["review_count"] == 39
    assert [v["color"] for v in product["variants"]] == ["Branco", "Azul"]


def test_product_group_url_without_a_matching_variant_takes_the_first() -> None:
    [product] = M._parse_product(
        _GROUP_PAGE, "https://www.mercadolivre.com.br/rolo/p/MLB999"
    )
    assert product["title"] == "Rolo Branco"


def test_product_group_variants_reach_the_markdown() -> None:
    products = M._parse_product(
        _GROUP_PAGE, "https://www.mercadolivre.com.br/rolo/p/MLB52966082"
    )
    markdown = M._render_markdown(products, page_type="product", currency="BRL")
    assert "- Branco:" in markdown and "- Azul:" in markdown


def test_product_group_without_variants_is_still_a_parse_failure() -> None:
    html = (
        '<html><script type="application/ld+json">'
        '{"@type": "ProductGroup", "name": "x", "hasVariant": []}'
        "</script></html>"
    )
    with pytest.raises(AdapterParseError):
        M._parse_product(html, "https://www.mercadolivre.com.br/x/p/MLB1")


def _item_page(canonical: str) -> str:
    return (
        f'<html><head><link rel="canonical" href="{canonical}"></head>'
        '<body><div class="poly-card"></div></body></html>'
    )


async def test_item_sent_to_a_category_listing_is_not_found() -> None:
    html = _item_page("https://lista.mercadolivre.com.br/casa/protetores-colchoes/")

    async def fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(
        "https://produto.mercadolivre.com.br/MLB-5800197466-pillow-top-_JM",
        fetch_html=fetch_html,
    )
    assert env["failure"]["reason"] == M.FailureReason.NOT_FOUND
    assert "ended" in env["failure"]["message"]


async def test_item_page_that_lost_its_jsonld_is_still_a_parse_failure() -> None:
    """Related-product cards alone don't make a page a listing."""
    html = _item_page("https://www.mercadolivre.com.br/x/p/MLB1")

    async def fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(
        "https://www.mercadolivre.com.br/x/p/MLB1", fetch_html=fetch_html
    )
    assert env["failure"]["reason"] == M.FailureReason.PARSE_FAILED


def _card(href: str, title: str, price: str, cents: str = "") -> str:
    cents_tag = (
        f'<span class="andes-money-amount__cents">{cents}</span>' if cents else ""
    )
    return (
        '<div class="poly-card"><img class="poly-component__picture" '
        'src="https://http2.mlstatic.com/a.webp">'
        f'<a class="poly-component__title" href="{href}">{title}</a>'
        '<span class="poly-component__seller">Loja X</span>'
        '<s class="andes-money-amount andes-money-amount--previous">'
        '<span class="andes-money-amount__fraction">2.169</span></s>'
        '<div class="poly-price__current"><span class="andes-money-amount">'
        f'<span class="andes-money-amount__fraction">{price}</span>{cents_tag}</span></div>'
        '<div class="poly-component__shipping-v2">Frete grátis</div></div>'
    )


def test_search_without_jsonld_parses_the_cards() -> None:
    html = (
        "<html><body>"
        + _card(
            "https://click1.mercadolivre.com.br/mclics/clicks/external/MLB/x?wid=MLB5",
            "Ad",
            "10",
        )
        + _card(
            "https://www.mercadolivre.com.br/colchao/p/MLB28374695#position=1&wid=MLB35",
            "Colchão",
            "1.379",
        )
        + _card(
            "https://produto.mercadolivre.com.br/MLB-5408593708-tenis-_JM#position=2",
            "Tênis",
            "89",
            "99",
        )
        + "</body></html>"
    )
    first, second = M._parse_search(html)
    assert first == {
        "position": 1,
        "title": "Colchão",
        "url": "https://www.mercadolivre.com.br/colchao/p/MLB28374695",
        "product_id": "MLB28374695",
        "price": 1379,
        "original_price": 2169,
        "currency": "BRL",
        "seller": "Loja X",
        "free_shipping": True,
        "image": "https://http2.mlstatic.com/a.webp",
    }
    assert second["position"] == 2
    assert second["price"] == 89.99
    assert second["product_id"] == "MLB5408593708"


def test_search_without_jsonld_or_cards_is_a_parse_failure() -> None:
    with pytest.raises(AdapterParseError):
        M._parse_search("<html><body>nothing here</body></html>")


def _search_html(*names_prices: tuple[str, str]) -> str:
    graph = [
        {
            "@type": "Product",
            "name": name,
            "offers": {
                "@type": "Offer",
                "url": f"https://www.mercadolivre.com.br/MLB-{i}",
                "price": price,
                "priceCurrency": "BRL",
            },
        }
        for i, (name, price) in enumerate(names_prices, 1)
    ]
    import json as _json

    return (
        '<html><body><script type="application/ld+json">'
        + _json.dumps({"@graph": graph})
        + "</script></body></html>"
    )


async def test_fetch_search_demotes_off_query_by_default() -> None:
    # ad placement (caderno) listed first in ML's native order; notebook second
    html = _search_html(("Caderno A5", "10"), ("Notebook Dell Inspiron", "3000"))

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html)

    assert env["quality"]["result_count"] == 2  # nothing dropped
    assert env["quality"]["demoted"] == 1
    assert "filtered" not in env["quality"]
    assert env["quality"]["products"][0]["title"] == "Notebook Dell Inspiron"


async def test_fetch_search_drop_off_query_via_cfg() -> None:
    html = _search_html(("Caderno A5", "10"), ("Notebook Dell Inspiron", "3000"))
    cfg = Config(
        adapters=AdaptersCfg(mercadolivre=MercadolivreCfg(drop_off_query=True))
    )

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html, cfg=cfg)

    assert env["quality"]["result_count"] == 1
    assert env["quality"]["filtered"] == {"off_query": 1}
    assert "demoted" not in env["quality"]
    assert env["quality"]["products"][0]["title"] == "Notebook Dell Inspiron"


async def test_fetch_search_relevance_filter_disabled() -> None:
    html = _search_html(("Caderno A5", "10"), ("Notebook Dell", "3000"))
    cfg = Config(
        adapters=AdaptersCfg(mercadolivre=MercadolivreCfg(relevance_filter=False))
    )

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html, cfg=cfg)

    # untouched: native order preserved, no demote/filter reporting
    assert env["quality"]["result_count"] == 2
    assert env["quality"]["products"][0]["title"] == "Caderno A5"
    assert "demoted" not in env["quality"]
    assert "filtered" not in env["quality"]


# --- seller reputation (PDP) -------------------------------------------------


def _pdp_with_seller(
    *,
    label: str = "Vendido por",
    name: str = "Spoetry",
    subtitle: str = "<span>MercadoLíder | </span><span><span>+10 mil vendas</span></span>",
    medal: str | None = "MercadoLíder Platinum",
    thermometer: int | None = 5,
    sales_title: str = "+10 mil",
    event: dict | None = None,
) -> str:
    event = (
        event
        if event is not None
        else {
            "seller_id": 3244936463,
            "seller_name": name,
            "reputation_level": "5_green",
            "power_seller_status": "silver",
            "official_store_id": None,
        }
    )
    product = {
        "@type": "Product",
        "name": "Fone",
        "sku": "MLB7381698236",
        "offers": {"price": 72, "priceCurrency": "BRL", "url": PRODUCT_URL},
    }
    medal_html = (
        f'<p class="ui-seller-data-status__title"><span>{medal}</span></p>'
        if medal
        else ""
    )
    thermo_html = (
        f'<ul class="ui-seller-data-status__thermometer" value="{thermometer}"></ul>'
        if thermometer is not None
        else ""
    )
    return (
        '<html><body><script type="application/ld+json">'
        + json.dumps(product)
        + "</script>"
        '<div class="ui-pdp-seller-summary__header">'
        f'<span class="ui-pdp-seller-summary__label-sold"><span>{label}</span></span>'
        '<a class="ui-pdp-seller-summary__link" '
        'href="https://www.mercadolivre.com.br/pagina/nzedvcif?item_id=MLB1#origin=vpp">'
        f"<span>{name}</span></a>"
        f'<p class="ui-pdp-seller-summary__header__subtitle">{subtitle}</p></div>'
        '<div class="ui-seller-data-status__container">'
        + medal_html
        + thermo_html
        + '<div class="ui-seller-data-status__info">'
        f'<p class="ui-seller-data-status__info-title"><span>{sales_title}</span></p>'
        '<p class="ui-seller-data-status__info-subtitle"><span>Vendas</span></p></div>'
        '<div class="ui-seller-data-status__info">'
        '<p class="ui-seller-data-status__info-subtitle"><span>Bom atendimento</span></p></div>'
        '<div class="ui-seller-data-status__info">'
        '<p class="ui-seller-data-status__info-subtitle"><span>Entrega no prazo</span></p></div>'
        "</div>"
        f'<script>melidata("add","event_data",{json.dumps(event)});</script>'
        "</body></html>"
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("+10 mil vendas", 10000),
        ("+73,3 mil", 73300),
        ("+1.500", 1500),
        ("1 venda", 1),
        ("+2 mi vendas", 2_000_000),
        ("sem número", None),
    ],
)
def test_count(text: str, expected: int | None) -> None:
    assert M._count(text) == expected


def test_seller_info_reads_sales_medal_and_reputation() -> None:
    [p] = M._parse_product(_pdp_with_seller(), PRODUCT_URL)
    assert p["seller"] == "Spoetry"
    assert p["seller_info"] == {
        "name": "Spoetry",
        "id": 3244936463,
        "profile_url": "https://www.mercadolivre.com.br/pagina/nzedvcif",
        "sales": 10000,
        "sales_text": "+10 mil vendas",
        "mercadolider": "MercadoLíder Platinum",
        "reputation": 5,
        "reputation_level": "5_green",
        "reputation_notes": ["Bom atendimento", "Entrega no prazo"],
    }


def test_seller_without_medal_is_not_called_a_mercadolider() -> None:
    """The analytics payload says "silver" even for a one-sale seller; only the
    medal on the page counts."""
    [p] = M._parse_product(
        _pdp_with_seller(
            subtitle="<span>1 venda</span>", medal=None, thermometer=4, sales_title="1"
        ),
        PRODUCT_URL,
    )
    info = p["seller_info"]
    assert info["sales"] == 1
    assert info["sales_text"] == "1 venda"
    assert info["reputation"] == 4
    assert "mercadolider" not in info


def test_seller_official_store_from_label_or_event() -> None:
    [labelled] = M._parse_product(_pdp_with_seller(label="Loja oficial"), PRODUCT_URL)
    assert labelled["seller_info"]["official_store"] is True
    [by_event] = M._parse_product(
        _pdp_with_seller(event={"seller_id": 1, "official_store_id": 190206}),
        PRODUCT_URL,
    )
    assert by_event["seller_info"]["official_store"] is True
    [plain] = M._parse_product(_pdp_with_seller(), PRODUCT_URL)
    assert "official_store" not in plain["seller_info"]


def test_seller_sales_fall_back_to_the_status_box() -> None:
    [p] = M._parse_product(_pdp_with_seller(subtitle=""), PRODUCT_URL)
    assert p["seller_info"]["sales"] == 10000
    assert p["seller_info"]["sales_text"] == "+10 mil vendas"


def test_seller_reaches_the_markdown() -> None:
    products = M._parse_product(_pdp_with_seller(), PRODUCT_URL)
    md = M._render_markdown(products, page_type="product", currency="BRL")
    assert (
        "Vendedor: Spoetry · MercadoLíder Platinum · +10 mil vendas · reputação 5/5"
        " · Bom atendimento · Entrega no prazo"
    ) in md


# --- search: card sellers + MercadoLivre's quality filters --------------------


def _official_card(href: str, seller: str) -> str:
    return (
        '<div class="poly-card">'
        f'<a class="poly-component__title" href="{href}">X</a>'
        f'<span class="poly-component__seller">{seller} '
        '<svg aria-label="Loja oficial"><use href="#poly_cockade"></use></svg></span>'
        "</div>"
    )


def test_search_jsonld_products_get_the_card_seller() -> None:
    graph = {
        "@graph": [
            {
                "@type": "Product",
                "name": name,
                "offers": {
                    "price": 10,
                    "url": f"https://www.mercadolivre.com.br/x/p/{pid}",
                },
            }
            for name, pid in [("Fone JBL", "MLB111"), ("Fone genérico", "MLB222")]
        ]
    }
    html = (
        '<html><body><script type="application/ld+json">'
        + json.dumps(graph)
        + "</script>"
        + _official_card(
            "https://www.mercadolivre.com.br/x/p/MLB111?pdp_filters=item_id%3AMLB9#position=1",
            "JBL",
        )
        + "</body></html>"
    )
    jbl, generic = M._parse_search(html)
    assert jbl["seller"] == "JBL"
    assert jbl["official_store"] is True
    assert "seller" not in generic and "official_store" not in generic


def test_card_path_marks_official_store() -> None:
    [p] = M._parse_search(
        "<html><body>"
        + _official_card("https://www.mercadolivre.com.br/x/p/MLB333", "Dell")
        + "</body></html>"
    )
    assert p["seller"] == "Dell"
    assert p["official_store"] is True


def _filter_link(
    base: str, filter_id: str, filter_name: str, value: str, n: int
) -> str:
    from urllib.parse import quote_plus

    frag = (
        f"applied_filter_id%3D{filter_id}%26applied_filter_name%3D{quote_plus(filter_name)}"
        f"%26applied_value_name%3D{quote_plus(value)}%26applied_value_results%3D{n}"
    )
    return f'<li class="ui-search-filter-container"><a href="{base}#{frag}">{value}</a></li>'


_FILTERS_HTML = (
    "<html><body>"
    '<section class="ui-search-applied-filters">'
    '<div class="andes-tag ui-search-applied-filters__tag">'
    '<div class="andes-tag__label">Novo</div></div></section>'
    + _filter_link(
        "https://lista.mercadolivre.com.br/fone_BestSellers_YES_NoIndex_True",
        "power_seller",
        "Filtro MercadoLíderes",
        "Melhores vendedores",
        1856,
    )
    + _filter_link(
        "https://lista.mercadolivre.com.br/fone_Frete_Full_NoIndex_True",
        "shipping",
        "Tipo de envio",
        "Full",
        1,
    )
    + _filter_link(
        "https://lista.mercadolivre.com.br/fone_ITEM*CONDITION_2230284_NoIndex_True",
        "ITEM_CONDITION",
        "Condição",
        "Novo",
        2435,
    )
    + _filter_link(
        "https://lista.mercadolivre.com.br/fone_BRAND_9344_NoIndex_True",
        "BRAND",
        "Marca",
        "JBL",
        300,
    )
    + "</body></html>"
)


def test_search_filters_keep_quality_ones_with_their_urls() -> None:
    filters, applied = M._search_filters(_FILTERS_HTML)
    assert applied == ["Novo"]
    assert filters == [
        {
            "filter": "power_seller",
            "name": "Filtro MercadoLíderes",
            "value": "Melhores vendedores",
            "results": 1856,
            "url": "https://lista.mercadolivre.com.br/fone_BestSellers_YES_NoIndex_True",
        },
        # On/off switches all claim "1" result, so no count is reported.
        {
            "filter": "shipping",
            "name": "Tipo de envio",
            "value": "Full",
            "url": "https://lista.mercadolivre.com.br/fone_Frete_Full_NoIndex_True",
        },
    ]


async def test_fetch_search_reports_filters() -> None:
    html = _fx("search.html").replace("</body>", _FILTERS_HTML + "</body>")

    async def fake_fetch_html(_url: str):
        return html, 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(SEARCH_URL, fetch_html=fake_fetch_html)
    q = env["quality"]
    assert [f["filter"] for f in q["filters"]] == ["power_seller", "shipping"]
    assert q["applied_filters"] == ["Novo"]
    assert "Filtro MercadoLíderes: Melhores vendedores (1856)" in env["markdown"]
    assert "Filtros aplicados: Novo" in env["markdown"]


async def test_fetch_product_has_no_filters() -> None:
    async def fake_fetch_html(_url: str):
        return _fx("product.html"), 200, {}, M.FailureReason.OK, "browser"

    env = await M.fetch_mercadolivre(PRODUCT_URL, fetch_html=fake_fetch_html)
    assert "filters" not in env["quality"]
