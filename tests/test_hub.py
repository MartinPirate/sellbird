"""The products hub: one port, every product, each product's token kept server side."""

import secrets
import sqlite3
from unittest import mock

import httpx
import pytest
from fastapi.testclient import TestClient

from sellbird import hub
from sellbird import products as P
from sellbird.web_assets import index_html

ORIGIN = "http://127.0.0.1:5555"


def _write_token(path, token):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token)
    path.chmod(0o600)


def _db(path, drafts=0, sent=0, prospects=0, companies=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE outbox (id TEXT, status TEXT)")
        db.execute("CREATE TABLE prospects (id TEXT)")
        db.execute("CREATE TABLE companies (id TEXT)")
        db.executemany("INSERT INTO outbox VALUES (?, 'pending_review')", [(str(i),) for i in range(drafts)])
        db.executemany("INSERT INTO outbox VALUES (?, 'sent')", [(f"s{i}",) for i in range(sent)])
        db.executemany("INSERT INTO prospects VALUES (?)", [(str(i),) for i in range(prospects)])
        db.executemany("INSERT INTO companies VALUES (?)", [(str(i),) for i in range(companies)])


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "products.yaml").write_text(
        "groups:\n  work: {}\n  personal: {}\n"
        "products:\n"
        "- {slug: acme, name: Acme, website: 'https://acme.example', group: work, port: 5561}\n"
        "- {slug: globex, name: Globex, group: personal, port: 5562}\n")
    registry = P.load_registry(tmp_path / "products.yaml")
    acme_home = tmp_path / "products" / "acme"
    _db(acme_home / "data" / "sellbird.db", drafts=3, sent=1, prospects=4, companies=9)
    engine_token = secrets.token_urlsafe(32)
    _write_token(acme_home / "data" / "dashboard-token", engine_token)
    return {"registry": registry, "engine_token": engine_token, "tmp": tmp_path}


def _client(registry, handler):
    app = hub.create_app(registry, transport=httpx.MockTransport(handler))
    token = app.state.token_store.get()
    return TestClient(app, base_url=ORIGIN, headers={"Authorization": f"Bearer {token}"})


def test_projects_lists_every_product_with_its_numbers(setup):
    def engines(request):
        if request.url.port == 5561 and request.url.path == "/api/instance":
            return httpx.Response(200, json={"instance": "x"})
        raise httpx.ConnectError("refused")
    with _client(setup["registry"], engines) as c:
        projects = c.get("/hub/api/projects").json()["projects"]
    acme, globex = projects
    assert acme["counts"] == {"drafts": 3, "approved": 0, "sent": 1, "prospects": 4, "companies": 9}
    assert acme["reachable"] is True and acme["running"] is False
    assert globex["reachable"] is False
    assert globex["counts"] == {k: None for k in hub.COUNTS}   # no database yet
    assert acme["delivery"] == "You paste approvals"


def test_the_proxy_sends_the_products_token_never_the_hubs(setup):
    seen = {}

    def engine(request):
        seen.update(url=str(request.url), auth=request.headers.get("authorization"),
                    body=request.content, ctype=request.headers.get("content-type"))
        return httpx.Response(200, json={"success": True},
                              headers={"content-disposition": "attachment; filename=x.csv",
                                       "set-cookie": "nope=1"})
    with _client(setup["registry"], engine) as c:
        hub_auth = c.headers["Authorization"]
        r = c.post("/p/acme/api/outbox/o1/reject?x=1", json={"reason": "Not a fit"})
    assert r.status_code == 200 and r.json() == {"success": True}
    assert seen["url"] == "http://127.0.0.1:5561/api/outbox/o1/reject?x=1"
    assert seen["auth"] == f"Bearer {setup['engine_token']}" != hub_auth
    assert seen["body"] == b'{"reason":"Not a fit"}' and seen["ctype"] == "application/json"
    assert r.headers["content-disposition"] == "attachment; filename=x.csv"
    assert "set-cookie" not in r.headers


@pytest.mark.parametrize("status", [401, 503])
def test_a_product_refusing_its_token_never_locks_the_page(setup, status):
    with _client(setup["registry"], lambda r: httpx.Response(status, json={})) as c:
        r = c.get("/p/acme/api/outbox")
    assert r.status_code == 502 and r.json()["error"] == "engine_down"


def test_a_stopped_product_says_how_to_start_it(setup):
    def down(request):
        raise httpx.ConnectError("refused")
    with _client(setup["registry"], down) as c:
        r = c.get("/p/acme/api/outbox")
        never_ran = c.get("/p/globex/api/outbox")     # no dashboard token yet
    assert r.status_code == 502 and "sellbird products start acme" in r.json()["message"]
    assert never_ran.status_code == 502


def test_refusals(setup):
    calls = []
    with _client(setup["registry"], lambda r: calls.append(r) or httpx.Response(200, json={})) as c:
        assert c.get("/p/nope/api/outbox").status_code == 404
        assert c.get("/p/acme/api/a/../../static/app.js").status_code in (400, 404)
        assert c.get("/p/acme/api/x//y").status_code == 400
        assert c.get("/p/acme/static/app.js").status_code == 404
        assert c.get("/hub/api/projects", headers={"Authorization": "Bearer wrong"}).status_code == 401
        big = b"{" + b" " * hub.MAX_BODY_BYTES + b"}"
        assert c.post("/p/acme/api/outbox", content=big,
                      headers={"Content-Type": "application/json"}).status_code == 413
    assert calls == []


def test_safe_api_path():
    assert hub.safe_api_path("outbox/o 1/reject") == "outbox/o%201/reject"
    for bad in ("", "a/../b", "./a", "a//b", "a/"):
        assert hub.safe_api_path(bad) is None


def test_only_the_hub_page_loads_the_picker(setup):
    with _client(setup["registry"], lambda r: httpx.Response(200)) as c:
        page = c.get("/", headers={"Authorization": ""}).text
        assert c.get("/static/hub.js").status_code == 200
    assert '<script src="/static/hub.js"></script>' in page
    assert "hub.js" not in index_html()
    assert page.index("auth.js") < page.index("hub.js") < page.index("app.js")


def test_registry_hub_port(tmp_path):
    path = tmp_path / "products.yaml"
    path.write_text("products:\n- {slug: a1, name: A, port: 5555}\n")
    with pytest.raises(P.ProductsError, match="hub port"):
        P.load_registry(path)
    path.write_text("hub_port: 6000\nproducts:\n- {slug: a1, name: A, port: 5561}\n")
    registry = P.load_registry(path)
    assert registry.hub_port == 6000
    P.save_registry(registry)
    assert P.load_registry(path).hub_port == 6000


def test_new_products_never_take_the_hub_port(tmp_path):
    registry = P.Registry(path=tmp_path / "products.yaml", hub_port=P.FIRST_PORT)
    assert P.next_port(registry) == P.FIRST_PORT + 1


def test_start_runs_each_engine_quietly_and_one_hub(setup, monkeypatch):
    launched = []

    class FakeProc:
        pid = 1

        def __init__(self, cmd, cwd, env):
            launched.append((cmd[3:], env.get(P.REGISTRY_ENV)))

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(P.subprocess, "Popen", FakeProc)
    registry = setup["registry"]
    with mock.patch.object(P.time, "sleep"):
        P.start(registry, registry.products[:1], heartbeats=False)
    commands = [cmd for cmd, _ in launched]
    assert commands == [["dashboard", "--port", "5561", "--quiet"], ["products", "hub"]]
    assert launched[1][1] == str(registry.path)
