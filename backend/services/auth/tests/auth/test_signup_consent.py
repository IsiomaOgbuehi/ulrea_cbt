"""Sign-up records agreement to the terms, and organisations confirm parental consent."""
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from auth.database.schema.organization.organization_db import OrganizationModel
from auth.database.schema.user.user_db import UserModel
from ..conftest import SIGNUP_PAYLOAD, engine


def _student(email: str, **extra: Any) -> dict[str, Any]:
    return {
        "firstname": "Ada", "lastname": "Okafor", "email": email,
        "password": "Passw0rd!x", "confirm_password": "Passw0rd!x", **extra,
    }


def test_organisation_sign_up_needs_terms_and_parental_consent(client: TestClient) -> None:
    for missing in ("accept_terms", "confirm_parental_consent"):
        r = client.post("/api/v1/auth/signup", json={**SIGNUP_PAYLOAD, missing: False})
        assert r.status_code == 422, missing
    ok = client.post("/api/v1/auth/signup", json=SIGNUP_PAYLOAD)
    assert ok.status_code == 200, ok.json()
    with Session(engine) as db:
        owner = db.exec(select(UserModel).where(UserModel.email == SIGNUP_PAYLOAD["user"]["email"])).one()
        org = db.exec(select(OrganizationModel).where(OrganizationModel.owner_user_id == owner.id)).one()
        assert owner.terms_accepted_at is not None
        assert org.parental_consent_confirmed_at is not None


def test_student_sign_up_needs_terms(client: TestClient) -> None:
    assert client.post("/api/v1/student/signup", json=_student("a@x.ng")).status_code == 422
    ok = client.post("/api/v1/student/signup", json=_student("b@x.ng", accept_terms=True))
    assert ok.status_code == 200, ok.json()
    with Session(engine) as db:
        u = db.exec(select(UserModel).where(UserModel.email == "b@x.ng")).one()
        assert u.terms_accepted_at is not None
