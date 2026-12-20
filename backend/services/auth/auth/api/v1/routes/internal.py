from datetime import datetime
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Depends
from pydantic import BaseModel, Field
from uuid import UUID
from sqlmodel import col, select
from auth.database.schema.user.user_db import UserModel
from auth.database.database import SessionDep
from auth.core.settings import settings
from auth.services.cohort_service import CohortService
from auth.database.schema.membership.membership_db import OrgMembership
from auth.database.schema.user.enums import MembershipStatus, UserRole

router = APIRouter(prefix="/internal", tags=["internal"])

def verify_internal_secret(x_internal_secret: str = Header(...)):
    if x_internal_secret != settings.INTERNAL_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden.")
    
class UserSummaryResponse(BaseModel):
    id: UUID
    firstname: str
    lastname: str
    email: str | None
    role: UserRole | None
    institution_id: str | None = None   # the org's own number for the person (e.g. student number)


class BulkUserRequest(BaseModel):
    user_ids: list[UUID]
    org_id: UUID


class FilterStudentsRequest(BaseModel):
    user_ids: list[UUID] = Field(max_length=500)
    org_id: UUID
    # Also students who haven't signed in for the first time yet (pending):
    # fine for certificates, badges and results, which don't need them to sign in.
    include_pending: bool = False


@router.get(
    "/users/{user_id}",
    response_model=UserSummaryResponse,
)
def get_user_internal(
    user_id: UUID,
    session: SessionDep,
    _: str = Depends(verify_internal_secret),
):
    result = session.exec(
        select(UserModel, OrgMembership)
        .outerjoin(
            OrgMembership,
            OrgMembership.user_id == UserModel.id,
        )
        .where(UserModel.id == user_id)
    ).first()

    if not result:
        raise HTTPException(status_code=404, detail="User not found.")

    user, membership = result

    return UserSummaryResponse(
        id=user.id,
        firstname=user.firstname,
        lastname=user.lastname,
        email=user.email,
        role=membership.role if membership else None,
    )


@router.post(
    "/users/bulk",
    response_model=list[UserSummaryResponse],
)
def get_users_bulk_internal(
    payload: BulkUserRequest,
    session: SessionDep,
    _: str = Depends(verify_internal_secret),
):
    if not payload.user_ids:
        return []

    results = session.exec(
        select(UserModel, OrgMembership)
        .outerjoin(
            OrgMembership,
            (OrgMembership.user_id == UserModel.id)
            & (OrgMembership.org_id == payload.org_id),
        )
        .where(UserModel.id.in_(payload.user_ids))
    ).all()

    return [
        UserSummaryResponse(
            id=user.id,
            firstname=user.firstname,
            lastname=user.lastname,
            email=user.email,
            role=membership.role if membership else None,
            institution_id=membership.institution_id if membership else None,
        )
        for user, membership in results
    ]



@router.get("/cohorts/{cohort_id}/student_ids")
def get_cohort_student_ids_internal(
    cohort_id: UUID,
    session: SessionDep,
    x_org_id: UUID = Header(...),
    _: str = Depends(verify_internal_secret),
):
    """Called by exam service to get student IDs for cohort assignment."""
    student_ids = CohortService.get_active_student_ids(session, cohort_id, x_org_id)
    return [str(i) for i in student_ids]



@router.post("/students/filter", response_model=list[UUID])
def filter_active_students_internal(
    payload: FilterStudentsRequest,
    session: SessionDep,
    _: str = Depends(verify_internal_secret),
) -> list[UUID]:
    """Return the subset of user_ids that are ACTIVE students in org_id
    (or pending too, with include_pending)."""
    if not payload.user_ids:
        return []
    statuses: list[MembershipStatus] = [MembershipStatus.ACTIVE]
    if payload.include_pending:
        statuses.append(MembershipStatus.PENDING)

    valid_ids: list[UUID] = list(
        session.exec(
            select(OrgMembership.user_id).where(
                OrgMembership.org_id == payload.org_id,
                col(OrgMembership.user_id).in_(payload.user_ids),
                OrgMembership.role == UserRole.STUDENT,
                col(OrgMembership.status).in_(statuses),
            )
        ).all()
    )
    return list(dict.fromkeys(valid_ids))

class ExamStartsRead(BaseModel):
    allowed: bool
    reason: str | None = None


@router.get("/orgs/{org_id}/exam-starts", response_model=ExamStartsRead)
def org_exam_starts(
    org_id: UUID,
    session: SessionDep,
    _: str = Depends(verify_internal_secret),
) -> ExamStartsRead:
    """Whether the organisation's candidates may start new exams: not once its
    trial or paid period has ended (and only while limits are enforced).
    Exams already under way are never affected. Public organisations (exam
    bodies) are governed by their candidates' own subscriptions instead."""
    from auth.database.schema.organization.enums import OrganizationVisibility
    from auth.database.schema.organization.organization_db import OrganizationModel
    from auth.services.billing import org_billing

    org = session.get(OrganizationModel, org_id)
    if org is None or org.visibility == OrganizationVisibility.PUBLIC:
        return ExamStartsRead(allowed=True)
    st = org_billing.status(session, org)
    if not st.enforced or st.state in ("trial", "active"):
        return ExamStartsRead(allowed=True)
    return ExamStartsRead(
        allowed=False,
        reason="Your organisation's plan has ended, so new exams can't be started. Please let your school or organisation know.",
    )


class OrgProfileRead(BaseModel):
    id: UUID
    name: str
    logo_url: str | None = None
    organization_type: str | None = None


@router.get("/orgs/{org_id}/profile", response_model=OrgProfileRead)
def org_profile(org_id: UUID, session: SessionDep, _: str = Depends(verify_internal_secret)) -> OrgProfileRead:
    """Name, logo and type: printed on certificates and report cards."""
    from auth.database.schema.organization.organization_db import OrganizationModel

    org = session.get(OrganizationModel, org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="Organisation not found.")
    return OrgProfileRead(
        id=org.id, name=org.name, logo_url=org.logo_url,
        organization_type=org.organization_type.value if org.organization_type else None,
    )


class ExamAccessRead(BaseModel):
    public: bool
    allowed: bool
    expires_at: datetime | None = None


@router.get("/exam-access", response_model=ExamAccessRead)
def exam_access_internal(
    student_id: UUID,
    exam_body_org_id: UUID,
    session: SessionDep,
    _: str = Depends(verify_internal_secret),
) -> ExamAccessRead:
    """For the exam service: is this an exam body, and may the student practise its exams."""
    from auth.services.billing import exam_access
    a = exam_access.check(session, student_id, exam_body_org_id)
    return ExamAccessRead(public=a.public, allowed=a.active, expires_at=a.expires_at)


class ExamBodyRef(BaseModel):
    id: UUID
    name: str


@router.get("/exam-bodies", response_model=list[ExamBodyRef])
def exam_bodies_internal(session: SessionDep, _: str = Depends(verify_internal_secret)) -> list[ExamBodyRef]:
    """For the exam service: exam bodies sharing questions now (public organisations)."""
    from auth.database.schema.organization.enums import OrganizationVisibility
    from auth.database.schema.organization.organization_db import OrganizationModel

    return [
        ExamBodyRef(id=o.id, name=o.name) for o in session.exec(
            select(OrganizationModel).where(OrganizationModel.visibility == OrganizationVisibility.PUBLIC)
            .order_by(col(OrganizationModel.name))
        ).all()
    ]


@router.get("/orgs/{org_id}/question-library", response_model=ExamStartsRead)
def org_question_library(
    org_id: UUID,
    session: SessionDep,
    _: str = Depends(verify_internal_secret),
) -> ExamStartsRead:
    """Whether the organisation may copy exam bodies' questions: free on a trial
    or a paid plan (whether or not limits are enforced). Exam bodies may too."""
    from auth.database.schema.organization.enums import OrganizationVisibility
    from auth.database.schema.organization.organization_db import OrganizationModel
    from auth.services.billing import org_billing

    org = session.get(OrganizationModel, org_id)
    if org is None:
        return ExamStartsRead(allowed=False, reason="Organisation not found.")
    if org.visibility == OrganizationVisibility.PUBLIC or org_billing.status(session, org).state in ("trial", "active"):
        return ExamStartsRead(allowed=True)
    return ExamStartsRead(
        allowed=False,
        reason="Questions from exam bodies come free with a plan. Your plan has ended: renew it under Billing to use them.",
    )


# ------------------------------------------------------------------ report cards


class CohortRef(BaseModel):
    id: UUID
    name: str
    academic_year: str | None = None
    status: str


@router.get("/orgs/{org_id}/cohorts", response_model=list[CohortRef])
def org_cohorts(org_id: UUID, session: SessionDep, _: str = Depends(verify_internal_secret)) -> list[CohortRef]:
    """The organisation's classes (any status), for report cards."""
    from auth.database.schema.cohort.cohort_db import CohortModel

    rows = session.exec(
        select(CohortModel).where(CohortModel.org_id == org_id).order_by(col(CohortModel.name))
    ).all()
    return [CohortRef(id=c.id, name=c.name, academic_year=c.academic_year, status=c.status.value) for c in rows]


class CohortMemberRef(BaseModel):
    student_id: UUID
    status: str
    joined_at: datetime
    ended_at: datetime | None = None


@router.get("/cohorts/{cohort_id}/members", response_model=list[CohortMemberRef])
def cohort_members(
    cohort_id: UUID, session: SessionDep, x_org_id: UUID = Header(...), _: str = Depends(verify_internal_secret),
) -> list[CohortMemberRef]:
    """Everyone who is or was in the class, so a past term's class list can be rebuilt."""
    from auth.database.schema.cohort.cohort_db import CohortMember

    rows = session.exec(
        select(CohortMember).where(CohortMember.cohort_id == cohort_id, CohortMember.org_id == x_org_id)
    ).all()
    return [
        CohortMemberRef(student_id=m.student_id, status=str(m.status), joined_at=m.created_at, ended_at=m.ended_at)
        for m in rows
    ]


@router.get("/staff/{user_id}/cohort_ids", response_model=list[UUID])
def staff_cohort_ids(
    user_id: UUID, session: SessionDep, x_org_id: UUID = Header(...), _: str = Depends(verify_internal_secret),
) -> list[UUID]:
    """Classes a staff member is assigned to (their "assigned" reach for report cards)."""
    from auth.database.schema.cohort.cohort_db import TeacherCohortAssignment

    return list(session.exec(
        select(TeacherCohortAssignment.cohort_id).where(
            TeacherCohortAssignment.teacher_id == user_id, TeacherCohortAssignment.org_id == x_org_id,
        )
    ).all())


# ------------------------------------------------------------------ transcript payments


class TranscriptCheckoutRequest(BaseModel):
    request_id: UUID
    user_id: UUID
    org_id: UUID
    amount: float = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)
    description: str = Field(max_length=200)
    redirect_url: str = Field(max_length=500)


class InternalCheckoutRead(BaseModel):
    reference: str
    checkout_url: str


@router.post("/payments/transcript-checkout", response_model=InternalCheckoutRead)
async def transcript_checkout(
    payload: TranscriptCheckoutRequest, session: SessionDep, _: str = Depends(verify_internal_secret),
) -> InternalCheckoutRead:
    """Start paying a transcript fee. Juwazi collects it and pays the school."""
    from decimal import Decimal

    from starlette.concurrency import run_in_threadpool

    from auth.database.schema.billing.billing_db import PaymentPurpose
    from auth.services.billing import payments
    from auth.utility.payment.providers.registry import active_provider

    user = await run_in_threadpool(session.get, UserModel, payload.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    email: str = user.email or f"{user.id}@students.juwazi.com"     # some students have no email
    name: str = f"{user.firstname} {user.lastname}".strip()
    payment, url = await payments.start_checkout(
        session, active_provider(),
        purpose=PaymentPurpose.TRANSCRIPT, user_id=user.id, org_id=payload.org_id,
        email=email, name=name, amount=Decimal(str(payload.amount)), currency=payload.currency,
        description=payload.description,
        details={"transcript_request_id": str(payload.request_id), "payee_org_id": str(payload.org_id)},
        redirect_url=payload.redirect_url,
    )
    return InternalCheckoutRead(reference=payment.reference, checkout_url=url)


class InternalPaymentRead(BaseModel):
    reference: str
    status: str
    amount: float
    currency: str
    user_id: UUID
    transcript_request_id: UUID | None = None
    paid_at: datetime | None = None


@router.post("/payments/{reference}/confirm", response_model=InternalPaymentRead)
async def confirm_payment_internal(
    reference: str, session: SessionDep, _: str = Depends(verify_internal_secret),
) -> InternalPaymentRead:
    """Check a payment with the provider (safe to repeat) and say where it stands."""
    from auth.services.billing import payments

    payment = await payments.confirm(session, reference)
    raw_id = (payment.details or {}).get("transcript_request_id")
    return InternalPaymentRead(
        reference=payment.reference, status=payment.status.value, amount=float(payment.amount),
        currency=payment.currency, user_id=payment.user_id,
        transcript_request_id=UUID(str(raw_id)) if raw_id else None, paid_at=payment.paid_at,
    )


# ------------------------------------------------------------------ matching uploaded spreadsheets


class StudentNumbersRequest(BaseModel):
    numbers: list[str] = Field(max_length=5000)


class StudentByNumber(BaseModel):
    number: str
    student_id: UUID
    name: str


@router.post("/orgs/{org_id}/students/by-number", response_model=list[StudentByNumber])
def students_by_number(
    org_id: UUID, payload: StudentNumbersRequest, session: SessionDep, _: str = Depends(verify_internal_secret),
) -> list[StudentByNumber]:
    """The organisation's students with these admission / candidate numbers
    (compared ignoring case and spaces at the ends)."""
    from sqlalchemy import func as sa_func

    wanted = {n.strip().lower() for n in payload.numbers if n and n.strip()}
    if not wanted:
        return []
    rows = session.exec(
        select(UserModel, OrgMembership)
        .join(OrgMembership, OrgMembership.user_id == UserModel.id)
        .where(
            OrgMembership.org_id == org_id, OrgMembership.role == UserRole.STUDENT,
            sa_func.lower(sa_func.trim(OrgMembership.institution_id)).in_(wanted),
        )
    ).all()
    return [
        StudentByNumber(
            number=(m.institution_id or "").strip(), student_id=u.id, name=f"{u.firstname} {u.lastname}".strip(),
        )
        for u, m in rows
    ]


# ------------------------------------------------------------ emails for other services

class OutgoingEmail(BaseModel):
    """To `email` when given (e.g. an institution receiving a transcript), else the user's login email."""
    user_id: UUID | None = None
    email: str | None = Field(default=None, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    subject: str = Field(min_length=1, max_length=200)
    html: str = Field(min_length=1, max_length=50_000)


class SendEmailsRequest(BaseModel):
    messages: list[OutgoingEmail] = Field(max_length=1000)


class SendEmailsRead(BaseModel):
    queued: int
    skipped: int      # no address (e.g. a student without an email)


EMAIL_CONCURRENCY: int = 5


async def _deliver(batch: list[tuple[str, str, str]]) -> None:
    """Send in the background, a few at a time; one failure doesn't stop the rest."""
    import asyncio
    import logging

    from auth.utility.email.email_service import EmailService

    log = logging.getLogger(__name__)
    gate = asyncio.Semaphore(EMAIL_CONCURRENCY)

    async def one(to: str, subject: str, html: str) -> None:
        async with gate:
            try:
                await EmailService._send_email(email_to=to, subject=subject, html=html)
            except Exception:
                log.warning("Couldn't send %r to %s", subject, EmailService.mask_email(to), exc_info=True)

    await asyncio.gather(*(one(to, subject, html) for to, subject, html in batch))


@router.post("/emails", response_model=SendEmailsRead)
async def send_emails(
    payload: SendEmailsRequest, session: SessionDep, background: BackgroundTasks,
    _: str = Depends(verify_internal_secret),
) -> SendEmailsRead:
    """Queue emails from the cbt service (certificates, badges, report cards, transcripts)."""
    from starlette.concurrency import run_in_threadpool

    ids: list[UUID] = list({m.user_id for m in payload.messages if m.user_id is not None and not m.email})

    def lookup() -> dict[UUID, str]:
        if not ids:
            return {}
        rows = session.exec(select(UserModel.id, UserModel.email).where(col(UserModel.id).in_(ids))).all()
        return {uid: email for uid, email in rows if email}

    emails: dict[UUID, str] = await run_in_threadpool(lookup)
    batch: list[tuple[str, str, str]] = []
    for m in payload.messages:
        to: str | None = m.email or (emails.get(m.user_id) if m.user_id else None)
        if to:
            batch.append((to, m.subject, m.html))
    if batch:
        background.add_task(_deliver, batch)
    return SendEmailsRead(queued=len(batch), skipped=len(payload.messages) - len(batch))
