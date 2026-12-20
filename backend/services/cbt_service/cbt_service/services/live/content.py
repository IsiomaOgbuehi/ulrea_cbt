"""
An exam's questions, cached: everyone sitting an exam loads the same questions
(shuffling is done per attempt afterwards), so build them once, not once per
candidate. Sync: used inside the database thread. Falls back to building from
the database whenever Redis fails.
"""
import json
import logging
from collections.abc import Callable
from uuid import UUID

from cbt_service.core.redis.sync_client import sync_redis
from cbt_service.core.settings import settings
from cbt_service.schemas.attempt_schemas import AttemptSectionRead
from cbt_service.services.live import keys

log = logging.getLogger(__name__)


def sections(exam_id: UUID, build: Callable[[], list[AttemptSectionRead]]) -> list[AttemptSectionRead]:
    """The exam's sections and questions (not shuffled), from the cache or `build`."""
    redis = sync_redis if settings.LIVE_EXAM_REDIS else None
    if redis is None:
        return build()
    try:
        exam_epoch, global_epoch = redis.mget(keys.exam_epoch(exam_id), keys.GLOBAL_EPOCH)  # type: ignore[misc]
        key = keys.exam_content(exam_id, f"{keys.text(exam_epoch) or 0}.{keys.text(global_epoch) or 0}")
        cached = keys.text(redis.get(key))  # type: ignore[arg-type]
        if cached:
            return [AttemptSectionRead.model_validate(x) for x in json.loads(str(cached))]
    except Exception:
        log.warning("Question cache unavailable; loading from the database", exc_info=True)
        return build()
    built = build()
    try:
        redis.set(key, json.dumps([x.model_dump(mode="json") for x in built]), ex=keys.CONTENT_TTL)
    except Exception:
        pass
    return built
