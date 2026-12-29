"""Several products from one install: registry, homes, per-group Slack."""

import yaml
import pytest

import sellbird.home
from sellbird import products as P

# conftest stubs seed_home so tests never write into the checkout; product
# homes live in tmp_path, so these tests use the real one.
REAL_SEED_HOME = sellbird.home.seed_home


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(sellbird.home, "seed_home", REAL_SEED_HOME)
    return P.load_registry(tmp_path / "products.yaml")


def test_empty_registry(registry):
    assert registry.products == [] and registry.groups == {}
    with pytest.raises(P.ProductsError):
        registry.select([], all_=True)


def test_add_creates_home_slack_config_and_saves(registry, tmp_path):
    product = P.add_product(registry, "acme", "Acme", website="https://acme.example",
                            group="work")
    home = tmp_path / "products" / "acme"
    assert product.port == P.FIRST_PORT
    assert (home / "data").is_dir() and (home / "sellbird.yaml").is_file()
    config = yaml.safe_load((home / "sellbird.yaml").read_text())
    assert config["channels"]["email"]["provider"] == "slack"
    again = P.load_registry(tmp_path / "products.yaml")
    assert [p.slug for p in again.products] == ["acme"]
    assert again.groups == {"work": "SLACK_WEBHOOK_WORK"}
    # A home without .env counts as never set up, so it gets one (private,
    # holding no secrets of its own), and an existing one is left alone.
    env_file = home / ".env"
    assert env_file.is_file() and (env_file.stat().st_mode & 0o777) == 0o600
    env_file.write_text("KEEP=1\n")
    P.ensure_home_env(home)
    assert env_file.read_text() == "KEEP=1\n"


def test_ports_are_unique_and_duplicates_refused(registry):
    a = P.add_product(registry, "a1", "A", group="work")
    b = P.add_product(registry, "b2", "B", group="personal")
    assert a.port != b.port
    with pytest.raises(P.ProductsError):
        P.add_product(registry, "a1", "Again")
    with pytest.raises(P.ProductsError):
        P.add_product(registry, "c3", "C", port=a.port)


@pytest.mark.parametrize("slug", ["", "Upper", "../up", "a b", "x" * 41])
def test_bad_slugs_refused(registry, slug):
    with pytest.raises(P.ProductsError):
        P.add_product(registry, slug, "Bad")


def test_each_product_gets_only_its_groups_webhook(registry, tmp_path):
    work = P.add_product(registry, "w", "Work tool", group="work")
    mine = P.add_product(registry, "m", "Mine", group="personal")
    plain = P.add_product(registry, "e", "Email tool")
    registry.slack_env_path.write_text(
        "SLACK_WEBHOOK_WORK=https://hooks.slack.com/services/W/W/w\n"
        "SLACK_WEBHOOK_PERSONAL=https://hooks.slack.com/services/P/P/p\n")
    base = {"PATH": "/bin", "SLACK_WEBHOOK_URL": "https://hooks.slack.com/stale",
            "SLACK_WEBHOOK_WORK": "https://hooks.slack.com/from-shell"}

    env = P.child_env(registry, work, base=base)
    assert env["SLACK_WEBHOOK_URL"].endswith("/W/W/w")
    assert "SLACK_WEBHOOK_WORK" not in env and "SLACK_WEBHOOK_PERSONAL" not in env
    assert env["SELLBIRD_HOME"] == str(tmp_path / "products" / "w")

    assert P.child_env(registry, mine, base=base)["SLACK_WEBHOOK_URL"].endswith("/P/P/p")
    # A product without a group never inherits a webhook from the shell.
    assert "SLACK_WEBHOOK_URL" not in P.child_env(registry, plain, base=base)


def test_webhook_status_names_the_group_variable(registry):
    product = P.add_product(registry, "w", "Work tool", group="work")
    assert "SLACK_WEBHOOK_WORK" in P.webhook_status(registry, product)
    assert "not set" in P.webhook_status(registry, product)
    registry.slack_env_path.write_text("SLACK_WEBHOOK_WORK=https://hooks.slack.com/services/a/b/c\n")
    assert P.webhook_status(registry, product).endswith("ready")


def test_registry_validation(tmp_path):
    path = tmp_path / "products.yaml"
    path.write_text(yaml.safe_dump({"groups": {}, "products": [{"slug": "a", "group": "work"}]}))
    with pytest.raises(P.ProductsError, match="isn't under 'groups'"):
        P.load_registry(path)
    path.write_text(yaml.safe_dump({"products": [{"slug": "a", "port": 6000},
                                                 {"slug": "b", "port": 6000}]}))
    with pytest.raises(P.ProductsError, match="share a dashboard port"):
        P.load_registry(path)
    path.write_text(yaml.safe_dump({"products": [{"slug": "a"}, {"slug": "a"}]}))
    with pytest.raises(P.ProductsError, match="listed twice"):
        P.load_registry(path)


def test_select(registry):
    P.add_product(registry, "a1", "A")
    P.add_product(registry, "b2", "B")
    assert [p.slug for p in registry.select([], all_=True)] == ["a1", "b2"]
    assert [p.slug for p in registry.select(["b2"], all_=False)] == ["b2"]
    with pytest.raises(P.ProductsError):
        registry.select(["zz"], all_=False)
