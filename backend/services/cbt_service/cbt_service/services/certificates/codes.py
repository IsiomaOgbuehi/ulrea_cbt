"""
Public verify IDs: JZ-<type>-XXXX-XXX<check>, e.g. JZ-C-7K3M-Q9PX.

7 random Crockford base32 characters (no I, L, O, U) plus one check
character: sum(value * position) over the type and the 7 characters, mod 32.
A typing mistake is caught without a lookup. Input forgives case, spaces,
missing dashes, O for 0 and I/L for 1.
"""
import secrets

ALPHABET: str = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
VALUES: dict[str, int] = {ch: i for i, ch in enumerate(ALPHABET)}
TYPES: tuple[str, ...] = ("C", "T", "B", "R")      # certificate, transcript, badge, report card
RANDOM_LENGTH: int = 7


def _check(kind: str, body: str) -> str:
    total: int = sum(VALUES[ch] * (i + 1) for i, ch in enumerate(kind + body))
    return ALPHABET[total % 32]


def make_code(kind: str = "C") -> str:
    if kind not in TYPES:
        raise ValueError(f"Unknown code type {kind!r}")
    body: str = "".join(secrets.choice(ALPHABET) for _ in range(RANDOM_LENGTH))
    full: str = body + _check(kind, body)
    return f"JZ-{kind}-{full[:4]}-{full[4:]}"


class BadCode(ValueError):
    """Not a Juwazi ID, or a typing mistake (check character doesn't match)."""


def normalise(raw: str) -> tuple[str, str]:
    """(kind, canonical code) for anything a person might type or scan."""
    text: str = "".join(ch for ch in raw.upper() if ch.isalnum())
    text = text.replace("O", "0").replace("I", "1").replace("L", "1")
    if text.startswith("J2"):       # "JZ" typed with a 2
        text = "JZ" + text[2:]
    if not text.startswith("JZ") or len(text) != 2 + 1 + RANDOM_LENGTH + 1:
        raise BadCode("That isn't a Juwazi ID.")
    kind, body, check = text[2], text[3:3 + RANDOM_LENGTH], text[-1]
    if kind not in TYPES or any(ch not in VALUES for ch in body + check):
        raise BadCode("That isn't a Juwazi ID.")
    if _check(kind, body) != check:
        raise BadCode("That ID has a typing mistake. Please check it and try again.")
    full: str = body + check
    return kind, f"JZ-{kind}-{full[:4]}-{full[4:]}"


# Access codes: sent with a transcript or printed under a report card's QR, and
# needed on the verify page to see grades. No look-alikes (0/O, 1/I/L, U).
ACCESS_ALPHABET: str = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
ACCESS_LENGTH: int = 6


def make_access_code() -> str:
    return "".join(secrets.choice(ACCESS_ALPHABET) for _ in range(ACCESS_LENGTH))


def same_access_code(given: str, stored: str | None) -> bool:
    """Case and spaces don't matter; compared in constant time."""
    if not stored:
        return False
    cleaned = "".join(ch for ch in given.upper() if ch.isalnum())
    return secrets.compare_digest(cleaned, stored.upper())
