"""Our own mailbox check: ask the domain's mail server whether an address
exists, without sending anything.

One SMTP conversation per address: EHLO, ``MAIL FROM:<>`` (the null sender
that bounce and verification traffic uses), ``RCPT TO`` the address, then
``RCPT TO`` a random address at the same domain to tell a real mailbox from a
server that accepts everything, then QUIT. No DATA is ever sent.

The hard part is reading the answer honestly. A 5xx reply is "this mailbox
does not exist" only when the server says so (enhanced codes 5.1.x, or the
usual wording). A 5xx that is about *us* (a blocklist, a residential IP, a
policy) says nothing about the mailbox, so it is ``unknown``, never
``undeliverable``: calling a real address invalid would drop a good prospect,
and calling a bad one valid would bounce. 4xx (greylisting, rate limits) is
``unknown`` too.

Port 25 is blocked on most laptops and cloud hosts, so this runs on a machine
where it is open, behind ``sellbird probe-server`` (sellbird/probe_server.py).
"""

import asyncio
import logging
import re
import secrets
from dataclasses import asdict, dataclass

import dns.asyncresolver
import dns.exception
import dns.resolver

logger = logging.getLogger("sellbird.probe")

DELIVERABLE = "deliverable"
UNDELIVERABLE = "undeliverable"
CATCH_ALL = "catch_all"
UNKNOWN = "unknown"

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}$")
MAX_EMAIL_LENGTH = 254
CONNECT_TIMEOUT = 10.0
COMMAND_TIMEOUT = 15.0
MAX_MX_TRIED = 2
SMTP_PORT = 25          # tests point this at a local fake server

# Throwaway-address services: nobody reads these.
DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "yopmail.com", "trashmail.com", "getnada.com",
    "sharklasers.com", "dispostable.com", "maildrop.cc", "throwawaymail.com",
    "fakeinbox.com", "mintemail.com", "emailondeck.com", "moakt.com",
})

# The mailbox itself doesn't exist (or no longer does).
_NO_MAILBOX_CODES = re.compile(r"\b5\.1\.(?:0|1|2|3|6|10)\b")
_NO_MAILBOX_TEXT = re.compile(
    r"user unknown|unknown user|no such user|does not exist|doesn't exist|"
    r"no mailbox|mailbox unavailable|mailbox not found|"
    r"invalid recipient|unknown recipient|recipient not found|"
    r"account (?:is )?disabled|account has been disabled|"
    r"no longer (?:active|available)|unrouteable address|recipnotfound",
    re.IGNORECASE,
)
# The refusal is about the sender or connection, not the mailbox.
_ABOUT_US = re.compile(
    r"\b5\.7\.\d+\b|spamhaus|blocklist|blacklist|block list|\bpbl\b|\bsbl\b|"
    r"\bxbl\b|dynamic|residential|reputation|policy|not allowed|"
    r"access denied|relay|rejected due to|banned|too many|rate limit|"
    r"try again later|\bspf\b|dmarc|dkim|helo|reverse dns|rdns|\bptr\b",
    re.IGNORECASE,
)


@dataclass
class ProbeResult:
    status: str
    code: int = 0
    reason: str = ""
    mx: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def valid_syntax(email: str) -> bool:
    email = (email or "").strip()
    return len(email) <= MAX_EMAIL_LENGTH and bool(EMAIL_RE.match(email))


def classify_rcpt(code: int, message: str) -> str:
    """What one RCPT reply says about the mailbox."""
    if 200 <= code < 300:
        return DELIVERABLE
    if 400 <= code < 500:
        return UNKNOWN
    if 500 <= code < 600:
        text = message or ""
        # A refusal about us wins over mailbox wording ("5.7.1 ... user
        # unknown or blocked" can't be trusted either way).
        if _ABOUT_US.search(text):
            return UNKNOWN
        if _NO_MAILBOX_CODES.search(text) or _NO_MAILBOX_TEXT.search(text):
            return UNDELIVERABLE
        # A bare 550/551/553 with nothing else is the classic "no such user".
        if code in (550, 551, 553) and not text.strip():
            return UNDELIVERABLE
        return UNKNOWN
    return UNKNOWN


async def mx_hosts(domain: str) -> list[str]:
    """The domain's mail hosts, best first. An empty list means the domain
    takes no mail. Raises LookupError when DNS itself fails."""
    resolver = dns.asyncresolver.Resolver()
    resolver.lifetime = 8.0
    try:
        answer = await resolver.resolve(domain, "MX")
        hosts = sorted((r.preference, str(r.exchange).rstrip(".")) for r in answer)
        return [h for _, h in hosts if h and h != "."]   # null MX: takes no mail
    except dns.resolver.NXDOMAIN:
        return []
    except dns.resolver.NoAnswer:
        # No MX: mail goes to the domain's own A record (RFC 5321 5.1).
        try:
            await resolver.resolve(domain, "A")
            return [domain]
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []
        except dns.exception.DNSException as e:
            raise LookupError(f"DNS lookup failed for {domain}: {type(e).__name__}") from e
    except dns.exception.DNSException as e:
        raise LookupError(f"DNS lookup failed for {domain}: {type(e).__name__}") from e


class _SmtpSession:
    """Just enough SMTP to ask about recipients."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def reply(self) -> tuple[int, str]:
        lines = []
        while True:
            raw = await asyncio.wait_for(self.reader.readline(), COMMAND_TIMEOUT)
            if not raw:
                raise ConnectionError("server closed the connection")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            lines.append(line[4:])
            if len(line) < 4 or line[3] != "-":
                try:
                    code = int(line[:3])
                except ValueError as e:
                    raise ConnectionError(f"not an SMTP reply: {line[:60]!r}") from e
                return code, " ".join(lines).strip()
            if len(lines) > 100:
                raise ConnectionError("reply too long")

    async def command(self, text: str) -> tuple[int, str]:
        if any(c in text for c in "\r\n"):
            raise ValueError("SMTP command can't contain line breaks")
        self.writer.write((text + "\r\n").encode("ascii"))
        await asyncio.wait_for(self.writer.drain(), COMMAND_TIMEOUT)
        return await self.reply()

    async def close(self) -> None:
        try:
            self.writer.write(b"QUIT\r\n")
            await asyncio.wait_for(self.writer.drain(), 3)
        except (OSError, asyncio.TimeoutError) as e:
            logger.debug(f"probe: QUIT failed: {type(e).__name__}")
        finally:
            self.writer.close()
            try:
                await asyncio.wait_for(self.writer.wait_closed(), 3)
            except (OSError, asyncio.TimeoutError) as e:
                logger.debug(f"probe: close failed: {type(e).__name__}")


async def _ask(mx: str, email: str, helo: str) -> ProbeResult:
    domain = email.rsplit("@", 1)[1]
    reader, writer = await asyncio.wait_for(asyncio.open_connection(mx, SMTP_PORT), CONNECT_TIMEOUT)
    session = _SmtpSession(reader, writer)
    try:
        code, text = await session.reply()                    # greeting
        if code != 220:
            return ProbeResult(UNKNOWN, code, f"greeting refused: {text[:160]}", mx)
        code, text = await session.command(f"EHLO {helo}")
        if code != 250:
            code, text = await session.command(f"HELO {helo}")
            if code != 250:
                return ProbeResult(UNKNOWN, code, f"HELO refused: {text[:160]}", mx)
        code, text = await session.command("MAIL FROM:<>")
        if code != 250:
            return ProbeResult(UNKNOWN, code, f"sender refused: {text[:160]}", mx)
        code, text = await session.command(f"RCPT TO:<{email}>")
        verdict = classify_rcpt(code, text)
        if verdict != DELIVERABLE:
            return ProbeResult(verdict, code, text[:200], mx)
        # Accepted. A server that also takes a random address accepts anything.
        fake = f"no-such-user-{secrets.token_hex(6)}@{domain}"
        fake_code, fake_text = await session.command(f"RCPT TO:<{fake}>")
        if classify_rcpt(fake_code, fake_text) == DELIVERABLE:
            return ProbeResult(CATCH_ALL, code, "server accepts any address", mx)
        return ProbeResult(DELIVERABLE, code, text[:200], mx)
    finally:
        await session.close()


async def probe(email: str, helo: str = "localhost") -> ProbeResult:
    """Check one address. Never raises for a network problem: that is an
    ``unknown`` result with the reason."""
    email = (email or "").strip()
    if not valid_syntax(email):
        return ProbeResult(UNDELIVERABLE, 0, "not a valid email address")
    domain = email.rsplit("@", 1)[1].lower()
    if domain in DISPOSABLE_DOMAINS:
        return ProbeResult(UNDELIVERABLE, 0, "disposable address")
    try:
        hosts = await mx_hosts(domain)
    except LookupError as e:
        return ProbeResult(UNKNOWN, 0, str(e))
    if not hosts:
        return ProbeResult(UNDELIVERABLE, 0, "domain takes no mail (no MX)")
    last = ProbeResult(UNKNOWN, 0, "no mail server answered")
    for mx in hosts[:MAX_MX_TRIED]:
        try:
            result = await _ask(mx, email, helo)
        except (OSError, asyncio.TimeoutError, ConnectionError, ValueError) as e:
            last = ProbeResult(UNKNOWN, 0, f"{mx}: {type(e).__name__}", mx)
            continue
        if result.status != UNKNOWN:
            return result
        last = result
    return last
