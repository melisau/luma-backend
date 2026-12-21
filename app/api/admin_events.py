"""Owner event management: list, create, update and delete events."""
import logging


from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_settings
from app.db.database import get_db
from app.db.models import AdminUser, Event, EventMember
from app.schemas.event import EventAdmin, EventCreateAdmin, EventUpdateAdmin
from app.services.event_service import (
    create_event_admin,
    delete_event_admin,
    event_to_admin,
    get_admin_event_or_404,
    update_event_admin,
)

from app.api.deps import get_current_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["events"])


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
