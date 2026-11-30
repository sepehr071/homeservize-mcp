import asyncio
import json
from pathlib import Path

import httpx
import pytest

from homeservize_mcp import server

PAGES = json.loads((Path(__file__).parent / "fixtures" / "public_pages.json").read_text(encoding="utf-8"))


@pytest.fixture
def public_pages(monkeypatch):
    requests = []

    def serve(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "m.homeservize.com"
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        slug = request.url.path.removeprefix("/")
        if slug == "broken":
            return httpx.Response(200, text="<html>Unavailable</html>")
        catalog = slug == "service"
        service_slug, _, city_slug = slug.partition("/")
        if city_slug == "missing-city":
            return httpx.Response(301, headers={"location": f"/{service_slug}"})
        data = PAGES.get("catalog" if catalog else service_slug)
        if data is None or city_slug not in ("", "tehran", "karaj", "fallback"):
            return httpx.Response(404)
        query = "getCategoryListWithSub" if catalog else "getServiceInfoByName"
        results = {query: data}
        context = {}
        content = "<script>other JavaScript</script>"
        if service_slug == "house-cleaning":
            data = {**data, "score": 4.6, "maxScore": 5, "commentCount": 2749}
            results[query] = data
            label = data["title"] + " تهران"
            results["getSupportedCitiesByName"] = [
                {
                    "title": label,
                    "link": None if city_slug == "tehran" else "/house-cleaning/tehran",
                    "latin": "tehran",
                },
                {"title": "نظافت منزل مشهد", "link": "/house-cleaning/mashhad", "latin": "mashad"},
                {"title": "Invalid link", "link": "//other.test/house-cleaning/example"},
            ]
            if not city_slug:
                data["includesServices"] = [{"title": "گردگیری لوازم منزل"}]
                content += (
                    '<h2 class="typography ConditionsArea-title">شرایط نظافت منزل</h2>'
                    '<p class="ConditionsArea-text typography">ابزار لازم بر عهده <b>مشتری</b> است.</p>'
                    "<p>Irrelevant description.</p>"
                )
            elif city_slug == "tehran":
                context["cityName"] = city_slug
                data["title"] = label
                results["getSupportedAreasByName"] = [
                    {"title": "نزدیک من", "link": "/house-cleaning/nearme"},
                    {"title": "نظافت منزل شرق تهران", "link": "/house-cleaning/tehran/east-of-tehran"},
                ] + [
                    {"title": f"محله نمونه {index}", "link": f"/house-cleaning/tehran/example-{index}"}
                    for index in range(16)
                ]
                results["getRelatedHamyarsByName"] = [
                    {
                        "hamyarName": "همیار نمونه اول",
                        "rate": "۴٫۶ از ۵",
                        "grade": "همیار با تجربه",
                        "signalUrl": "Abc123",
                        "isAds": False,
                    },
                    {"hamyarName": "همیار نمونه دوم", "signalUrl": "https://other.test", "isAds": True},
                ]
            elif city_slug == "karaj":
                context["cityName"] = city_slug
                results["getRelatedHamyarsByName"] = None
        queries = [
            {"queryKey": [key, "all"], "state": {"data": {"hasError": False, "resultData": value}}}
            for key, value in results.items()
        ]
        props = {"pageProps": {"dehydratedState": {"queries": queries}}}
        state = json.dumps({"props": props, "query": context}, ensure_ascii=False)
        return httpx.Response(
            200, text=f"<html>{content}<script type='application/json' id='__NEXT_DATA__'>{state}</script>"
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        server.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs)
    )
    return requests


def test_search_deduplicates_and_ranks(public_pages):
    result = asyncio.run(server.hs_search_services("نظافت منزل", limit=1))
    assert result["total"] == 2
    assert result["services"] == [
        {
            "service_slug": "house-cleaning",
            "name": "نظافت منزل",
            "category": "نظافت و پذیرایی",
            "source_url": "https://m.homeservize.com/house-cleaning",
        }
    ]


@pytest.mark.parametrize(
    "query, slug",
    [("كولر گازي", "install-gas-cooler"), ("قالی\u200cشویی", "carpet-cleaning"), ("HOUSE-CLEANING", "house-cleaning")],
)
def test_search_persian_variants_and_slugs(public_pages, query, slug):
    result = asyncio.run(server.hs_search_services(query))
    assert result["services"][0]["service_slug"] == slug


def test_search_without_matches(public_pages):
    assert asyncio.run(server.hs_search_services("no service name"))["services"] == []


def test_hourly_and_package_prices(public_pages):
    result = asyncio.run(server.hs_get_service_prices("house-cleaning"))
    assert result["currency"] == "toman"
    assert result["published_period"] == "پاییز 1405"
    assert [row["amount_toman"] for row in result["prices"]] == [1_300_000, 160_000]
    assert [row["billing_unit"] for row in result["prices"]] == ["4-hour session", "additional hour"]


def test_range_and_capacity_label(public_pages):
    result = asyncio.run(server.hs_get_service_prices("install-gas-cooler"))
    assert result["source_url"].endswith("/install-gas-cooler")
    price_range, fixed = result["prices"]
    assert (price_range["price_type"], price_range["min_toman"], price_range["max_toman"]) == (
        "range",
        1_000_000,
        1_200_000,
    )
    assert fixed["amount_toman"] == 3_800_000
    assert "billing_unit" not in fixed


def test_negotiable_and_area_pricing(public_pages):
    priced, negotiable, package = asyncio.run(server.hs_get_service_prices("carpet-cleaning"))["prices"]
    assert priced["amount_toman"] == 100_000
    assert priced["billing_unit"] == "square meter"
    assert negotiable["price_type"] == "negotiable"
    assert negotiable["billing_unit"] == "square meter"
    assert "amount_toman" not in negotiable
    assert "billing_unit" not in package


@pytest.mark.parametrize(
    "text, kind, minimum",
    [("از ۱٬۲۰۰٬۰۰۰ تومان", "starting_at", 1_200_000), ("تومان 400-600", "unparsed", None)],
)
def test_price_text_does_not_invent_numeric_values(text, kind, minimum):
    row = server._price_row({"title": "نمونه", "price": text})
    assert row["price_type"] == kind
    assert row.get("min_toman") == minimum
    assert row["price_text"] == text


def test_invalid_slug_is_rejected_without_a_request(public_pages):
    with pytest.raises(server.ToolError, match="Enter a service slug"):
        asyncio.run(server.hs_get_service_prices("https://example.com/other"))
    assert public_pages == []


@pytest.mark.parametrize("slug, error", [("missing", "Service page not found"), ("broken", "unreadable public page")])
def test_upstream_errors_are_reported(public_pages, slug, error):
    with pytest.raises(server.ToolError, match=error):
        asyncio.run(server.hs_get_service_prices(slug))


def test_service_details_include_visible_conditions_and_city_slugs(public_pages):
    result = asyncio.run(server.hs_get_service_details("house-cleaning"))
    assert result["conditions"] == ["ابزار لازم بر عهده مشتری است."]
    assert result["conditions_heading"] == "شرایط نظافت منزل"
    assert result["included_services"] == ["گردگیری لوازم منزل"]
    assert result["published_rating"] == {"score": 4.6, "maximum": 5, "review_count": 2749}
    assert [city["city_slug"] for city in result["cities"]] == ["tehran", "mashhad"]


def test_city_details_preserve_current_city_and_filter_neighborhoods(public_pages):
    result = asyncio.run(server.hs_get_service_details("house-cleaning", "tehran"))
    assert result["cities"][0]["source_url"] == result["source_url"]
    assert result["neighborhood_count"] == 17
    assert len(result["neighborhoods"]) == 16
    assert result["neighborhoods"][0]["source_url"].endswith("/tehran/east-of-tehran")
    assert result["conditions"] == []
    last_page = asyncio.run(server.hs_get_service_details("house-cleaning", "tehran", result["next_neighborhood_page"]))
    assert last_page["neighborhood_page"] == 2
    assert last_page["neighborhoods"][0]["source_url"].endswith("/tehran/example-15")
    assert "next_neighborhood_page" not in last_page


def test_providers_keep_public_fields_and_respect_limit(public_pages):
    result = asyncio.run(server.hs_list_service_providers("house-cleaning", "tehran", limit=1))
    assert result["listed_count"] == 2
    assert result["providers"] == [
        {
            "name": "همیار نمونه اول",
            "grade": "همیار با تجربه",
            "rating": 4.6,
            "rating_maximum": 5,
            "profile_url": "https://m.homeservize.com/signal/Abc123",
        },
    ]
    all_providers = asyncio.run(server.hs_list_service_providers("house-cleaning", "tehran"))
    assert all_providers["providers"][1] == {"name": "همیار نمونه دوم", "sponsored": True}


def test_empty_provider_list_is_returned(public_pages):
    result = asyncio.run(server.hs_list_service_providers("house-cleaning", "karaj"))
    assert result["providers"] == []
    assert result["listed_count"] == 0


def test_city_slug_validation_rejects_a_path(public_pages):
    with pytest.raises(server.ToolError, match="Enter a city slug"):
        asyncio.run(server.hs_get_service_details("house-cleaning", "../tehran"))
    assert public_pages == []


def test_requested_city_must_match_public_page(public_pages):
    with pytest.raises(server.ToolError, match="did not publish a page for this city"):
        asyncio.run(server.hs_get_service_details("house-cleaning", "fallback"))


def test_unlisted_city_redirect_is_not_followed(public_pages):
    with pytest.raises(server.ToolError, match="city slugs with hs_get_service_details"):
        asyncio.run(server.hs_get_service_details("house-cleaning", "missing-city"))
    assert len(public_pages) == 1
