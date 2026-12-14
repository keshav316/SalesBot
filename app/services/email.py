import hashlib
import secrets

import httpx

from app.config import get_settings


settings = get_settings()


def generate_otp_code() -> str:
    """Generate a cryptographically random 6-digit numeric OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(email: str, purpose: str, code: str) -> str:
    raw = f"{settings.TOKEN_HASH_PEPPER}:{email.lower()}:{purpose}:{code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def send_otp_email(to_email: str, code: str, purpose: str = "login") -> tuple[bool, str | None]:
    """Send a sleek monochrome OTP verification email using the Resend API."""
    if not settings.RESEND_API_KEY:
        return False, "RESEND_API_KEY is not configured."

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

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "from": settings.RESEND_FROM_EMAIL,
                "to": [to_email],
                "subject": subject,
                "html": html,
            },
        )
        if resp.status_code >= 400:
            return False, f"Resend API error ({resp.status_code}): {resp.text}"
        return True, None
