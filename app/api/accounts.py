"""Owner accounts: sign-up, sign-in, session refresh, profile, data export, deletion, password and e-mail links."""

import logging

import hashlib
import secrets
from datetime import timedelta
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import create_admin_token, hash_password, verify_password
from app.db.database import get_db
from app.db.models import AccountToken, AdminUser, Event, EventMember
from app.schemas.admin import AdminProfile, AdminProfileUpdate
from app.schemas.photo import (
    AdminChangePasswordRequest,
    AdminDeleteAccountRequest,
    AdminLoginRequest,
    AdminLoginResponse,
    AdminRegisterRequest,
    EmailRequest,
    AccountTokenConfirm,
    PasswordResetConfirm,
)
from app.services.email_service import send_email
from app.services.event_service import (
    delete_event_admin,
)
from app.services.rate_limit import (
    enforce_login_rate_limit,
    enforce_register_rate_limit,
)

from app.api.deps import get_current_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["accounts"])


def _account_token(db: Session, admin: AdminUser, purpose: str, minutes: int) -> str:
    raw = secrets.token_urlsafe(32)
    db.add(
        AccountToken(
            admin_id=admin.id,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            purpose=purpose,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=minutes),
        )
    )
    db.commit()
    return raw


def _app_url() -> str:
    return f"{(get_settings().public_base_url or 'http://localhost:5500').rstrip('/')}/app.html"


def _frontend_link(kind: str, token: str) -> str:
    # app.html handles these links; the landing page (/) does not load that code.
    return f"{_app_url()}?{kind}_token={token}"


def _consume_token(db: Session, raw: str, purpose: str, *, lock: bool = False) -> AccountToken:
    query = db.query(AccountToken).filter(
        AccountToken.token_hash == hashlib.sha256(raw.encode()).hexdigest(),
        AccountToken.purpose == purpose,
        AccountToken.used_at.is_(None),
    )
    if lock:
        query = query.with_for_update()
    item = query.one_or_none()
    if not item:
        raise HTTPException(status_code=400, detail="Bağlantı geçersiz veya daha önce kullanılmış.")
    expiry = item.expires_at if item.expires_at.tzinfo else item.expires_at.replace(tzinfo=timezone.utc)
    if expiry < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Bağlantının süresi dolmuş.")
    return item


REGISTER_CHECK_EMAIL = "E-posta adresinize bir bağlantı gönderdik. Bağlantıya tıklayıp adresinizi doğruladıktan sonra giriş yapabilirsiniz."


@router.post("/admin/register", response_model=AdminLoginResponse, status_code=status.HTTP_201_CREATED)
def admin_register(payload: AdminRegisterRequest, request: Request, db: Session = Depends(get_db)):
    """Creates an owner account.

    When e-mail verification is required (production), the answer is the same 202 whether or not
    the address already has an account, so the form does not reveal who is a member: a new
    account gets a verification link, an existing one an e-mail saying it already exists.
    Elsewhere (development, tests) the new account is logged in at once, as before.
    """
    client_ip = request.client.host if request.client else "unknown"
    enforce_login_rate_limit(client_ip)
    enforce_register_rate_limit(client_ip)
    if not payload.accept_terms:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Kayıt için Kullanım Koşulları'nı kabul etmeniz gerekir.",
        )
    email = payload.email.strip().lower()
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Geçerli bir e-posta adresi girin."
        )
    private = get_settings().email_verification_required
    # Hash before the lookup so both branches take about the same time.
    password_hash = hash_password(payload.password)
    existing = db.query(AdminUser).filter(AdminUser.email == email).one_or_none()
    if existing:
        if not private:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Bu e-posta adresi zaten kayıtlı."
            )
        try:
            send_email(
                existing.email,
                "Liora: bu e-posta ile zaten hesabınız var",
                "Biri (muhtemelen siz) bu e-posta adresiyle Liora'da yeni hesap açmayı denedi. "
                f"Hesabınız zaten var; giriş yapabilirsiniz: {_app_url()}\n"
                'Şifrenizi hatırlamıyorsanız giriş ekranındaki "Şifremi unuttum" bağlantısını kullanın. '
                "Bu isteği siz yapmadıysanız bu e-postayı yok sayabilirsiniz.",
            )
        except Exception:
            logger.exception("Existing-account email failed")
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"status": "check_email", "detail": REGISTER_CHECK_EMAIL},
        )
    display_name = (
        payload.display_name.strip() if payload.display_name and payload.display_name.strip() else None
    )
    admin = AdminUser(
        email=email,
        password_hash=password_hash,
        display_name=display_name,
        terms_accepted_at=datetime.now(timezone.utc),
        terms_version=get_settings().terms_version,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    raw = _account_token(db, admin, "verify", 24 * 60)
    try:
        send_email(
            admin.email,
            "Liora e-posta doğrulama",
            f"E-posta adresinizi doğrulayın: {_frontend_link('verify', raw)}",
        )
    except Exception:
        logger.exception("Verification email failed")
    if private:
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"status": "check_email", "detail": REGISTER_CHECK_EMAIL},
        )
    return AdminLoginResponse(
        access_token=create_admin_token(admin.id, admin.token_version),
        expires_in=get_settings().admin_token_minutes * 60,
        email=admin.email,
        display_name=admin.display_name,
    )


@router.post("/admin/login", response_model=AdminLoginResponse)
def admin_login(payload: AdminLoginRequest, request: Request, db: Session = Depends(get_db)):
    client_ip = request.client.host if request.client else "unknown"
    enforce_login_rate_limit(client_ip)
    admin = db.query(AdminUser).filter(AdminUser.email == payload.email.lower()).one_or_none()
    if not admin or not verify_password(payload.password, admin.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Geçersiz kimlik bilgileri.")
    if get_settings().email_verification_required and admin.email_verified_at is None:
        # Only reached with the right password, so it reveals nothing to a stranger.
        raw = _account_token(db, admin, "verify", 24 * 60)
        try:
            send_email(
                admin.email,
                "Liora e-posta doğrulama",
                f"E-posta adresinizi doğrulayın: {_frontend_link('verify', raw)}",
            )
        except Exception:
            logger.exception("Verification email failed")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Giriş için önce e-posta adresinizi doğrulayın. Yeni bir doğrulama bağlantısı gönderdik.",
        )
    return AdminLoginResponse(
        access_token=create_admin_token(admin.id, admin.token_version),
        expires_in=get_settings().admin_token_minutes * 60,
        email=admin.email,
        display_name=admin.display_name,
    )


@router.post("/admin/refresh", response_model=AdminLoginResponse)
def admin_refresh(admin: AdminUser = Depends(get_current_admin)):
    """Issues a fresh admin token for a still-valid session (B6: no silent 30-minute logout).

    Only a valid, unexpired token with the current token_version can be renewed, so a password
    change or logout-everywhere (token_version bump) still ends every session.
    """
    return AdminLoginResponse(
        access_token=create_admin_token(admin.id, admin.token_version),
        expires_in=get_settings().admin_token_minutes * 60,
        email=admin.email,
        display_name=admin.display_name,
    )


@router.get("/admin/me", response_model=AdminProfile)
def admin_me(admin: AdminUser = Depends(get_current_admin)):
    return AdminProfile.model_validate(admin)


@router.patch("/admin/me", response_model=AdminProfile)
def admin_update_me(
    payload: AdminProfileUpdate,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    if "display_name" in payload.model_dump(exclude_unset=True):
        name = payload.display_name
        admin.display_name = name.strip() if name and name.strip() else None
    db.commit()
    db.refresh(admin)
    return AdminProfile.model_validate(admin)


@router.get("/admin/me/export")
def admin_export_me(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)):
    """Download everything stored about this account as JSON (KVKK m.11)."""
    import json

    from app.services.account_export import export_account

    body = json.dumps(export_account(db, admin), ensure_ascii=False, indent=2)
    filename = f"luma-event-verilerim-{datetime.now(timezone.utc):%Y%m%d}.json"
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.delete("/admin/me", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_me(
    payload: AdminDeleteAccountRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    """Delete the account and everything it owns (KVKK m.11 / m.7). Cannot be undone."""
    enforce_login_rate_limit(request.client.host if request.client else "unknown")
    if not verify_password(payload.password, admin.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Şifre hatalı.")

    admin_id, email = admin.id, admin.email
    # Owned events go through the normal delete so their photos, cover and music files are removed too.
    for event in db.query(Event).filter(Event.admin_id == admin_id).all():
        delete_event_admin(db, event)
    db.query(EventMember).filter(EventMember.admin_id == admin_id).delete(synchronize_session=False)
    db.query(AccountToken).filter(AccountToken.admin_id == admin_id).delete(synchronize_session=False)
    db.delete(db.get(AdminUser, admin_id))  # contacts go with it (cascade)
    db.commit()
    logger.info("Admin account deleted id=%s", admin_id)

    try:
        send_email(
            email,
            "Liora hesabınız silindi",
            "Liora hesabınız ve hesabınıza ait etkinlikler, misafir listeleri, fotoğraflar ve mesajlar silindi.\n\n"
            "Bu işlemi siz yapmadıysanız kvkk@melisauyar.com adresine yazın.",
        )
    except Exception:
        logger.exception("Account deletion email failed")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/admin/change-password", status_code=status.HTTP_204_NO_CONTENT)
def admin_change_password(
    payload: AdminChangePasswordRequest,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    if not verify_password(payload.current_password, admin.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Mevcut şifre hatalı.")
    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Yeni şifre mevcut şifreden farklı olmalı.",
        )
    admin.password_hash = hash_password(payload.new_password)
    admin.token_version += 1
    db.commit()


@router.post("/admin/password-reset/request", status_code=202)
def request_password_reset(payload: EmailRequest, request: Request, db: Session = Depends(get_db)):
    enforce_login_rate_limit(request.client.host if request.client else "unknown")
    admin = db.query(AdminUser).filter(AdminUser.email == payload.email.strip().lower()).one_or_none()
    if admin:
        raw = _account_token(db, admin, "reset", 30)
        try:
            send_email(
                admin.email,
                "Liora parola sıfırlama",
                f"Parolanızı 30 dakika içinde sıfırlayın: {_frontend_link('reset', raw)}",
            )
        except Exception:
            logger.exception("Password reset email failed")
    return {"detail": "Hesap varsa parola sıfırlama bağlantısı gönderildi."}


@router.post("/admin/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetConfirm, db: Session = Depends(get_db)):
    item = _consume_token(db, payload.token, "reset", lock=True)
    item.admin.password_hash = hash_password(payload.new_password)
    item.admin.token_version += 1
    item.used_at = datetime.now(timezone.utc)
    db.commit()
    return {"detail": "Parola güncellendi."}


@router.post("/admin/email-verification/request", status_code=202)
def request_email_verification(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)):
    raw = _account_token(db, admin, "verify", 24 * 60)
    try:
        send_email(
            admin.email,
            "Liora e-posta doğrulama",
            f"E-posta adresinizi doğrulayın: {_frontend_link('verify', raw)}",
        )
    except Exception:
        logger.exception("Verification email failed")
    return {"detail": "Doğrulama bağlantısı gönderildi."}


@router.post("/admin/email-verification/confirm")
def confirm_email_verification(payload: AccountTokenConfirm, db: Session = Depends(get_db)):
    item = _consume_token(db, payload.token, "verify")
    item.admin.email_verified_at = datetime.now(timezone.utc)
    item.used_at = datetime.now(timezone.utc)
    db.commit()
    return {"detail": "E-posta doğrulandı."}
