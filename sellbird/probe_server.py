"""``sellbird probe-server``: the mailbox check as a small private service.

Runs on a machine where outbound port 25 is open, so Sellbird installs on
machines where it is blocked (most laptops) can still check addresses
themselves (sellbird/integrations/smtp_probe.py). One endpoint:

    POST /v1/verify   {"email": "pat@shop.example"}   Authorization: Bearer <token>
    ->  {"status": "deliverable|undeliverable|catch_all|unknown", "code": 250,
         "reason": "...", "mx": "...", "cached": false}

Guards, because this machine's IP is what mail servers see:

- It binds only to loopback or a Tailscale address (100.64.0.0/10), never a
  public interface, and refuses any other.
- Every request needs the token, compared in constant time. The token comes
  from SELLBIRD_PROBE_TOKEN (at least 32 characters) and is never logged.
- At most one conversation per domain at a time, a pause between them, a
  small global concurrency limit and a daily cap, so no mail server sees a
  burst from this IP.
- Results are cached for a week, so the same address is never asked twice.
- Logs name the domain and the verdict, never the full address.
"""

import asyncio
import hmac
import ipaddress
import logging
import os
import time
from collections import OrderedDict

logger = logging.getLogger("sellbird.probe_server")

TOKEN_ENV = "SELLBIRD_PROBE_TOKEN"
MIN_TOKEN_LENGTH = 32
DEFAULT_PORT = 8725
DOMAIN_GAP_SECONDS = 3.0
MAX_CONCURRENT = 4
DEFAULT_DAILY_CAP = 1500
CACHE_SECONDS = 7 * 24 * 3600
CACHE_MAX = 20_000
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


class ServerRefused(Exception):
    """A setting the server won't start with."""


def check_bind_host(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as e:
        raise ServerRefused(f"--host must be an IP address, not {host!r}") from e
    if ip.is_loopback or (ip.version == 4 and ip in TAILSCALE_NET):
        return host
    raise ServerRefused(
        f"Refusing to listen on {host}: use 127.0.0.1 or this machine's Tailscale "
        "address (100.x.y.z). The probe must never be on a public interface.")


def check_token(token: str) -> str:
    token = (token or "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise ServerRefused(f"{TOKEN_ENV} must be set to at least {MIN_TOKEN_LENGTH} characters.")
    return token


class Limiter:
    """Per-domain pacing, global concurrency and a daily cap."""

    def __init__(self, daily_cap: int = DEFAULT_DAILY_CAP, gap: float = DOMAIN_GAP_SECONDS,
                 concurrent: int = MAX_CONCURRENT, clock=time.monotonic):
        self.daily_cap = daily_cap
        self.gap = gap
        self.clock = clock
        self._sem = asyncio.Semaphore(concurrent)
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}
        self._day = time.strftime("%Y-%m-%d")
        self._count = 0
        self._count_lock = asyncio.Lock()

    async def take(self) -> bool:
        """Count one probe against today's cap; False when it is used up."""
        async with self._count_lock:
            today = time.strftime("%Y-%m-%d")
            if today != self._day:
                self._day, self._count = today, 0
            if self._count >= self.daily_cap:
                return False
            self._count += 1
            return True

    def domain_lock(self, domain: str) -> asyncio.Lock:
        if len(self._domain_locks) > 5000:   # keep the map bounded
            for key in [k for k, lock in self._domain_locks.items() if not lock.locked()][:2500]:
                self._domain_locks.pop(key, None)
                self._last.pop(key, None)
        return self._domain_locks.setdefault(domain, asyncio.Lock())

    async def wait_turn(self, domain: str) -> None:
        last = self._last.get(domain)
        if last is not None:
            delay = self.gap - (self.clock() - last)
            if delay > 0:
                await asyncio.sleep(delay)

    def done(self, domain: str) -> None:
        self._last[domain] = self.clock()


class Cache:
    def __init__(self, ttl: float = CACHE_SECONDS, size: int = CACHE_MAX, clock=time.time):
        self.ttl, self.size, self.clock = ttl, size, clock
        self._items: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def get(self, key: str) -> dict | None:
        item = self._items.get(key)
        if item is None:
            return None
        stamp, value = item
        if self.clock() - stamp > self.ttl:
            self._items.pop(key, None)
            return None
        return value

    def put(self, key: str, value: dict) -> None:
        self._items[key] = (self.clock(), value)
        self._items.move_to_end(key)
        while len(self._items) > self.size:
            self._items.popitem(last=False)


def build_app(token: str, helo: str, limiter: Limiter | None = None,
              cache: Cache | None = None, probe_fn=None):
    """The FastAPI app; ``probe_fn`` is replaceable in tests."""
    from fastapi import FastAPI, Header, HTTPException
    from pydantic import BaseModel, Field

    from sellbird.integrations import smtp_probe

    token = check_token(token)
    limiter = limiter or Limiter()
    cache = cache or Cache()
    probe_fn = probe_fn or smtp_probe.probe
    app = FastAPI(title="Sellbird probe", docs_url=None, redoc_url=None, openapi_url=None)

    class VerifyRequest(BaseModel):
        email: str = Field(min_length=3, max_length=smtp_probe.MAX_EMAIL_LENGTH)

    def authorize(header: str | None) -> None:
        given = (header or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), token.encode()):
            logger.warning("probe: refused a request with a missing or wrong token")
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/v1/health")
    async def health(authorization: str | None = Header(default=None)):
        authorize(authorization)
        return {"ok": True}

    @app.post("/v1/verify")
    async def verify(body: VerifyRequest, authorization: str | None = Header(default=None)):
        authorize(authorization)
        email = body.email.strip().lower()
        if not smtp_probe.valid_syntax(email):
            return {**smtp_probe.ProbeResult(smtp_probe.UNDELIVERABLE, 0,
                                             "not a valid email address").to_dict(), "cached": False}
        cached = cache.get(email)
        if cached is not None:
            return {**cached, "cached": True}
        if not await limiter.take():
            raise HTTPException(status_code=429, detail="daily probe cap reached")
        domain = email.rsplit("@", 1)[1]
        async with limiter.domain_lock(domain):
            await limiter.wait_turn(domain)
            async with limiter._sem:
                try:
                    result = await probe_fn(email, helo=helo)
                finally:
                    limiter.done(domain)
        data = result.to_dict()
        logger.info(f"probe: {domain} -> {data['status']} ({data['code']})")
        if data["status"] != smtp_probe.UNKNOWN:
            cache.put(email, data)   # don't pin a temporary failure for a week
        return {**data, "cached": False}

    return app


def serve(host: str, port: int, helo: str, daily_cap: int) -> None:
    import uvicorn

    host = check_bind_host(host)
    token = check_token(os.environ.get(TOKEN_ENV, ""))
    app = build_app(token, helo, limiter=Limiter(daily_cap=daily_cap))
    print(f"  Sellbird probe listening on http://{host}:{port} (daily cap {daily_cap})")
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)
