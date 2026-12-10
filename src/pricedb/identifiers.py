"""Validators for the identifiers we store.

These exist because the seed writes ISINs and FIGIs into the natural key, and a
structurally valid but wrong identifier is far more dangerous than a missing one — see
the yfinance.isin finding in CLAUDE.md.
"""

from __future__ import annotations

import re

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
# BBG + 8 consonant-safe alphanumerics + 1 numeric check digit.
FIGI_RE = re.compile(r"^BBG[A-Z0-9]{8}[0-9]$")

# FIGI excludes vowels to avoid spelling words, and 'BBG' is the only issued prefix.
_FIGI_FORBIDDEN = set("AEIOU")


def isin_check_digit(body: str) -> int:
    """Luhn check digit over the digit-expanded 11-character ISIN body (ISO 6166)."""
    digits = "".join(str(int(c, 36)) for c in body)
    total, double = 0, True
    for ch in reversed(digits):
        d = int(ch)
        if double:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        double = not double
    return (10 - total % 10) % 10


def isin_valid(value: str | None) -> bool:
    """True only for a well-formed ISIN with a correct check digit."""
    if not value or not ISIN_RE.match(value):
        return False
    return isin_check_digit(value[:-1]) == int(value[-1])


def figi_valid(value: str | None) -> bool:
    """True for a structurally valid FIGI: 'BBG' + 9 consonant-safe alphanumerics."""
    if not value or not FIGI_RE.match(value):
        return False
    return not (_FIGI_FORBIDDEN & set(value[3:-1]))
