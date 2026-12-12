import logging
import threading
import time

import anyio
from starlette.concurrency import run_in_threadpool
import hashlib
import secrets
from datetime import timedelta
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_settings
from app.core.security import create_admin_token, hash_password, verify_password
from app.db.database import get_db
from app.db.models import AccountToken, AdminUser, Event, EventMember
from app.schemas.admin import AdminProfile, AdminProfileUpdate
from app.schemas.event import EventAdmin, EventCreateAdmin, EventUpdateAdmin
from app.schemas.photo import (
    AdminChangePasswordRequest,
    AdminDeleteAccountRequest,
    AdminLoginRequest,
    AdminLoginResponse,
    AdminRegisterRequest,
    PhotoAdmin,
    PhotoPublic,
    PhotoUpdateAdmin,
    PhotoUploadResponse,
    SignedPhotoResponse,
    EmailRequest, AccountTokenConfirm, PasswordResetConfirm,
)
from app.services.email_service import send_email
from app.services.event_service import (
    create_event_admin,
    delete_event_admin,
    event_to_admin,
    get_admin_event_or_404,
    update_event_admin,
)
from app.services.photo_service import PhotoService
from app.services.rate_limit import (
    enforce_login_rate_limit,
    enforce_register_rate_limit,
    enforce_upload_rate_limit,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["photos"])

def _account_token(db: Session, admin: AdminUser, purpose: str, minutes: int) -> str:
    raw=secrets.token_urlsafe(32)
    db.add(AccountToken(admin_id=admin.id,token_hash=hashlib.sha256(raw.encode()).hexdigest(),purpose=purpose,expires_at=datetime.now(timezone.utc)+timedelta(minutes=minutes)))
    db.commit();return raw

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
    if not item: raise HTTPException(status_code=400,detail="Bağlantı geçersiz veya daha önce kullanılmış.")
    expiry=item.expires_at if item.expires_at.tzinfo else item.expires_at.replace(tzinfo=timezone.utc)
    if expiry<datetime.now(timezone.utc): raise HTTPException(status_code=400,detail="Bağlantının süresi dolmuş.")
    return item


def get_photo_service() -> PhotoService:
    return PhotoService()


def get_event_by_token(db: Session, event_token: str) -> Event:
    event = db.query(Event).filter(Event.private_token == event_token).one_or_none()
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Etkinlik bulunamadı.")
    if not event.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bu etkinlik artık aktif değil.")
    if event.publish_at:
        publish_at = event.publish_at if event.publish_at.tzinfo else event.publish_at.replace(tzinfo=timezone.utc)
        if publish_at > datetime.now(timezone.utc):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bu davetiye henüz yayında değil.")
    return event


def photo_public(photo, event_token: str, *, admin: bool = False) -> PhotoPublic | PhotoAdmin:
    settings = get_settings()
    base = f"/api/photos/{photo.id}"
    token_query = f"?access={event_token}" if not admin else ""
    thumb = f"{base}/thumbnail{token_query}"
    original = f"{base}{token_query}"
    if admin:
        return PhotoAdmin(
            id=photo.id,
            created_at=photo.created_at,
            original_filename=photo.original_filename,
            mime_type=photo.mime_type,
            size=photo.size,
            width=photo.width,
            height=photo.height,
            uploader_name=photo.uploader_name,
            caption=photo.caption,
            status=photo.status,
            favorite=photo.favorite,
            thumbnail_url=thumb,
            original_url=original,
        )
    return PhotoPublic(
        id=photo.id,
        created_at=photo.created_at,
        thumbnail_url=thumb,
        uploader_name=photo.uploader_name,
    )


def _resolve_admin(authorization: str | None, db: Session) -> AdminUser:
    from app.core.security import decode_admin_token

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Yönetici oturumu gerekli.")
    token = authorization.removeprefix("Bearer ").strip()
    claims = decode_admin_token(token)
    if not claims:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Yönetici oturumu geçersiz.")
    admin_id, token_version = claims
    admin = db.query(AdminUser).filter(AdminUser.id == admin_id).one_or_none()
    if not admin or admin.token_version != token_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Yönetici oturumu geçersiz.")
    return admin


def get_current_admin(
    authorization: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
) -> AdminUser:
    return _resolve_admin(authorization, db)


@router.get("/events/{event_token}/photos", response_model=list[PhotoPublic])
def list_event_photos(
    event_token: str,
    db: Session = Depends(get_db),
    photos: PhotoService = Depends(get_photo_service),
):
    event = get_event_by_token(db, event_token)
    items = photos.list_photos_for_guest(db, event)
    return [photo_public(item, event_token) for item in items]


# Photo processing is CPU work (decode, rotate, resize, re-encode). It runs in a worker thread so
# the rest of the site keeps answering, and at most PHOTO_PROCESSING_CONCURRENCY photos are in work
# at once on the shared server. Requests waiting for a slot wait on the event loop, not in a thread:
# a waiting thread would hold one of the threadpool tokens that every other page needs (measured:
# invitation p95 10 s during a 300-photo burst). No slot in time: 503 + Retry-After, the uploader retries.
_processing_slots = threading.BoundedSemaphore(max(1, get_settings().photo_processing_concurrency))


async def _take_processing_slot(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while not _processing_slots.acquire(blocking=False):
        if time.monotonic() >= deadline:
            return False
        await anyio.sleep(0.05)
    return True


@router.post("/events/{event_token}/photos", response_model=PhotoUploadResponse)
async def upload_event_photos(
    request: Request,
    event_token: str,
    uploader_name: Annotated[str, Form()],
    caption: Annotated[str, Form()] = "",
    files: Annotated[list[UploadFile], File()] = ...,
    db: Session = Depends(get_db),
    photos: PhotoService = Depends(get_photo_service),
):
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="En az bir dosya gerekli.")

    # The access check already used this request's session. Give its connection back to the pool
    # right away (a quick rollback, done here so it does not queue for a worker thread while holding
    # the connection): otherwise 150 waiting guests exhaust the pool and every page times out. The
    # session reconnects by itself when the upload runs.
    db.close()
    # Personal links: count per guest, so 300 guests on one venue Wi-Fi do not share one IP budget.
    guest_id = getattr(request.state, "luma_guest_id", None)
    client_key = f"guest:{guest_id}" if guest_id else (request.client.host if request.client else "unknown")
    await run_in_threadpool(enforce_upload_rate_limit, client_key, event_token)

    if not await _take_processing_slot(get_settings().photo_processing_wait_seconds):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Şu anda çok sayıda fotoğraf işleniyor. Birkaç saniye sonra yeniden deneyin.",
                            headers={"Retry-After": "5"})
    try:
        saved = await run_in_threadpool(photos.upload_photos, db, event_token, files, uploader_name, caption)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Photo upload failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Fotoğraf yüklenirken bir hata oluştu. Lütfen tekrar deneyin.",
        ) from None
    finally:
        _processing_slots.release()

    return PhotoUploadResponse(uploaded=[photo_public(item, event_token) for item in saved], duplicates_skipped=len(files)-len(saved))



@router.get("/photos/{photo_id}")
def get_photo(
    photo_id: str,
    request: Request,
    access: str | None = None,
    x_event_token: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
    photos: PhotoService = Depends(get_photo_service),
):
    photo = None
    if authorization and authorization.startswith("Bearer "):
        admin = _resolve_admin(authorization, db)
        photo = photos.get_photo_admin(db, photo_id, admin.id, write=False)
    else:
        token = x_event_token or access
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Erişim reddedildi.")
        photo = photos.get_photo_for_event(db, photo_id, token, request)
    signed = photos.signed_access_url(photo, thumbnail=False) if authorization and authorization.startswith("Bearer ") else None
    if signed:
        return SignedPhotoResponse(url=signed, expires_in=get_settings().signed_url_expiry_seconds)

    data, content_type = photos.stream_photo(photo, thumbnail=False)
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex, nofollow, noimageindex",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/photos/{photo_id}/thumbnail")
def get_photo_thumbnail(
    photo_id: str,
    request: Request,
    access: str | None = None,
    x_event_token: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
    photos: PhotoService = Depends(get_photo_service),
):
    photo = None
    if authorization and authorization.startswith("Bearer "):
        admin = _resolve_admin(authorization, db)
        photo = photos.get_photo_admin(db, photo_id, admin.id, write=False)
    else:
        token = x_event_token or access
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Erişim reddedildi.")
        photo = photos.get_photo_for_event(db, photo_id, token, request)
    signed = photos.signed_access_url(photo, thumbnail=True) if authorization and authorization.startswith("Bearer ") else None
    if signed:
        return SignedPhotoResponse(url=signed, expires_in=get_settings().signed_url_expiry_seconds)

    data, content_type = photos.stream_photo(photo, thumbnail=True)
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex, nofollow, noimageindex",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


REGISTER_CHECK_EMAIL = (
    "E-posta adresinize bir bağlantı gönderdik. Bağlantıya tıklayıp adresinizi doğruladıktan sonra giriş yapabilirsiniz."
)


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
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="Kayıt için Kullanım Koşulları'nı kabul etmeniz gerekir.")
    email = payload.email.strip().lower()
    if not email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Geçerli bir e-posta adresi girin.")
    private = get_settings().email_verification_required
    # Hash before the lookup so both branches take about the same time.
    password_hash = hash_password(payload.password)
    existing = db.query(AdminUser).filter(AdminUser.email == email).one_or_none()
    if existing:
        if not private:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Bu e-posta adresi zaten kayıtlı.")
        try:
            send_email(existing.email, "Luma: bu e-posta ile zaten hesabınız var",
                       "Biri (muhtemelen siz) bu e-posta adresiyle Luma'da yeni hesap açmayı denedi. "
                       f"Hesabınız zaten var; giriş yapabilirsiniz: {_app_url()}\n"
                       "Şifrenizi hatırlamıyorsanız giriş ekranındaki \"Şifremi unuttum\" bağlantısını kullanın. "
                       "Bu isteği siz yapmadıysanız bu e-postayı yok sayabilirsiniz.")
        except Exception:
            logger.exception("Existing-account email failed")
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"status": "check_email", "detail": REGISTER_CHECK_EMAIL})
    display_name = payload.display_name.strip() if payload.display_name and payload.display_name.strip() else None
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
    raw=_account_token(db,admin,"verify",24*60)
    try: send_email(admin.email,"Luma e-posta doğrulama",f"E-posta adresinizi doğrulayın: {_frontend_link('verify',raw)}")
    except Exception: logger.exception("Verification email failed")
    if private:
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"status": "check_email", "detail": REGISTER_CHECK_EMAIL})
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
        try: send_email(admin.email, "Luma e-posta doğrulama", f"E-posta adresinizi doğrulayın: {_frontend_link('verify', raw)}")
        except Exception: logger.exception("Verification email failed")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Giriş için önce e-posta adresinizi doğrulayın. Yeni bir doğrulama bağlantısı gönderdik.")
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
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "private, no-store"},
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
            "Luma Event hesabınız silindi",
            "Luma Event hesabınız ve hesabınıza ait etkinlikler, misafir listeleri, fotoğraflar ve mesajlar silindi.\n\n"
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


@router.get("/admin/events", response_model=list[EventAdmin])
def admin_list_events(
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    owned = (
        db.query(Event)
        .filter(Event.admin_id == admin.id)
        .all()
    )
    memberships = (
        db.query(EventMember)
        .options(joinedload(EventMember.event))
        .filter(EventMember.admin_id == admin.id)
        .all()
    )
    result = [event_to_admin(event, "owner") for event in owned]
    result.extend(event_to_admin(member.event, member.role) for member in memberships)
    return sorted(result, key=lambda item: item.created_at, reverse=True)

@router.post("/admin/password-reset/request", status_code=202)
def request_password_reset(payload: EmailRequest, request: Request, db: Session=Depends(get_db)):
    enforce_login_rate_limit(request.client.host if request.client else "unknown")
    admin=db.query(AdminUser).filter(AdminUser.email==payload.email.strip().lower()).one_or_none()
    if admin:
        raw=_account_token(db,admin,"reset",30)
        try: send_email(admin.email,"Luma parola sıfırlama",f"Parolanızı 30 dakika içinde sıfırlayın: {_frontend_link('reset',raw)}")
        except Exception: logger.exception("Password reset email failed")
    return {"detail":"Hesap varsa parola sıfırlama bağlantısı gönderildi."}

@router.post("/admin/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetConfirm, db: Session=Depends(get_db)):
    item = _consume_token(db, payload.token, "reset", lock=True)
    item.admin.password_hash = hash_password(payload.new_password)
    item.admin.token_version += 1
    item.used_at = datetime.now(timezone.utc)
    db.commit()
    return {"detail": "Parola güncellendi."}

@router.post("/admin/email-verification/request", status_code=202)
def request_email_verification(db: Session=Depends(get_db), admin: AdminUser=Depends(get_current_admin)):
    raw=_account_token(db,admin,"verify",24*60)
    try: send_email(admin.email,"Luma e-posta doğrulama",f"E-posta adresinizi doğrulayın: {_frontend_link('verify',raw)}")
    except Exception: logger.exception("Verification email failed")
    return {"detail":"Doğrulama bağlantısı gönderildi."}

@router.post("/admin/email-verification/confirm")
def confirm_email_verification(payload: AccountTokenConfirm, db: Session=Depends(get_db)):
    item=_consume_token(db,payload.token,"verify");item.admin.email_verified_at=datetime.now(timezone.utc);item.used_at=datetime.now(timezone.utc);db.commit();return {"detail":"E-posta doğrulandı."}


@router.post("/admin/events", response_model=EventAdmin, status_code=status.HTTP_201_CREATED)
def admin_create_event(
    payload: EventCreateAdmin,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    limit = get_settings().max_events_per_account
    owned_count = db.query(Event.id).filter(Event.admin_id == admin.id).count()
    if owned_count >= limit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Bir hesapta en fazla {limit} etkinlik olabilir. Yeni etkinlik için eskilerden birini silin.",
        )
    event = create_event_admin(db, payload, admin.id)
    return event_to_admin(event)


@router.patch("/admin/events/{event_token}", response_model=EventAdmin)
def admin_update_event(
    event_token: str,
    payload: EventUpdateAdmin,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    event = get_admin_event_or_404(db, event_token, admin.id)
    event = update_event_admin(db, event, payload)
    return event_to_admin(event)


@router.delete("/admin/events/{event_token}", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_event(
    event_token: str,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
):
    event = get_admin_event_or_404(db, event_token, admin.id, owner=True)
    delete_event_admin(db, event)


@router.get("/admin/events/{event_token}/photos", response_model=list[PhotoAdmin])
def admin_list_photos(
    event_token: str,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
    photos: PhotoService = Depends(get_photo_service),
):
    event = get_admin_event_or_404(db, event_token, admin.id, write=False)
    items = photos.list_photos_for_event_admin(db, event.id)
    return [photo_public(item, event_token, admin=True) for item in items]


@router.delete("/admin/photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_photo(
    photo_id: str,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
    photos: PhotoService = Depends(get_photo_service),
):
    photos.delete_photo_admin(db, photo_id, admin.id)


@router.patch("/admin/photos/{photo_id}", response_model=PhotoAdmin)
def admin_update_photo(
    photo_id: str,
    payload: PhotoUpdateAdmin,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
    photos: PhotoService = Depends(get_photo_service),
):
    photo = photos.update_photo_admin(
        db,
        photo_id,
        admin_id=admin.id,
        favorite=payload.favorite,
        status_value=payload.status,
    )
    event = db.query(Event).filter(Event.id == photo.event_id).one()
    return photo_public(photo, event.private_token, admin=True)


@router.get("/admin/events/{event_token}/album.zip")
def download_album(event_token: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin), photos: PhotoService = Depends(get_photo_service)):
    import tempfile
    import zipfile
    from fastapi.responses import StreamingResponse
    from starlette.background import BackgroundTask
    event = get_admin_event_or_404(db, event_token, admin.id)
    items = photos.list_photos_for_event_admin(db, event.id)
    if not items:
        raise HTTPException(status_code=404, detail="İndirilecek fotoğraf yok.")
    limit = 200 * 1024 * 1024
    if sum(photo.size for photo in items) > limit:
        raise HTTPException(status_code=413, detail="Albüm 200 MB sınırını aşıyor. Fotoğrafları tek tek indirin.")
    archive = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode='w+b')
    try:
        total = 0
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED) as bundle:
            for photo in items:
                data, mime = photos.stream_photo(photo)
                total += len(data)
                if total > limit:
                    raise HTTPException(status_code=413, detail="Albüm 200 MB sınırını aşıyor.")
                extension = {'image/jpeg':'.jpg','image/png':'.png','image/webp':'.webp'}.get(mime,'.bin')
                bundle.writestr(f'{photo.id}{extension}', data)
        archive.seek(0)
    except HTTPException:
        archive.close()
        raise
    except Exception:
        archive.close()
        logger.exception('Album export failed')
        raise HTTPException(status_code=503, detail="Albümün bazı dosyalarına erişilemiyor. Lütfen tekrar deneyin.") from None
    def chunks():
        try:
            while chunk := archive.read(64 * 1024):
                yield chunk
        finally:
            archive.close()
    return StreamingResponse(chunks(), media_type='application/zip', headers={'Content-Disposition':'attachment; filename="luma-album.zip"','Cache-Control':'private, no-store'}, background=BackgroundTask(archive.close))
