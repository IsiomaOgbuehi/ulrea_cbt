"""
Emails to candidates and to people they send documents to. The auth service
holds the addresses and sends them: a message with only a user_id goes to that
user's login email; one with `email` goes there (an institution receiving a
transcript). Sending never fails the action that triggered it.
"""
from dataclasses import dataclass
from html import escape
from uuid import UUID

from cbt_service.clients.auth_client import AuthClient
from cbt_service.core.redis import redis_client as redis_module
from cbt_service.core.settings import settings


@dataclass(frozen=True)
class Email:
    subject: str
    html: str
    user_id: UUID | None = None
    email: str | None = None

    def payload(self) -> dict[str, str | None]:
        return {
            "user_id": str(self.user_id) if self.user_id else None,
            "email": self.email, "subject": self.subject, "html": self.html,
        }


def app_link(path: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}{path}"


def _layout(org: str, heading: str, body: str, button: tuple[str, str] | None = None, footer: str = "") -> str:
    btn: str = ""
    if button:
        label, href = button
        btn = (
            f'<p style="text-align:center;margin:28px 0"><a href="{escape(href, quote=True)}" '
            'style="background:#1f4fd8;color:#fff;padding:12px 22px;border-radius:8px;'
            f'text-decoration:none;font-weight:600">{escape(label)}</a></p>'
        )
    return (
        '<html><body style="font-family:Arial,sans-serif;color:#222;line-height:1.6">'
        '<div style="max-width:600px;margin:0 auto;padding:24px;border:1px solid #e5e5e5;border-radius:12px">'
        f'<p style="font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:#666;margin:0">{escape(org)}</p>'
        f'<h2 style="margin:6px 0 16px;color:#111">{escape(heading)}</h2>'
        f"{body}{btn}{footer}"
        '<hr style="border:none;border-top:1px solid #eee;margin:24px 0">'
        '<p style="font-size:12px;color:#888;text-align:center">Sent by Juwazi for '
        f"{escape(org)}. This is an automated message; please don't reply.</p>"
        "</div></body></html>"
    )


def _code_box(label: str, value: str) -> str:
    return (
        f'<p style="margin:4px 0;color:#555">{escape(label)}</p>'
        '<p style="font-family:monospace;font-size:20px;font-weight:700;letter-spacing:.12em;'
        f'background:#f4f4f4;padding:8px 14px;border-radius:6px;display:inline-block;margin:0 0 12px">{escape(value)}</p>'
    )


def p(text: str) -> str:
    return f"<p>{escape(text)}</p>"


# ------------------------------------------------------------ builders

def certificate_issued(student_id: UUID, name: str, org: str, title: str, what: str, code: str) -> Email:
    return Email(
        user_id=student_id, subject=f"Your certificate from {org}",
        html=_layout(
            org, title,
            p(f"Congratulations, {name or 'there'}! {org} has issued you a certificate for {what}.")
            + _code_box("Certificate ID", code)
            + p("You can view, print or share it from your account. Anyone can check it is genuine with the ID or the link below."),
            ("View certificate", app_link(f"/verify/certificate/{code}")),
        ),
    )


def badge_awarded(student_id: UUID, name: str, org: str, badge: str, description: str, code: str) -> Email:
    return Email(
        user_id=student_id, subject=f"You've earned a badge: {badge}",
        html=_layout(
            org, badge,
            p(f"Well done, {name or 'there'}! You've earned the “{badge}” badge from {org}.")
            + (p(description) if description else "")
            + _code_box("Badge ID", code),
            ("See your badges", app_link("/app/my-certificates?tab=badges")),
        ),
    )


def report_card_published(student_id: UUID, name: str, org: str, term: str, code: str, access_code: str | None) -> Email:
    return Email(
        user_id=student_id, subject=f"Your {term} report card is ready",
        html=_layout(
            org, f"{term} report card",
            p(f"Hello {name or 'there'}, {org} has published your report card for {term}.")
            + _code_box("Report card ID", code)
            + (_code_box("Access code (needed to see grades on the verify page)", access_code) if access_code else ""),
            ("View report card", app_link("/app/my-report-cards")),
        ),
    )


def transcript_to_recipient(
    *, student_id: UUID, email: str | None, recipient: str | None, holder: str, org: str, code: str,
    access_code: str | None, years: str, reissued: bool = False,
) -> Email:
    """To the institution named on the request, or the student (email=None: their login email)."""
    intro: str = (
        f"{org} has issued a{' corrected' if reissued else 'n'} official transcript for {holder} ({years})"
        + (f", addressed to {recipient}." if recipient else ".")
    )
    return Email(
        user_id=student_id, email=email,
        subject=f"{'Corrected transcript' if reissued else 'Transcript'}: {holder}, {org}",
        html=_layout(
            org, "Official transcript",
            p(intro)
            + _code_box("Transcript ID", code)
            + (_code_box("Access code", access_code) if access_code else "")
            + p("Open the link and enter the access code to see the full transcript. Juwazi shows it exactly as issued, so you can rely on it."),
            ("Open transcript", app_link(f"/verify/transcript/{code}")),
        ),
    )


def transcript_update(student_id: UUID, name: str, org: str, heading: str, message: str) -> Email:
    return Email(
        user_id=student_id, subject=f"{heading} · {org}",
        html=_layout(org, heading, p(f"Hello {name or 'there'},") + p(message), ("My transcripts", app_link("/app/my-transcripts"))),
    )


# ------------------------------------------------------------ sending

async def send(emails: list[Email]) -> int:
    """Queue them; returns how many had an address. Never raises."""
    if not emails:
        return 0
    try:
        return await AuthClient(redis_module.redis_client).send_emails([e.payload() for e in emails])
    except Exception:
        return 0
