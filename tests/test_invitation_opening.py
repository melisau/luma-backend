TOKEN = "event-a-token-123456789012345678901234"


def test_opening_style_persists(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    assert client.get(f"/api/events/{TOKEN}/invitation").json()["opening_style"] == "classic"
    response = client.patch(url, headers=admin_headers, json={"opening_style": "envelope"})
    assert response.status_code == 200
    assert client.get(f"/api/events/{TOKEN}/invitation").json()["opening_style"] == "envelope"
    client.patch(url, headers=admin_headers, json={"tagline": "Yeni"})
    assert client.get(f"/api/events/{TOKEN}/invitation").json()["opening_style"] == "envelope"
    assert client.patch(url, headers=admin_headers, json={"opening_style": "unknown"}).status_code == 422
    assert client.patch(url, headers=admin_headers, json={"opening_style": None}).status_code == 422
    assert client.patch(url, json={"opening_style": "classic"}).status_code == 401
    assert (
        client.patch(url, headers=admin_headers, json={"opening_style": "classic"}).json()["opening_style"]
        == "classic"
    )


def test_every_opening_theme_persists(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    for style in (
        "arch_doors",
        "satin_curtain",
        "postage_stamp",
        "event_badge",
        "birthday_cake",
        "fireworks",
        "princess_castle",
        "race_track",
        "forest_party",
        "gold_balloons",
        "new_year_party",
        "halloween_night",
        "space_trip",
        "baby_balloon",
        "travel",
        "disco_party",
        "concert_stage",
        "greeting_card",
    ):
        assert client.patch(url, headers=admin_headers, json={"opening_style": style}).status_code == 200
        assert client.get(f"/api/events/{TOKEN}/invitation").json()["opening_style"] == style


def test_ready_made_stickers_are_off_until_chosen(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    stored = client.patch(url, headers=admin_headers, json={"presentation": {"look": "orman"}}).json()
    assert stored["presentation"]["stickers"] == "none"
    chosen = {"presentation": {"look": "orman", "stickers": "look"}}
    assert client.patch(url, headers=admin_headers, json=chosen).status_code == 200
    assert client.get(f"/api/events/{TOKEN}/invitation").json()["presentation"]["stickers"] == "look"
    wrong = {"presentation": {"stickers": "all"}}
    assert client.patch(url, headers=admin_headers, json=wrong).status_code == 422


def test_birthday_age_and_car_are_kept(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    stored = client.patch(url, headers=admin_headers, json={"presentation": {"look": "yaris-mavi"}}).json()
    assert (stored["presentation"]["age"], stored["presentation"]["car"]) == (None, "racer")
    chosen = {"presentation": {"look": "yaris-mavi", "age": 7, "car": "jeep"}}
    assert client.patch(url, headers=admin_headers, json=chosen).status_code == 200
    public = client.get(f"/api/events/{TOKEN}/invitation").json()["presentation"]
    assert (public["age"], public["car"]) == (7, "jeep")
    for wrong in ({"age": 0}, {"age": 121}, {"car": "tank"}):
        assert client.patch(url, headers=admin_headers, json={"presentation": wrong}).status_code == 422


def test_new_kinds_of_event_and_the_trip_are_kept(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    for event_type in ("new_year", "halloween", "party", "concert", "travel", "greeting"):
        chosen = {"presentation": {"event_type": event_type}}
        assert client.patch(url, headers=admin_headers, json=chosen).status_code == 200
        public = client.get(f"/api/events/{TOKEN}/invitation").json()["presentation"]
        assert (public["event_type"], public["trip"]) == (event_type, "ship")
    for trip in ("ship", "bus", "seaside", "history", "winter"):
        chosen = {"presentation": {"event_type": "travel", "trip": trip}}
        assert client.patch(url, headers=admin_headers, json=chosen).status_code == 200
        assert client.get(f"/api/events/{TOKEN}/invitation").json()["presentation"]["trip"] == trip
    assert (
        client.patch(url, headers=admin_headers, json={"presentation": {"trip": "plane"}}).status_code == 422
    )


def test_envelope_appearance_persists_and_validates(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    appearance = {
        "envelope_color": "#345678",
        "seal_color": "#982345",
        "paper_color": "#fffaaa",
        "envelope_texture": "grain",
        "envelope_pattern": "botanical",
        "seal_motif": "monogram",
    }
    assert client.patch(url, headers=admin_headers, json=appearance).status_code == 200
    public = client.get(f"/api/events/{TOKEN}/invitation").json()
    for key, value in appearance.items():
        assert public[key] == value
    client.patch(url, headers=admin_headers, json={"tagline": "Updated"})
    assert client.get(f"/api/events/{TOKEN}/invitation").json()["envelope_color"] == "#345678"
    for invalid in [
        {"seal_color": "red"},
        {"envelope_texture": "invalid"},
        {"seal_motif": None},
        {"paper_color": "#fff;url(x)"},
        {"envelope_pattern": "invalid"},
    ]:
        assert client.patch(url, headers=admin_headers, json=invalid).status_code == 422


def test_reference_patterns_persist(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    for pattern in ("lace", "floral_cut", "embossed"):
        response = client.patch(url, headers=admin_headers, json={"envelope_pattern": pattern})
        assert response.status_code == 200
        assert client.get(f"/api/events/{TOKEN}/invitation").json()["envelope_pattern"] == pattern


def test_original_photographic_seal_persists(client, admin_headers):
    url = f"/api/admin/events/{TOKEN}/invitation"
    assert client.patch(url, headers=admin_headers, json={"seal_motif": "original"}).status_code == 200
    assert client.get(f"/api/events/{TOKEN}/invitation").json()["seal_motif"] == "original"
