"""Shared request dependencies: the signed-in owner, the event behind a guest link, photo responses."""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import AdminUser, Event
from app.schemas.photo import (
    PhotoAdmin,
    PhotoPublic,
)
from app.services.photo_service import PhotoService


def get_photo_service() -> PhotoService:
    return PhotoService()


def get_event_by_token(db: Session, event_token: str) -> Event:
    event = db.query(Event).filter(Event.private_token == event_token).one_or_none()
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Etkinlik bulunamadı.")
    if not event.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bu etkinlik artık aktif değil.")
    if event.publish_at:
        publish_at = (
            event.publish_at if event.publish_at.tzinfo else event.publish_at.replace(tzinfo=timezone.utc)
        )
        if publish_at > datetime.now(timezone.utc):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Bu davetiye henüz yayında değil."
            )
    return event


def photo_public(photo, event_token: str, *, admin: bool = False) -> PhotoPublic | PhotoAdmin:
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


def resolve_admin(authorization: str | None, db: Session) -> AdminUser:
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
    return resolve_admin(authorization, db)
