from sqlalchemy.exc import IntegrityError
import hashlib
import secrets

from fastapi import HTTPException, status
from sqlalchemy.orm import Session, selectinload

from app.db.models import (
    Contact,
    Event,
    Guest,
    GuestSource,
    GuestbookMessage,
    GuestStatus,
    MessageStatus,
    utc_now,
)
from app.schemas.guest import GuestCreateAdmin, GuestUpdateAdmin, RsvpSubmit
from app.schemas.invitation import InvitationUpdateAdmin
from app.services.activity_service import record_activity

STATUS_LABELS = {
    GuestStatus.ATTENDING.value: "Gelecek",
    GuestStatus.DECLINED.value: "Gelmeyecek",
    GuestStatus.PENDING.value: "Cevap bekleniyor",
}


def normalize_email(value: str) -> str:
    return value.strip().lower()


def get_event_or_404(db: Session, event_token: str) -> Event:
    event = db.query(Event).filter(Event.private_token == event_token).one_or_none()
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Etkinlik bulunamadı.")
    return event


def list_guests(db: Session, event: Event) -> list[Guest]:
    # device_count/opened_at read Guest.devices; load them in one query instead of one per guest.
    return (
        db.query(Guest)
        .options(selectinload(Guest.devices))
        .filter(Guest.event_id == event.id)
        .order_by(Guest.created_at.desc())
        .all()
    )


def create_guest_admin(db: Session, event: Event, payload: GuestCreateAdmin) -> Guest:
    email = normalize_email(payload.email)
    existing = db.query(Guest).filter(Guest.event_id == event.id, Guest.email == email).one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Bu e-posta zaten misafir listesinde."
        )
    guest = Guest(
        event_id=event.id,
        name=payload.name.strip(),
        email=email,
        status=payload.status,
        people=payload.people,
        dietary_requirements=payload.dietary_requirements,
        notes=payload.notes,
        group_name=payload.group_name,
        table_name=payload.table_name,
        phone=payload.phone or "",
        source=payload.source,
    )
    db.add(guest)
    db.commit()
    db.refresh(guest)
    record_activity(db, event, f"{guest.name} misafir listesine eklendi", "userplus")
    return guest


def update_guest_admin(db: Session, event: Event, guest_id: str, payload: GuestUpdateAdmin) -> Guest:
    guest = db.query(Guest).filter(Guest.id == guest_id, Guest.event_id == event.id).one_or_none()
    if not guest:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Misafir bulunamadı.")
    if payload.email is not None:
        email = normalize_email(payload.email)
        conflict = (
            db.query(Guest)
            .filter(Guest.event_id == event.id, Guest.email == email, Guest.id != guest.id)
            .one_or_none()
        )
        if conflict:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Bu e-posta zaten misafir listesinde."
            )
        guest.email = email
    if payload.name is not None:
        guest.name = payload.name.strip()
    if payload.status is not None:
        guest.status = payload.status
    if payload.people is not None:
        guest.people = payload.people
    if (
        payload.dietary_requirements is not None
        and payload.dietary_requirements != guest.dietary_requirements
    ):
        guest.dietary_requirements = payload.dietary_requirements
        # Planner-entered dietary info is the planner's responsibility (data controller); any earlier
        # guest consent covered only the text the guest wrote, so it no longer applies.
        guest.dietary_consent_at = None
    for field in ("notes", "group_name", "table_name", "phone"):
        if getattr(payload, field) is not None:
            setattr(guest, field, getattr(payload, field))
    db.commit()
    db.refresh(guest)
    return guest


def delete_guest_admin(db: Session, event: Event, guest_id: str) -> None:
    guest = db.query(Guest).filter(Guest.id == guest_id, Guest.event_id == event.id).one_or_none()
    if not guest:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Misafir bulunamadı.")
    db.delete(guest)
    db.commit()


def submit_rsvp(
    db: Session, event: Event, payload: RsvpSubmit, link_guest: Guest | None = None
) -> tuple[Guest, str, bool]:
    """link_guest: in personal-link mode, the guest whose device opened the invitation. Their own
    record is updated (the e-mail stays the invited one) and nobody else can be created."""
    if not event.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bu etkinlik artık aktif değil.")
    email = normalize_email(payload.email)
    guest = db.query(Guest).filter(Guest.event_id == event.id, Guest.email == email).one_or_none()
    edit_token = payload.edit_token
    if link_guest is not None:
        guest, edit_token = link_guest, ""
    elif (event.invite_mode or "open") == "personal":
        raise HTTPException(
            status_code=403,
            detail="Bu davetiye kişiye özeldir. Yanıtınızı size gönderilen kişisel bağlantıdan verin.",
        )
    elif guest:
        if (
            not edit_token
            or not guest.rsvp_token_hash
            or not secrets.compare_digest(
                guest.rsvp_token_hash, hashlib.sha256(edit_token.encode()).hexdigest()
            )
        ):
            raise HTTPException(
                status_code=403,
                detail="Bu yanıt için kişisel RSVP bağlantınızı kullanın veya etkinlik sahibinden yeni bağlantı isteyin.",
            )
    elif edit_token:
        raise HTTPException(
            status_code=403,
            detail="Kişisel bağlantı bu e-posta ile eşleşmiyor. Davet edilen e-posta adresini kullanın.",
        )
    else:
        edit_token = secrets.token_urlsafe(32)
    now = utc_now()
    created = guest is None
    # KVKK m.6: dietary info may reveal health or religious data, so it is stored only with the
    # guest's explicit consent. Without it the rest of the RSVP is still saved; an empty field
    # withdraws consent and removes the stored info.
    dietary = payload.dietary_requirements if payload.dietary_consent else ""
    dietary_consent_at = now if dietary else None
    dietary_dropped = bool(payload.dietary_requirements) and not payload.dietary_consent
    if guest:
        guest.name = payload.name.strip()
        guest.status = payload.status
        guest.people = payload.people
        guest.dietary_requirements = dietary
        guest.dietary_consent_at = dietary_consent_at
        guest.notes = payload.notes
        guest.responded_at = now
    else:
        guest = Guest(
            event_id=event.id,
            rsvp_token_hash=hashlib.sha256(edit_token.encode()).hexdigest(),
            name=payload.name.strip(),
            email=email,
            status=payload.status,
            people=payload.people,
            dietary_requirements=dietary,
            dietary_consent_at=dietary_consent_at,
            notes=payload.notes,
            source=GuestSource.EXTERNAL.value,
            responded_at=now,
        )
        db.add(guest)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Bu e-posta için yanıt kaydedilmiş. Kişisel bağlantınızı kullanın."
        ) from None
    db.refresh(guest)
    status_label = STATUS_LABELS.get(payload.status, payload.status)
    if created:
        text = f"{guest.name}, listede olmadan davet linkinden yanıt verdi"
    else:
        text = f"{guest.name} katılım durumunu “{status_label}” olarak güncelledi"
    record_activity(db, event, text, "check")
    return guest, edit_token, dietary_dropped


def list_messages(db: Session, event: Event, *, approved_only: bool = False) -> list[GuestbookMessage]:
    query = db.query(GuestbookMessage).filter(GuestbookMessage.event_id == event.id)
    if approved_only:
        query = query.filter(GuestbookMessage.status == MessageStatus.APPROVED.value)
    return query.order_by(GuestbookMessage.created_at.desc()).all()


def create_message(db: Session, event: Event, name: str, message: str) -> GuestbookMessage:
    from app.services.memory_retention import memories_expired

    db.refresh(event, with_for_update=True)
    if memories_expired(event):
        raise HTTPException(status_code=410, detail="Anı saklama süresi doldu.")
    if not event.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bu etkinlik artık aktif değil.")
    item = GuestbookMessage(
        event_id=event.id,
        name=name.strip(),
        message=message.strip(),
        status=MessageStatus.PENDING.value,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    record_activity(db, event, f"{item.name} anı defterine yazdı (onay bekliyor)", "book")
    return item


def update_message_admin(
    db: Session,
    event: Event,
    message_id: str,
    status: str,
) -> GuestbookMessage:
    allowed = {
        MessageStatus.PENDING.value,
        MessageStatus.APPROVED.value,
        MessageStatus.HIDDEN.value,
    }
    if status not in allowed:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Geçersiz mesaj durumu.")
    item = (
        db.query(GuestbookMessage)
        .filter(GuestbookMessage.id == message_id, GuestbookMessage.event_id == event.id)
        .one_or_none()
    )
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mesaj bulunamadı.")
    item.status = status
    db.commit()
    db.refresh(item)
    if status == MessageStatus.APPROVED.value:
        record_activity(db, event, f"{item.name} mesajı onaylandı", "book")
    return item


def delete_message_admin(db: Session, event: Event, message_id: str) -> None:
    item = (
        db.query(GuestbookMessage)
        .filter(GuestbookMessage.id == message_id, GuestbookMessage.event_id == event.id)
        .one_or_none()
    )
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mesaj bulunamadı.")
    db.delete(item)
    db.commit()


def invitation_to_public(
    event: Event,
    cover_url: str | None = None,
    music_url: str | None = None,
    memory_cover_url: str | None = None,
):
    from app.schemas.invitation import InvitationPublic

    return InvitationPublic(
        presentation={
            **(event.presentation or {}),
            "editor_saved": bool((event.presentation or {}).get("editor_saved", bool(event.presentation))),
        },
        visual_layers=[
            {**layer, "src": f"/api/events/{event.private_token}/visual-assets/{layer['id']}"}
            for layer in (event.visual_layers or [])
        ],
        name=event.name,
        slug=event.slug,
        event_date=event.event_date,
        venue=event.venue or "",
        city=event.city or "",
        tagline=event.tagline or "",
        story_title=event.story_title or "",
        story_text=event.story_text or "",
        guest_note=event.guest_note or "",
        signature_text=event.signature_text or "",
        memory_title=event.memory_title or "",
        memory_text=event.memory_text or "",
        language=event.language,
        design_theme=event.design_theme,
        palette=event.palette or {},
        memory_cover_url=memory_cover_url,
        opening_style=event.opening_style,
        address=event.address,
        transport_notes=event.transport_notes,
        contact_info=event.contact_info,
        schedule=event.schedule,
        envelope_color=event.envelope_color,
        seal_color=event.seal_color,
        ribbon_color=event.ribbon_color,
        paper_color=event.paper_color,
        envelope_texture=event.envelope_texture,
        envelope_pattern=event.envelope_pattern,
        seal_motif=event.seal_motif,
        cover_url=cover_url,
        music_url=music_url,
        music_filename=event.music_filename,
    )


def update_invitation_admin(db: Session, event: Event, payload: InvitationUpdateAdmin) -> Event:
    data = payload.model_dump(exclude_unset=True)
    removed_assets = []
    if "visual_layers" in data:
        ids = [layer["id"] for layer in data["visual_layers"]]
        if len(ids) != len(set(ids)) or any(asset_id not in (event.visual_assets or []) for asset_id in ids):
            raise HTTPException(
                status_code=400, detail="Görsel katmanları bu etkinliğe ait olmalı ve tekrarlanmamalı."
            )
        removed_assets = [asset_id for asset_id in (event.visual_assets or []) if asset_id not in ids]
        event.visual_assets = ids
    text_fields = {
        "venue",
        "city",
        "tagline",
        "story_title",
        "story_text",
        "guest_note",
        "signature_text",
        "memory_title",
        "memory_text",
    }
    for key, value in data.items():
        if key in text_fields and isinstance(value, str):
            setattr(event, key, value.strip())
        elif key == "name" and isinstance(value, str):
            event.name = value.strip()
        else:
            setattr(event, key, value)
    db.commit()
    db.refresh(event)
    if removed_assets:
        from app.services.storage import get_storage

        for asset_id in removed_assets:
            try:
                get_storage().delete(f"events/{event.id}/visual-assets/{asset_id}.webp")
            except Exception:
                pass
    return event


def list_contacts(db: Session, admin_id: str) -> list[Contact]:
    return db.query(Contact).filter(Contact.admin_id == admin_id).order_by(Contact.created_at.desc()).all()


def create_contact(db: Session, admin_id: str, name: str, email: str) -> Contact:
    normalized = normalize_email(email)
    existing = (
        db.query(Contact).filter(Contact.admin_id == admin_id, Contact.email == normalized).one_or_none()
    )
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Bu e-posta rehberde zaten kayıtlı.")
    contact = Contact(admin_id=admin_id, name=name.strip(), email=normalized)
    db.add(contact)
    db.commit()
    db.refresh(contact)
    return contact


def delete_contact(db: Session, admin_id: str, contact_id: str) -> None:
    contact = db.query(Contact).filter(Contact.id == contact_id, Contact.admin_id == admin_id).one_or_none()
    if not contact:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kişi bulunamadı.")
    db.delete(contact)
    db.commit()
