from sqlalchemy import UniqueConstraint

from app.core.config import get_settings
from app.db.models import Photo


def test_photo_model_keeps_both_unique_constraints():
    names = {c.name for c in Photo.__table__.constraints if isinstance(c, UniqueConstraint)}
    assert {"uq_event_photo_hash", "uq_event_photo"} <= names


def test_login_reports_expiry(client):
    r = client.post("/api/admin/login", json={"email": "admin@test.com", "password": "testpassword123"})
    assert r.status_code == 200
    assert r.json()["expires_in"] == get_settings().admin_token_minutes * 60


def test_refresh_issues_working_token(client, admin_headers):
    r = client.post("/api/admin/refresh", headers=admin_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["expires_in"] > 0
    me = client.get("/api/admin/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200


def test_refresh_requires_valid_session(client):
    assert client.post("/api/admin/refresh").status_code == 401
    assert client.post("/api/admin/refresh", headers={"Authorization": "Bearer junk"}).status_code == 401


def test_refresh_rejected_after_password_change(client, admin_headers):
    r = client.post(
        "/api/admin/change-password",
        headers=admin_headers,
        json={"current_password": "testpassword123", "new_password": "newpassword456"},
    )
    assert r.status_code == 204
    assert client.post("/api/admin/refresh", headers=admin_headers).status_code == 401


def test_event_limit_per_account(client, admin_headers, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_events_per_account", 2)
    # The fixture already owns one event.
    ok = client.post("/api/admin/events", headers=admin_headers, json={"name": "İkinci"})
    assert ok.status_code == 201
    blocked = client.post("/api/admin/events", headers=admin_headers, json={"name": "Üçüncü"})
    assert blocked.status_code == 409
    assert "en fazla 2" in blocked.json()["detail"]
    token = ok.json()["private_token"]
    assert client.delete(f"/api/admin/events/{token}", headers=admin_headers).status_code == 204
    assert client.post("/api/admin/events", headers=admin_headers, json={"name": "Üçüncü"}).status_code == 201


def test_list_events_includes_memberships(client, admin_headers):
    r = client.get("/api/admin/events", headers=admin_headers)
    assert r.status_code == 200
    assert any(e["role"] == "owner" for e in r.json())


def test_guest_list_does_not_query_per_guest(client, admin_headers):
    from sqlalchemy import event as sa_event
    from app.db import database as db_module

    token = "event-a-token-123456789012345678901234"
    for i in range(15):
        r = client.post(
            f"/api/admin/events/{token}/guests",
            headers=admin_headers,
            json={"name": f"G{i}", "email": f"g{i}@example.com", "status": "pending"},
        )
        assert r.status_code == 201
    statements = []
    listener = lambda *args: statements.append(args[2])
    sa_event.listen(db_module.engine, "before_cursor_execute", listener)
    try:
        r = client.get(f"/api/admin/events/{token}/guests", headers=admin_headers)
    finally:
        sa_event.remove(db_module.engine, "before_cursor_execute", listener)
    assert r.status_code == 200 and len(r.json()) == 15
    device_queries = [s for s in statements if "guest_devices" in s]
    assert len(device_queries) <= 1, device_queries


def test_rsvp_confirmation_email_is_sent_after_response_and_failure_is_harmless(client, monkeypatch):
    import app.api.event_data as event_data

    sent = []
    monkeypatch.setattr(event_data, "send_email", lambda to, subject, body: sent.append(to))
    token = "event-a-token-123456789012345678901234"
    body = {"name": "Ayşe", "email": "ayse@example.com", "status": "attending", "people": 2}
    r = client.post(f"/api/events/{token}/rsvp", json=body)
    assert r.status_code == 200, r.text
    assert sent == ["ayse@example.com"]

    def boom(*args):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(event_data, "send_email", boom)
    r = client.post(f"/api/events/{token}/rsvp", json={**body, "email": "b@example.com"})
    assert r.status_code == 200
