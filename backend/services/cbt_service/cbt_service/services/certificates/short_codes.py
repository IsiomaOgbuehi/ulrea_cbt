"""
Short codes staff can type into a certificate's title or award reason, filled
in for each student when the certificate is issued:

    "Certificate in {subject}"  ->  "Certificate in Mathematics"

Unknown codes are left as typed, so a stray brace never breaks anything. The
web app has the same list (src/lib/cert-short-codes.ts) for text placed on
uploaded designs, which it fills in when drawing the certificate.
"""
import re
from datetime import datetime

CODES: tuple[str, ...] = (
    "student_name", "exam", "subject", "score", "band", "date", "valid_until", "org", "number", "verify_id",
)
_PATTERN: re.Pattern[str] = re.compile(r"\{\s*([a-z_]+)\s*\}")


def cert_date(value: datetime | None) -> str:
    """Like the certificate itself: 8 December 2026."""
    return f"{value.day} {value.strftime('%B %Y')}" if value else ""


def score_text(score: float | None) -> str:
    if score is None:
        return ""
    rounded = round(score, 1)
    return f"{rounded:g}%"


def fill(text: str | None, values: dict[str, str]) -> str | None:
    """Replace the known {codes}; leave anything else exactly as typed."""
    if not text or "{" not in text:
        return text

    def one(match: re.Match[str]) -> str:
        key = match.group(1)
        return values[key] if key in values else match.group(0)

    return re.sub(r"\s{2,}", " ", _PATTERN.sub(one, text)).strip()


def has_code(text: str | None, code: str) -> bool:
    return bool(text) and any(m.group(1) == code for m in _PATTERN.finditer(text or ""))
