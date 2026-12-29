"""Keyless discovery: Wikidata, and OpenStreetMap searched by country."""

from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from sellbird.collectors import discover as D


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ── OpenStreetMap: a whole country is the country, not a circle ──


def test_country_or_town():
    osm = D.OpenStreetMap()
    assert osm.country_name("Romania") == "Romania"
    assert osm.country_name("Cluj-Napoca, Cluj County, Romania") == ""
    assert osm.country_name('Ro"mania\\') == "Romania"   # can't break out of the query
    assert osm.country_name("") == ""


def test_country_query_uses_the_border_and_town_query_a_circle():
    osm = D.OpenStreetMap()
    tags = ["office=employment_agency"]
    country = osm.build_query(D.DiscoveryQuery(term="recruitment", location="Romania"), tags)
    assert '["admin_level"="2"]["name:en"="Romania"]' in country
    assert "(area.country)" in country and "around:" not in country
    town = osm.build_query(D.DiscoveryQuery(term="recruitment", location="Cluj, Romania",
                                            coordinate="46.77,23.62,15"), tags)
    assert "around:15000,46.77,23.62" in town and "area" not in town


@pytest.mark.asyncio
async def test_country_search_reads_businesses_and_skips_the_area():
    body = {"elements": [
        {"type": "area", "id": 3600000001},
        {"type": "node", "id": 7, "tags": {"name": "Example Cabinet", "healthcare": "psychotherapist",
                                           "website": "https://cabinet.example"}},
    ]}
    async with _client(lambda r: httpx.Response(200, json=body)) as client:
        out = await D.OpenStreetMap().fetch(client, {}, D.DiscoveryQuery(
            term="Clinical psychology practices", location="Romania"))
    assert [(b.name, b.domain, b.category) for b in out] == [
        ("Example Cabinet", "cabinet.example", "psychotherapist")]


@pytest.mark.asyncio
async def test_unknown_country_is_an_error_not_an_empty_market():
    async with _client(lambda r: httpx.Response(200, json={"elements": []})) as client:
        with pytest.raises(RuntimeError, match="no country called"):
            await D.OpenStreetMap().fetch(client, {}, D.DiscoveryQuery(
                term="recruitment", location="Atlantis"))


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [403, 406])
async def test_a_mirror_that_refuses_us_hands_over_to_the_next(monkeypatch, refusal):
    monkeypatch.setattr(D.OpenStreetMap, "BACKOFF", 0.0)
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            return httpx.Response(refusal, text="<html>406 Not Acceptable</html>")
        return httpx.Response(200, json={"elements": [
            {"type": "node", "id": 1, "tags": {"name": "Example Bistro", "amenity": "restaurant"}}]})

    async with _client(handler) as client:
        out = await D.OpenStreetMap().fetch(client, {}, D.DiscoveryQuery(
            term="Bistros", location="Town, Country", coordinate="1,2,5"))
    assert len(seen) == 2 and seen[0] != seen[1]
    assert [b.name for b in out] == ["Example Bistro"]


# ── Wikidata ──


def test_wikidata_maps_terms_and_refuses_what_it_has_not():
    wd = D.Wikidata()
    industries, types = wd.industries("Software development agencies")
    assert "Q880371" in industries and "Q1058914" in types
    assert wd.industries("Executive search and headhunting firms")[0]
    assert wd.industries("Private psychology practices") == ((), ())
    assert wd.country_of("Thika, Kiambu County, Kenya") == "Kenya"


def test_wikidata_query_only_takes_ids():
    wd = D.Wikidata()
    query = wd.build_query(("Q880371",), ("Q1058914",), "Q218", 50)
    assert "wdt:P452" in query and "wdt:P31" in query and "wd:Q218" in query
    assert "LIMIT 50" in query
    with pytest.raises(ValueError):
        wd.build_query(("Q1 } DELETE {",), (), "Q218", 5)


def _wikidata_handler(calls):
    def handler(request):
        query = parse_qs(urlparse(str(request.url)).query)["query"][0]
        calls.append(query)
        assert "Sellbird" in request.headers["user-agent"]   # Wikidata's policy
        if "rdfs:label" in query:   # the country lookup
            found = '"Exampleland"' in query
            rows = [{"c": {"value": "http://www.wikidata.org/entity/Q999"}}] if found else []
            return httpx.Response(200, json={"results": {"bindings": rows}})
        rows = [
            {"c": {"value": "http://www.wikidata.org/entity/Q1"}, "cLabel": {"value": "Example Soft"},
             "site": {"value": "https://www.examplesoft.example/"}},
            {"c": {"value": "http://www.wikidata.org/entity/Q1"}, "cLabel": {"value": "Example Soft"},
             "site": {"value": "https://examplesoft.example/en"}},          # same domain twice
            {"c": {"value": "http://www.wikidata.org/entity/Q2"}, "cLabel": {"value": "Q2"},
             "site": {"value": "https://nameless.example"}},                # no real name
        ]
        return httpx.Response(200, json={"results": {"bindings": rows}})
    return handler


@pytest.mark.asyncio
async def test_wikidata_fetch_reads_companies_once_each(monkeypatch):
    monkeypatch.setattr(D.Wikidata, "MIN_INTERVAL", 0.0)
    calls = []
    wd = D.Wikidata()
    async with _client(_wikidata_handler(calls)) as client:
        out = await wd.fetch(client, {}, D.DiscoveryQuery(term="SaaS", location="Town, Exampleland"))
        again = await wd.fetch(client, {}, D.DiscoveryQuery(term="Software firms", location="Exampleland"))
    assert [(b.name, b.domain, b.external_id) for b in out] == [
        ("Example Soft", "examplesoft.example", "wikidata:Q1")]
    assert len(again) == 1
    # The country is looked up once, however many searches use it.
    assert sum("rdfs:label" in q for q in calls) == 1


@pytest.mark.asyncio
async def test_wikidata_unknown_country_or_term_is_an_error(monkeypatch):
    monkeypatch.setattr(D.Wikidata, "MIN_INTERVAL", 0.0)
    async with _client(_wikidata_handler([])) as client:
        with pytest.raises(RuntimeError, match="no country called"):
            await D.Wikidata().fetch(client, {}, D.DiscoveryQuery(term="SaaS", location="Atlantis"))
        with pytest.raises(RuntimeError, match="no industry mapped"):
            await D.Wikidata().fetch(client, {}, D.DiscoveryQuery(term="Psychologists",
                                                                   location="Exampleland"))


@pytest.mark.asyncio
async def test_wikidata_slow_down_stops_the_run(monkeypatch):
    monkeypatch.setattr(D.Wikidata, "MIN_INTERVAL", 0.0)
    async with _client(lambda r: httpx.Response(429, text="")) as client:
        with pytest.raises(D.ProviderExhausted):
            await D.Wikidata().fetch(client, {}, D.DiscoveryQuery(term="SaaS", location="Exampleland"))


def test_wikidata_is_registered_and_needs_no_key():
    provider = D.PROVIDERS["wikidata"]
    assert provider.configured({})
    assert provider.estimate([D.DiscoveryQuery(term="x")]) == 0.0
