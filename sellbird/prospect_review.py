"""Send a hand-reviewed list of prospects to a team's own approvals page.

    sellbird products send-prospects picks.json --group work

The page lets a person approve or skip each company before any email is
written; nothing is sent from here. The list is a JSON array a person has
already read through. Every entry names a registered product, and products
outside ``--group`` are refused, so one group's prospects never reach another
group's page.

The page's address and key live in ``products/prospects.env`` (gitignored),
as PROSPECTS_URL and PROSPECTS_SECRET. The key is never printed.
"""

import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from sellbird.products import HOMES_DIR, ProductsError, Registry

PROSPECTS_ENV_FILE = "prospects.env"
BATCH = 100          # the page takes at most this many per request
TIMEOUT = httpx.Timeout(30.0)
SOURCE = "sellbird"
LOOPBACK = ("127.0.0.1", "localhost")


def load_picks(path: Path, registry: Registry, group: str) -> list[dict]:
    """The list, checked as a whole: one bad entry refuses all of it."""
    try:
        picks = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ProductsError(f"Can't read the prospects list: {e}") from e
    if not isinstance(picks, list) or not picks or not all(isinstance(p, dict) for p in picks):
        raise ProductsError("The prospects list must be a JSON array with at least one entry.")
    if group not in registry.groups:
        raise ProductsError(f"No group '{group}' in {registry.path.name}.")
    seen: set[str] = set()
    for n, pick in enumerate(picks, 1):
        product = registry.get(str(pick.get("product") or ""))
        if product.group != group:
            raise ProductsError(
                f"Entry {n} is for '{product.slug}', which isn't in the '{group}' group. Nothing was sent.")
        external_id = str(pick.get("external_id") or "")
        if not external_id or external_id in seen:
            raise ProductsError(f"Entry {n} needs its own external_id. Nothing was sent.")
        seen.add(external_id)
    return [{**p, "source": SOURCE} for p in picks]


def load_target(registry: Registry) -> tuple[str, str]:
    path = registry.dir / HOMES_DIR / PROSPECTS_ENV_FILE
    values = dotenv_values(path) if path.exists() else {}
    url, secret = (values.get("PROSPECTS_URL") or "").strip(), (values.get("PROSPECTS_SECRET") or "").strip()
    if not url or not secret:
        raise ProductsError(f"Set PROSPECTS_URL and PROSPECTS_SECRET in {HOMES_DIR}/{PROSPECTS_ENV_FILE}.")
    parts = urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
        raise ProductsError("PROSPECTS_URL must start with https://.")
    return url, secret


def send_picks(picks: list[dict], url: str, secret: str,
               transport: httpx.BaseTransport | None = None) -> dict[str, int]:
    """Post the list. Redirects are not followed: the key goes to this address only."""
    totals = {"received": 0, "written": 0, "unchanged": 0}
    with httpx.Client(timeout=TIMEOUT, follow_redirects=False, transport=transport) as client:
        for start in range(0, len(picks), BATCH):
            try:
                reply = client.post(url, json={"prospects": picks[start:start + BATCH]},
                                    headers={"Authorization": f"Bearer {secret}"})
            except httpx.HTTPError as e:
                raise ProductsError(f"The approvals page didn't answer ({type(e).__name__}); "
                                    f"{totals['received']} sent before that.") from e
            if reply.status_code != 200:
                raise ProductsError(f"The approvals page refused the list ({reply.status_code}): "
                                    f"{_why(reply)}; {totals['received']} sent before that.")
            try:
                answer = reply.json()
                for key in totals:
                    totals[key] += int(answer[key])
            except (ValueError, KeyError, TypeError) as e:
                raise ProductsError("The approvals page gave an answer this command doesn't know.") from e
    return totals


def _why(reply: httpx.Response) -> str:
    try:
        body = reply.json()
        fields = body.get("fields") or []
        return str(body.get("error") or "no reason given") + (f" ({', '.join(map(str, fields))})" if fields else "")
    except (ValueError, AttributeError):
        return "no reason given"
