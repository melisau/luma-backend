def test_api_schema_builds(client):
    # /docs reads /openapi.json; an upload parameter defaulting to ... made it fail with 500.
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert "/api/events/{event_token}/photos" in response.json()["paths"]
