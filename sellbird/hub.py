"""The products hub: one port, one dashboard, every product.

Each product keeps its own home (config, prompts, database) and its own
dashboard process: Sellbird decides its home once per process, so one
process can't serve two. The hub is the only one you open. It shows the
dashboard page, with a project picker and an "All projects" overview, and
forwards the page's API calls for the chosen project to that product's own
dashboard on loopback.

Security is the same as a single dashboard's (sellbird.dashboard_auth): the
hub answers to localhost only and wants its own token (products/hub-token).
It adds each product dashboard's token itself, server side, so those tokens
never reach the browser. Only paths under /api/ are forwarded, never a path
that climbs out of it, and a product's 401/503 comes back as 502 so the page
doesn't take it for a wrong hub token and lock itself.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
import sqlite3
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from sellbird import dashboard_auth as auth
from sellbird.pidfile import loop_lock_held
from sellbird.products import Product, Registry, child_env
from sellbird.web_assets import index_html, static_response

logger = logging.getLogger("sellbird.hub")

HUB_SCRIPTS = ("hub.js",)
ENGINE_HOST = "127.0.0.1"
MAX_BODY_BYTES = 5 * 1024 * 1024
PROXY_TIMEOUT_SECONDS = 120.0
PING_TIMEOUT_SECONDS = 1.5
PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
REQUEST_HEADERS = ("content-type", "accept")
RESPONSE_HEADERS = ("content-type", "content-disposition", "cache-control")

# What the overview counts, per product database. Each query stands alone, so
# a table an older home lacks only blanks that one number.
COUNTS = {
    "drafts": "SELECT COUNT(*) FROM outbox WHERE status = 'pending_review'",
    "approved": "SELECT COUNT(*) FROM outbox WHERE status = 'approved'",
    "sent": "SELECT COUNT(*) FROM outbox WHERE status = 'sent'",
    "prospects": "SELECT COUNT(*) FROM prospects",
    "companies": "SELECT COUNT(*) FROM companies",
}


def engine_token(registry: Registry, product: Product) -> str | None:
    """The product dashboard's token, read fresh (it may have been recreated);
    None while that dashboard has never run."""
    path = product.home_path(registry.dir) / "data" / "dashboard-token"
    try:
        return auth.TokenStore(path).peek()
    except auth.TokenError as e:
        logger.warning("hub: can't read %s's dashboard token: %s", product.slug, e)
        return None


def product_counts(db_path: Path) -> dict[str, int | None]:
    """The overview numbers for one product, read-only. Missing database:
    every number None."""
    counts: dict[str, int | None] = {key: None for key in COUNTS}
    if not db_path.is_file():
        return counts
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error as e:
        logger.warning("hub: can't open %s: %s", db_path, e)
        return counts
    try:
        for key, sql in COUNTS.items():
            try:
                counts[key] = int(db.execute(sql).fetchone()[0])
            except sqlite3.Error as e:
                logger.warning("hub: %s count failed for %s: %s", key, db_path, e)
    finally:
        db.close()
    return counts


def heartbeat_running(registry: Registry, product: Product) -> bool:
    """True while the product's heartbeat loop holds its lock (as the
    product's own dashboard decides it)."""
    return loop_lock_held(product.home_path(registry.dir) / "data" / "sellbird.lock")


def delivery_label(registry: Registry, product: Product) -> str:
    """Where this product's drafts end up, without naming the webhook."""
    if child_env(registry, product, base={}).get("SLACK_WEBHOOK_URL"):
        return "Posts to Slack"
    return "You paste approvals"


def safe_api_path(rest: str) -> str | None:
    """``rest`` re-encoded for the product's URL, or None if any segment is
    empty, '.' or '..' (a path that could leave /api/)."""
    segments = rest.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    return "/".join(quote(seg, safe="") for seg in segments)


def _engine_down(product: Product, why: str) -> JSONResponse:
    return JSONResponse(
        {"success": False, "error": "engine_down",
         "message": f"{product.name} isn't answering ({why}). Start it: "
                    f"sellbird products start {product.slug}"},
        status_code=502)


def create_app(registry: Registry, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """The hub for ``registry``. ``transport`` replaces the network in tests."""
    client = httpx.AsyncClient(transport=transport, timeout=PROXY_TIMEOUT_SECONDS,
                               follow_redirects=False)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(title="Sellbird", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    token_store = auth.TokenStore(registry.hub_token_path)
    app.state.token_store = token_store
    app.add_middleware(auth.DashboardGuard, store=token_store)
    by_slug = {p.slug: p for p in registry.products}

    def engine_url(product: Product, path: str) -> str:
        return f"http://{ENGINE_HOST}:{product.port}/{path}"

    async def running(product: Product) -> bool:
        if not product.port:
            return False
        try:
            r = await client.get(engine_url(product, "api/instance"), timeout=PING_TIMEOUT_SECONDS)
        except httpx.HTTPError:
            return False
        return r.status_code == 200

    @app.get("/static/{path:path}")
    async def static_file(path: str):
        return static_response(path)

    @app.get("/", response_class=HTMLResponse)
    async def page():
        return index_html(HUB_SCRIPTS)

    @app.get("/hub/api/projects")
    async def projects():
        alive = await asyncio.gather(*(running(p) for p in registry.products))
        counts = await asyncio.gather(*(
            asyncio.to_thread(product_counts, p.home_path(registry.dir) / "data" / "sellbird.db")
            for p in registry.products))
        beating = await asyncio.gather(*(
            asyncio.to_thread(heartbeat_running, registry, p) for p in registry.products))
        # "running": its heartbeat is finding, writing and sending. "reachable":
        # its dashboard answers, so the hub can show it at all.
        return {"projects": [
            {"slug": p.slug, "name": p.name, "website": p.website, "group": p.group,
             "delivery": delivery_label(registry, p), "running": beat, "reachable": up,
             "counts": n}
            for p, up, beat, n in zip(registry.products, alive, beating, counts)
        ]}

    @app.api_route("/p/{slug}/api/{rest:path}", methods=PROXY_METHODS)
    async def proxy(slug: str, rest: str, request: Request):
        product = by_slug.get(slug)
        if product is None:
            return JSONResponse({"success": False, "error": "unknown_project",
                                 "message": f"There is no project '{slug}'."}, status_code=404)
        path = safe_api_path(rest)
        if path is None:
            return JSONResponse({"success": False, "error": "bad_path",
                                 "message": "That path isn't allowed."}, status_code=400)
        if not product.port:
            return _engine_down(product, "it has no dashboard port")
        token = engine_token(registry, product)
        if token is None:
            return _engine_down(product, "its dashboard has never run")
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"success": False, "error": "too_large",
                                 "message": "That request is too large."}, status_code=413)
        headers = {k: request.headers[k] for k in REQUEST_HEADERS if k in request.headers}
        headers["authorization"] = f"Bearer {token}"
        url = engine_url(product, f"api/{path}")
        if request.url.query:
            url += f"?{request.url.query}"
        try:
            r = await client.request(request.method, url, content=body, headers=headers)
        except httpx.HTTPError as e:
            logger.warning("hub: %s unreachable: %s", product.slug, type(e).__name__)
            return _engine_down(product, "not running")
        if r.status_code in (401, 503):
            # The product refused its own token, or can't load it: never pass
            # that on as-is, or the page would lock as if the hub token were wrong.
            logger.warning("hub: %s answered %s to the hub", product.slug, r.status_code)
            return _engine_down(product, f"it answered {r.status_code}")
        out = {k: r.headers[k] for k in RESPONSE_HEADERS if k in r.headers}
        return Response(r.content, status_code=r.status_code, headers=out)

    return app


def hub_url(registry: Registry, host: str = "127.0.0.1") -> str:
    """The hub's unlock link: the token rides in the #fragment, as for a
    product dashboard (see dashboard.dashboard_url)."""
    token = auth.TokenStore(registry.hub_token_path).get()
    return f"http://{host}:{registry.hub_port}/#token={token}"


def serve(registry: Registry, host: str = "127.0.0.1") -> None:
    """Run the hub until interrupted (loopback only)."""
    import uvicorn

    if not auth.is_loopback(host):
        raise ValueError(f"Refusing to listen on {host!r}: the hub only listens on this machine.")
    url = hub_url(registry, host)
    print(f"\n  Sellbird, every product on one page. Open this link to unlock it:\n\n    {url}\n")
    print(f"  The token is stored in {registry.hub_token_path} (owner-only). Keep the link private.\n")
    uvicorn.run(create_app(registry), host=host, port=registry.hub_port, log_level="warning",
                proxy_headers=False, server_header=False, date_header=False)
