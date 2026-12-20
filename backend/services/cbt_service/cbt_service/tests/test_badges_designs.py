"""Badges, uploaded certificate designs, certificate numbers and emails on issue."""
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session, select
from starlette.testclient import TestClient

from cbt_service.core.storage.file_storage import LocalFileStorage, get_storage
from cbt_service.database.models.certificate import Certificate
from cbt_service.main import app
from cbt_service.services.certificates.numbers import BadPattern, check_pattern, render
from .conftest import ORG_ID, STUDENT_ID, engine
from .test_certificates import _exam, _sat

H = dict[str, str]
V1 = "/api/v1"
SENT: list[dict[str, str | None]] = []


def _png(w: int, h: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00" + b"\x00" * 16


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def org(self: Any, org_id: UUID) -> dict[str, str | None]:
        return {"name": "Greenfield Model College", "logo_url": None}

    async def known(self: Any, ids: list[UUID], org_id: UUID, include_pending: bool = False) -> list[UUID]:
        return [i for i in ids if i == STUDENT_ID]

    async def send(self: Any, messages: list[dict[str, str | None]]) -> int:
        SENT.extend(messages)
        return len(messages)

    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.org_profile", org)
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.filter_student_ids", known)
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.send_emails", send)
    SENT.clear()
    yield
    SENT.clear()


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[LocalFileStorage]:
    store = LocalFileStorage(root=tmp_path, base_url="http://media.test/media")
    app.dependency_overrides[get_storage] = lambda: store
    yield store
    app.dependency_overrides.pop(get_storage, None)


def _settings(client: TestClient, h: H, **extra: Any) -> Any:
    body = {"template": "classic", "signatories": [], "default_trigger": "off", **extra}
    return client.put(f"{V1}/certificate-settings", json=body, headers=h)


def _award(client: TestClient, h: H, **extra: Any) -> Any:
    body = {"title": "Head Prefect", "reason": "For service as head prefect, 2025/2026", "student_ids": [str(STUDENT_ID)], **extra}
    return client.post(f"{V1}/certificates/awards", json=body, headers=h)


# ------------------------------------------------------------ numbers

def test_number_patterns() -> None:
    from datetime import datetime, timezone
    when = datetime(2026, 11, 2, tzinfo=timezone.utc)
    assert render("{ORG}-{YYYY}-{SEQ:4}", seq=7, org_name="Greenfield Model College", exam_title=None, when=when) == "GMC-2026-0007"
    assert render("{EXAM}/{YY}/{SEQ:3}", seq=12, org_name="X", exam_title="Biology Mock", when=when) == "BM/26/012"
    assert len(render("C-{RAND:6}", seq=1, org_name="X", exam_title=None, when=when)) == 8
    for bad in ("GMC-{YYYY}", "{NAME}-{SEQ}", "A{SEQ:0}", "x" * 61, "A<b>{SEQ}"):
        with pytest.raises(BadPattern):
            check_pattern(bad)


def test_certificates_get_the_schools_own_number(client: TestClient, admin_headers: H) -> None:
    assert _settings(client, admin_headers, number_pattern="GMC-{SEQ}").status_code == 200
    bad = _settings(client, admin_headers, number_pattern="GMC-{YYYY}")
    assert bad.status_code == 422 and "SEQ" in bad.json()["detail"]
    s = _settings(client, admin_headers, number_pattern="{ORG}-{YYYY}-{SEQ:4}").json()
    assert s["number_pattern"] == "{ORG}-{YYYY}-{SEQ:4}"
    assert _award(client, admin_headers).status_code == 200
    row = client.get(f"{V1}/certificates", headers=admin_headers).json()["items"][0]
    assert row["number"].startswith("GMC-") and row["number"].endswith("-0001")
    assert client.get(f"{V1}/public/certificates/{row['code']}").json()["number"] == row["number"]
    again = client.post(f"{V1}/certificates/{row['id']}/reissue", headers=admin_headers).json()
    assert again["number"].endswith("-0002")
    assert client.get(f"{V1}/certificate-settings", headers=admin_headers).json()["number_next"] == 3
    found = client.get(f"{V1}/certificates", params={"q": "0002"}, headers=admin_headers).json()["items"]
    assert [r["code"] for r in found] == [again["code"]]


# ------------------------------------------------------------ emails

def test_emails_go_to_holders_unless_turned_off(client: TestClient, admin_headers: H) -> None:
    assert _award(client, admin_headers).status_code == 200
    assert len(SENT) == 1 and SENT[0]["user_id"] == str(STUDENT_ID) and SENT[0]["email"] is None
    assert "Head Prefect" in str(SENT[0]["html"]) and "/verify/certificate/JZ-C-" in str(SENT[0]["html"])
    SENT.clear()
    _settings(client, admin_headers, email_on_issue=False)
    assert _award(client, admin_headers, title="Librarian").status_code == 200
    assert SENT == []


# ------------------------------------------------------------ designs

def test_uploaded_designs(client: TestClient, admin_headers: H, teacher_headers: H, storage: LocalFileStorage) -> None:
    small = client.post(f"{V1}/certificate-designs/artwork", files={"file": ("a.png", _png(300, 200), "image/png")}, headers=admin_headers)
    assert small.status_code == 422
    up = client.post(f"{V1}/certificate-designs/artwork", files={"file": ("a.png", _png(1754, 1240), "image/png")}, headers=admin_headers)
    assert up.status_code == 201, up.text
    art = up.json()
    assert art["width"] == 1754 and art["height"] == 1240 and f"orgs/{ORG_ID}/certificate-art/" in art["url"]
    assert client.post(f"{V1}/certificate-designs/artwork", files={"file": ("a.png", _png(1754, 1240), "image/png")}, headers=teacher_headers).status_code == 403

    fields = [{"field": "holder_name", "x": 50, "y": 45, "w": 70, "size": 4, "font": "serif", "weight": 700}]
    design = {"name": "Our certificate", "background_url": art["url"], "width": 1754, "height": 1240, "fields": fields}
    assert client.post(f"{V1}/certificate-designs", json=design, headers=admin_headers).status_code == 422   # no QR / ID
    outside = {**design, "background_url": "https://evil.example/x.png", "fields": fields + [{"field": "qr", "x": 90, "y": 14, "w": 9}]}
    assert client.post(f"{V1}/certificate-designs", json=outside, headers=admin_headers).status_code == 422
    design["fields"] = fields + [{"field": "qr", "x": 90, "y": 14, "w": 9}, {"field": "number", "x": 90, "y": 25, "w": 18, "size": 1}]
    made = client.post(f"{V1}/certificate-designs", json=design, headers=admin_headers)
    assert made.status_code == 201, made.text
    design_id = made.json()["id"]

    assert _settings(client, admin_headers, design_id=design_id).status_code == 200
    assert client.get(f"{V1}/certificate-designs", headers=admin_headers).json()[0]["in_use"] == 1
    assert _award(client, admin_headers).status_code == 200
    code = client.get(f"{V1}/certificates", headers=admin_headers).json()["items"][0]["code"]
    shown = client.get(f"{V1}/public/certificates/{code}").json()["design"]
    assert shown["template"] == "upload" and shown["upload"]["background_url"] == art["url"]
    assert [f["field"] for f in shown["upload"]["fields"]] == ["holder_name", "qr", "number"]

    # A Juwazi design on the award wins over the default; archiving the default is blocked.
    assert _award(client, admin_headers, template="modern").status_code == 200
    code = client.get(f"{V1}/certificates", headers=admin_headers).json()["items"][0]["code"]
    assert client.get(f"{V1}/public/certificates/{code}").json()["design"]["template"] == "modern"
    assert client.post(f"{V1}/certificate-designs/{design_id}/archive", headers=admin_headers).status_code == 409
    _settings(client, admin_headers)
    assert client.post(f"{V1}/certificate-designs/{design_id}/archive", headers=admin_headers).json()["archived"] is True
    assert client.get(f"{V1}/certificate-designs", headers=admin_headers).json() == []
    assert _award(client, admin_headers, design_id=design_id).status_code == 409
    # Certificates already issued keep the artwork.
    first = client.get(f"{V1}/certificates", headers=admin_headers).json()["items"][-1]["code"]
    assert client.get(f"{V1}/public/certificates/{first}").json()["design"]["template"] == "upload"


# ------------------------------------------------------------ badges

def test_staff_badges(client: TestClient, admin_headers: H, teacher_headers: H, student_headers: H, monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"name": "School Farm Volunteer", "description": "Helped run the school farm for a term.", "icon": "Sprout", "shape": "shield", "colour": "#166534"}
    assert client.post(f"{V1}/badges", json=body, headers=teacher_headers).status_code == 403      # award, not manage
    badge = client.post(f"{V1}/badges", json=body, headers=admin_headers).json()
    assert badge["kind"] == "manual" and badge["criteria"] == "Awarded by staff"

    r = client.post(f"{V1}/badges/{badge['id']}/awards", json={"student_ids": [str(STUDENT_ID), str(uuid4())], "note": "Term 1 2026"}, headers=admin_headers)
    assert r.status_code == 200 and r.json() == {"awarded": 1, "skipped": 1}
    assert client.post(f"{V1}/badges/{badge['id']}/awards", json={"student_ids": [str(STUDENT_ID)]}, headers=admin_headers).json()["awarded"] == 0
    assert len(SENT) == 1 and "School Farm Volunteer" in str(SENT[0]["subject"])

    # A teacher awards only to candidates in their classes.
    async def no_classes(self: Any, user_id: UUID, org_id: UUID) -> set[UUID]:
        return set()
    monkeypatch.setattr("cbt_service.clients.auth_client.AuthClient.staff_cohort_ids", no_classes)
    other = client.post(f"{V1}/badges", json={**body, "name": "Debate Club Speaker"}, headers=admin_headers).json()
    assert client.post(f"{V1}/badges/{other['id']}/awards", json={"student_ids": [str(STUDENT_ID)]}, headers=teacher_headers).status_code == 422

    awards = client.get(f"{V1}/badge-awards", headers=admin_headers).json()
    assert awards["total"] == 1 and awards["items"][0]["note"] == "Term 1 2026" and awards["items"][0]["automatic"] is False
    code = awards["items"][0]["code"]
    assert code.startswith("JZ-B-")
    pub = client.get(f"{V1}/public/badges/{code}").json()
    assert pub["status"] == "active" and pub["badge"]["name"] == "School Farm Volunteer" and pub["org"]["name"] == "Greenfield Model College"
    assert client.get(f"{V1}/public/badges/{code.replace('JZ-B', 'JZ-C')}").status_code in (400, 404)

    mine = client.get(f"{V1}/me/badges", headers=student_headers).json()
    assert [b["code"] for b in mine["earned"]] == [code]

    # Editing the badge doesn't change awards already given; revoking shows on verify.
    client.put(f"{V1}/badges/{badge['id']}", json={**body, "name": "Farm Hero"}, headers=admin_headers)
    assert client.get(f"{V1}/public/badges/{code}").json()["badge"]["name"] == "School Farm Volunteer"
    rv = client.post(f"{V1}/badge-awards/{awards['items'][0]['id']}/revoke", json={"reason": "Given by mistake"}, headers=admin_headers)
    assert rv.status_code == 200
    assert client.get(f"{V1}/public/badges/{code}").json()["revoked_reason"] == "Given by mistake"
    # Archived badges can't be awarded.
    client.post(f"{V1}/badges/{badge['id']}/archive", headers=admin_headers)
    assert client.post(f"{V1}/badges/{badge['id']}/awards", json={"student_ids": [str(STUDENT_ID)]}, headers=admin_headers).status_code == 409


def test_automatic_badges(client: TestClient, admin_headers: H, student_headers: H) -> None:
    hidden = _exam(pass_mark=50, show_results=False)
    shown = _exam(pass_mark=50)
    _sat(hidden, STUDENT_ID, 95)
    _sat(shown, STUDENT_ID, 70)
    star = client.post(f"{V1}/badges", json={"name": "High Flyer", "kind": "auto", "icon": "Star", "rule": {"type": "score", "min_score": 90, "count": 1}}, headers=admin_headers)
    assert star.status_code == 201, star.text
    assert star.json()["criteria"] == "Score at least 90% in any exam"
    two = client.post(f"{V1}/badges", json={"name": "Two Done", "kind": "auto", "rule": {"type": "finish", "count": 2}}, headers=admin_headers).json()
    both = client.post(f"{V1}/badges", json={"name": "Science Set", "kind": "auto", "rule": {"type": "pass_all", "exam_ids": [str(hidden), str(shown)]}}, headers=admin_headers).json()
    assert client.post(f"{V1}/badges", json={"name": "No rule", "kind": "auto"}, headers=admin_headers).status_code == 422

    # Back-award: count first, then award. Finishing counts even with results hidden.
    preview = client.post(f"{V1}/badges/{two['id']}/back-award", headers=admin_headers).json()
    assert preview == {"qualifying": 1, "awarded": 0}
    assert client.post(f"{V1}/badges/{two['id']}/back-award", params={"apply": True}, headers=admin_headers).json()["awarded"] == 1
    assert client.post(f"{V1}/badges/{star.json()['id']}/back-award", headers=admin_headers).json()["qualifying"] == 0   # 95 is hidden

    mine = client.get(f"{V1}/me/badges", headers=student_headers).json()
    assert [b["badge"]["name"] for b in mine["earned"]] == ["Two Done"]
    progress = {p["badge"]["name"]: (p["value"], p["target"]) for p in mine["working_towards"]}
    assert progress == {"High Flyer": (0, 1), "Science Set": (1, 2)}

    # Releasing the results awards what's now earned, automatically.
    r = client.patch(f"{V1}/exams/{hidden}/show-results", json={"show_result_immediately": True}, headers=admin_headers)
    assert r.status_code == 200, r.text
    earned = {b["badge"]["name"] for b in client.get(f"{V1}/me/badges", headers=student_headers).json()["earned"]}
    assert earned == {"Two Done", "High Flyer", "Science Set"}
    assert client.post(f"{V1}/badges/{both['id']}/awards", json={"student_ids": [str(STUDENT_ID)]}, headers=admin_headers).status_code == 409
    with Session(engine) as s:
        assert s.exec(select(Certificate)).all() == []


# ------------------------------------------------------------ permissions

def _staff(*perms: str) -> H:
    from .conftest import make_auth_header, make_token_payload
    payload = make_token_payload(uuid4(), ORG_ID, "staff")
    payload["perms"] = {p: "all" for p in perms}
    return make_auth_header(payload)


def test_certificate_and_result_settings_permissions(client: TestClient, storage: LocalFileStorage) -> None:
    nobody, certs_only = _staff(), _staff("certificates.settings")
    org_settings, results_only = _staff("settings.manage"), _staff("report_cards.settings")
    design_upload = {"file": ("a.png", _png(1754, 1240), "image/png")}

    # Certificate settings, numbering, emails and designs: certificates.settings (or settings.manage).
    for h, ok in ((nobody, False), (results_only, False), (certs_only, True), (org_settings, True)):
        assert (_settings(client, h, number_pattern="C-{SEQ}").status_code == 200) is ok
        up = client.post(f"{V1}/certificate-designs/artwork", files=design_upload, headers=h)
        assert (up.status_code == 201) is ok
        assert (client.get(f"{V1}/certificate-designs", headers=h).status_code == 200) is ok
    art = client.post(f"{V1}/certificate-designs/artwork", files=design_upload, headers=certs_only).json()
    design = {"name": "Ours", "background_url": art["url"], "width": 1754, "height": 1240,
              "fields": [{"field": "qr", "x": 90, "y": 14, "w": 9}]}
    assert client.post(f"{V1}/certificate-designs", json=design, headers=certs_only).status_code == 201
    assert client.post(f"{V1}/certificate-designs", json=design, headers=results_only).status_code == 403
    # Viewing certificates lets you see the designs, not change them.
    viewer = _staff("certificates.view")
    assert client.get(f"{V1}/certificate-designs", headers=viewer).status_code == 200
    assert client.post(f"{V1}/certificate-designs", json=design, headers=viewer).status_code == 403

    # Result settings (incl. emailing students on publish): report_cards.settings (or settings.manage).
    current = client.get(f"{V1}/report-settings", headers=org_settings).json()
    body = {k: current[k] for k in ("components", "grades", "show_position", "require_approval", "publish_on_approval", "students_can_view")}
    body["email_on_publish"] = False
    assert client.put(f"{V1}/report-settings", json=body, headers=certs_only).status_code == 403
    r = client.put(f"{V1}/report-settings", json=body, headers=results_only)
    assert r.status_code == 200 and r.json()["email_on_publish"] is False
    assert client.put(f"{V1}/report-settings", json=body, headers=org_settings).status_code == 200


def test_badge_permissions(client: TestClient, admin_headers: H) -> None:
    look = {"name": "Reading Champion", "icon": "BookOpen"}
    award_only, manage = _staff("badges.award"), _staff("badges.manage")
    assert client.post(f"{V1}/badges", json=look, headers=award_only).status_code == 403
    badge = client.post(f"{V1}/badges", json=look, headers=manage)
    assert badge.status_code == 201
    bid = badge.json()["id"]
    # Award (any candidate, reach "all"), list and revoke: badges.award. Managing implies awarding.
    assert client.get(f"{V1}/badges", headers=award_only).status_code == 200
    r = client.post(f"{V1}/badges/{bid}/awards", json={"student_ids": [str(STUDENT_ID)]}, headers=award_only)
    assert r.status_code == 200 and r.json()["awarded"] == 1
    award_id = client.get(f"{V1}/badge-awards", headers=award_only).json()["items"][0]["id"]
    assert client.post(f"{V1}/badges/{bid}/archive", headers=award_only).status_code == 403
    assert client.post(f"{V1}/badge-awards/{award_id}/revoke", json={"reason": "Mistake"}, headers=manage).status_code == 200
    # Neither: no access.
    nobody = _staff("exams.view")
    assert client.get(f"{V1}/badges", headers=nobody).status_code == 403
    assert client.post(f"{V1}/badges/{bid}/awards", json={"student_ids": [str(STUDENT_ID)]}, headers=nobody).status_code == 403
