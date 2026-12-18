"""Inspect a Postgres connection URL without connecting, and without leaking it.

DATABASE_URL is the most error-prone value in the whole setup: three of its parts can be
individually plausible and still wrong, and every mistake surfaces only as a CI failure
minutes later. Worse, an unencoded password makes `urlsplit` itself raise, so a naive
check crashes before it can explain anything.

Everything here is string inspection. Nothing connects, and nothing returns the password.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

PLACEHOLDERS = ("[YOUR-PASSWORD]", "YOUR-PASSWORD", "[your-password]", "YOUR_PASSWORD")

# Characters that must be percent-encoded in a URL's userinfo. libpq rejects them too, so
# this is not merely a Python parsing quirk.
# '[' and ']' make urlsplit raise; '/', '?' and '#' silently move the netloc boundary.
# '@' and ':' do parse deterministically (last '@', first ':'), so they are listed for the
# advice but are not faults on their own.
MUST_ENCODE = {
    "[": "%5B",
    "]": "%5D",
    "@": "%40",
    "/": "%2F",
    ":": "%3A",
    "?": "%3F",
    "#": "%23",
}

BREAKS_PARSING = ("[", "]", "/", "?", "#")

SESSION_POOLER_PORT = 5432
TRANSACTION_POOLER_PORT = 6543


@dataclass(frozen=True, slots=True)
class UrlReport:
    """What the URL says about itself. `problems` empty means it is worth a connection."""

    host: str | None = None
    port: int | None = None
    user: str | None = None
    dbname: str | None = None
    has_password: bool = False
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _password_region(url: str) -> str:
    """The raw text where the password sits, found without parsing.

    Parsing is exactly what cannot be trusted here: '[' makes urlsplit raise, while '/',
    '?' and '#' quietly cut the URL in the wrong place, so the characters have to be
    spotted in the original string.
    """
    after_scheme = url.split("://", 1)[1] if "://" in url else url
    return after_scheme.rpartition("@")[0].partition(":")[2]


def _encoding_hint(url: str) -> str | None:
    """Name the characters in the password that must be percent-encoded."""
    found = sorted({c for c in MUST_ENCODE if c in _password_region(url)})
    if not found:
        return None
    pairs = ", ".join(f"{c} as {MUST_ENCODE[c]}" for c in found)
    return (
        f"If your password contains any of {' '.join(found)}, percent-encode it: {pairs}. "
        "To encode it without it appearing on screen:\n"
        "  python3 -c \"import urllib.parse,getpass; "
        "print(urllib.parse.quote(getpass.getpass('password: '), safe=''))\""
    )


def describe(url: str) -> UrlReport:
    """Inspect `url`, checking the raw text before parsing so a bad one still explains."""
    if not url.strip():
        return UrlReport(problems=["The URL is empty."])

    if url != url.strip():
        return UrlReport(
            problems=[
                "The URL has leading or trailing whitespace -- most likely a stray "
                "newline from the paste. Set the secret again."
            ]
        )

    for placeholder in PLACEHOLDERS:
        if placeholder in url:
            return UrlReport(
                problems=[
                    f"The password placeholder {placeholder!r} is still in the URL. "
                    "Supabase does not fill this in for you: replace it, square "
                    "brackets included, with your real database password."
                ]
            )

    # A password region wrapped entirely in brackets is a placeholder whatever its
    # wording, and the list above cannot keep up with every variant Supabase ships. A
    # real password that merely contains brackets will not match, and falls through to
    # the percent-encoding advice instead.
    region = _password_region(url)
    if len(region) > 1 and region.startswith("[") and region.endswith("]"):
        return UrlReport(
            problems=[
                f"The password is still the placeholder {region!r}. Replace it, square "
                "brackets included, with your real database password."
            ]
        )

    if not url.startswith(("postgresql://", "postgres://")):
        scheme = url.split("://", 1)[0] if "://" in url else "(none)"
        return UrlReport(problems=[f"Scheme is {scheme!r}; expected postgresql://."])

    try:
        parts = urlsplit(url)
    except ValueError as exc:
        problems = [
            f"The URL will not parse ({exc}). A '[' or ']' in the password is the "
            "usual cause -- it makes the host look like an IPv6 literal."
        ]
        hint = _encoding_hint(url)
        if hint:
            problems.append(hint)
        return UrlReport(problems=problems)

    host = parts.hostname
    user = parts.username
    try:
        port = parts.port
    except ValueError:
        # Almost always a '/', '?' or '#' in the password: those do not raise, they move
        # the netloc boundary, so the first visible symptom is a nonsense port.
        problems = ["The port is not a number."]
        hint = _encoding_hint(url)
        if hint:
            problems.append(hint)
        return UrlReport(host=host, user=user, problems=problems)

    problems: list[str] = []

    if not unquote(parts.password or ""):
        problems.append("There is no password in the URL.")

    if not host:
        problems.append("No host in the URL.")
    elif host.startswith("db.") and host.endswith(".supabase.co"):
        problems.append(
            f"{host} is the DIRECT connection, which Supabase serves over IPv6 only on "
            "the free plan. GitHub Actions runners are IPv4-only, so every CI run will "
            "fail on it. Use the Session pooler URI: Connect -> Direct -> Session pooler."
        )
    elif "pooler.supabase.com" not in host:
        problems.append(f"{host} is not a Supabase pooler host (expected *.pooler.supabase.com).")

    if port == TRANSACTION_POOLER_PORT:
        problems.append(
            "Port 6543 is the TRANSACTION pooler, which does not support prepared "
            "statements -- psycopg uses them by default. Use the session pooler, 5432."
        )
    elif port != SESSION_POOLER_PORT:
        problems.append(f"Port {port} is unexpected; the session pooler listens on 5432.")

    if not user:
        problems.append("No username in the URL.")
    elif "." not in user:
        problems.append(
            f"Username {user!r} carries no project ref. The pooler needs "
            "postgres.<project-ref>; plain 'postgres' is the direct-connection form."
        )

    # A '/', '?' or '#' in the password does not raise -- it silently moves the netloc
    # boundary, so the symptom is a nonsense host or port. Say what actually caused it.
    if problems:
        hint = _encoding_hint(url)
        if hint:
            problems.append(hint)

    return UrlReport(
        host=host,
        port=port,
        user=user,
        dbname=parts.path.lstrip("/") or None,
        has_password=bool(parts.password),
        problems=problems,
    )


def scrubber(url: str):
    """Build a function that removes the URL's password from arbitrary text.

    Driver errors and tracebacks can echo connection details, and these logs are public.
    """
    try:
        password = unquote(urlsplit(url).password or "")
    except ValueError:
        password = ""
    if not password:
        return lambda text: text
    return lambda text: text.replace(password, "***")
