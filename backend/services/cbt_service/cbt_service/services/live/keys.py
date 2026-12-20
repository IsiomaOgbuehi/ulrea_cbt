"""Redis key names for live exam state (one place, so they never drift apart)."""
from collections.abc import Mapping
from uuid import UUID


def text(value: bytes | str | None) -> str | None:
    """Redis replies as str (the clients decode responses); typed as bytes too."""
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else value


def texts(values: Mapping[bytes | str, bytes | str]) -> dict[str, str]:
    return {str(text(k)): str(text(v)) for k, v in values.items()}

PREFIX: str = "live:"
GLOBAL_EPOCH: str = f"{PREFIX}epoch"                # bumped by bulk changes: every cached copy is stale
DIRTY: str = f"{PREFIX}ans-dirty"                   # attempts with buffered answers waiting to be written
PROCESSING: str = f"{PREFIX}ans-proc-index"         # answers being written: key -> when taken

META_TTL: int = 300          # seconds; a backstop: commits clear these immediately
ITEMS_TTL: int = 3600
CONTENT_TTL: int = 300       # question text: short, in case a typo is fixed mid-exam
BUFFER_TTL: int = 2 * 86400  # buffered answers outlive any Redis or database outage worth surviving


def meta(attempt_id: UUID | str) -> str:
    return f"{PREFIX}att:{attempt_id}"


def attempt_version(attempt_id: UUID | str) -> str:
    """Bumped on every committed change to the attempt (or its violations)."""
    return f"{PREFIX}att-v:{attempt_id}"


def exam_epoch(exam_id: UUID | str) -> str:
    return f"{PREFIX}exam-epoch:{exam_id}"


def exam_items(exam_id: UUID | str, epoch: str) -> str:
    return f"{PREFIX}exam-items:{exam_id}:{epoch}"


def exam_content(exam_id: UUID | str, epoch: str) -> str:
    return f"{PREFIX}exam-content:{exam_id}:{epoch}"


def answers(attempt_id: UUID | str) -> str:
    return f"{PREFIX}ans:{attempt_id}"


def processing(attempt_id: UUID | str, token: str) -> str:
    return f"{PREFIX}ans-proc:{attempt_id}:{token}"


def starts(exam_id: UUID | str, second: int) -> str:
    return f"{PREFIX}starts:{exam_id}:{second}"
