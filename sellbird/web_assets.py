"""The dashboard's own files (sellbird/web), served the same way by every
server that shows them: a product's dashboard and the products hub."""

from pathlib import Path

from fastapi.responses import PlainTextResponse, Response

WEB_DIR = Path(__file__).resolve().parent / "web"

TEXT_TYPES = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}
BINARY_TYPES = {".woff2": "font/woff2", ".woff": "font/woff", ".png": "image/png"}


def static_response(path: str, web_dir: Path = WEB_DIR) -> Response:
    """One asset from disk, or a 404 for anything outside the web folder.

    Read per-request rather than cached at import: editing app.css and hitting
    reload is the whole point of having them as real files. Fonts are vendored
    rather than fetched from a CDN: this is a local tool and it should work
    with the network off.
    """
    target = (web_dir / path).resolve()
    root = web_dir.resolve()
    if not target.is_file() or not target.is_relative_to(root):
        return PlainTextResponse("not found", status_code=404)
    if target.suffix in BINARY_TYPES:
        return Response(
            target.read_bytes(),
            media_type=BINARY_TYPES[target.suffix],
            headers={"Cache-Control": "public, max-age=604800"},
        )
    return PlainTextResponse(
        target.read_text(encoding="utf-8"),
        media_type=TEXT_TYPES.get(target.suffix, "text/plain"),
        headers={"Cache-Control": "no-store"},
    )


def index_html(extra_scripts: tuple[str, ...] = (), web_dir: Path = WEB_DIR) -> str:
    """The dashboard page. ``extra_scripts`` (paths under /static/) load right
    after auth.js, before app.js, so they can wrap what app.js calls."""
    page = (web_dir / "index.html").read_text(encoding="utf-8")
    if not extra_scripts:
        return page
    anchor = '<script src="/static/auth.js"></script>'
    if anchor not in page:
        raise RuntimeError("index.html no longer loads /static/auth.js; update web_assets.index_html.")
    tags = "".join(f'\n<script src="/static/{name}"></script>' for name in extra_scripts)
    return page.replace(anchor, anchor + tags, 1)
