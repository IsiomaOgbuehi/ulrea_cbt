"""Sign-in lockout, the generic student sign-in message, and request protection."""
from fastapi.testclient import TestClient

from auth.main import app
from auth.utility.security import login_guard

STUDENT_LOGIN: str = "/api/v1/users/student/login"
STAFF_LOGIN: str = "/api/v1/auth/login"


def test_unknown_access_code_gets_the_same_answer_as_a_wrong_answer(client: TestClient) -> None:
    response = client.post(STUDENT_LOGIN, json={"access_code": "NO-SUCH-CODE", "favorite_answer": "x"})
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid access code or answer."


def test_student_code_locks_after_too_many_wrong_attempts(client: TestClient) -> None:
    body = {"access_code": "GUESSED-CODE", "favorite_answer": "x"}
    for _ in range(login_guard.MAX_FAILURES):
        assert client.post(STUDENT_LOGIN, json=body).status_code == 401
    locked = client.post(STUDENT_LOGIN, json=body)
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0
    # Other students (same school network) are unaffected.
    other = client.post(STUDENT_LOGIN, json={"access_code": "OTHER-CODE", "favorite_answer": "x"})
    assert other.status_code == 401


def test_staff_account_locks_after_too_many_wrong_passwords(client: TestClient) -> None:
    form = {"username": "someone@example.com", "password": "wrong"}
    for _ in range(login_guard.MAX_FAILURES):
        assert client.post(STAFF_LOGIN, data=form).status_code == 401
    assert client.post(STAFF_LOGIN, data=form).status_code == 429
    # Case and spaces don't give a fresh count.
    assert client.post(STAFF_LOGIN, data={**form, "username": " SomeOne@Example.com "}).status_code == 429


def test_a_correct_sign_in_clears_the_count() -> None:
    login_guard.record_failure("staff", "a@b.c")
    login_guard.clear("staff", "a@b.c")
    for _ in range(login_guard.MAX_FAILURES - 1):
        login_guard.record_failure("staff", "a@b.c")
    login_guard.ensure_allowed("staff", "a@b.c")  # still allowed: 9 failures


def test_lockout_fails_open_when_redis_is_down(client: TestClient) -> None:
    class Down:
        def get(self, key: str) -> None:
            raise ConnectionError("down")

        def pipeline(self, transaction: bool = False) -> None:
            raise ConnectionError("down")

        def delete(self, key: str) -> None:
            raise ConnectionError("down")

    login_guard._client = Down()  # type: ignore[assignment]  # the fixture restores it
    body = {"access_code": "ANY", "favorite_answer": "x"}
    assert all(client.post(STUDENT_LOGIN, json=body).status_code == 401 for _ in range(12))


def test_health_and_headers(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200 and response.text == "ok"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_protection_is_installed_and_webhooks_are_exempt() -> None:
    names = {m.cls.__name__ for m in app.user_middleware}  # type: ignore[attr-defined]
    assert {"RateLimit", "BodySizeLimit", "ProxyOnly", "SecurityHeaders"} <= names
    for m in app.user_middleware:
        if m.cls.__name__ == "ProxyOnly":  # type: ignore[attr-defined]
            exempt = m.kwargs["exempt_prefixes"]
            assert isinstance(exempt, tuple)
            assert "/api/v1/payments/webhook/" in exempt
            assert "/api/v1/platform/webhook/" in exempt
            assert "/api/v1/subscriptions/webhook/" in exempt
            assert "/api/v1/internal" in exempt


def test_student_filter_can_include_students_who_have_not_signed_in_yet(client: TestClient) -> None:
    """Certificates, badges and results go to students who never signed in (pending);
    exams still want active ones."""
    from uuid import uuid4

    from sqlmodel import Session

    from auth.core.settings import settings as auth_settings
    from auth.database.schema.membership.membership_db import OrgMembership
    from auth.database.schema.user.enums import MembershipStatus, UserRole
    from ..conftest import engine

    org_id = uuid4()
    active, pending, removed = uuid4(), uuid4(), uuid4()
    with Session(engine) as s:
        for user_id, status in ((active, MembershipStatus.ACTIVE), (pending, MembershipStatus.PENDING),
                                (removed, MembershipStatus.REMOVED)):
            s.add(OrgMembership(user_id=user_id, org_id=org_id, role=UserRole.STUDENT, status=status))
        s.commit()
    h = {"X-Internal-Secret": auth_settings.INTERNAL_SECRET}
    body = {"user_ids": [str(active), str(pending), str(removed)], "org_id": str(org_id)}
    url = "/api/v1/internal/students/filter"
    assert set(client.post(url, json=body, headers=h).json()) == {str(active)}
    with_pending = client.post(url, json={**body, "include_pending": True}, headers=h).json()
    assert set(with_pending) == {str(active), str(pending)}
