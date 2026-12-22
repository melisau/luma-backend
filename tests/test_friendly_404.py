"""Missing pages show the branded 404 page to browsers; API clients still get JSON."""

from fastapi.testclient import TestClient


def client_with(monkeypatch, tmp_path, *, page=True, icon=True):
    import app.main as main

    if page:
        (tmp_path / "404.html").write_text("<!doctype html><title>Sayfa bulunamadı</title>", encoding="utf-8")
    if icon:
        (tmp_path / "assets" / "icons").mkdir(parents=True)
        (tmp_path / "assets" / "icons" / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    monkeypatch.setattr(main, "frontend_dir", tmp_path)
    return TestClient(main.app)


def test_browser_gets_branded_404(monkeypatch, tmp_path):
    response = client_with(monkeypatch, tmp_path).get(
        "/yok-boyle-sayfa", headers={"Accept": "text/html,application/xhtml+xml"}
    )
    assert response.status_code == 404
    assert "Sayfa bulunamadı" in response.text
    assert response.headers["content-type"].startswith("text/html")


def test_api_404_stays_json(monkeypatch, tmp_path):
    response = client_with(monkeypatch, tmp_path).get("/api/yok-boyle", headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_non_html_client_gets_json(monkeypatch, tmp_path):
    response = client_with(monkeypatch, tmp_path).get(
        "/yok-boyle-sayfa", headers={"Accept": "application/json"}
    )
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_without_page_falls_back_to_json(monkeypatch, tmp_path):
    response = client_with(monkeypatch, tmp_path, page=False).get("/yok", headers={"Accept": "text/html"})
    assert response.status_code == 404 and response.json() == {"detail": "Not Found"}


def test_other_http_errors_unchanged(monkeypatch, tmp_path):
    response = client_with(monkeypatch, tmp_path).post("/health", headers={"Accept": "text/html"})
    assert response.status_code == 405
    assert response.json() == {"detail": "Method Not Allowed"}


def test_favicon_ico_at_root(monkeypatch, tmp_path):
    client = client_with(monkeypatch, tmp_path)
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/x-icon"
    assert "max-age=604800" in response.headers["cache-control"]


def test_favicon_missing_is_404(monkeypatch, tmp_path):
    assert client_with(monkeypatch, tmp_path, icon=False).get("/favicon.ico").status_code == 404
