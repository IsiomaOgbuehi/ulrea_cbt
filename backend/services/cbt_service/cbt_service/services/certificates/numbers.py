"""
The school's own printed certificate number, from a pattern such as
"GMC-{YYYY}-{SEQ:4}". The public verify ID (JZ-C-...) is separate and fixed.

Tokens: {ORG} the organisation's initials, {YYYY} / {YY} the year of issue,
{EXAM} the exam's initials ("AWD" for awards), {SEQ:n} a per-organisation
counter padded to n digits, {RAND:n} n random characters. A pattern needs
{SEQ} or {RAND} so numbers are unique.
"""
import re
import secrets
from datetime import datetime

from cbt_service.services.certificates.codes import ALPHABET

TOKEN = re.compile(r"\{(ORG|YYYY|YY|EXAM|SEQ|RAND)(?::(\d{1,2}))?\}")
LITERAL = re.compile(r"^[A-Za-z0-9 /._\-]*$")
MAX_LENGTH: int = 60


class BadPattern(ValueError):
    pass


def initials(text: str, most: int = 4) -> str:
    words: list[str] = [w for w in re.split(r"[^A-Za-z0-9]+", text) if w]
    if not words:
        return "X"
    if len(words) == 1:
        return words[0][:3].upper()
    return "".join(w[0] for w in words)[:most].upper()


def check_pattern(pattern: str) -> str:
    """The pattern, trimmed, or BadPattern with a reason a person can act on."""
    pattern = pattern.strip()
    if not pattern:
        raise BadPattern("Enter a pattern.")
    if len(pattern) > MAX_LENGTH:
        raise BadPattern(f"Keep the pattern under {MAX_LENGTH} characters.")
    tokens = TOKEN.findall(pattern)
    leftovers: str = TOKEN.sub("", pattern)
    if "{" in leftovers or "}" in leftovers:
        raise BadPattern("Unknown token. Use {ORG}, {YYYY}, {YY}, {EXAM}, {SEQ:n} or {RAND:n}.")
    if not LITERAL.match(leftovers):
        raise BadPattern("Use letters, numbers, spaces and - / . _ between tokens.")
    kinds: list[str] = [k for k, _ in tokens]
    if "SEQ" not in kinds and "RAND" not in kinds:
        raise BadPattern("Add {SEQ:n} or {RAND:n} so every number is different.")
    for kind, n in tokens:
        if kind in ("SEQ", "RAND"):
            width: int = int(n or ("4" if kind == "SEQ" else "6"))
            if not 1 <= width <= 12:
                raise BadPattern("Use 1 to 12 digits for {SEQ:n} and {RAND:n}.")
        elif n:
            raise BadPattern(f"{{{kind}}} doesn't take a number.")
    return pattern


def uses_seq(pattern: str) -> bool:
    return any(k == "SEQ" for k, _ in TOKEN.findall(pattern))


def render(pattern: str, *, seq: int, org_name: str, exam_title: str | None, when: datetime) -> str:
    def one(m: re.Match[str]) -> str:
        kind, n = m.group(1), m.group(2)
        if kind == "ORG":
            return initials(org_name)
        if kind == "YYYY":
            return f"{when.year:04d}"
        if kind == "YY":
            return f"{when.year % 100:02d}"
        if kind == "EXAM":
            return initials(exam_title) if exam_title else "AWD"
        if kind == "SEQ":
            return str(seq).zfill(int(n or 4))
        return "".join(secrets.choice(ALPHABET) for _ in range(int(n or 6)))
    return TOKEN.sub(one, pattern)
