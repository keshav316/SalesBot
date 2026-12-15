import hashlib
import logging
import secrets

import httpx

from app.config import get_settings


settings = get_settings()
logger = logging.getLogger("salesforge")


def generate_otp_code() -> str:
    """Generate a cryptographically random 6-digit numeric OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(email: str, purpose: str, code: str) -> str:
    raw = f"{settings.TOKEN_HASH_PEPPER}:{email.lower()}:{purpose}:{code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def _send_email(to_email: str, subject: str, html: str) -> tuple[bool, str | None]:
    """Deliver one transactional email through the Brevo API."""
    if not settings.BREVO_API_KEY:
        return False, "BREVO_API_KEY is not configured."
    if not settings.BREVO_FROM_EMAIL:
        return False, "BREVO_FROM_EMAIL is not configured."

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": settings.BREVO_API_KEY.strip()},
                json={
                    "sender": {
                        "name": settings.BREVO_FROM_NAME,
                        "email": settings.BREVO_FROM_EMAIL.strip(),
                    },
                    "to": [{"email": to_email}],
                    "subject": subject,
                    "htmlContent": html,
                },
            )
    except httpx.HTTPError as exc:
        return False, f"Could not reach Brevo: {exc}"
    if resp.status_code >= 400:
        # Keep provider details (which can include server IPs) in the logs only.
        logger.error("Brevo API error (%s): %s", resp.status_code, resp.text)
        return False, "Failed to send the verification email. Please try again later."
    return True, None


async def send_otp_email(to_email: str, code: str, purpose: str = "login") -> tuple[bool, str | None]:
    """Send a sleek monochrome OTP verification email using the Brevo API."""
    action_label = "Verify your account" if purpose == "register" else "Sign in to SalesForge AI"
    subject = f"{code} — {action_label}"
    html = f"""
    <div style="background:#09090b;color:#fafafa;font-family:Inter,system-ui,sans-serif;padding:40px 24px;">
      <div style="max-width:480px;margin:0 auto;background:#111113;border:1px solid #27272a;border-radius:16px;padding:32px;">
        <div style="font-size:18px;font-weight:700;letter-spacing:-0.02em;color:#ffffff;margin-bottom:8px;">
          {settings.APP_NAME}
        </div>
        <p style="font-size:14px;color:#a1a1aa;margin:0 0 24px;">
          Use the 6-digit verification code below to {action_label.lower()}. This code expires in 10 minutes.
        </p>
        <div style="background:#000000;border:1px solid #3f3f46;border-radius:12px;padding:18px;text-align:center;font-family:monospace;font-size:32px;font-weight:700;letter-spacing:0.28em;color:#ffffff;">
          {code}
        </div>
        <p style="font-size:12px;color:#71717a;margin:24px 0 0;">
          If you did not request this code, you can safely ignore this email.
        </p>
      </div>
    </div>
    """

    return await _send_email(to_email, subject, html)


def _layout(body: str) -> str:
    return f"""
    <div style="background:#09090b;color:#fafafa;font-family:Inter,system-ui,sans-serif;padding:40px 24px;">
      <div style="max-width:480px;margin:0 auto;background:#111113;border:1px solid #27272a;border-radius:16px;padding:32px;">
        <div style="font-size:18px;font-weight:700;color:#ffffff;margin-bottom:16px;">{settings.APP_NAME}</div>
        {body}
      </div>
    </div>
    """


async def send_password_reset_email(to_email: str, link: str, minutes: int) -> tuple[bool, str | None]:
    body = f"""
        <p style="font-size:14px;color:#a1a1aa;">We received a request to reset your password.
          This link works once and expires in {minutes} minutes.</p>
        <p style="margin:24px 0;"><a href="{link}" style="background:#ffffff;color:#000000;padding:12px 20px;border-radius:10px;font-size:14px;font-weight:600;text-decoration:none;">Reset password</a></p>
        <p style="font-size:12px;color:#71717a;word-break:break-all;">Or paste this address into your browser:<br>{link}</p>
        <p style="font-size:12px;color:#71717a;">If you did not ask for this, ignore this email. Your password stays the same.</p>
    """
    return await _send_email(to_email, f"Reset your {settings.APP_NAME} password", _layout(body))


async def send_password_changed_email(to_email: str) -> tuple[bool, str | None]:
    body = """
        <p style="font-size:14px;color:#a1a1aa;">Your password was just changed.</p>
        <p style="font-size:12px;color:#71717a;">If this was not you, reset your password now and review your API tokens.</p>
    """
    return await _send_email(to_email, f"Your {settings.APP_NAME} password was changed", _layout(body))
