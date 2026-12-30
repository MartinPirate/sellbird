"""products send-prospects: what may leave, and where to."""

import json

import httpx
import pytest

from sellbird import prospect_review as R
from sellbird.products import Product, ProductsError, Registry

URL = "https://approvals.example/webhooks/prospects"


@pytest.fixture
def registry(tmp_path):
    (tmp_path / "products").mkdir()
    return Registry(path=tmp_path / "products.yaml", groups={"work": "W", "personal": "P"},
                    products=[Product("acme", "Acme", group="work"), Product("mine", "Mine", group="personal")])


def write(tmp_path, picks):
    path = tmp_path / "picks.json"
    path.write_text(json.dumps(picks))
    return path


def pick(n=1, product="acme"):
    return {"external_id": f"{product}:{n}", "product": product, "company_name": "Example Ltd"}


def test_picks_are_stamped_with_the_source(registry, tmp_path):
    got = R.load_picks(write(tmp_path, [pick(1), pick(2)]), registry, "work")
    assert [(p["external_id"], p["source"]) for p in got] == [("acme:1", "sellbird"), ("acme:2", "sellbird")]


@pytest.mark.parametrize("picks, why", [
    ([pick(1), pick(1, "mine")], "isn't in the 'work' group"),
    ([pick(1), pick(1)], "own external_id"),
    ([pick(1, "nobody")], "No product"),
    ([], "at least one"),
    ({"a": 1}, "JSON array"),
])
def test_one_bad_entry_refuses_the_whole_list(registry, tmp_path, picks, why):
    with pytest.raises(ProductsError, match=why):
        R.load_picks(write(tmp_path, picks), registry, "work")


@pytest.mark.parametrize("env, why", [
    ("", "Set PROSPECTS_URL"), (f"PROSPECTS_URL={URL}\n", "Set PROSPECTS_URL"),
    ("PROSPECTS_URL=http://approvals.example/x\nPROSPECTS_SECRET=k\n", "https"),
])
def test_target_must_be_complete_and_https(registry, env, why):
    (registry.dir / "products" / R.PROSPECTS_ENV_FILE).write_text(env)
    with pytest.raises(ProductsError, match=why):
        R.load_target(registry)


def test_sends_in_batches_with_the_key_and_adds_up_the_answers():
    seen = []

    def handler(request):
        n = len(json.loads(request.content)["prospects"])
        seen.append((str(request.url), request.headers["authorization"], n))
        return httpx.Response(200, json={"received": n, "written": n - 1, "unchanged": 1})

    totals = R.send_picks([pick(n) for n in range(101)], URL, "k", httpx.MockTransport(handler))
    assert seen == [(URL, "Bearer k", 100), (URL, "Bearer k", 1)]
    assert totals == {"received": 101, "written": 99, "unchanged": 2}


@pytest.mark.parametrize("reply, why", [
    (httpx.Response(400, json={"error": "bad_request", "fields": ["prospects.0.about"]}), "prospects.0.about"),
    (httpx.Response(302, headers={"location": "https://elsewhere.example"}), "302"),
    (httpx.Response(200, text="ok"), "doesn't know"),
])
def test_anything_but_a_known_answer_is_a_failure_and_never_shows_the_key(reply, why):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return reply

    with pytest.raises(ProductsError, match=why) as e:
        R.send_picks([pick()], URL, "top-secret", httpx.MockTransport(handler))
    assert "top-secret" not in str(e.value)
    assert calls == ["approvals.example"]
