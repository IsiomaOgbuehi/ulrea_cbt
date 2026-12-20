import pytest
from unittest.mock import patch, MagicMock
from uuid import uuid4
from sqlmodel import Session, SQLModel, select
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from starlette.testclient import TestClient
from uuid import UUID

from cbt_service.main import app
from cbt_service.database.database import database
from cbt_service.clients.auth_client import AuthClient

# ============================================================
# TEST DATABASE
# ============================================================

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

# ============================================================
# SHARED TEST DATA
# ============================================================

SUPER_ADMIN_ID = uuid4()
ADMIN_ID = uuid4()
TEACHER_ID = uuid4()
ORG_ID = uuid4()
STUDENT_ID = uuid4()
EXAM_ID = uuid4()
ASSIGNMENT_ID = uuid4()


def make_token_payload(user_id, org_id, role, verified=True):
    return {
        "sub": str(user_id),
        "org_id": str(org_id),
        "role": role,
        "verified": verified,
        "type": "access",
        "jti": str(uuid4()),
        "exp": 9999999999,
    }


SUPER_ADMIN_PAYLOAD = make_token_payload(SUPER_ADMIN_ID, ORG_ID, "super_admin")
ADMIN_PAYLOAD = make_token_payload(ADMIN_ID, ORG_ID, "admin")
TEACHER_PAYLOAD = make_token_payload(TEACHER_ID, ORG_ID, "teacher")
STUDENT_PAYLOAD = make_token_payload(STUDENT_ID, ORG_ID, "student")


# ============================================================
# FIXTURES
# ============================================================

def override_get_db():
    with Session(engine) as session:
        yield session


@pytest.fixture(scope="function")
def client():
    SQLModel.metadata.create_all(bind=engine)
    app.dependency_overrides[database.get_session] = override_get_db
    with TestClient(app) as c:
        yield c
    SQLModel.metadata.drop_all(bind=engine)
    app.dependency_overrides.clear()

TEST_SECRET = "test-secret-key-that-is-long-enough-for-hmac-sha256"  # ← at least 32 bytes


def make_auth_header(payload: dict) -> dict:
    """
    Creates a mock Authorization header by patching JWT decode.
    No real token needed in tests.
    """
    import jwt
    token = jwt.encode(payload, TEST_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def super_admin_headers():
    return make_auth_header(SUPER_ADMIN_PAYLOAD)


@pytest.fixture
def admin_headers():
    return make_auth_header(ADMIN_PAYLOAD)


@pytest.fixture
def teacher_headers():
    return make_auth_header(TEACHER_PAYLOAD)


@pytest.fixture
def student_headers():
    return make_auth_header(STUDENT_PAYLOAD)


@pytest.fixture(autouse=True)
def mock_jwt(monkeypatch):
    """
    Patch JWT decode in dependencies to use test secret.
    This means tests don't need a real JWT_SECRET env var.
    """
    import jwt as pyjwt
    original_decode = pyjwt.decode

    def fake_decode(token, key, algorithms, **kwargs):
        # Always decode with test secret in tests
        return original_decode(token, TEST_SECRET, algorithms=algorithms)

    monkeypatch.setattr("cbt_service.dependencies.jwt.decode", fake_decode)


@pytest.fixture(autouse=True)
def mock_redis(monkeypatch):
    store = {}

    async def fake_set(key, value, ex=None): store[key] = value
    async def fake_get(key): return store.get(key)
    async def fake_delete(key): store.pop(key, None)

    mock = MagicMock()
    mock.set = fake_set
    mock.get = fake_get
    mock.delete = fake_delete

    monkeypatch.setattr("cbt_service.core.redis.redis_client.redis_client", mock)
    monkeypatch.setattr("cbt_service.api.v1.routes.subjects.redis_client", mock)
    yield store

@pytest.fixture(autouse=True)
def mock_auth_client(monkeypatch):
    """Prevent real HTTP calls to auth service in tests."""
    async def fake_get_users_bulk(self, user_ids, org_id):
        # Return a fake UserSummary for each requested id
        from cbt_service.schemas.item_subject_schemas import UserSummary
        return {
            str(uid): UserSummary(
                id=uid,
                firstname="Test",
                lastname="User",
                email=f"{uid}@test.com",
                role="teacher",
            )
            for uid in user_ids
        }

    monkeypatch.setattr(
        "cbt_service.clients.auth_client.AuthClient.get_users_bulk",
        fake_get_users_bulk,
    )

    async def fake_exam_starts_allowed(self, org_id):
        return True, None

    monkeypatch.setattr(
        "cbt_service.clients.auth_client.AuthClient.exam_starts_allowed",
        fake_exam_starts_allowed,
    )

@pytest.fixture
def all_students_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend every submitted ID is an active student in the caller's org."""
    async def _all_valid(self: AuthClient, student_ids: list[UUID], org_id: UUID, include_pending: bool = False) -> list[UUID]:
        return list(dict.fromkeys(student_ids))

    monkeypatch.setattr(AuthClient, "filter_student_ids", _all_valid)

# ============================================================
# HELPERS
# ============================================================

def create_subject(client, headers, name="Mathematics", description="Math subject"):
    response = client.post(
        "/api/v1/subjects",
        json={"name": name, "description": description},
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    return response.json()


def assign_teacher(client, headers, subject_id, teacher_id):
    response = client.post(
        f"/api/v1/subjects/{subject_id}/assign",
        json={"user_ids": [str(teacher_id)]},
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    return response.json()


def create_exam(client, headers, subject_id=None, **kwargs):
    from uuid import uuid4
    payload = {
        "title": kwargs.pop("title", "Math Final Exam"),
        "subject_id": str(subject_id or uuid4()),
        "duration_minutes": 60,
        **kwargs,
    }
    response = client.post("/api/v1/exams", json=payload, headers=headers)
    assert response.status_code == 200, response.json()
    return response.json()


def add_items(client, headers, exam_id, item_ids):
    response = client.post(
        f"/api/v1/exams/{exam_id}/items",
        json={"item_ids": [str(i) for i in item_ids]},
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    return response.json()


def seed_items(
    subject_id,
    count: int = 1,
    org_id: UUID = ORG_ID,
    status: str = "active",
) -> list[UUID]:
    """
    Insert `count` real questions in `subject_id` (creating the subject row if
    needed) and return their ids. Exams only accept questions from their own
    subject and organisation, so tests use this instead of made-up ids.
    """
    from cbt_service.database.models.item import ItemModel
    from cbt_service.database.models.subject import SubjectModel
    from cbt_service.database.models.enums.item_subject_enums import ItemStatus, ItemType

    sid = UUID(str(subject_id))
    ids: list[UUID] = []
    with Session(engine) as session:
        if session.get(SubjectModel, sid) is None:
            session.add(SubjectModel(id=sid, org_id=org_id, name=f"Subject {sid.hex[:6]}", created_by=uuid4()))
        for n in range(count):
            item = ItemModel(
                org_id=org_id,
                subject_id=sid,
                created_by=uuid4(),
                question_text=f"Seeded question {n + 1}",
                item_type=ItemType.SHORT_ANSWER,
                status=ItemStatus(status),
            )
            session.add(item)
            ids.append(item.id)
        session.commit()
    return ids
