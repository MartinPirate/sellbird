"""Several products from one install.

One Sellbird home sells one product: its config, knowledge, database and
dashboard are its own. This module keeps a registry of products, each with
its own home folder, and runs Sellbird commands in them:

    sellbird products add acme --name "Acme" --website https://acme.example --group work
    sellbird products list
    sellbird products exec acme -- train https://acme.example
    sellbird products exec --all -- status
    sellbird products start            # every product's heartbeat + dashboard
    sellbird products slack-test acme  # posts one test message to its channel

Each product runs as its own process with ``SELLBIRD_HOME`` set to its home,
so no product can read another's data. Products that deliver to Slack belong
to a group (for example ``work`` and ``personal``), and each group names the
environment variable holding its channel's webhook. Webhooks live in one
gitignored file next to the registry (``products/slack.env``); the runner hands
each process only its own group's webhook, as ``SLACK_WEBHOOK_URL``.

The registry (``products.yaml``) and the homes (``products/``) are gitignored:
they hold real product details, which a public fork must not publish.
"""

import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import dotenv_values

REGISTRY_ENV = "SELLBIRD_PRODUCTS"
REGISTRY_NAME = "products.yaml"
HOMES_DIR = "products"
SLACK_ENV_FILE = "slack.env"
# Settings every product gets (the address checker, shared keys).
SHARED_ENV_FILE = "shared.env"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,29}$")
FIRST_PORT = 5561
# The one port you open: the products hub (sellbird.hub). Each product's own
# dashboard still runs, on its port above, as the engine the hub talks to.
HUB_PORT = 5555
HUB_TOKEN_FILE = "hub-token"
# Ports a product dashboard may use; the dashboard itself binds loopback only.
PORT_RANGE = range(1024, 65536)


class ProductsError(Exception):
    """A registry problem with a message the user can act on."""


@dataclass
class Product:
    slug: str
    name: str
    website: str = ""
    group: str = ""
    port: int = 0
    home: str = ""          # blank: <registry dir>/products/<slug>

    def home_path(self, registry_dir: Path) -> Path:
        return Path(self.home).expanduser() if self.home else registry_dir / HOMES_DIR / self.slug


@dataclass
class Registry:
    path: Path
    groups: dict[str, str] = field(default_factory=dict)   # group -> webhook env var
    products: list[Product] = field(default_factory=list)
    hub_port: int = HUB_PORT

    @property
    def dir(self) -> Path:
        return self.path.parent

    @property
    def slack_env_path(self) -> Path:
        return self.dir / HOMES_DIR / SLACK_ENV_FILE

    @property
    def shared_env_path(self) -> Path:
        return self.dir / HOMES_DIR / SHARED_ENV_FILE

    @property
    def hub_token_path(self) -> Path:
        return self.dir / HOMES_DIR / HUB_TOKEN_FILE

    def get(self, slug: str) -> Product:
        for product in self.products:
            if product.slug == slug:
                return product
        known = ", ".join(p.slug for p in self.products) or "none yet"
        raise ProductsError(f"No product '{slug}' (known: {known}).")

    def select(self, slugs: list[str], all_: bool) -> list[Product]:
        if all_:
            if not self.products:
                raise ProductsError("No products yet: add one with `sellbird products add`.")
            return list(self.products)
        if not slugs:
            raise ProductsError("Name a product, or pass --all.")
        return [self.get(s) for s in slugs]


def default_registry_path() -> Path:
    override = (os.environ.get(REGISTRY_ENV) or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    from sellbird.paths import PROJECT_ROOT
    return Path(PROJECT_ROOT) / REGISTRY_NAME


def _validate_slug(slug: str) -> str:
    if not SLUG_RE.match(slug or ""):
        raise ProductsError(
            f"'{slug}' can't be a product id: use lowercase letters, digits and dashes (max 40).")
    return slug


def _validate_group(group: str) -> str:
    if group and not GROUP_RE.match(group):
        raise ProductsError(
            f"'{group}' can't be a group name: use lowercase letters, digits, - and _ (max 30).")
    return group


def _validate_port(port: int) -> int:
    if port and port not in PORT_RANGE:
        raise ProductsError(f"Port {port} is out of range (1024-65535).")
    return port


def group_env_var(group: str) -> str:
    """The default webhook variable for a group: SLACK_WEBHOOK_<GROUP>."""
    return "SLACK_WEBHOOK_" + re.sub(r"[^A-Z0-9]", "_", group.upper())


def load_registry(path: Path | None = None) -> Registry:
    path = Path(path) if path else default_registry_path()
    if not path.exists():
        return Registry(path=path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ProductsError(f"{path.name} isn't valid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ProductsError(f"{path.name} must be a mapping with 'groups' and 'products'.")
    groups = {}
    for name, spec in (raw.get("groups") or {}).items():
        _validate_group(str(name))
        env_var = (spec or {}).get("webhook_env") if isinstance(spec, dict) else None
        groups[str(name)] = str(env_var or group_env_var(str(name)))
    products = []
    seen: set[str] = set()
    for item in raw.get("products") or []:
        if not isinstance(item, dict):
            raise ProductsError(f"Every entry under 'products' in {path.name} must be a mapping.")
        product = Product(
            slug=_validate_slug(str(item.get("slug", ""))),
            name=str(item.get("name") or item.get("slug")),
            website=str(item.get("website") or ""),
            group=_validate_group(str(item.get("group") or "")),
            port=_validate_port(int(item.get("port") or 0)),
            home=str(item.get("home") or ""),
        )
        if product.slug in seen:
            raise ProductsError(f"Product '{product.slug}' is listed twice in {path.name}.")
        if product.group and product.group not in groups:
            raise ProductsError(
                f"Product '{product.slug}' is in group '{product.group}', which isn't under 'groups'.")
        seen.add(product.slug)
        products.append(product)
    ports = [p.port for p in products if p.port]
    if len(ports) != len(set(ports)):
        raise ProductsError(f"Two products share a dashboard port in {path.name}.")
    hub_port = _validate_port(int(raw.get("hub_port") or HUB_PORT))
    if hub_port in ports:
        raise ProductsError(f"The hub port {hub_port} is also a product's port in {path.name}.")
    return Registry(path=path, groups=groups, products=products, hub_port=hub_port)


def save_registry(registry: Registry) -> None:
    data = {
        **({"hub_port": registry.hub_port} if registry.hub_port != HUB_PORT else {}),
        "groups": {g: {"webhook_env": env} for g, env in registry.groups.items()},
        "products": [
            {k: v for k, v in {
                "slug": p.slug, "name": p.name, "website": p.website,
                "group": p.group, "port": p.port, "home": p.home,
            }.items() if v}
            for p in registry.products
        ],
    }
    registry.path.parent.mkdir(parents=True, exist_ok=True)
    tmp = registry.path.with_suffix(".tmp")
    tmp.write_text(
        "# Sellbird products (gitignored). Edit with `sellbird products add`, or by hand.\n"
        + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8")
    os.replace(tmp, registry.path)


def next_port(registry: Registry) -> int:
    used = {p.port for p in registry.products if p.port} | {registry.hub_port}
    port = FIRST_PORT
    while port in used:
        port += 1
    return port


def _set_slack_provider(config_path: Path) -> None:
    """Point a home's config at Slack delivery, keeping the rest of the file."""
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    email = data.setdefault("channels", {}).setdefault("email", {})
    email["provider"] = "slack"
    config_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                           encoding="utf-8")


HOME_ENV_NOTE = (
    "# This product's own keys, if any. The Slack webhook and the shared\n"
    "# settings (products/slack.env, products/shared.env) are passed in by\n"
    "# 'sellbird products start' and 'exec', so they don't belong here.\n"
)


def ensure_home_env(home: Path) -> None:
    """Give a product home its own .env. Sellbird treats a home without one
    as never set up and refuses to run unattended."""
    env_file = home / ".env"
    if not env_file.exists():
        env_file.write_text(HOME_ENV_NOTE, encoding="utf-8")
        env_file.chmod(0o600)


def add_product(registry: Registry, slug: str, name: str, website: str = "",
                group: str = "", port: int = 0) -> Product:
    """Register a product and create its home from the shipped defaults."""
    _validate_slug(slug)
    _validate_group(group)
    _validate_port(port)
    if any(p.slug == slug for p in registry.products):
        raise ProductsError(f"Product '{slug}' already exists.")
    if group and group not in registry.groups:
        registry.groups[group] = group_env_var(group)
    port = port or next_port(registry)
    if any(p.port == port for p in registry.products):
        raise ProductsError(f"Port {port} is already used by another product.")
    product = Product(slug=slug, name=name or slug, website=website, group=group, port=port)
    home = product.home_path(registry.dir)
    from sellbird import home as home_seed
    home_seed.seed_home(home, home_seed.bundled_defaults())
    ensure_home_env(home)
    if group:
        _set_slack_provider(home / "sellbird.yaml")
    registry.products.append(product)
    save_registry(registry)
    return product


def child_env(registry: Registry, product: Product,
              base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for one product's process: its own home, and only its
    own group's Slack webhook."""
    env = dict(os.environ if base is None else base)
    # No product sees another group's webhook, nor one left in the shell.
    for key in list(env):
        if key == "SLACK_WEBHOOK_URL" or key.startswith("SLACK_WEBHOOK_"):
            env.pop(key)
    env["SELLBIRD_HOME"] = str(product.home_path(registry.dir))
    # Shared settings (the address checker, a verifier key) reach every
    # product; a Slack webhook is never taken from here.
    if registry.shared_env_path.exists():
        for key, value in dotenv_values(registry.shared_env_path).items():
            if value and not key.startswith("SLACK_WEBHOOK"):
                env[key] = value
    if product.group:
        var = registry.groups.get(product.group, group_env_var(product.group))
        secrets = dotenv_values(registry.slack_env_path) if registry.slack_env_path.exists() else {}
        url = (secrets.get(var) or os.environ.get(var) or "").strip()
        if url:
            env["SLACK_WEBHOOK_URL"] = url
    return env


def sellbird_command(args: list[str]) -> list[str]:
    return [sys.executable, "-m", "sellbird", *args]


def exec_in(registry: Registry, product: Product, args: list[str]) -> int:
    """Run one sellbird command in a product's home; return its exit code."""
    home = product.home_path(registry.dir)
    if not home.is_dir():
        raise ProductsError(f"{product.slug}'s home {home} is missing: re-add the product.")
    proc = subprocess.run(sellbird_command(args), cwd=home, env=child_env(registry, product))
    return proc.returncode


def webhook_status(registry: Registry, product: Product) -> str:
    if not product.group:
        return "email (no Slack group)"
    from sellbird.integrations.slack_delivery import webhook_problem
    url = child_env(registry, product, base={}).get("SLACK_WEBHOOK_URL", "")
    problem = webhook_problem(url)
    var = registry.groups.get(product.group, group_env_var(product.group))
    return f"Slack '{product.group}' ({var}): " + ("ready" if not problem else problem.replace(
        "SLACK_WEBHOOK_URL", var))


def start(registry: Registry, products: list[Product], dashboards: bool = True,
          poll_seconds: float = 2.0, heartbeats: bool = True) -> int:
    """Run products' heartbeats and the one dashboard until interrupted.

    With dashboards, each product's own dashboard runs quietly on its port as
    the engine behind the hub, and the hub (sellbird.hub) is the one page you
    open, on registry.hub_port. A process that exits is reported and not
    restarted: a crash loop would hide the problem. Ctrl-C stops them all."""
    procs: list[tuple[str, subprocess.Popen]] = []

    def launch(args: list[str], label: str, cwd: Path, env: dict[str, str]) -> None:
        proc = subprocess.Popen(sellbird_command(args), cwd=cwd, env=env)
        procs.append((label, proc))
        print(f"  started {label} (pid {proc.pid})")

    try:
        for product in products:
            home, env = product.home_path(registry.dir), child_env(registry, product)
            if heartbeats:
                launch(["run"], f"{product.slug}: heartbeat", home, env)
            if dashboards:
                launch(["dashboard", "--port", str(product.port), "--quiet"],
                       f"{product.slug}: engine for the hub", home, env)
        if dashboards:
            hub_env = dict(os.environ, **{REGISTRY_ENV: str(registry.path)})
            launch(["products", "hub"], f"hub on http://127.0.0.1:{registry.hub_port}",
                   registry.dir, hub_env)
        live = dict(procs)
        while live:
            time.sleep(poll_seconds)
            for label, proc in list(live.items()):
                code = proc.poll()
                if code is not None:
                    print(f"  {label} stopped (exit {code})")
                    live.pop(label)
        return 0
    except KeyboardInterrupt:
        print("\n  Stopping every product...")
        return 130
    finally:
        for _, proc in procs:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
        deadline = time.time() + 15
        for _, proc in procs:
            try:
                proc.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                proc.kill()


async def slack_test(registry: Registry, product: Product) -> tuple[bool, str]:
    """Post one test message to a product's Slack channel."""
    if not product.group:
        return False, f"{product.slug} has no Slack group."
    from sellbird.config import EnvConfig
    from sellbird.integrations.slack_delivery import SlackProvider
    url = child_env(registry, product, base={}).get("SLACK_WEBHOOK_URL", "")
    cfg = type("Cfg", (), {"product": type("P", (), {"name": product.name})(),
                           "persona": None})()
    result = await SlackProvider(cfg, EnvConfig(slack_webhook_url=url)).post_test(product.name)
    return result.ok, ("posted" if result.ok else result.error)
