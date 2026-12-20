from fastapi import HTTPException
import httpx
import json
import logging
from uuid import UUID
import time
from datetime import datetime
from typing import ClassVar


from pydantic import BaseModel
from cbt_service.core.http_client import get_http_client
from cbt_service.core.settings import settings
from cbt_service.schemas.item_subject_schemas import UserSummary

logger: logging.Logger = logging.getLogger(__name__)



class CohortRef(BaseModel):
    id: UUID
    name: str
    academic_year: str | None = None
    status: str


class CohortMemberRef(BaseModel):
    student_id: UUID
    status: str
    joined_at: datetime
    ended_at: datetime | None = None


class PaymentState(BaseModel):
    reference: str
    status: str
    amount: float
    currency: str
    user_id: UUID
    transcript_request_id: UUID | None = None
    paid_at: datetime | None = None


class AuthClient:
    """
    Internal HTTP client for calling the auth service.

    Features:
    - Redis caching for 5 minutes.
    - Single-user and bulk user lookups.
    - Async HTTP requests.
    - Graceful handling of timeouts and auth-service failures.
    """

    CACHE_TTL_SECONDS: int = 300
    REQUEST_TIMEOUT_SECONDS: float = 7.0
    _REDIS_COOLDOWN_SECONDS: ClassVar[float] = 30.0
    _redis_down_until: ClassVar[float] = 0.0   # monotonic timestamp; shared by all instances

    # ---- Redis circuit breaker -------------------------------------------

    @classmethod
    def _redis_available(cls) -> bool:
        return time.monotonic() >= cls._redis_down_until

    @classmethod
    def _trip_redis_breaker(cls) -> None:
        cls._redis_down_until = time.monotonic() + cls._REDIS_COOLDOWN_SECONDS

    async def _cache_get(self, key: str) -> str | bytes | None:
        if not self._redis_available():
            return None
        try:
            return await self.redis.get(key)
        except Exception:
            self._trip_redis_breaker()
            return None

    async def _cache_mget(self, keys: list[str]) -> list[str | bytes | None]:
        if not keys or not self._redis_available():
            return [None] * len(keys)
        try:
            return list(await self.redis.mget(keys))
        except Exception:
            self._trip_redis_breaker()
            return [None] * len(keys)

    async def _cache_set(self, key: str, value: str, ex: int) -> None:
        if not self._redis_available():
            return
        try:
            await self.redis.set(key, value, ex=ex)
        except Exception:
            self._trip_redis_breaker()

    async def _cache_set_many(self, items: list[tuple[str, str]], ex: int) -> None:
        if not items or not self._redis_available():
            return
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for key, value in items:
                    pipe.set(key, value, ex=ex)
                await pipe.execute()
        except Exception:
            self._trip_redis_breaker()




    def __init__(self, redis_client, base_url: str | None = None):
        # Calls below add /api/v1 themselves, so accept the URL with or without it.
        url: str = (base_url or settings.AUTH_SERVICE_URL).rstrip("/")
        self.base_url = url[: -len("/api/v1")] if url.endswith("/api/v1") else url
        self.redis = redis_client

    @staticmethod
    def _cache_key(user_id: UUID) -> str:
        return f"user_cache:{user_id}"
    

    # async def get_user(self, user_id: UUID) -> UserSummary | None:
    #     """Fetch one user, using Redis before calling auth service."""

    #     cache_key = self._cache_key(user_id)

    #     try:
    #         cached = await self.redis.get(cache_key)

    #         if cached:
    #             return UserSummary(**json.loads(cached))

    #     except Exception:
    #         # A Redis failure should not prevent a direct auth lookup.
    #         pass

    #     try:
    #         async with httpx.AsyncClient(
    #             timeout=self.REQUEST_TIMEOUT_SECONDS
    #         ) as client:
    #             response = await client.get(
    #                 f"{self.base_url}/api/v1/internal/users/{user_id}",
    #                 headers={
    #                     "X-Internal-Secret": settings.INTERNAL_SECRET,
    #                 },
    #             )

    #             if response.status_code == 404:
    #                 return None

    #             response.raise_for_status()
    #             user = UserSummary(**response.json())

    #     except (httpx.HTTPError, ValueError):
    #         return None

    #     try:
    #         await self.redis.set(
    #             cache_key,
    #             json.dumps(user.model_dump(mode="json")),
    #             ex=self.CACHE_TTL_SECONDS,
    #         )
    #     except Exception:
    #         # The user lookup succeeded; caching is optional.
    #         pass

    #     return user

    async def get_user(self, user_id: UUID) -> UserSummary | None:
        cache_key: str = self._cache_key(user_id)

        cached = await self._cache_get(cache_key)
        if cached:
            try:
                return UserSummary(**json.loads(cached))
            except (ValueError, TypeError):
                pass  # malformed entry: refetch

        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/users/{user_id}",
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            user: UserSummary = UserSummary(**response.json())
        except (httpx.HTTPError, ValueError):
            return None

        await self._cache_set(
            cache_key, json.dumps(user.model_dump(mode="json")), self.CACHE_TTL_SECONDS
        )
        return user

    

    # async def get_users_bulk(
    #     self,
    #     user_ids: list[UUID],
    #     org_id: UUID
    # ) -> dict[str, UserSummary]:
    #     """
    #     Fetch multiple users in one request.

    #     Cached users are returned immediately. Uncached IDs are fetched
    #     in one bulk request.

    #     Pass org_id when retrieving users for a particular organization.
    #     """

    #     results: dict[str, UserSummary] = {}

    #     # Remove duplicates while preserving order.
    #     unique_ids = list(dict.fromkeys(user_ids))

    #     if not unique_ids:
    #         return results

    #     uncached_ids: list[UUID] = []

    #     # Check Redis cache.
    #     for user_id in unique_ids:
    #         cache_key = self._cache_key(user_id)

    #         try:
    #             cached = await self.redis.get(cache_key)
    #         except Exception:
    #             # Treat Redis errors as cache misses.
    #             cached = None

    #         if cached:
    #             try:
    #                 results[str(user_id)] = UserSummary(
    #                     **json.loads(cached)
    #                 )
    #                 continue
    #             except (ValueError, TypeError):
    #                 # Ignore malformed cached data and fetch it again.
    #                 pass

    #         uncached_ids.append(user_id)

    #     if not uncached_ids:
    #         return results

    #     payload = {
    #         "user_ids": [str(user_id) for user_id in uncached_ids],
    #     }

    #     if org_id is not None:
    #         payload["org_id"] = str(org_id)

    #     try:
    #         async with httpx.AsyncClient(
    #             timeout=self.REQUEST_TIMEOUT_SECONDS
    #         ) as client:
    #             response = await client.post(
    #                 f"{self.base_url}/api/v1/internal/users/bulk",
    #                 json=payload,
    #                 headers={
    #                     "X-Internal-Secret": settings.INTERNAL_SECRET,
    #                 },
    #             )

    #             response.raise_for_status()

    #             for user_data in response.json():
    #                 user = UserSummary(**user_data)
    #                 user_id = str(user.id)

    #                 results[user_id] = user

    #                 try:
    #                     await self.redis.set(
    #                         self._cache_key(user.id),
    #                         json.dumps(user.model_dump(mode="json")),
    #                         ex=self.CACHE_TTL_SECONDS,
    #                     )
    #                 except Exception:
    #                     # Do not discard successful API results if Redis fails.
    #                     pass

    #     except (httpx.HTTPError, ValueError, TypeError):
    #         # Return whatever was available from cache.
    #         pass

    #     return results


    async def get_users_bulk(
    self,
    user_ids: list[UUID],
    org_id: UUID | None = None,
) -> dict[str, UserSummary]:
        results: dict[str, UserSummary] = {}
        unique_ids: list[UUID] = list(dict.fromkeys(user_ids))
        if not unique_ids:
            return results

        cached_values: list[str | bytes | None] = await self._cache_mget(
            [self._cache_key(u) for u in unique_ids]
        )

        uncached_ids: list[UUID] = []
        for user_id, cached in zip(unique_ids, cached_values):
            if cached:
                try:
                    results[str(user_id)] = UserSummary(**json.loads(cached))
                    continue
                except (ValueError, TypeError):
                    pass
            uncached_ids.append(user_id)

        if not uncached_ids:
            return results

        payload: dict[str, object] = {"user_ids": [str(u) for u in uncached_ids]}
        if org_id is not None:
            payload["org_id"] = str(org_id)

        try:
            response: httpx.Response = await get_http_client().post(
                f"{self.base_url}/api/v1/internal/users/bulk",
                json=payload,
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            fetched: list[UserSummary] = [UserSummary(**d) for d in response.json()]
        except (httpx.HTTPError, ValueError, TypeError):
            return results

        for user in fetched:
            results[str(user.id)] = user

        await self._cache_set_many(
            [(self._cache_key(u.id), json.dumps(u.model_dump(mode="json"))) for u in fetched],
            self.CACHE_TTL_SECONDS,
        )
        return results


    # --------------------------------------------------------
    # COHORT LOOKUPS
    # --------------------------------------------------------

    # async def get_cohort_student_ids(
    #     self,
    #     cohort_id: UUID,
    #     org_id: UUID,
    # ) -> list[UUID]:
    #     """
    #     Fetch active student IDs for a cohort.
    #     Called before assigning an exam to a whole cohort.
    #     Raises HTTPException if cohort is graduated.
    #     """
    #     cache_key = f"cohort_students:{cohort_id}"

    #     cached = await self.redis.get(cache_key)
    #     if cached:
    #         return [UUID(i) for i in json.loads(cached)]

    #     try:
    #         async with httpx.AsyncClient() as client:
    #             response = await client.get(
    #                 f"{self.base_url}/api/v1/internal/cohorts/{cohort_id}/student_ids",
    #                 headers={
    #                     "X-Internal-Secret": settings.INTERNAL_SECRET,
    #                     "X-Org-Id": str(org_id),
    #                 },
    #                 timeout=5.0,
    #             )

    #             if response.status_code == 200:
    #                 ids = response.json()
    #                 # Cache for 2 minutes — cohort membership changes infrequently
    #                 await self.redis.set(
    #                     cache_key,
    #                     json.dumps(ids),
    #                     ex=120,
    #                 )
    #                 return [UUID(i) for i in ids]

    #             if response.status_code == 400:
    #                 # Graduated cohort — surface the error
    #                 from fastapi import HTTPException
    #                 detail = response.json().get("detail", "Cohort is not available for exam assignment.")
    #                 raise HTTPException(status_code=400, detail=detail)

    #             if response.status_code == 404:
    #                 from fastapi import HTTPException
    #                 raise HTTPException(status_code=404, detail="Cohort not found.")

    #             return []

    #     except httpx.TimeoutException:
    #         from fastapi import HTTPException
    #         raise HTTPException(
    #             status_code=502,
    #             detail="Auth service timed out fetching cohort members."
            # )

    EXAM_ACCESS_TTL_SECONDS: int = 60

    async def exam_access(self, student_id: UUID, exam_body_org_id: UUID) -> tuple[bool, bool]:
        """(is an exam body, the student is subscribed). Cached for a minute."""
        key = f"exam_access:{exam_body_org_id}:{student_id}"
        cached = await self._cache_get(key)
        if cached is not None:
            text = cached.decode() if isinstance(cached, bytes) else cached
            return text[0] == "1", text[1] == "1"
        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/exam-access",
                params={"student_id": str(student_id), "exam_body_org_id": str(exam_body_org_id)},
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Couldn't check your subscription. Please try again.")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't check your subscription. Please try again.")
        data = response.json()
        public, allowed = bool(data.get("public")), bool(data.get("allowed"))
        await self._cache_set(key, f"{int(public)}{int(allowed)}", self.EXAM_ACCESS_TTL_SECONDS)
        return public, allowed

    async def exam_bodies(self) -> dict[UUID, str]:
        """Exam bodies sharing questions now: id -> name. Cached for a minute."""
        key = "exam_bodies"
        cached = await self._cache_get(key)
        if cached is not None:
            raw: dict[str, str] = json.loads(cached)
            return {UUID(k): v for k, v in raw.items()}
        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/exam-bodies",
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Couldn't load exam bodies. Please try again.")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't load exam bodies. Please try again.")
        rows: list[dict[str, str]] = response.json()
        bodies: dict[UUID, str] = {UUID(r["id"]): r["name"] for r in rows}
        await self._cache_set(key, json.dumps({str(k): v for k, v in bodies.items()}), self.EXAM_ACCESS_TTL_SECONDS)
        return bodies

    async def question_library_allowed(self, org_id: UUID) -> tuple[bool, str | None]:
        """(allowed, reason): may this organisation copy exam bodies' questions
        (on a trial or a paid plan). Cached for a minute."""
        key = f"org_question_library:{org_id}"
        cached = await self._cache_get(key)
        if cached is not None:
            text = cached.decode() if isinstance(cached, bytes) else cached
            return (True, None) if text == "1" else (False, text[2:] or None)
        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/orgs/{org_id}/question-library",
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Couldn't check your plan. Please try again.")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't check your plan. Please try again.")
        data = response.json()
        allowed = bool(data.get("allowed"))
        reason: str | None = data.get("reason")
        await self._cache_set(key, "1" if allowed else f"0:{reason or ''}", self.EXAM_ACCESS_TTL_SECONDS)
        return allowed, reason

    EXAM_STARTS_TTL_SECONDS: int = 60

    async def exam_starts_allowed(self, org_id: UUID) -> tuple[bool, str | None]:
        """(allowed, reason): may this organisation's candidates start new exams
        (its plan hasn't ended). Cached for a minute. If the auth service can't
        be reached, exams are allowed: a hiccup must never stop an exam."""
        key = f"org_exam_starts:{org_id}"
        cached = await self._cache_get(key)
        if cached is not None:
            text = cached.decode() if isinstance(cached, bytes) else cached
            return (True, None) if text == "1" else (False, text[2:] or None)
        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/orgs/{org_id}/exam-starts",
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            logger.warning("Couldn't check exam starts for org %s; allowing", org_id)
            return True, None
        if response.status_code != 200:
            logger.warning("Exam-starts check for org %s answered %s; allowing", org_id, response.status_code)
            return True, None
        data = response.json()
        allowed = bool(data.get("allowed", True))
        reason: str | None = data.get("reason")
        await self._cache_set(key, "1" if allowed else f"0:{reason or ''}", self.EXAM_STARTS_TTL_SECONDS)
        return allowed, reason

    ORG_PROFILE_TTL_SECONDS: int = 300

    async def org_profile(self, org_id: UUID) -> dict[str, str | None]:
        """The organisation's name, logo and type (certificates, report cards). Cached for 5 minutes;
        {} if the auth service can't be reached (the caller decides what to show)."""
        key = f"org_profile:{org_id}"
        cached = await self._cache_get(key)
        if cached is not None:
            loaded: dict[str, str | None] = json.loads(cached)
            return loaded
        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/orgs/{org_id}/profile",
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            logger.warning("Couldn't load the profile of org %s", org_id)
            return {}
        if response.status_code != 200:
            return {}
        data: dict[str, str | None] = {
            "name": response.json().get("name"), "logo_url": response.json().get("logo_url"),
            "organization_type": response.json().get("organization_type"),
        }
        await self._cache_set(key, json.dumps(data), self.ORG_PROFILE_TTL_SECONDS)
        return data

    async def get_cohort_student_ids(self, cohort_id: UUID, org_id: UUID) -> list[UUID]:
        """
        Active student IDs in a cohort, for assigning an exam to it. Not cached:
        it's an occasional admin action, and a cached list would miss students
        just added or removed, and a cohort just graduated.
        """
        try:
            response: httpx.Response = await get_http_client().get(
                f"{self.base_url}/api/v1/internal/cohorts/{cohort_id}/student_ids",
                headers={
                    "X-Internal-Secret": settings.INTERNAL_SECRET,
                    "X-Org-Id": str(org_id),
                },
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.TimeoutException:
            raise HTTPException(status_code=502, detail="Auth service timed out fetching cohort members.")
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Could not reach auth service.")

        if response.status_code == 400:
            detail: str = response.json().get("detail", "Cohort is not available for exam assignment.")
            raise HTTPException(status_code=400, detail=detail)
        if response.status_code == 404:
            raise HTTPException(status_code=404, detail="Cohort not found.")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Unexpected response from auth service.")

        ids: list[str] = response.json()
        return [UUID(i) for i in ids]

    


    # async def filter_student_ids(
    #     self,
    #     student_ids: list[UUID],
    #     org_id: UUID,
    # ) -> list[UUID]:
    #     """
    #     Return the subset of student_ids that are active students in org_id.
    #     Raises on any auth-service failure, so the caller can tell
    #     "service unavailable" (502) apart from "no valid students" (422).
    #     Deliberately not cached: membership changes should apply immediately.
    #     """
    #     unique_ids: list[UUID] = list(dict.fromkeys(student_ids))
    #     if not unique_ids:
    #         return []

    #     try:
    #         async with httpx.AsyncClient(timeout=self.REQUEST_TIMEOUT_SECONDS) as client:
    #             response: httpx.Response = await client.post(
    #                 f"{self.base_url}/api/v1/internal/students/filter",
    #                 json={
    #                     "user_ids": [str(i) for i in unique_ids],
    #                     "org_id": str(org_id),
    #                 },
    #                 headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
    #             )
    #             response.raise_for_status()
    #             return [UUID(i) for i in response.json()]
    #     except (httpx.HTTPError, ValueError) as exc:
    #         raise RuntimeError("Could not verify students with auth service.") from exc


    async def filter_student_ids(
        self, student_ids: list[UUID], org_id: UUID, include_pending: bool = False,
    ) -> list[UUID]:
        """The ones that are students of org_id: active, or also not yet signed in
        for the first time (pending) with include_pending."""
        unique_ids: list[UUID] = list(dict.fromkeys(student_ids))
        if not unique_ids:
            return []

        try:
            response: httpx.Response = await get_http_client().post(
                f"{self.base_url}/api/v1/internal/students/filter",
                json={"user_ids": [str(i) for i in unique_ids], "org_id": str(org_id), "include_pending": include_pending},
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return [UUID(i) for i in response.json()]
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError("Could not verify students with auth service.") from exc

    # ------------------------------------------------------------ report cards and transcripts

    async def _internal_get(self, path: str, org_id: UUID | None = None) -> httpx.Response:
        headers: dict[str, str] = {"X-Internal-Secret": settings.INTERNAL_SECRET}
        if org_id is not None:
            headers["X-Org-Id"] = str(org_id)
        try:
            return await get_http_client().get(
                f"{self.base_url}/api/v1/internal{path}", headers=headers, timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Could not reach the auth service. Please try again.")

    async def org_cohorts(self, org_id: UUID) -> list[CohortRef]:
        """The organisation's classes, any status."""
        response = await self._internal_get(f"/orgs/{org_id}/cohorts")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't load the classes. Please try again.")
        return [CohortRef.model_validate(c) for c in response.json()]

    async def cohort_members(self, cohort_id: UUID, org_id: UUID) -> list[CohortMemberRef]:
        """Everyone who is or was in a class."""
        response = await self._internal_get(f"/cohorts/{cohort_id}/members", org_id)
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't load the class list. Please try again.")
        return [CohortMemberRef.model_validate(m) for m in response.json()]

    async def staff_cohort_ids(self, user_id: UUID, org_id: UUID) -> set[UUID]:
        """Classes a staff member is assigned to."""
        response = await self._internal_get(f"/staff/{user_id}/cohort_ids", org_id)
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't load your classes. Please try again.")
        return {UUID(str(i)) for i in response.json()}

    async def transcript_checkout(
        self, *, request_id: UUID, user_id: UUID, org_id: UUID, amount: float, currency: str,
        description: str, redirect_url: str,
    ) -> tuple[str, str]:
        """Start paying a transcript fee: (payment reference, checkout URL)."""
        try:
            response: httpx.Response = await get_http_client().post(
                f"{self.base_url}/api/v1/internal/payments/transcript-checkout",
                json={
                    "request_id": str(request_id), "user_id": str(user_id), "org_id": str(org_id),
                    "amount": amount, "currency": currency, "description": description, "redirect_url": redirect_url,
                },
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=20.0,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Couldn't reach the payment service. Please try again.")
        if response.status_code != 200:
            detail: str = "Couldn't start the payment. Please try again."
            try:
                detail = str(response.json().get("detail") or detail)
            except ValueError:
                pass
            raise HTTPException(status_code=502, detail=detail)
        body: dict[str, str] = response.json()
        return body["reference"], body["checkout_url"]

    async def send_emails(self, messages: list[dict[str, str | None]]) -> int:
        """Queue emails in the auth service: {user_id, email?, subject, html}; without
        an email it goes to the user's login email. Returns how many were queued;
        never raises (an email failing mustn't undo what was done)."""
        if not messages:
            return 0
        queued: int = 0
        for start in range(0, len(messages), 500):
            try:
                response: httpx.Response = await get_http_client().post(
                    f"{self.base_url}/api/v1/internal/emails",
                    json={"messages": messages[start:start + 500]},
                    headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                    timeout=20.0,
                )
                if response.status_code == 200:
                    queued += int(response.json().get("queued", 0))
                else:
                    logger.warning("Auth refused emails: %s %s", response.status_code, response.text[:200])
            except (httpx.HTTPError, ValueError):
                logger.warning("Couldn't reach auth to send emails", exc_info=True)
        return queued

    async def confirm_payment(self, reference: str) -> PaymentState | None:
        """Where a payment stands (checked with the provider). None if unknown or unreachable."""
        try:
            response: httpx.Response = await get_http_client().post(
                f"{self.base_url}/api/v1/internal/payments/{reference}/confirm",
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=20.0,
            )
        except httpx.HTTPError:
            logger.warning("Couldn't confirm payment %s", reference)
            return None
        if response.status_code != 200:
            return None
        return PaymentState.model_validate(response.json())

    async def students_by_number(self, org_id: UUID, numbers: list[str]) -> dict[str, tuple[UUID, str]]:
        """Students with these admission / candidate numbers: lowercased number -> (id, name)."""
        wanted = list(dict.fromkeys(n.strip() for n in numbers if n and n.strip()))
        if not wanted:
            return {}
        try:
            response: httpx.Response = await get_http_client().post(
                f"{self.base_url}/api/v1/internal/orgs/{org_id}/students/by-number",
                json={"numbers": wanted},
                headers={"X-Internal-Secret": settings.INTERNAL_SECRET},
                timeout=20.0,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Could not reach the auth service. Please try again.")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Couldn't match the students. Please try again.")
        out: dict[str, tuple[UUID, str]] = {}
        for row in response.json():
            out[str(row["number"]).strip().lower()] = (UUID(str(row["student_id"])), str(row["name"]))
        return out
