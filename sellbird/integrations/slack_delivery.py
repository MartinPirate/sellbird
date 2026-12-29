"""Slack delivery: post each approved email to a Slack channel instead of
sending it.

Set ``channels.email.provider: slack`` and put the channel's incoming-webhook
address in ``.env`` as ``SLACK_WEBHOOK_URL``. Everything upstream works as for
a mailbox (writing, approval, the pre-send gate, daily caps, follow-up
scheduling), but the last step posts the email (recipient, subject and body)
to the channel, where a person sends it by hand. Nothing is emailed.

There is no inbox behind a webhook, so ``get_replies`` returns nothing:
replies land with whoever sent the email and are recorded there.

The webhook address is a secret (anyone holding it can post to the channel).
It is never logged, and only ``https://hooks.slack.com/`` addresses are
accepted, so a mistyped value can't ship email bodies to another host.
"""

import logging
import uuid
from collections.abc import Sequence

import httpx

from sellbird.integrations.mail_provider import (
    InboundMessage,
    MailProvider,
    SendResult,
)

logger = logging.getLogger("sellbird.mail.slack")

WEBHOOK_PREFIX = "https://hooks.slack.com/"
# Slack's limit for one section block's text is 3,000 characters; leave room
# for the quote markers added to each line.
SECTION_LIMIT = 2_800
# Slack accepts at most 50 blocks in one message.
MAX_BLOCKS = 50
TIMEOUT_SECONDS = 15.0


def webhook_problem(url: str) -> str:
    """Why this webhook address can't be used, or "" when it can."""
    url = (url or "").strip()
    if not url:
        return "SLACK_WEBHOOK_URL is not set"
    if not url.startswith(WEBHOOK_PREFIX):
        return "SLACK_WEBHOOK_URL must start with https://hooks.slack.com/"
    if any(c.isspace() for c in url):
        return "SLACK_WEBHOOK_URL contains whitespace"
    return ""


def _escape(text: str) -> str:
    """Escape the three characters Slack's mrkdwn treats as control."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _chunks(text: str, limit: int = SECTION_LIMIT) -> list[str]:
    """Quote text (Slack ``>`` per line) and pack it into pieces of at most
    ``limit`` characters, breaking on line ends where possible. A line too
    long for one piece is cut, and each part keeps its quote marker."""
    quoted: list[str] = []
    for line in (text or "").split("\n"):
        if not line:
            quoted.append(">")
            continue
        while line:
            quoted.append(">" + line[:limit - 1])
            line = line[limit - 1:]
    pieces: list[str] = []
    current = ""
    for line in quoted:
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > limit:
            pieces.append(current)
            current = line
        else:
            current = candidate
    pieces.append(current)
    return pieces


def build_message(*, product: str, sender: str, to_email: str, subject: str,
                  body: str, follow_up: bool) -> dict:
    """The Slack payload for one email: a header, who it goes to, the
    subject, then the body quoted so it can be copied as written."""
    kind = "Follow-up" if follow_up else "New outreach"
    title = f"{kind}: {product}" if product else kind
    meta = [f"*To:* {_escape(to_email)}"]
    if sender:
        meta.append(f"*Send from:* {_escape(sender)}")
    meta.append(f"*Subject:* {_escape(subject)}")
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(meta)}},
    ]
    footer = {"type": "context", "elements": [{
        "type": "mrkdwn",
        "text": "Drafted by Sellbird. Nothing was emailed: send it yourself, "
                "and reply-handling happens in your own mailbox.",
    }]}
    room = MAX_BLOCKS - len(blocks) - 1
    pieces = _chunks(_escape(body))
    if len(pieces) > room:
        pieces = pieces[:room - 1] + ["_(cut short: the email is longer than one Slack message holds)_"]
    for piece in pieces:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": piece}})
    blocks.append(footer)
    return {
        # Shown in notifications and by clients that can't draw blocks.
        "text": f"{title}: {to_email}: {subject}"[:300],
        "blocks": blocks,
        "unfurl_links": False,
        "unfurl_media": False,
    }


def paste_text(*, product: str, to_email: str, subject: str, body: str,
               step: int = 1, send_at: str = "") -> str:
    """One draft as plain text to paste into a Slack message by hand: the
    same parts as a posted one, in Slack's formatting."""
    kind = "Follow-up" if step and step > 1 else "New outreach"
    title = f"{kind}: {product}" if product else kind
    lines = [f"*{title}*" + (f" (step {step})" if step else ""),
             f"*To:* {to_email}", f"*Subject:* {subject}"]
    if send_at:
        lines.append(f"*Send on:* {send_at[:16].replace('T', ' ')}")
    lines.append("")
    lines += [f">{line}" if line else ">" for line in (body or "").split("\n")]
    return "\n".join(lines)


class SlackProvider(MailProvider):
    """Posts approved email to a Slack channel; sends no email."""

    name = "slack"
    carries_headers = False

    def __init__(self, config, env, client: httpx.AsyncClient | None = None):
        self.config = config
        self.webhook_url = (getattr(env, "slack_webhook_url", "") or "").strip()
        self._client = client   # tests pass a client with a mock transport

    def is_configured(self) -> bool:
        return not webhook_problem(self.webhook_url)

    def _product(self) -> str:
        product = getattr(self.config, "product", None)
        return (getattr(product, "name", "") or "").strip()

    def _sender(self) -> str:
        persona = getattr(self.config, "persona", None)
        name = (getattr(persona, "name", "") or "").strip()
        email = (getattr(persona, "email", "") or "").strip()
        if name and email:
            return f"{name} <{email}>"
        return email or name

    async def _post(self, payload: dict) -> SendResult:
        problem = webhook_problem(self.webhook_url)
        if problem:
            return SendResult(ok=False, error=f"slack: {problem}")
        client = self._client or httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
        try:
            response = await client.post(self.webhook_url, json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # Never connected, so nothing was posted: safe to say it failed.
            logger.warning(f"Slack: couldn't reach Slack: {type(e).__name__}")
            return SendResult(ok=False, error=f"slack: couldn't reach Slack ({type(e).__name__})")
        except httpx.HTTPError as e:
            # The request may have gone out: never retried (see SendResult).
            logger.warning(f"Slack: post may have gone through: {type(e).__name__}")
            return SendResult(ok=False, uncertain=True,
                              error=f"slack: no answer from Slack ({type(e).__name__})")
        finally:
            if self._client is None:
                await client.aclose()
        if response.status_code == 200:
            return SendResult(ok=True)
        detail = (response.text or "").strip()[:120]
        if response.status_code >= 500:
            logger.warning(f"Slack: server error {response.status_code}")
            return SendResult(ok=False, uncertain=True,
                              error=f"slack: Slack answered {response.status_code} {detail}")
        # 4xx: Slack refused the post (bad payload, revoked or unknown webhook).
        logger.warning(f"Slack: refused with {response.status_code}: {detail}")
        return SendResult(ok=False, error=f"slack: Slack refused the post ({response.status_code} {detail})")

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_ref: str = "",
        in_reply_to: str = "",
        headers: Sequence[tuple[str, str]] = (),
    ) -> SendResult:
        payload = build_message(
            product=self._product(), sender=self._sender(), to_email=to_email,
            subject=subject, body=body, follow_up=bool(thread_ref or in_reply_to),
        )
        result = await self._post(payload)
        if result.ok:
            # Follow-ups carry the first email's handle back, so they are
            # labelled as follow-ups in the channel.
            ref = thread_ref or f"slack:{uuid.uuid4()}"
            return SendResult(ok=True, message_id=f"<{uuid.uuid4()}@slack.sellbird>",
                              thread_ref=ref)
        return result

    async def get_replies(self, limit: int = 50) -> list[InboundMessage]:
        return []

    async def test_connection(self) -> tuple[bool, str]:
        """Checks the address only: posting here would put a message in a
        real channel. ``sellbird products slack-test`` posts on purpose."""
        problem = webhook_problem(self.webhook_url)
        if problem:
            return False, problem
        return True, "Slack webhook is set (not posted to: run `sellbird products slack-test` to post a test message)"

    async def post_test(self, label: str) -> SendResult:
        """Post one clearly marked test message to the channel."""
        product = self._product() or label
        return await self._post({
            "text": f"Sellbird test for {product}: drafts will be posted here.",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text":
                f":white_check_mark: *Sellbird test for {_escape(product)}.* "
                "Outreach drafts for this product will be posted here. Nothing is emailed."}}],
        })
