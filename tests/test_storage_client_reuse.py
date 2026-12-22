"""The S3 clients are built once and shared; building them on every request slowed guest pages."""

from app.core.config import get_settings
from app.services import storage


def _use_s3(monkeypatch, bucket="luma"):
    for key, value in {
        "STORAGE_BACKEND": "s3",
        "STORAGE_ENDPOINT": "http://127.0.0.1:9",
        "STORAGE_BUCKET": bucket,
        "STORAGE_ACCESS_KEY_ID": "key",
        "STORAGE_SECRET_ACCESS_KEY": "secret",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


def test_same_settings_share_one_client(monkeypatch):
    _use_s3(monkeypatch)
    try:
        first, second = storage.get_storage(), storage.get_storage()
        assert first is second
        assert isinstance(first, storage.S3CompatibleStorage)
    finally:
        get_settings.cache_clear()


def test_changed_settings_get_their_own_client(monkeypatch):
    _use_s3(monkeypatch, bucket="one")
    try:
        one = storage.get_storage()
        _use_s3(monkeypatch, bucket="two")
        two = storage.get_storage()
        assert one is not two and two.bucket == "two"
    finally:
        get_settings.cache_clear()


def test_local_storage_is_unchanged(client):
    assert isinstance(storage.get_storage(), storage.LocalPrivateStorage)
