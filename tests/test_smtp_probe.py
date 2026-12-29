"""Our own address check: the SMTP probe, its service, and the client."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from sellbird import probe_server
from sellbird.integrations import email_finder as ef
from sellbird.integrations import smtp_probe as sp

TOKEN = "t" * 40


# ── reading RCPT replies ──


@pytest.mark.parametrize("code,text,expected", [
    (250, "2.1.5 OK", sp.DELIVERABLE),
    (550, "5.1.1 The email account that you tried to reach does not exist", sp.UNDELIVERABLE),
    (550, "Recipient address rejected: User unknown in virtual mailbox table", sp.UNDELIVERABLE),
    (550, "", sp.UNDELIVERABLE),
    (550, "5.7.1 Service unavailable; client host blocked using Spamhaus PBL", sp.UNKNOWN),
    (554, "5.7.1 rejected due to policy; user unknown or blocked", sp.UNKNOWN),
    (550, "5.7.606 Access denied, banned sending IP", sp.UNKNOWN),
    (451, "4.7.1 Greylisted, try again later", sp.UNKNOWN),
    (421, "Too many connections", sp.UNKNOWN),
    (553, "something unexpected", sp.UNKNOWN),
])
def test_classify_rcpt(code, text, expected):
    assert sp.classify_rcpt(code, text) == expected


def test_syntax():
    assert sp.valid_syntax("pat@shop.example")
    assert not sp.valid_syntax("pat@shop")
    assert not sp.valid_syntax("pat@@shop.example")
    assert not sp.valid_syntax("a" * 70 + "@shop.example")
    assert not sp.valid_syntax("pat@shop.example\r\nRCPT TO:<x@y.example>")


# ── a full conversation against a fake mail server ──


def _fake_server(mailboxes: set[str], accept_all: bool = False, greeting=b"220 mx ready\r\n"):
    seen = []

    async def handle(reader, writer):
        writer.write(greeting)
        await writer.drain()
        while True:
            line = (await reader.readline()).decode().strip()
            if not line:
                break
            seen.append(line)
            verb = line.split(" ", 1)[0].upper()
            if verb == "EHLO":
                writer.write(b"250-mx.example\r\n250 OK\r\n")
            elif verb == "MAIL":
                writer.write(b"250 2.1.0 OK\r\n")
            elif verb == "RCPT":
                addr = line[line.index("<") + 1:line.index(">")]
                if accept_all or addr in mailboxes:
                    writer.write(b"250 2.1.5 OK\r\n")
                else:
                    writer.write(b"550 5.1.1 User unknown\r\n")
            elif verb == "QUIT":
                writer.write(b"221 bye\r\n")
                await writer.drain()
                break
            elif verb == "DATA":
                raise AssertionError("the probe must never send DATA")
            await writer.drain()
        writer.close()

    return handle, seen


async def _run(monkeypatch, handle, email):
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(sp, "SMTP_PORT", port)

    async def hosts(domain):
        return ["127.0.0.1"]

    monkeypatch.setattr(sp, "mx_hosts", hosts)
    try:
        return await sp.probe(email)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_real_mailbox_is_deliverable_and_no_data_sent(monkeypatch):
    handle, seen = _fake_server({"pat@shop.example"})
    result = await _run(monkeypatch, handle, "pat@shop.example")
    assert result.status == sp.DELIVERABLE and result.code == 250
    assert "MAIL FROM:<>" in seen
    assert not any(line.upper().startswith("DATA") for line in seen)
    # It asked about a random address too, to rule out a catch-all.
    assert sum(line.startswith("RCPT") for line in seen) == 2


@pytest.mark.asyncio
async def test_missing_mailbox_is_undeliverable(monkeypatch):
    handle, _ = _fake_server({"pat@shop.example"})
    result = await _run(monkeypatch, handle, "nobody@shop.example")
    assert result.status == sp.UNDELIVERABLE and result.code == 550


@pytest.mark.asyncio
async def test_accept_all_server_is_catch_all(monkeypatch):
    handle, _ = _fake_server(set(), accept_all=True)
    result = await _run(monkeypatch, handle, "anyone@shop.example")
    assert result.status == sp.CATCH_ALL


@pytest.mark.asyncio
async def test_refused_greeting_is_unknown(monkeypatch):
    handle, _ = _fake_server(set(), greeting=b"554 5.7.1 blocked using Spamhaus\r\n")
    result = await _run(monkeypatch, handle, "pat@shop.example")
    assert result.status == sp.UNKNOWN


@pytest.mark.asyncio
async def test_no_mx_and_disposable_are_undeliverable(monkeypatch):
    async def none(domain):
        return []

    monkeypatch.setattr(sp, "mx_hosts", none)
    assert (await sp.probe("pat@nomail.example")).status == sp.UNDELIVERABLE
    assert (await sp.probe("x@mailinator.com")).status == sp.UNDELIVERABLE


@pytest.mark.asyncio
async def test_unreachable_server_is_unknown(monkeypatch):
    monkeypatch.setattr(sp, "SMTP_PORT", 1)   # nothing listens there

    async def hosts(domain):
        return ["127.0.0.1"]

    monkeypatch.setattr(sp, "mx_hosts", hosts)
    assert (await sp.probe("pat@shop.example")).status == sp.UNKNOWN


# ── the service ──


def _client(results=None, daily_cap=100):
    calls = []

    async def fake_probe(email, helo="localhost"):
        calls.append(email)
        return (results or {}).get(email, sp.ProbeResult(sp.DELIVERABLE, 250, "OK", "mx"))

    app = probe_server.build_app(TOKEN, "probe.example",
                                 limiter=probe_server.Limiter(daily_cap=daily_cap, gap=0),
                                 probe_fn=fake_probe)
    return TestClient(app), calls


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def test_service_needs_the_token():
    client, calls = _client()
    assert client.post("/v1/verify", json={"email": "pat@shop.example"}).status_code == 401
    assert client.post("/v1/verify", json={"email": "pat@shop.example"},
                       headers=_auth("wrong" * 10)).status_code == 401
    assert calls == []


def test_service_answers_and_caches():
    client, calls = _client()
    first = client.post("/v1/verify", json={"email": "Pat@Shop.example"}, headers=_auth()).json()
    second = client.post("/v1/verify", json={"email": "pat@shop.example"}, headers=_auth()).json()
    assert first["status"] == sp.DELIVERABLE and first["cached"] is False
    assert second["cached"] is True and calls == ["pat@shop.example"]


def test_service_does_not_cache_unknown():
    client, calls = _client({"pat@shop.example": sp.ProbeResult(sp.UNKNOWN, 451, "greylisted")})
    for _ in range(2):
        client.post("/v1/verify", json={"email": "pat@shop.example"}, headers=_auth())
    assert len(calls) == 2


def test_service_daily_cap_and_bad_syntax():
    client, calls = _client(daily_cap=1)
    assert client.post("/v1/verify", json={"email": "a@shop.example"}, headers=_auth()).status_code == 200
    assert client.post("/v1/verify", json={"email": "b@shop.example"}, headers=_auth()).status_code == 429
    bad = client.post("/v1/verify", json={"email": "not-an-email"}, headers=_auth()).json()
    assert bad["status"] == sp.UNDELIVERABLE and len(calls) == 1


def test_server_refuses_public_hosts_and_short_tokens():
    assert probe_server.check_bind_host("127.0.0.1") == "127.0.0.1"
    assert probe_server.check_bind_host("100.90.1.2") == "100.90.1.2"
    for host in ("0.0.0.0", "192.168.1.10", "8.8.8.8", "localhost"):
        with pytest.raises(probe_server.ServerRefused):
            probe_server.check_bind_host(host)
    with pytest.raises(probe_server.ServerRefused):
        probe_server.check_token("short")


# ── the client in email_finder ──


def test_probe_url_rules():
    assert ef.probe_url_problem("https://probe.example") == ""
    assert ef.probe_url_problem("http://100.90.1.2:8725") == ""
    assert ef.probe_url_problem("http://127.0.0.1:8725") == ""
    assert ef.probe_url_problem("http://probe.example")      # plain http to a public name
    assert ef.probe_url_problem("http://8.8.8.8:8725")
    assert ef.probe_url_problem("")


def _mock_httpx(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)

    monkeypatch.setattr(ef.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,expected", [
    ("deliverable", "verified"), ("undeliverable", "invalid"), ("catch_all", "risky"),
])
async def test_candidate_uses_the_probe_first(monkeypatch, answer, expected):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"status": answer, "code": 250})

    _mock_httpx(monkeypatch, handler)
    env = type("E", (), {"probe_url": "http://100.90.1.2:8725", "probe_token": TOKEN,
                         "reoon_api_key": "", "zerobounce_api_key": ""})()
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    status, catch_all = await ef._verify_candidate("pat@shop.example", "google", env)
    assert status == expected and seen["auth"] == f"Bearer {TOKEN}"
    assert catch_all is (answer == "catch_all")


@pytest.mark.asyncio
async def test_unknown_or_unreachable_probe_falls_through(monkeypatch):
    _mock_httpx(monkeypatch, lambda r: httpx.Response(200, json={"status": "unknown"}))
    assert await ef.verify_self_probe("pat@shop.example", "http://127.0.0.1:1", TOKEN) is None
    _mock_httpx(monkeypatch, lambda r: httpx.Response(401, json={"detail": "unauthorized"}))
    assert await ef.verify_self_probe("pat@shop.example", "http://127.0.0.1:1", TOKEN) is None
    # A public plain-http address is never called.
    calls = []
    _mock_httpx(monkeypatch, lambda r: calls.append(r) or httpx.Response(200, json={}))
    assert await ef.verify_self_probe("pat@shop.example", "http://probe.example", TOKEN) is None
    assert calls == []
