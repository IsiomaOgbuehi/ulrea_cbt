"""Internal endpoints the cbt service uses for report cards and transcript fees."""
from collections.abc import Iterator

from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from auth.core.settings import settings as auth_settings
from auth.database.schema.billing.billing_db import Payment, PaymentPurpose, PaymentStatus
from auth.database.schema.cohort.cohort_db import CohortMember, CohortModel, TeacherCohortAssignment
from auth.database.schema.organization.organization_db import OrganizationModel
from auth.database.schema.user.user_db import UserModel
from .test_billing import FakeProvider
from ..conftest import engine, get_super_admin_token

H = {"X-Internal-Secret": auth_settings.INTERNAL_SECRET}


@pytest.fixture
def fake() -> Iterator[FakeProvider]:
    provider = FakeProvider()
    pick = lambda name=None: provider  # noqa: E731
    with patch("auth.utility.payment.providers.registry.active_provider", pick), \
         patch("auth.services.billing.payments.provider_named", pick):
        yield provider


def _org_and_user(client: TestClient) -> tuple[UUID, UUID]:
    get_super_admin_token(client)
    with Session(engine) as s:
        org = s.exec(select(OrganizationModel)).first()
        user = s.exec(select(UserModel)).first()
        assert org is not None and user is not None
        return org.id, user.id


def test_classes_members_and_staff_classes(client: TestClient) -> None:
    org_id, user_id = _org_and_user(client)
    with Session(engine) as s:
        cohort = CohortModel(org_id=org_id, name="SS1A", created_by=user_id, academic_year="2025/2026")
        s.add(cohort)
        s.flush()
        s.add(CohortMember(cohort_id=cohort.id, student_id=user_id, org_id=org_id, added_by=user_id))
        s.add(TeacherCohortAssignment(teacher_id=user_id, cohort_id=cohort.id, org_id=org_id))
        s.commit()
        cohort_id = cohort.id

    r = client.get(f"/api/v1/internal/orgs/{org_id}/cohorts", headers=H)
    assert r.status_code == 200 and r.json()[0]["name"] == "SS1A" and r.json()[0]["status"] == "active"
    members = client.get(f"/api/v1/internal/cohorts/{cohort_id}/members", headers={**H, "X-Org-Id": str(org_id)}).json()
    assert members[0]["student_id"] == str(user_id) and members[0]["status"] == "active"
    mine = client.get(f"/api/v1/internal/staff/{user_id}/cohort_ids", headers={**H, "X-Org-Id": str(org_id)}).json()
    assert mine == [str(cohort_id)]
    profile = client.get(f"/api/v1/internal/orgs/{org_id}/profile", headers=H).json()
    assert profile["organization_type"]
    assert client.get(f"/api/v1/internal/orgs/{org_id}/cohorts", headers={"X-Internal-Secret": "wrong"}).status_code == 403


def test_transcript_fee_checkout_and_confirm(client: TestClient, fake: FakeProvider) -> None:
    org_id, user_id = _org_and_user(client)
    request_id = "6f2c1a4e-0d6b-4c55-9a3e-1b2c3d4e5f60"
    r = client.post("/api/v1/internal/payments/transcript-checkout", json={
        "request_id": request_id, "user_id": str(user_id), "org_id": str(org_id), "amount": 2500,
        "currency": "NGN", "description": "Transcript", "redirect_url": "http://localhost:8080/app/my-transcripts",
    }, headers=H)
    assert r.status_code == 200, r.json()
    reference = r.json()["reference"]
    assert r.json()["checkout_url"].endswith(reference) and fake.checkouts[0].amount == 2500

    with Session(engine) as s:
        payment = s.exec(select(Payment).where(Payment.reference == reference)).one()
        assert payment.purpose == PaymentPurpose.TRANSCRIPT and payment.status == PaymentStatus.PENDING
        assert payment.details["payee_org_id"] == str(org_id)

    state = client.post(f"/api/v1/internal/payments/{reference}/confirm", headers=H).json()
    assert state["status"] == "successful" and state["transcript_request_id"] == request_id
    assert state["amount"] == 2500 and state["user_id"] == str(user_id) and state["paid_at"]
    assert client.post("/api/v1/internal/payments/jw_nope/confirm", headers=H).status_code == 404



def test_students_by_admission_number(client: TestClient) -> None:
    from .test_user_management import _create_student
    from ..conftest import get_super_admin_token as token_of

    token = token_of(client)
    student = _create_student(client, token, institution_id="SS-0042", firstname="Ada", lastname="Obi")
    with Session(engine) as s:
        org = s.exec(select(OrganizationModel)).first()
        assert org is not None
    r = client.post(
        f"/api/v1/internal/orgs/{org.id}/students/by-number", json={"numbers": [" ss-0042 ", "NOPE"]}, headers=H,
    )
    assert r.status_code == 200, r.json()
    assert len(r.json()) == 1 and r.json()[0]["number"] == "SS-0042"
    assert r.json()[0]["name"] == "Ada Obi" and student


def test_emails_go_to_the_given_address_or_the_login_email(client: TestClient) -> None:
    _, user_id = _org_and_user(client)
    sent: list[tuple[str, str]] = []

    async def fake_send(*, email_to: str, subject: str, html: str) -> None:
        sent.append((email_to, subject))

    with patch("auth.utility.email.email_service.EmailService._send_email", fake_send):
        r = client.post("/api/v1/internal/emails", headers=H, json={"messages": [
            {"user_id": str(user_id), "subject": "Your certificate", "html": "<p>Hi</p>"},
            {"user_id": str(user_id), "email": "admissions@uni.example", "subject": "A transcript", "html": "<p>T</p>"},
            {"user_id": "00000000-0000-0000-0000-000000000001", "subject": "Nobody", "html": "<p>x</p>"},
        ]})
    assert r.status_code == 200, r.text
    assert r.json() == {"queued": 2, "skipped": 1}
    with Session(engine) as s:
        user = s.get(UserModel, user_id)
        assert user is not None
        login = user.email
    assert sorted(sent) == sorted([(login, "Your certificate"), ("admissions@uni.example", "A transcript")])
    assert client.post("/api/v1/internal/emails", json={"messages": []}).status_code in (403, 422)
