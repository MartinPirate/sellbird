"""Slack delivery: approved email is posted to a channel, never sent."""

import json
from types import SimpleNamespace

import httpx
import pytest

from tests.test_outbox_native import state  # noqa: F401  (the StateManager fixture)

from sellbird.config import EnvConfig
from sellbird.integrations.mail_provider import NATIVE_PROVIDERS, get_mail_provider
from sellbird.integrations.slack_delivery import (
    MAX_BLOCKS,
    SECTION_LIMIT,
    SlackProvider,
    _chunks,
    paste_text,
    build_message,
    webhook_problem,
)

WEBHOOK = "https://hooks.slack.com/services/T000/B000/fakefakefake"


def _config(product="Acme Booking", name="Alex", email="alex@acme.example"):
    return SimpleNamespace(
        product=SimpleNamespace(name=product),
        persona=SimpleNamespace(name=name, email=email),
        channels=SimpleNamespace(email=SimpleNamespace(provider="slack")),
    )


def _provider(handler, url=WEBHOOK):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SlackProvider(_config(), EnvConfig(slack_webhook_url=url), client=client)


def test_webhook_must_be_slack():
    assert webhook_problem("") == "SLACK_WEBHOOK_URL is not set"
    assert "hooks.slack.com" in webhook_problem("https://evil.example/collect")
    assert "hooks.slack.com" in webhook_problem("http://hooks.slack.com/services/x")
    assert webhook_problem(WEBHOOK + " x") == "SLACK_WEBHOOK_URL contains whitespace"
    assert webhook_problem(WEBHOOK) == ""


def test_factory_builds_slack_and_it_counts_as_native():
    provider = get_mail_provider(_config(), EnvConfig(slack_webhook_url=WEBHOOK))
    assert isinstance(provider, SlackProvider)
    assert provider.is_configured()
    assert "slack" in NATIVE_PROVIDERS


@pytest.mark.asyncio
async def test_send_posts_recipient_subject_and_body():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, text="ok")

    result = await _provider(handler).send_email(
        "pat@shop.example", "Quick question", "Hi Pat,\n\nA <b> & c.\n\nAlex")
    assert result.ok and result.thread_ref.startswith("slack:") and result.message_id
    assert seen["url"] == WEBHOOK
    payload = seen["payload"]
    text = json.dumps(payload)
    assert "pat@shop.example" in text and "Quick question" in text
    assert "New outreach: Acme Booking" in text
    # mrkdwn control characters are escaped, so the body shows as written.
    assert "&lt;b&gt; &amp; c." in text
    assert "Alex &lt;alex@acme.example&gt;" in text
    assert payload["unfurl_links"] is False


@pytest.mark.asyncio
async def test_follow_up_is_labelled_and_keeps_thread():
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, text="ok")

    result = await _provider(handler).send_email(
        "pat@shop.example", "Re: Quick question", "Bumping this.", thread_ref="slack:abc")
    assert result.ok and result.thread_ref == "slack:abc"
    assert "Follow-up: Acme Booking" in json.dumps(payloads[0])


@pytest.mark.asyncio
async def test_refused_post_is_a_plain_failure():
    result = await _provider(lambda r: httpx.Response(404, text="no_service")).send_email(
        "pat@shop.example", "S", "B")
    assert not result.ok and not result.uncertain
    assert "404" in result.error and "no_service" in result.error


@pytest.mark.asyncio
async def test_server_error_and_timeout_are_uncertain():
    result = await _provider(lambda r: httpx.Response(503, text="busy")).send_email(
        "pat@shop.example", "S", "B")
    assert not result.ok and result.uncertain

    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    result = await _provider(timeout).send_email("pat@shop.example", "S", "B")
    assert not result.ok and result.uncertain


@pytest.mark.asyncio
async def test_connect_error_is_a_plain_failure():
    def refuse(request):
        raise httpx.ConnectError("down", request=request)

    result = await _provider(refuse).send_email("pat@shop.example", "S", "B")
    assert not result.ok and not result.uncertain


@pytest.mark.asyncio
async def test_bad_webhook_never_posts():
    calls = []
    provider = _provider(lambda r: calls.append(r) or httpx.Response(200), url="https://x.example/")
    result = await provider.send_email("pat@shop.example", "S", "B")
    assert not result.ok and calls == []
    ok, detail = await provider.test_connection()
    assert not ok and "hooks.slack.com" in detail


@pytest.mark.asyncio
async def test_no_replies_and_test_connection_does_not_post():
    calls = []
    provider = _provider(lambda r: calls.append(r) or httpx.Response(200))
    assert await provider.get_replies() == []
    ok, _ = await provider.test_connection()
    assert ok and calls == []


def test_long_body_is_split_within_slack_limits():
    body = "\n".join(["word " * 100] * 1000)     # ~500k characters
    payload = build_message(product="P", sender="", to_email="a@b.example",
                            subject="S", body=body, follow_up=False)
    assert len(payload["blocks"]) <= MAX_BLOCKS
    for block in payload["blocks"]:
        text = (block.get("text") or {}).get("text", "")
        assert len(text) <= 3000
    assert "cut short" in json.dumps(payload)


def test_chunks_keep_every_character_and_respect_the_limit():
    text = "short line\n" + "x" * (SECTION_LIMIT * 2 + 5) + "\nend"
    pieces = _chunks(text)
    assert all(len(p) <= SECTION_LIMIT for p in pieces)
    assert "".join(pieces).replace("\n", "").replace(">", "") == text.replace("\n", "")


def test_many_short_lines_stay_under_the_limit_once_quoted():
    pieces = _chunks("\n".join(["a"] * 5000))
    assert all(len(p) <= SECTION_LIMIT for p in pieces)
    assert sum(p.count(">a") for p in pieces) == 5000


# ── through the real Sender ──


@pytest.mark.asyncio
async def test_sender_posts_approved_email_to_slack_and_emails_nobody(state):
    """A staged campaign drains through the outbox, gate and caps as for a
    mailbox, and its due email is posted to Slack."""
    from tests.test_outbox_native import make_sender, seed_campaign, seed_prospect

    posted = []

    def handler(request):
        posted.append(json.loads(request.content))
        return httpx.Response(200, text="ok")

    pid = await seed_prospect(state)
    await seed_campaign(state, [pid])
    provider = _provider(handler)
    sender = make_sender(state, provider, require_approval=False)

    await sender._run_native()

    sent = await state.get_outbox(status="sent")
    assert len(sent) == 1 and len(posted) == 1
    assert "jane@acme.com" in json.dumps(posted[0])
    assert (await state.get_prospect(pid)).status == "contacted"
    # The follow-up waits for its day, then posts as a follow-up.
    assert len(await state.get_outbox(status="approved")) == 1


@pytest.mark.asyncio
async def test_sender_marks_refused_slack_post_failed(state):
    from tests.test_outbox_native import make_sender, seed_campaign, seed_prospect

    pid = await seed_prospect(state)
    await seed_campaign(state, [pid])
    sender = make_sender(state, _provider(lambda r: httpx.Response(403, text="invalid_token")),
                         require_approval=False)
    await sender._run_native()
    failed = await state.get_outbox(status="failed")
    assert len(failed) == 1 and "403" in failed[0]["error"]
    assert await state.get_outbox(status="sent") == []


def test_paste_text_keeps_the_whole_body():
    body = "Hi Pat,\n\n" + "long line " * 80 + "\n\nAlex"
    text = paste_text(product="Acme", to_email="pat@shop.example", subject="Hello",
                      body=body, step=2, send_at="2027-01-05T09:30:00")
    assert text.startswith("*Follow-up: Acme* (step 2)")
    assert "*To:* pat@shop.example" in text and "*Send on:* 2027-01-05 09:30" in text
    assert text.count("long line") == 80 and text.rstrip().endswith(">Alex")
