"""The organisation's own certificate designs: uploaded artwork with Juwazi's fields placed on it."""
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlmodel import Session, col, func, select
from starlette.concurrency import run_in_threadpool

from cbt_service.core.permissions import P
from cbt_service.core.storage.file_storage import FileStorage, get_storage
from cbt_service.database.database import SessionDep
from cbt_service.database.models.certificate import CertificateDesign, CertificateSettings, ExamCertificateRule
from cbt_service.dependencies import require_permission
from cbt_service.schemas.certificate_schemas import ArtworkUpload, DesignField, DesignRead, DesignWrite
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.services.certificates.artwork import is_org_art, store_artwork
from cbt_service.services.item.bulk_upload_service import read_upload_within_limit

router = APIRouter(tags=["certificates"])

ART_FOLDER: str = "certificate-art"
MAX_ART_BYTES: int = 10 * 1024 * 1024
MIN_ART_SIDE: int = 600
FIELDS_NEEDED: frozenset[str] = frozenset({"qr", "code"})

VIEW = Depends(require_permission(P.CERTIFICATES_VIEW, P.CERTIFICATES_SETTINGS))
EDIT = Depends(require_permission(P.CERTIFICATES_SETTINGS))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _in_use(session: Session, org_id: UUID) -> dict[UUID, int]:
    counts: dict[UUID, int] = {
        design_id: int(n) for design_id, n in session.exec(
            select(ExamCertificateRule.design_id, func.count())
            .where(ExamCertificateRule.org_id == org_id, col(ExamCertificateRule.design_id).is_not(None))
            .group_by(col(ExamCertificateRule.design_id))
        ).all() if design_id is not None
    }
    settings: CertificateSettings | None = session.get(CertificateSettings, org_id)
    if settings is not None and settings.design_id is not None:
        counts[settings.design_id] = counts.get(settings.design_id, 0) + 1
    return counts


def _read(row: CertificateDesign, in_use: int) -> DesignRead:
    return DesignRead(
        id=row.id, name=row.name, background_url=row.background_url, width=row.width, height=row.height,
        fields=[DesignField.model_validate(f) for f in row.fields], archived=row.archived, in_use=in_use,
        created_at=row.created_at, updated_at=row.updated_at,
    )


def _get(session: Session, org_id: UUID, design_id: UUID) -> CertificateDesign:
    row: CertificateDesign | None = session.get(CertificateDesign, design_id)
    if row is None or row.org_id != org_id:
        raise HTTPException(status_code=404, detail="Design not found.")
    return row


def _check(payload: DesignWrite, org_id: UUID) -> None:
    if not is_org_art(payload.background_url, org_id, ART_FOLDER):
        raise HTTPException(status_code=422, detail="Upload the artwork through Juwazi first.")
    if not FIELDS_NEEDED & {f.field for f in payload.fields}:
        raise HTTPException(status_code=422, detail="Add the QR code or the certificate ID so it can be verified.")


@router.get("/certificate-designs", response_model=list[DesignRead])
def list_designs(session: SessionDep, archived: bool = False, user: CurrentUser = VIEW) -> list[DesignRead]:
    stmt = select(CertificateDesign).where(CertificateDesign.org_id == user.org_id)
    if not archived:
        stmt = stmt.where(col(CertificateDesign.archived).is_(False))
    rows = session.exec(stmt.order_by(col(CertificateDesign.created_at).desc())).all()
    used = _in_use(session, user.org_id)
    return [_read(r, used.get(r.id, 0)) for r in rows]


@router.get("/certificate-designs/{design_id}", response_model=DesignRead)
def get_design(design_id: UUID, session: SessionDep, user: CurrentUser = VIEW) -> DesignRead:
    row = _get(session, user.org_id, design_id)
    return _read(row, _in_use(session, user.org_id).get(row.id, 0))


@router.post("/certificate-designs", response_model=DesignRead, status_code=201)
def create_design(payload: DesignWrite, session: SessionDep, user: CurrentUser = EDIT) -> DesignRead:
    _check(payload, user.org_id)
    row = CertificateDesign(
        org_id=user.org_id, name=payload.name, background_url=payload.background_url, width=payload.width,
        height=payload.height, fields=[f.model_dump() for f in payload.fields], created_by=user.id,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return _read(row, 0)


@router.put("/certificate-designs/{design_id}", response_model=DesignRead)
def update_design(design_id: UUID, payload: DesignWrite, session: SessionDep, user: CurrentUser = EDIT) -> DesignRead:
    """Changes apply to certificates issued from now on; issued ones keep their look."""
    row = _get(session, user.org_id, design_id)
    _check(payload, user.org_id)
    row.name, row.background_url = payload.name, payload.background_url
    row.width, row.height = payload.width, payload.height
    row.fields = [f.model_dump() for f in payload.fields]
    row.updated_at = _now()
    session.add(row)
    session.commit()
    session.refresh(row)
    return _read(row, _in_use(session, user.org_id).get(row.id, 0))


@router.post("/certificate-designs/{design_id}/archive", response_model=DesignRead)
def archive_design(design_id: UUID, session: SessionDep, user: CurrentUser = EDIT) -> DesignRead:
    """Not offered for new certificates. Certificates already issued keep showing it."""
    row = _get(session, user.org_id, design_id)
    settings: CertificateSettings | None = session.get(CertificateSettings, user.org_id)
    if settings is not None and settings.design_id == row.id:
        raise HTTPException(status_code=409, detail="It's your default design. Choose another default first.")
    used = _in_use(session, user.org_id).get(row.id, 0)
    if used:
        raise HTTPException(
            status_code=409, detail=f"{used} exam{'s use' if used != 1 else ' uses'} it. Change their design first.",
        )
    row.archived, row.updated_at = True, _now()
    session.add(row)
    session.commit()
    session.refresh(row)
    return _read(row, 0)


@router.post("/certificate-designs/{design_id}/restore", response_model=DesignRead)
def restore_design(design_id: UUID, session: SessionDep, user: CurrentUser = EDIT) -> DesignRead:
    row = _get(session, user.org_id, design_id)
    row.archived, row.updated_at = False, _now()
    session.add(row)
    session.commit()
    session.refresh(row)
    return _read(row, 0)


@router.post("/certificate-designs/artwork", response_model=ArtworkUpload, status_code=201)
async def upload_artwork(
    file: UploadFile = File(...), user: CurrentUser = EDIT, storage: FileStorage = Depends(get_storage),
) -> ArtworkUpload:
    """The certificate artwork: PNG or JPG up to 10 MB (a PDF's first page is converted in the browser)."""
    data: bytes = await read_upload_within_limit(file, max_bytes=MAX_ART_BYTES)
    url, width, height = await run_in_threadpool(store_artwork, data, user.org_id, ART_FOLDER, storage, MIN_ART_SIDE)
    return ArtworkUpload(url=url, width=width, height=height)
