"""The connection URL is the most error-prone value in the setup; pin every failure mode.

The parse-failure cases matter most: an unencoded password makes urlsplit itself raise,
which is how the first version of the CI check crashed before it could report anything.
"""

from __future__ import annotations

import pytest

from pricedb.dburl import BREAKS_PARSING, describe, scrubber

HOST = "aws-0-eu-central-1.pooler.supabase.com"
GOOD = f"postgresql://postgres.ftpzntctmmjicpqegeri:s3cret@{HOST}:5432/postgres"


def test_good_session_pooler_url_has_no_problems():
    report = describe(GOOD)
    assert report.ok, report.problems
    assert report.host == HOST
    assert report.port == 5432
    assert report.user == "postgres.ftpzntctmmjicpqegeri"
    assert report.dbname == "postgres"
    assert report.has_password


def test_report_never_exposes_the_password():
    assert "s3cret" not in repr(describe(GOOD))


@pytest.mark.parametrize(
    "placeholder", ["[YOUR-PASSWORD]", "YOUR-PASSWORD", "[your-password]", "YOUR_PASSWORD"]
)
def test_placeholder_password_is_caught_before_parsing(placeholder):
    """Supabase ships the URI with this in it; urlsplit raises on the bracketed form."""
    report = describe(f"postgresql://postgres.ref:{placeholder}@{HOST}:5432/postgres")
    assert not report.ok
    assert "placeholder" in report.problems[0]


@pytest.mark.parametrize("bad_char", BREAKS_PARSING)
def test_unencoded_password_characters_are_explained_not_crashed(bad_char):
    """Two different failure modes, one explanation.

    '[' and ']' make urlsplit raise outright; '/', '?' and '#' do not raise at all, they
    move the netloc boundary so the symptom is a nonsense port. Both must name
    percent-encoding rather than leaving the user with 'port is not a number'.
    """
    report = describe(f"postgresql://postgres.ref:pa{bad_char}ss@{HOST}:5432/postgres")
    assert not report.ok
    assert "percent-encode" in " ".join(report.problems)


@pytest.mark.parametrize("char", ["@", ":"])
def test_at_and_colon_in_a_password_parse_deterministically(char):
    """urlsplit takes the last '@' and the first ':', so these need no encoding."""
    report = describe(f"postgresql://postgres.ref:pa{char}ss@{HOST}:5432/postgres")
    assert report.ok, report.problems
    assert report.host == HOST


@pytest.mark.parametrize(
    "placeholder", ["[YOUR-PASSWORD]", "[password]", "[db-password]", "[YOUR_PASSWORD]"]
)
def test_any_fully_bracketed_password_reads_as_a_placeholder(placeholder):
    """The literal list cannot track every wording Supabase ships, so the shape decides."""
    report = describe(f"postgresql://postgres.ref:{placeholder}@{HOST}:5432/postgres")
    assert not report.ok
    assert "placeholder" in report.problems[0]


def test_a_real_password_containing_brackets_is_not_called_a_placeholder():
    """Brackets inside a genuine password need encoding, not replacing."""
    report = describe(f"postgresql://postgres.ref:pa[ss]word@{HOST}:5432/postgres")
    assert not report.ok
    assert "percent-encode" in " ".join(report.problems)
    assert "placeholder" not in " ".join(report.problems)


def test_bracketed_password_does_not_raise():
    """The exact shape that crashed the first CI run."""
    report = describe(f"postgresql://postgres.ref:pa[ss]word@{HOST}:5432/postgres")
    assert not report.ok
    assert "percent-encode" in " ".join(report.problems)


def test_direct_host_is_rejected_with_the_ipv6_reason():
    report = describe("postgresql://postgres:pw@db.abcdefghijklmnopqrst.supabase.co:5432/postgres")
    assert not report.ok
    joined = " ".join(report.problems)
    assert "DIRECT" in joined
    assert "IPv6" in joined


def test_transaction_pooler_port_is_rejected():
    report = describe(f"postgresql://postgres.ref:pw@{HOST}:6543/postgres")
    assert not report.ok
    assert "TRANSACTION" in " ".join(report.problems)


def test_username_without_project_ref_is_rejected():
    report = describe(f"postgresql://postgres:pw@{HOST}:5432/postgres")
    assert not report.ok
    assert "project ref" in " ".join(report.problems)


def test_missing_password_is_rejected():
    report = describe(f"postgresql://postgres.ref@{HOST}:5432/postgres")
    assert not report.ok
    assert "no password" in " ".join(report.problems).lower()


def test_trailing_newline_from_a_paste_is_caught():
    report = describe(GOOD + "\n")
    assert not report.ok
    assert "whitespace" in report.problems[0]


def test_empty_and_wrong_scheme():
    assert not describe("   ").ok
    assert "Scheme" in " ".join(describe(f"mysql://postgres.ref:pw@{HOST}:5432/db").problems)


def test_scrubber_removes_the_password_from_error_text():
    scrub = scrubber(GOOD)
    assert scrub("FATAL: password 's3cret' failed") == "FATAL: password '***' failed"


def test_scrubber_tolerates_an_unparseable_url():
    assert scrubber(f"postgresql://u:p[w]@{HOST}:5432/db")("anything") == "anything"
