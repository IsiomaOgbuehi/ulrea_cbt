"""Certificates: exam rules, issuing, automatic issuing, revoking, the register and public verify."""
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session, select
from starlette.testclient import TestClient

from cbt_service.database.models.attempt import AttemptModel, ResponseModel
from cbt_service.database.models.certificate import Certificate
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.database.models.enums.exam_enum import ExamStatus
from cbt_service.database.models.exam import ExamAssignment, ExamModel
from cbt_service.database.models.subject import SubjectModel
from cbt_service.services.certificate_service import add_months
from cbt_service.services.certificates.codes import BadCode, make_code, normalise
from .conftest import ORG_ID, STUDENT_ID, TEACHER_ID, engine

H = dict[str, str]
V1 = "/api/v1"


@pytest.fixture(autouse=True)
def org_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(self: Any, org_id: UUID) -> dict[str, str | None]:
        return {"name": "Greenfield College", "logo_url": None}
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.org_profile", fake)


def _exam(*, pass_mark: float | None = 50, show_results: bool = True) -> UUID:
    exam_id, subject_id = uuid4(), uuid4()
    with Session(engine) as s:
        s.add(SubjectModel(id=subject_id, org_id=ORG_ID, name="Biology", created_by=TEACHER_ID))
        s.add(ExamModel(
            id=exam_id, org_id=ORG_ID, subject_id=subject_id, created_by=TEACHER_ID, title="Biology Mock",
            status=ExamStatus.CLOSED, pass_mark=pass_mark, total_marks=10, show_result_immediately=show_results,
        ))
        s.commit()
    return exam_id


def _sat(
    exam_id: UUID, student_id: UUID, pct: float | None, status: AttemptStatus = AttemptStatus.SCORED,
    unmarked_answer: bool = False,
) -> None:
    with Session(engine) as s:
        a = ExamAssignment(exam_id=exam_id, student_id=student_id, org_id=ORG_ID, assigned_by=TEACHER_ID)
        s.add(a)
        s.flush()
        attempt = AttemptModel(
            exam_id=exam_id, student_id=student_id, org_id=ORG_ID, assignment_id=a.id, status=status,
            percentage=pct, submitted_at=datetime.now(timezone.utc),
        )
        s.add(attempt)
        s.flush()
        s.add(ResponseModel(
            attempt_id=attempt.id, item_id=uuid4(), exam_item_id=uuid4(), org_id=ORG_ID, answer=["x"],
            marks_awarded=None if unmarked_answer else 1.0,
        ))
        s.commit()


def _assign_only(exam_id: UUID, student_id: UUID) -> None:
    with Session(engine) as s:
        s.add(ExamAssignment(exam_id=exam_id, student_id=student_id, org_id=ORG_ID, assigned_by=TEACHER_ID))
        s.commit()


def _rule(client: TestClient, h: H, exam_id: UUID, **body: Any) -> Any:
    return client.put(f"{V1}/exams/{exam_id}/certificate/rule", json={"trigger": "manual", **body}, headers=h)


def test_codes_catch_typing_mistakes() -> None:
    code = make_code("C")
    assert code.startswith("JZ-C-") and len(code) == len("JZ-C-XXXX-XXXX")
    assert normalise(code.lower().replace("-", " ")) == ("C", code)
    body = code[5:9] + code[10:]
    wrong = body[0] + ("1" if body[1] != "1" else "2") + body[2:]
    with pytest.raises(BadCode):
        normalise(f"JZ-C-{wrong[:4]}-{wrong[4:]}")
    with pytest.raises(BadCode):
        normalise("hello")
    assert add_months(datetime(2026, 1, 31, tzinfo=timezone.utc), 1).day == 28


def test_manual_rule_states_and_issuing(client: TestClient, admin_headers: H) -> None:
    exam = _exam(pass_mark=50)
    passed, failed, marking, missed = STUDENT_ID, uuid4(), uuid4(), uuid4()
    _sat(exam, passed, 82.5)
    _sat(exam, failed, 31)
    _sat(exam, marking, None, AttemptStatus.SUBMITTED)
    _assign_only(exam, missed)

    off = client.get(f"{V1}/exams/{exam}/certificate", headers=admin_headers).json()
    assert off["rule"]["trigger"] == "off" and off["rule"]["uses_org_default"] is True
    assert off["rule"]["effective_min_score"] == 50

    assert _rule(client, admin_headers, exam, valid_for_months=24, title="Certificate of Merit").status_code == 200
    view = client.get(f"{V1}/exams/{exam}/certificate", headers=admin_headers).json()
    states = {c["student_id"]: c["state"] for c in view["candidates"]}
    assert states == {str(passed): "eligible", str(failed): "below", str(marking): "awaiting_marking", str(missed): "missed"}

    # Asking for everyone issues only to those who qualify; again issues nothing.
    r = client.post(f"{V1}/exams/{exam}/certificates", json={}, headers=admin_headers)
    assert r.status_code == 200 and r.json() == {"issued": 1, "skipped": 3}
    assert client.post(f"{V1}/exams/{exam}/certificates", json={"student_ids": [str(passed)]}, headers=admin_headers).json() == {"issued": 0, "skipped": 1}

    with Session(engine) as s:
        cert = s.exec(select(Certificate).where(Certificate.exam_id == exam)).one()
        assert cert.title == "Certificate of Merit" and cert.score == 82.5 and cert.holder_name == "Test User"
        assert cert.expires_at is not None and cert.snapshot["org"]["name"] == "Greenfield College"
        code = cert.code

    pub = client.get(f"{V1}/public/certificates/{code.lower()}")
    assert pub.status_code == 200, pub.json()
    body = pub.json()
    assert body["status"] == "valid" and body["holder_name"] == "Test User" and body["score"] == 82.5
    assert body["exam_title"] == "Biology Mock" and body["subject_name"] == "Biology"


def test_lower_minimum_and_no_pass_mark(client: TestClient, admin_headers: H) -> None:
    exam = _exam(pass_mark=None)
    assert _rule(client, admin_headers, exam).status_code == 422          # needs a minimum
    assert _rule(client, admin_headers, exam, min_score=30).status_code == 200
    _sat(exam, STUDENT_ID, 35)
    assert client.post(f"{V1}/exams/{exam}/certificates", json={}, headers=admin_headers).json()["issued"] == 1


def test_automatic_rule_waits_for_results_and_reaches_the_student(client: TestClient, admin_headers: H, student_headers: H) -> None:
    exam = _exam(pass_mark=50, show_results=False)
    _sat(exam, STUDENT_ID, 90)
    _rule(client, admin_headers, exam, trigger="on_release")
    assert client.get(f"{V1}/me/certificates", headers=student_headers).json() == []      # results hidden
    r = client.patch(f"{V1}/exams/{exam}/show-results", json={"show_result_immediately": True}, headers=admin_headers)
    assert r.status_code == 200, r.json()
    mine = client.get(f"{V1}/me/certificates", headers=student_headers).json()
    assert len(mine) == 1 and mine[0]["status"] == "valid" and mine[0]["score"] == 90
    assert client.get(f"{V1}/me/certificates", headers=student_headers).json()[0]["code"] == mine[0]["code"]   # not doubled


def test_hidden_score_revoke_reissue_and_register(client: TestClient, admin_headers: H, student_headers: H) -> None:
    put = client.put(f"{V1}/certificate-settings", json={
        "template": "modern", "accent_colour": "#1f4fd8", "show_score_on_verify": False,
        "signatories": [{"name": "Mrs A. Bello", "role": "Principal"}],
    }, headers=admin_headers)
    assert put.status_code == 200, put.json()
    exam = _exam()
    _sat(exam, STUDENT_ID, 70)
    _rule(client, admin_headers, exam)
    client.post(f"{V1}/exams/{exam}/certificates", json={}, headers=admin_headers)
    page = client.get(f"{V1}/certificates", params={"q": "test user"}, headers=admin_headers).json()
    assert page["total"] >= 1
    row = next(i for i in page["items"] if i["exam_id"] == str(exam))
    pub = client.get(f"{V1}/public/certificates/{row['code']}").json()
    assert pub["score"] is None and pub["passed_label"] == "Pass"
    assert pub["design"]["template"] == "modern" and pub["design"]["signatories"][0]["name"] == "Mrs A. Bello"

    new = client.post(f"{V1}/certificates/{row['id']}/reissue", headers=admin_headers)
    assert new.status_code == 200, new.json()
    old_pub = client.get(f"{V1}/public/certificates/{row['code']}").json()
    assert old_pub["status"] == "revoked" and old_pub["replaced_by_code"] == new.json()["code"]

    rv = client.post(f"{V1}/certificates/{new.json()['id']}/revoke", json={"reason": "Exam malpractice"}, headers=admin_headers)
    assert rv.status_code == 200 and rv.json()["status"] == "revoked"
    assert client.get(f"{V1}/public/certificates/{new.json()['code']}").json()["revoked_reason"] == "Exam malpractice"
    assert client.get(f"{V1}/certificates", params={"status": "revoked", "exam_id": str(exam)}, headers=admin_headers).json()["total"] == 2


def test_permissions_and_bad_codes(client: TestClient, teacher_headers: H, student_headers: H) -> None:
    exam = _exam()
    assert client.post(f"{V1}/exams/{exam}/certificates", json={}, headers=teacher_headers).status_code == 403
    assert client.get(f"{V1}/certificates", headers=teacher_headers).status_code == 403
    assert client.get(f"{V1}/certificates", headers=student_headers).status_code == 403
    assert client.get(f"{V1}/public/certificates/not-a-code").status_code == 400
    assert client.get(f"{V1}/public/certificates/{make_code('C')}").status_code == 404


def test_marked_attempts_count_even_while_status_says_submitted(client: TestClient, admin_headers: H) -> None:
    """After marking, an attempt can keep the status "submitted": what matters is a
    percentage and no answer still waiting for marks (as on the Results tab)."""
    exam = _exam(pass_mark=50)
    marked, half_marked = uuid4(), uuid4()
    _sat(exam, marked, 75, AttemptStatus.SUBMITTED)
    _sat(exam, half_marked, 90, AttemptStatus.SUBMITTED, unmarked_answer=True)
    _rule(client, admin_headers, exam)
    states = {c["student_id"]: (c["state"], c["score"]) for c in
              client.get(f"{V1}/exams/{exam}/certificate", headers=admin_headers).json()["candidates"]}
    assert states == {str(marked): ("eligible", 75), str(half_marked): ("awaiting_marking", None)}


def test_bands_awards_and_outside_checks(client: TestClient, admin_headers: H, student_headers: H) -> None:
    exam = _exam(pass_mark=50)
    top, mid, low = STUDENT_ID, uuid4(), uuid4()
    _sat(exam, top, 82)
    _sat(exam, mid, 63)
    _sat(exam, low, 52)
    bands = [{"label": "Pass", "min": 50}, {"label": "Distinction", "min": 75}, {"label": "Merit", "min": 60}]
    r = _rule(client, admin_headers, exam, bands=bands)
    assert r.status_code == 200, r.json()
    assert [b["label"] for b in r.json()["bands"]] == ["Distinction", "Merit", "Pass"] and r.json()["effective_min_score"] == 50
    dup = _rule(client, admin_headers, exam, bands=[{"label": "A", "min": 50}, {"label": "a", "min": 60}])
    assert dup.status_code == 422
    view = client.get(f"{V1}/exams/{exam}/certificate", headers=admin_headers).json()
    assert {c["student_id"]: c["band"] for c in view["candidates"]} == {str(top): "Distinction", str(mid): "Merit", str(low): "Pass"}
    assert client.post(f"{V1}/exams/{exam}/certificates", json={}, headers=admin_headers).json()["issued"] == 3
    mine = client.get(f"{V1}/me/certificates", headers=student_headers).json()
    assert mine[0]["band"] == "Distinction" and mine[0]["kind"] == "exam"

    # Outside checks are counted; the app's own viewers aren't.
    code = mine[0]["code"]
    client.get(f"{V1}/public/certificates/{code}")
    client.get(f"{V1}/public/certificates/{code}")
    client.get(f"{V1}/public/certificates/{code}", params={"count": "false"})
    row = next(i for i in client.get(f"{V1}/certificates", headers=admin_headers).json()["items"] if i["code"] == code)
    assert row["verify_count"] == 2 and row["band"] == "Distinction"


def test_award_certificates(client: TestClient, admin_headers: H, student_headers: H, monkeypatch: pytest.MonkeyPatch) -> None:
    async def only_known(self: Any, ids: list[UUID], org_id: UUID, include_pending: bool = False) -> list[UUID]:
        return [i for i in ids if i == STUDENT_ID]
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.filter_student_ids", only_known)
    body = {"title": "Best in Mathematics", "reason": "For the highest mark in SS2, 2025/2026", "student_ids": [str(STUDENT_ID), str(uuid4())]}
    r = client.post(f"{V1}/certificates/awards", json=body, headers=admin_headers)
    assert r.status_code == 200 and r.json() == {"issued": 1, "skipped": 1}
    mine = client.get(f"{V1}/me/certificates", headers=student_headers).json()
    award = mine[0]
    assert award["kind"] == "award" and award["reason"].startswith("For the highest") and award["exam_id"] is None
    assert award["score"] is None and award["title"] == "Best in Mathematics"
    row = client.get(f"{V1}/certificates", headers=admin_headers).json()["items"][0]
    assert row["kind"] == "award"
    again = client.post(f"{V1}/certificates/{row['id']}/reissue", headers=admin_headers)
    assert again.status_code == 200 and again.json()["kind"] == "award" and again.json()["code"] != row["code"]


def test_short_codes_are_filled_in_for_each_student(client: TestClient, admin_headers: H, student_headers: H, monkeypatch: pytest.MonkeyPatch) -> None:
    exam = _exam()
    _sat(exam, STUDENT_ID, 80)
    assert _rule(client, admin_headers, exam, title="Certificate in {subject} for {student_name} ({score}) {unknown}").status_code == 200
    assert client.post(f"{V1}/exams/{exam}/certificates", json={}, headers=admin_headers).json()["issued"] == 1
    mine = client.get(f"{V1}/me/certificates", headers=student_headers).json()[0]
    assert "{subject}" not in mine["title"] and "{student_name}" not in mine["title"]
    assert mine["holder_name"] in mine["title"] and "80%" in mine["title"]
    assert "{unknown}" in mine["title"]          # unknown codes are left as typed

    async def only_known(self: Any, ids: list[UUID], org_id: UUID, include_pending: bool = False) -> list[UUID]:
        return [i for i in ids if i == STUDENT_ID]
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.filter_student_ids", only_known)
    body = {"title": "Head prefect", "reason": "Awarded to {student_name}, ID {verify_id}", "student_ids": [str(STUDENT_ID)]}
    assert client.post(f"{V1}/certificates/awards", json=body, headers=admin_headers).json()["issued"] == 1
    award = next(c for c in client.get(f"{V1}/me/certificates", headers=student_headers).json() if c["kind"] == "award")
    assert award["reason"] == f"Awarded to {award['holder_name']}, ID {award['code']}"
    row = next(r for r in client.get(f"{V1}/certificates", headers=admin_headers).json()["items"] if r["kind"] == "award")
    again = client.post(f"{V1}/certificates/{row['id']}/reissue", headers=admin_headers).json()
    assert again["reason"] == f"Awarded to {again['holder_name']}, ID {again['code']}"   # the new ID, not the old one


def test_short_code_fill() -> None:
    from cbt_service.services.certificates.short_codes import fill
    assert fill("For {student_name} in { subject }", {"student_name": "Ada", "subject": "Maths"}) == "For Ada in Maths"
    assert fill("Score: {score} {band}", {"score": "", "band": ""}) == "Score:"
    assert fill("No codes", {}) == "No codes" and fill(None, {}) is None
