"""Photos: guest uploads and photo files, owner moderation and the album download."""

import logging
import threading
import time

import anyio
from starlette.concurrency import run_in_threadpool
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.database import get_db
from app.db.models import AdminUser, Event
from app.schemas.photo import (
    PhotoAdmin,
    PhotoPublic,
    PhotoUpdateAdmin,
    PhotoUploadResponse,
    SignedPhotoResponse,
)
from app.services.event_service import (
    get_admin_event_or_404,
)
from app.services.photo_service import PhotoService
from app.services.rate_limit import (
    enforce_upload_rate_limit,
)

from app.api.deps import get_current_admin, get_event_by_token, get_photo_service, photo_public, resolve_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["photos"])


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
    files: Annotated[list[UploadFile], File()],
    caption: Annotated[str, Form()] = "",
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
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Şu anda çok sayıda fotoğraf işleniyor. Birkaç saniye sonra yeniden deneyin.",
            headers={"Retry-After": "5"},
        )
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

    return PhotoUploadResponse(
        uploaded=[photo_public(item, event_token) for item in saved],
        duplicates_skipped=len(files) - len(saved),
    )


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
        admin = resolve_admin(authorization, db)
        photo = photos.get_photo_admin(db, photo_id, admin.id, write=False)
    else:
        token = x_event_token or access
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Erişim reddedildi.")
        photo = photos.get_photo_for_event(db, photo_id, token, request)
    signed = (
        photos.signed_access_url(photo, thumbnail=False)
        if authorization and authorization.startswith("Bearer ")
        else None
    )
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
        admin = resolve_admin(authorization, db)
        photo = photos.get_photo_admin(db, photo_id, admin.id, write=False)
    else:
        token = x_event_token or access
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Erişim reddedildi.")
        photo = photos.get_photo_for_event(db, photo_id, token, request)
    signed = (
        photos.signed_access_url(photo, thumbnail=True)
        if authorization and authorization.startswith("Bearer ")
        else None
    )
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
def download_album(
    event_token: str,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
    photos: PhotoService = Depends(get_photo_service),
):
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
        raise HTTPException(
            status_code=413, detail="Albüm 200 MB sınırını aşıyor. Fotoğrafları tek tek indirin."
        )
    archive = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        total = 0
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
            for photo in items:
                data, mime = photos.stream_photo(photo)
                total += len(data)
                if total > limit:
                    raise HTTPException(status_code=413, detail="Albüm 200 MB sınırını aşıyor.")
                extension = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(
                    mime, ".bin"
                )
                bundle.writestr(f"{photo.id}{extension}", data)
        archive.seek(0)
    except HTTPException:
        archive.close()
        raise
    except Exception:
        archive.close()
        logger.exception("Album export failed")
        raise HTTPException(
            status_code=503, detail="Albümün bazı dosyalarına erişilemiyor. Lütfen tekrar deneyin."
        ) from None

    def chunks():
        try:
            while chunk := archive.read(64 * 1024):
                yield chunk
        finally:
            archive.close()

    return StreamingResponse(
        chunks(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="luma-album.zip"',
            "Cache-Control": "private, no-store",
        },
        background=BackgroundTask(archive.close),
    )
