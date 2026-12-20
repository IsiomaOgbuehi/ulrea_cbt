"""Term report cards and transcripts."""
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session
from starlette.testclient import TestClient

from cbt_service.clients.auth_client import CohortMemberRef, CohortRef, PaymentState
from cbt_service.database.models.attempt import AttemptModel, ResponseModel
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.database.models.enums.exam_enum import ExamStatus
from cbt_service.database.models.exam import ExamAssignment, ExamModel
from cbt_service.database.models.period import Period
from cbt_service.database.models.subject import SubjectAssignment, SubjectModel
from cbt_service.services.report_cards.compute import (
    DEFAULT_GRADES, competition_rank, compute_class, grade_for, mark_from_percent,
)
from cbt_service.schemas.item_subject_schemas import UserSummary
from cbt_service.database.models.enums.enums import UserRole
from .conftest import ADMIN_ID, ORG_ID, STUDENT_ID, TEACHER_ID, engine

H = dict[str, str]
V1 = "/api/v1"
COHORT = uuid4()
OTHER_COHORT = uuid4()
STUDENT_B = uuid4()


class FakeAuth:
    org_type: str = "school"
    teacher_cohorts: set[UUID] = set()
    payment: PaymentState | None = None
    checkouts: list[dict[str, Any]] = []


@pytest.fixture(autouse=True)
def fake_auth(monkeypatch: pytest.MonkeyPatch) -> type[FakeAuth]:
    FakeAuth.org_type, FakeAuth.teacher_cohorts, FakeAuth.payment, FakeAuth.checkouts = "school", set(), None, []
    base = "cbt_service.clients.auth_client.AuthClient"

    async def org_profile(self: Any, org_id: UUID) -> dict[str, str | None]:
        return {"name": "Greenfield College", "logo_url": None, "organization_type": FakeAuth.org_type}

    async def org_cohorts(self: Any, org_id: UUID) -> list[CohortRef]:
        return [
            CohortRef(id=COHORT, name="SS1A", academic_year="2025/2026", status="active"),
            CohortRef(id=OTHER_COHORT, name="SS1B", academic_year="2025/2026", status="active"),
        ]

    async def cohort_members(self: Any, cohort_id: UUID, org_id: UUID) -> list[CohortMemberRef]:
        if cohort_id != COHORT:
            return []
        now = datetime.now(timezone.utc)
        return [CohortMemberRef(student_id=s, status="active", joined_at=now) for s in (STUDENT_ID, STUDENT_B)]

    async def staff_cohort_ids(self: Any, user_id: UUID, org_id: UUID) -> set[UUID]:
        return set(FakeAuth.teacher_cohorts)

    async def transcript_checkout(self: Any, **kw: Any) -> tuple[str, str]:
        FakeAuth.checkouts.append(kw)
        return "jw_transcript_abc", "https://pay.example/checkout"

    async def confirm_payment(self: Any, reference: str) -> PaymentState | None:
        return FakeAuth.payment

    numbers = {STUDENT_ID: "S-001", STUDENT_B: "S-002"}

    async def get_users_bulk(self: Any, user_ids: list[UUID], org_id: UUID) -> dict[str, UserSummary]:
        return {
            str(u): UserSummary(id=u, firstname="Test", lastname="User", email=None, role=UserRole.STUDENT,
                                institution_id=numbers.get(u))
            for u in user_ids
        }

    async def students_by_number(self: Any, org_id: UUID, wanted: list[str]) -> dict[str, tuple[UUID, str]]:
        return {n.lower(): (sid, "Test User") for sid, n in numbers.items() if n.lower() in {w.lower() for w in wanted}}

    async def filter_student_ids(self: Any, ids: list[UUID], org_id: UUID, include_pending: bool = False) -> list[UUID]:
        return [i for i in ids if i in numbers]

    for name, fn in {
        "get_users_bulk": get_users_bulk, "students_by_number": students_by_number,
        "filter_student_ids": filter_student_ids,
        "org_profile": org_profile, "org_cohorts": org_cohorts, "cohort_members": cohort_members,
        "staff_cohort_ids": staff_cohort_ids, "transcript_checkout": transcript_checkout,
        "confirm_payment": confirm_payment,
    }.items():
        monkeypatch.setattr(f"{base}.{name}", fn)
    return FakeAuth


def _term(year: int = 2026) -> UUID:
    with Session(engine) as s:
        sess = Period(org_id=ORG_ID, name=f"{year}/{year + 1}", created_by=ADMIN_ID, starts_on=date(year, 9, 1))
        s.add(sess)
        s.flush()
        term = Period(org_id=ORG_ID, parent_id=sess.id, name="First Term", created_by=ADMIN_ID, starts_on=date(year, 9, 8))
        s.add(term)
        s.commit()
        return term.id


def _subject(name: str = "Biology") -> UUID:
    with Session(engine) as s:
        sub = SubjectModel(org_id=ORG_ID, name=name, created_by=ADMIN_ID)
        s.add(sub)
        s.commit()
        return sub.id


def _exam(subject_id: UUID, term_id: UUID | None, title: str = "Biology exam") -> UUID:
    with Session(engine) as s:
        exam = ExamModel(
            org_id=ORG_ID, subject_id=subject_id, period_id=term_id, created_by=ADMIN_ID, title=title,
            status=ExamStatus.CLOSED, total_marks=10, pass_mark=50, show_result_immediately=True,
        )
        s.add(exam)
        s.commit()
        return exam.id


def _sat(exam_id: UUID, student_id: UUID, pct: float) -> None:
    with Session(engine) as s:
        a = ExamAssignment(exam_id=exam_id, student_id=student_id, org_id=ORG_ID, assigned_by=ADMIN_ID)
        s.add(a)
        s.flush()
        attempt = AttemptModel(
            exam_id=exam_id, student_id=student_id, org_id=ORG_ID, assignment_id=a.id, status=AttemptStatus.SCORED,
            percentage=pct, submitted_at=datetime.now(timezone.utc),
        )
        s.add(attempt)
        s.flush()
        s.add(ResponseModel(attempt_id=attempt.id, item_id=uuid4(), exam_item_id=uuid4(), org_id=ORG_ID, answer=["x"], marks_awarded=1))
        s.commit()


def _open(client: TestClient, h: H, term_id: UUID, cohort: UUID = COHORT) -> dict[str, Any]:
    r = client.post(f"{V1}/report-cards/batches", json={"term_id": str(term_id), "cohort_id": str(cohort)}, headers=h)
    assert r.status_code == 200, r.json()
    body: dict[str, Any] = r.json()
    return body


def _sheet(client: TestClient, h: H, batch: str, subject: UUID, entries: list[tuple[UUID, str, float | None]]) -> Any:
    return client.put(
        f"{V1}/report-cards/batches/{batch}/sheet", params={"subject_id": str(subject)},
        json={"entries": [{"student_id": str(s), "component_key": k, "value": v} for s, k, v in entries]}, headers=h,
    )


def _comment(client: TestClient, h: H, batch: str, field: str, students: list[UUID]) -> Any:
    return client.put(
        f"{V1}/report-cards/batches/{batch}/comments",
        json={"comments": [{"student_id": str(s), field: "Good work this term."} for s in students]}, headers=h,
    )


# ------------------------------------------------------------ arithmetic

def test_arithmetic() -> None:
    a, b, c = uuid4(), uuid4(), uuid4()
    assert competition_rank({a: 85, b: 85, c: 80}) == {a: 1, b: 1, c: 3}
    assert mark_from_percent(80, 60) == 48 and mark_from_percent(82.5, 20) == 17
    assert grade_for(74.6, DEFAULT_GRADES) == ("A1", "Excellent") and grade_for(39, DEFAULT_GRADES)[0] == "F9"
    comps = [{"key": "ca", "label": "CA", "weight": 40}, {"key": "exam", "label": "Exam", "weight": 60}]
    maths, eng = uuid4(), uuid4()
    r = compute_class(comps, DEFAULT_GRADES, [a, b, c], {maths: "Maths", eng: "English"}, {
        (a, maths, "ca"): 30, (a, maths, "exam"): 50, (a, eng, "ca"): 20, (a, eng, "exam"): 40,
        (b, maths, "ca"): 35, (b, maths, "exam"): 45,                # b doesn't take English
        (c, maths, "ca"): 10,                                         # c is missing the exam mark
    })
    assert r.students[a].average == 70.0 and r.students[b].average == 80.0
    assert r.students[b].position == 1 and r.students[a].position == 2 and r.students[c].position == 3
    assert r.students[c].provisional and not r.students[a].provisional
    assert r.students[a].subjects[maths].position == r.students[b].subjects[maths].position == 1   # tied on 80
    assert r.students[c].subjects[maths].position == 3 and r.class_size == 3


# ------------------------------------------------------------ settings and exam columns

def test_settings_and_exam_column(client: TestClient, admin_headers: H) -> None:
    s = client.get(f"{V1}/report-settings", headers=admin_headers).json()
    assert [c["weight"] for c in s["components"]] == [20, 20, 60] and s["grades"][0]["grade"] == "A1"
    assert s["transcript_source"] == "report_cards" and s["transcripts_enabled"] is False
    bad = {**s, "components": [{"key": "ca", "label": "CA", "weight": 30}, {"key": "exam", "label": "Exam", "weight": 60}]}
    assert client.put(f"{V1}/report-settings", json=bad, headers=admin_headers).status_code == 422

    term, subject = _term(), _subject()
    exam = _exam(subject, term)
    r = client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": "exam"}, headers=admin_headers)
    assert r.status_code == 200 and r.json()["component_key"] == "exam" and r.json()["term_name"] == "First Term · 2026/2027"
    assert client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": "nope"}, headers=admin_headers).status_code == 422
    # A column an exam still uses can't be removed.
    two = {**s, "components": [{"key": "ca1", "label": "CA", "weight": 40}, {"key": "ca2", "label": "CA 2", "weight": 60}]}
    assert client.put(f"{V1}/report-settings", json=two, headers=admin_headers).status_code == 409


# ------------------------------------------------------------ the whole flow

def test_scores_comments_approval_publish_and_student_view(
    client: TestClient, admin_headers: H, student_headers: H,
) -> None:
    term, bio, chem = _term(), _subject("Biology"), _subject("Chemistry")
    exam = _exam(bio, term)
    client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": "exam"}, headers=admin_headers)
    _sat(exam, STUDENT_ID, 80)            # 80% of 60 = 48
    _sat(exam, STUDENT_B, 50)             # 30

    classes = client.get(f"{V1}/report-cards/classes", params={"term_id": str(term)}, headers=admin_headers).json()
    assert {c["cohort_name"]: c["status"] for c in classes} == {"SS1A": "not_started", "SS1B": "not_started"}
    batch = _open(client, admin_headers, term)
    bid = batch["id"]
    assert batch["status"] == "draft" and {s["name"] for s in batch["subjects"]} == {"Biology", "Chemistry"}
    assert [e["title"] for e in next(s for s in batch["subjects"] if s["name"] == "Biology")["linked"]["exam"]] == ["Biology exam"]

    # Typed marks; the Juwazi exam mark can't be overwritten; above the maximum is refused.
    r = _sheet(client, admin_headers, bid, bio, [
        (STUDENT_ID, "ca1", 18), (STUDENT_ID, "ca2", 15), (STUDENT_ID, "exam", 5),
        (STUDENT_B, "ca1", 10), (STUDENT_B, "ca2", 12),
    ])
    assert r.status_code == 200, r.json()
    rows = {row["student_id"]: row for row in r.json()["rows"]}
    a = rows[str(STUDENT_ID)]
    assert a["cells"]["exam"] == {"value": 48, "source": "juwazi", "exam_percent": 80.0} and a["total"] == 81
    assert _sheet(client, admin_headers, bid, bio, [(STUDENT_ID, "ca1", 25)]).status_code == 422
    _sheet(client, admin_headers, bid, chem, [(STUDENT_ID, "ca1", 10), (STUDENT_ID, "ca2", 10), (STUDENT_ID, "exam", 40)])

    board = client.get(f"{V1}/report-cards/batches/{bid}/broadsheet", headers=admin_headers).json()
    by = {row["student_id"]: row for row in board["rows"]}
    assert by[str(STUDENT_ID)]["totals"] == {str(bio): 81, str(chem): 60}
    assert by[str(STUDENT_ID)]["average"] == 70.5 and by[str(STUDENT_ID)]["position"] == 1
    assert by[str(STUDENT_B)]["average"] == 52.0 and by[str(STUDENT_B)]["position"] == 2
    assert by[str(STUDENT_B)]["totals"][str(chem)] is None and board["class_size"] == 2

    # Sending needs class teacher comments; approving needs the principal's.
    r = client.post(f"{V1}/report-cards/batches/{bid}/submit", headers=admin_headers)
    assert r.status_code == 409 and "class teacher comment" in r.json()["detail"]
    _comment(client, admin_headers, bid, "teacher_comment", [STUDENT_ID, STUDENT_B])
    assert client.post(f"{V1}/report-cards/batches/{bid}/submit", headers=admin_headers).json()["status"] == "pending_approval"
    assert _sheet(client, admin_headers, bid, bio, [(STUDENT_B, "exam", 30)]).status_code == 409   # locked
    assert client.post(f"{V1}/report-cards/batches/{bid}/approve", headers=admin_headers).status_code == 409
    _comment(client, admin_headers, bid, "principal_comment", [STUDENT_ID, STUDENT_B])
    assert client.post(f"{V1}/report-cards/batches/{bid}/approve", headers=admin_headers).json()["status"] == "approved"
    assert client.get(f"{V1}/me/report-cards", headers=student_headers).json() == []
    published = client.post(f"{V1}/report-cards/batches/{bid}/publish", headers=admin_headers).json()
    assert published["status"] == "published" and published["published_at"]

    mine = client.get(f"{V1}/me/report-cards", headers=student_headers).json()
    assert len(mine) == 1 and mine[0]["term_name"] == "First Term" and mine[0]["session_name"] == "2026/2027"
    card = mine[0]["card"]
    assert card["class_name"] == "SS1A" and card["average"] == 70.5 and card["position"] == 1 and card["class_size"] == 2
    assert [s["name"] for s in card["subjects"]] == ["Biology", "Chemistry"]
    assert card["subjects"][0]["marks"] == {"ca1": 18, "ca2": 15, "exam": 48} and card["subjects"][0]["grade"] == "A1"
    assert card["code"].startswith("JZ-R-") and card["principal_comment"] == "Good work this term."

    pub = client.get(f"{V1}/public/report-cards/{card['code'].lower()}").json()
    assert pub["status"] == "valid" and pub["card"] is None
    assert pub["summary"] == {**pub["summary"], "holder_name": "Test User", "average": 70.5, "position": 1, "subjects": 2}
    assert card["access_code"] and len(card["access_code"]) == 6
    unlock = f"{V1}/public/report-cards/{card['code']}/unlock"
    assert client.post(unlock, json={"access_code": "WRONG1"}).status_code == 403
    full = client.post(unlock, json={"access_code": card["access_code"].lower()}).json()
    assert full["card"]["student"]["name"] == "Test User" and full["card"]["access_code"] is None

    # Withholding hides it from the student and the verify page.
    w = client.post(f"{V1}/report-cards/batches/{bid}/withhold", json={"student_id": str(STUDENT_ID), "reason": "Fees"}, headers=admin_headers)
    assert w.status_code == 200
    mine = client.get(f"{V1}/me/report-cards", headers=student_headers).json()
    assert mine[0]["withheld"] is True and mine[0]["card"] is None
    assert client.get(f"{V1}/public/report-cards/{card['code']}").json()["status"] == "withdrawn"
    client.delete(f"{V1}/report-cards/batches/{bid}/withhold/{STUDENT_ID}", headers=admin_headers)

    # Unpublishing hides cards; publishing again keeps the same IDs.
    assert client.post(f"{V1}/report-cards/batches/{bid}/unpublish", headers=admin_headers).json()["status"] == "approved"
    assert client.get(f"{V1}/me/report-cards", headers=student_headers).json() == []
    client.post(f"{V1}/report-cards/batches/{bid}/publish", headers=admin_headers)
    assert client.get(f"{V1}/me/report-cards", headers=student_headers).json()[0]["card"]["code"] == card["code"]


def test_no_approval_and_publish_on_approval(client: TestClient, admin_headers: H, student_headers: H) -> None:
    s = client.get(f"{V1}/report-settings", headers=admin_headers).json()
    s.update(require_approval=False, publish_on_approval=True, show_position=False)
    assert client.put(f"{V1}/report-settings", json=s, headers=admin_headers).status_code == 200
    term, bio = _term(), _subject()
    bid = _open(client, admin_headers, term)["id"]
    _sheet(client, admin_headers, bid, bio, [(STUDENT_ID, "ca1", 20), (STUDENT_ID, "ca2", 20), (STUDENT_ID, "exam", 60)])
    _comment(client, admin_headers, bid, "teacher_comment", [STUDENT_ID])
    assert client.post(f"{V1}/report-cards/batches/{bid}/submit", headers=admin_headers).json()["status"] == "published"
    card = client.get(f"{V1}/me/report-cards", headers=student_headers).json()[0]["card"]
    assert card["position"] is None and card["subjects"][0]["position"] is None and card["average"] == 100.0


def test_teacher_reach(client: TestClient, admin_headers: H, teacher_headers: H, fake_auth: type[FakeAuth]) -> None:
    term, bio, chem = _term(), _subject("Biology"), _subject("Chemistry")
    with Session(engine) as s:
        s.add(SubjectAssignment(subject_id=bio, org_id=ORG_ID, assigned_to=TEACHER_ID, assigned_by=ADMIN_ID))
        s.commit()
    fake_auth.teacher_cohorts = {COHORT}
    classes = client.get(f"{V1}/report-cards/classes", params={"term_id": str(term)}, headers=teacher_headers).json()
    assert {c["cohort_name"] for c in classes} == {"SS1A", "SS1B"}      # can enter their subject anywhere
    batch = _open(client, teacher_headers, term)
    subjects = {s["name"]: s for s in batch["subjects"]}
    assert subjects["Biology"]["can_edit"] and not subjects["Chemistry"]["can_edit"]
    assert batch["can"] == {"see_class": True, "comment": True, "approve": False, "publish": False}
    assert _sheet(client, teacher_headers, batch["id"], bio, [(STUDENT_ID, "ca1", 10)]).status_code == 200
    assert _sheet(client, teacher_headers, batch["id"], chem, [(STUDENT_ID, "ca1", 10)]).status_code == 403
    assert _comment(client, teacher_headers, batch["id"], "principal_comment", [STUDENT_ID]).status_code == 403
    assert client.post(f"{V1}/report-cards/batches/{batch['id']}/approve", headers=teacher_headers).status_code == 403
    # Not their class: no comments.
    other = _open(client, teacher_headers, term, OTHER_COHORT)
    assert other["can"]["comment"] is False


# ------------------------------------------------------------ transcripts

def _publish_one(client: TestClient, h: H, year: int = 2026) -> str:
    term, bio = _term(year), _subject(f"Biology {year}")
    bid = _open(client, h, term)["id"]
    _sheet(client, h, bid, bio, [(STUDENT_ID, "ca1", 15), (STUDENT_ID, "ca2", 15), (STUDENT_ID, "exam", 45)])
    _comment(client, h, bid, "teacher_comment", [STUDENT_ID])
    client.post(f"{V1}/report-cards/batches/{bid}/submit", headers=h)
    _comment(client, h, bid, "principal_comment", [STUDENT_ID])
    client.post(f"{V1}/report-cards/batches/{bid}/approve", headers=h)
    assert client.post(f"{V1}/report-cards/batches/{bid}/publish", headers=h).json()["status"] == "published"
    return bid


def _transcript_settings(client: TestClient, h: H, **kw: Any) -> None:
    body = {"transcripts_enabled": True, "transcript_fee": 0, "transcript_currency": "NGN", **kw}
    assert client.put(f"{V1}/transcript-settings", json=body, headers=h).status_code == 200


def test_free_transcript_from_report_cards(client: TestClient, admin_headers: H, student_headers: H) -> None:
    _publish_one(client, admin_headers, 2025)
    _publish_one(client, admin_headers, 2026)
    assert client.post(f"{V1}/me/transcripts", json={"from_year": 2025, "to_year": 2026}, headers=student_headers).status_code == 409
    _transcript_settings(client, admin_headers, transcript_note="Allow 3 working days.")
    opts = client.get(f"{V1}/me/transcripts/options", headers=student_headers).json()
    assert opts == {**opts, "enabled": True, "fee": 0, "first_year": 2025, "last_year": 2026, "org_name": "Greenfield College"}

    req = client.post(f"{V1}/me/transcripts", json={"from_year": 2026, "to_year": 2026, "purpose": "University"}, headers=student_headers)
    assert req.status_code == 201 and req.json()["status"] == "pending"
    rid = req.json()["id"]
    assert client.post(f"{V1}/me/transcripts", json={"from_year": 2025, "to_year": 2026}, headers=student_headers).status_code == 409

    desk = client.get(f"{V1}/transcripts", headers=admin_headers).json()
    assert desk["total"] == 1 and desk["items"][0]["holder_name"] == "Test User"
    preview = client.get(f"{V1}/transcripts/{rid}", headers=admin_headers).json()["document"]
    assert len(preview["sessions"]) == 1 and preview["sessions"][0]["session_name"] == "2026/2027"
    issued = client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).json()
    assert issued["status"] == "issued" and issued["code"].startswith("JZ-T-")
    assert issued["document"]["overall_average"] == 75.0

    mine = client.get(f"{V1}/me/transcripts/{rid}", headers=student_headers).json()
    assert mine["document"]["code"] == issued["code"]
    pub = client.get(f"{V1}/public/transcripts/{issued['code']}").json()
    assert pub["status"] == "valid" and pub["document"] is None
    assert pub["summary"]["holder_name"] == "Test User" and pub["summary"]["sessions"] == ["2026/2027"]
    assert mine["access_code"] and client.post(
        f"{V1}/public/transcripts/{issued['code']}/unlock", json={"access_code": "ZZZZZZ"},
    ).status_code == 403
    full = client.post(f"{V1}/public/transcripts/{issued['code']}/unlock", json={"access_code": mine["access_code"]}).json()
    assert full["document"]["student"]["name"] == "Test User"
    client.post(f"{V1}/transcripts/{rid}/revoke", json={"reason": "Issued in error"}, headers=admin_headers)
    assert client.get(f"{V1}/public/transcripts/{issued['code']}").json()["status"] == "revoked"


def test_paid_transcript_online_and_at_school(
    client: TestClient, admin_headers: H, student_headers: H, fake_auth: type[FakeAuth],
) -> None:
    _publish_one(client, admin_headers)
    _transcript_settings(client, admin_headers, transcript_fee=2500)
    rid = client.post(f"{V1}/me/transcripts", json={"from_year": 2026, "to_year": 2026}, headers=student_headers).json()["id"]
    assert client.get(f"{V1}/me/transcripts/{rid}", headers=student_headers).json()["status"] == "awaiting_payment"
    assert client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).status_code == 409

    pay = client.post(f"{V1}/me/transcripts/{rid}/pay", headers=student_headers)
    assert pay.status_code == 200 and pay.json()["checkout_url"] == "https://pay.example/checkout"
    assert fake_auth.checkouts[0]["amount"] == 2500 and fake_auth.checkouts[0]["redirect_url"].endswith(f"request={rid}")
    # The payment goes through: the next look settles it.
    fake_auth.payment = PaymentState(
        reference="jw_transcript_abc", status="successful", amount=2500, currency="NGN", user_id=STUDENT_ID,
        transcript_request_id=UUID(rid),
    )
    assert client.get(f"{V1}/me/transcripts", headers=student_headers).json()[0]["status"] == "pending"
    assert client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).json()["status"] == "issued"

    # Paid at the school instead.
    fake_auth.payment = None
    rid2 = client.post(f"{V1}/me/transcripts", json={"from_year": 2026, "to_year": 2026}, headers=student_headers).json()["id"]
    r = client.post(f"{V1}/transcripts/{rid2}/mark-paid", headers=admin_headers).json()
    assert r["status"] == "pending" and r["paid_offline"] is True
    assert client.post(f"{V1}/transcripts/{rid2}/reject", json={"reason": "Wrong years"}, headers=admin_headers).json()["status"] == "rejected"


def test_transcript_from_exams_for_non_schools(
    client: TestClient, admin_headers: H, student_headers: H, fake_auth: type[FakeAuth],
) -> None:
    fake_auth.org_type = "certification"
    subject = _subject("Data analysis")
    _sat(_exam(subject, None, "Module 1"), STUDENT_ID, 72)
    _sat(_exam(subject, None, "Module 2"), STUDENT_ID, 40)
    _transcript_settings(client, admin_headers)
    year = datetime.now(timezone.utc).year
    rid = client.post(f"{V1}/me/transcripts", json={"from_year": year, "to_year": year}, headers=student_headers).json()["id"]
    doc = client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).json()["document"]
    assert doc["source"] == "exams" and doc["sessions"] == []
    assert {(e["exam_title"], e["score"], e["passed"]) for e in doc["exams"]} == {("Module 1", 72, True), ("Module 2", 40, False)}
    assert doc["overall_average"] == 56.0


def test_exam_picker_can_set_the_term_after_approval(client: TestClient, admin_headers: H, student_headers: H) -> None:
    term, bio = _term(), _subject()
    exam = _exam(bio, None)                      # no term, and already closed
    _sat(exam, STUDENT_ID, 50)
    r = client.get(f"{V1}/exams/{exam}/report-link", headers=admin_headers).json()
    assert r["term_id"] is None and [t["name"] for t in r["terms"]] == ["First Term · 2026/2027"]
    r = client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": "exam", "term_id": str(term)}, headers=admin_headers)
    assert r.status_code == 200 and r.json()["term_id"] == str(term)
    bid = _open(client, admin_headers, term)["id"]
    sheet = client.get(f"{V1}/report-cards/batches/{bid}/sheet", params={"subject_id": str(bio)}, headers=admin_headers).json()
    cell = next(row for row in sheet["rows"] if row["student_id"] == str(STUDENT_ID))["cells"]["exam"]
    assert cell == {"value": 30, "source": "juwazi", "exam_percent": 50.0}
    # A term from elsewhere is refused; leaving term_id out keeps it.
    assert client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": "exam", "term_id": str(uuid4())}, headers=admin_headers).status_code == 404
    assert client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": None}, headers=admin_headers).json()["term_id"] == str(term)



# ------------------------------------------------------------ spreadsheets and entered results

def _xlsx(rows: list[list[Any]]) -> bytes:
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(client: TestClient, h: H, url: str, data: bytes, **params: str) -> Any:
    return client.post(url, params=params, headers=h, files={
        "file": ("sheet.xlsx", data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    })


def test_score_sheet_spreadsheet(client: TestClient, admin_headers: H) -> None:
    import io
    import openpyxl
    term, bio = _term(), _subject()
    exam = _exam(bio, term)
    client.put(f"{V1}/exams/{exam}/report-link", json={"component_key": "exam"}, headers=admin_headers)
    _sat(exam, STUDENT_ID, 80)
    bid = _open(client, admin_headers, term)["id"]
    t = client.get(f"{V1}/report-cards/batches/{bid}/sheet/template", params={"subject_id": str(bio)}, headers=admin_headers)
    assert t.status_code == 200 and "spreadsheetml" in t.headers["content-type"]
    ws = openpyxl.load_workbook(io.BytesIO(t.content)).worksheets[0]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    assert rows[0] == ["Admission no", "Name", "CA 1 (max 20)", "CA 2 (max 20)", "Exam (max 60)"]
    assert sorted(r[0] for r in rows[1:]) == ["S-001", "S-002"] and any(r[4] == 48 for r in rows[1:])

    sheet = _xlsx([
        ["admission no", "Name", "CA 1 (max 20)", "CA 2 (max 20)", "Exam (max 60)"],
        ["s-001", "Test User", 15, 12, 59],          # Exam comes from Juwazi: left alone
        ["S-002", "Test User", 25, "ten", 40],       # 25 is too high; "ten" isn't a number
        ["S-999", "Nobody", 10, 10, 10],
        [None, None, None, None, None],
    ])
    r = _upload(client, admin_headers, f"{V1}/report-cards/batches/{bid}/sheet/upload", sheet, subject_id=str(bio))
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["matched"] == 2 and body["from_juwazi"] == 1 and len(body["problems"]) == 3
    got = {(e["student_id"], e["component_key"]): e["value"] for e in body["entries"]}
    assert got == {(str(STUDENT_ID), "ca1"): 15, (str(STUDENT_ID), "ca2"): 12, (str(STUDENT_B), "exam"): 40}
    assert _upload(client, admin_headers, f"{V1}/report-cards/batches/{bid}/sheet/upload", b"not a sheet", subject_id=str(bio)).status_code == 422
    bad_header = _xlsx([["Name", "CA 1"], ["x", 1]])
    assert "Admission No" in _upload(client, admin_headers, f"{V1}/report-cards/batches/{bid}/sheet/upload", bad_header, subject_id=str(bio)).json()["detail"]


def test_past_results_on_transcripts(client: TestClient, admin_headers: H, student_headers: H) -> None:
    sheet = _xlsx([
        ["Admission no", "Session", "Term", "Year", "Class", "Subject", "Score", "Grade", "Position", "Class size"],
        ["S-001", "2021/2022", "First Term", 2021, "JSS1A", "Mathematics", 72, None, 3, 30],
        ["S-001", "2021/2022", "First Term", 2021, "JSS1A", "English", 60, "B3", None, None],
        ["S-001", "2021/2022", "Second Term", 2022, "JSS1A", "Mathematics", 80, None, None, None],
        ["S-404", "2021/2022", "First Term", 2021, "JSS1A", "Mathematics", 50, None, None, None],
        ["S-001", "2021/2022", "First Term", 2021, "JSS1A", "Physics", 120, None, None, None],
    ])
    preview = _upload(client, admin_headers, f"{V1}/past-results/upload", sheet).json()
    assert preview == {**preview, "rows": 5, "students": 1, "records": 2, "replaced": 0, "applied": False}
    assert len(preview["problems"]) == 2
    assert client.get(f"{V1}/students/{STUDENT_ID}/past-results", headers=admin_headers).json() == []
    applied = _upload(client, admin_headers, f"{V1}/past-results/upload", sheet, apply="true").json()
    assert applied["applied"] is True
    past = client.get(f"{V1}/students/{STUDENT_ID}/past-results", headers=admin_headers).json()
    first = next(p for p in past if p["term_name"] == "First Term")
    assert first["average"] == 66.0 and first["position"] == 3 and first["class_size"] == 30
    assert {s["name"]: s["grade"] for s in first["subjects"]} == {"Mathematics": "B2", "English": "B3"}
    # Uploading again replaces rather than duplicates.
    again = _upload(client, admin_headers, f"{V1}/past-results/upload", sheet, apply="true").json()
    assert again["replaced"] == 2 and len(client.get(f"{V1}/students/{STUDENT_ID}/past-results", headers=admin_headers).json()) == 2

    # One by one, and the same term twice is refused.
    one = {"session_name": "2022/2023", "term_name": "First Term", "year": 2022, "subjects": [{"name": "Biology", "score": 55}]}
    r = client.post(f"{V1}/students/{STUDENT_ID}/past-results", json=one, headers=admin_headers)
    assert r.status_code == 201 and r.json()["subjects"][0]["grade"] == "C5"
    assert client.post(f"{V1}/students/{STUDENT_ID}/past-results", json=one, headers=admin_headers).status_code == 409
    assert client.post(f"{V1}/students/{uuid4()}/past-results", json=one, headers=admin_headers).status_code == 404
    edited = client.put(f"{V1}/past-results/{r.json()['id']}", json={**one, "subjects": [{"name": "Biology", "score": 77}]}, headers=admin_headers)
    assert edited.json()["average"] == 77.0

    _transcript_settings(client, admin_headers)
    opts = client.get(f"{V1}/me/transcripts/options", headers=student_headers).json()
    assert opts["first_year"] == 2021 and opts["last_year"] == 2022
    rid = client.post(f"{V1}/me/transcripts", json={"from_year": 2021, "to_year": 2022}, headers=student_headers).json()["id"]
    doc = client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).json()["document"]
    names = [(s["session_name"], [(t["term_name"], t["entered"]) for t in s["terms"]]) for s in doc["sessions"]]
    assert names == [
        ("2021/2022", [("First Term", True), ("Second Term", True)]),
        ("2022/2023", [("First Term", True)]),
    ]
    assert client.delete(f"{V1}/past-results/{r.json()['id']}", headers=admin_headers).status_code == 204


def test_entered_results_for_non_schools(
    client: TestClient, admin_headers: H, student_headers: H, fake_auth: type[FakeAuth],
) -> None:
    from datetime import date as d
    fake_auth.org_type = "certification"
    subject = _subject("Data analysis")
    _sat(_exam(subject, None, "Module 1"), STUDENT_ID, 72)
    year = datetime.now(timezone.utc).year
    sheet = _xlsx([
        ["Candidate no", "Title", "Subject", "Date", "Score", "Result"],
        ["S-001", "Practical assessment", "Data analysis", d(year, 1, 15), 81, "Pass"],
        ["S-001", "Final project", None, f"20/02/{year}", 45, "fail"],
        ["S-001", "Broken", None, "yesterday", 45, None],
    ])
    preview = _upload(client, admin_headers, f"{V1}/entered-results/upload", sheet, apply="true").json()
    assert preview["records"] == 2 and len(preview["problems"]) == 1
    listed = client.get(f"{V1}/students/{STUDENT_ID}/entered-results", headers=admin_headers).json()
    assert {(e["title"], e["passed"]) for e in listed} == {("Practical assessment", True), ("Final project", False)}

    _transcript_settings(client, admin_headers)
    rid = client.post(f"{V1}/me/transcripts", json={"from_year": year, "to_year": year}, headers=student_headers).json()["id"]
    doc = client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).json()["document"]
    rows = {(e["exam_title"], e["entered"]) for e in doc["exams"]}
    assert rows == {("Module 1", False), ("Practical assessment", True), ("Final project", True)}
    assert doc["overall_average"] == round((72 + 81 + 45) / 3, 2)



# ------------------------------------------------------------ enhancements from the dev-ui spec

def test_transcript_copies_delivery_reissue_unofficial_and_expiry(
    client: TestClient, admin_headers: H, student_headers: H, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta
    from cbt_service.database.models.report_card import TranscriptRequest
    from cbt_service.database.models.certificate import CertificateSettings
    sent: list[dict[str, str | None]] = []

    async def send(self: object, messages: list[dict[str, str | None]]) -> int:
        sent.extend(messages)
        return len(messages)
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.send_emails", send)
    _publish_one(client, admin_headers)
    # The student is told their report card is out, with its access code, at their login email.
    assert len(sent) == 1 and sent[0]["email"] is None and "report card" in str(sent[0]["subject"]).lower()
    sent.clear()
    with Session(engine) as s:
        s.add(CertificateSettings(org_id=ORG_ID, signatories=[
            {"name": "Mr B. Ade", "role": "Bursar"}, {"name": "Mrs A. Bello", "role": "Principal", "signature_url": "https://x/s.png"},
        ]))
        s.commit()
    _transcript_settings(
        client, admin_headers, transcript_fee=1000, transcript_printed_extra=500, transcript_processing_days=3,
    )
    opts = client.get(f"{V1}/me/transcripts/options", headers=student_headers).json()
    assert opts["printed_extra"] == 500 and opts["processing_days"] == 3 and opts["unofficial_view"] is True

    unofficial = client.get(f"{V1}/me/unofficial-transcript", headers=student_headers).json()
    assert unofficial["unofficial"] is True and unofficial["code"] is None and len(unofficial["sessions"]) == 1

    bad = {"from_year": 2026, "to_year": 2026, "recipient_type": "institution"}
    assert client.post(f"{V1}/me/transcripts", json=bad, headers=student_headers).status_code == 422
    body = {
        "from_year": 2026, "to_year": 2026, "recipient_type": "institution", "recipient_name": "University of Lagos",
        "recipient_email": "admissions@unilag.edu.ng", "delivery": "printed", "copies": 2,
    }
    req = client.post(f"{V1}/me/transcripts", json=body, headers=student_headers).json()
    assert req["fee"] == 3000 and req["copies"] == 2 and req["recipient_name"] == "University of Lagos"
    rid = req["id"]
    paid = client.post(f"{V1}/transcripts/{rid}/mark-paid", headers=admin_headers).json()
    assert paid["status"] == "pending"
    row = client.get(f"{V1}/transcripts", headers=admin_headers).json()["items"][0]
    assert row["due_by"] and row["overdue"] is False and row["delivery"] == "printed"

    issued = client.post(f"{V1}/transcripts/{rid}/issue", headers=admin_headers).json()
    assert issued["document"]["signatory"]["name"] == "Mrs A. Bello" and issued["access_code"]
    # The link and access code go to the university; the student is told it went.
    assert [m["email"] for m in sent] == ["admissions@unilag.edu.ng", None]
    assert issued["access_code"] in str(sent[0]["html"]) and issued["code"] in str(sent[0]["html"])
    assert "printed" in str(sent[1]["html"])
    sent.clear()
    again = client.post(f"{V1}/transcripts/{rid}/reissue", headers=admin_headers).json()
    assert again["status"] == "issued" and again["code"] != issued["code"]
    old = client.get(f"{V1}/public/transcripts/{issued['code']}").json()
    assert old["status"] == "revoked" and old["replaced_by_code"] == again["code"]

    # A request left unpaid for a week is cancelled.
    stale = client.post(f"{V1}/me/transcripts", json={"from_year": 2026, "to_year": 2026}, headers=student_headers).json()
    with Session(engine) as s:
        row2 = s.get(TranscriptRequest, UUID(stale["id"]))
        assert row2 is not None
        row2.created_at = datetime.now(timezone.utc) - timedelta(days=8)
        s.add(row2)
        s.commit()
    mine = {r["id"]: r for r in client.get(f"{V1}/me/transcripts", headers=student_headers).json()}
    assert mine[stale["id"]]["status"] == "cancelled"

    # Schools can turn the unofficial view off.
    _transcript_settings(client, admin_headers, transcript_unofficial_view=False)
    assert client.get(f"{V1}/me/unofficial-transcript", headers=student_headers).status_code == 403
