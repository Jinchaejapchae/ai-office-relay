"""Tests for Oracle-hosted Mac app OTA release upload, check, and authenticated download."""

from __future__ import annotations

import hashlib
import io
import sys
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402


def _make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-admin-key-123456")
    monkeypatch.setenv("ALLOWED_EMAILS", "lee@gmail.com")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("APP_RELEASE_DIR", str(tmp_path / "releases"))
    db.store.path = tmp_path / "state.json"
    db.store.state = storage._ensure_state({})
    return TestClient(main.app)


def _make_fake_app_zip(version: str = "2026.12.27-1") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AI 비서실.app/Contents/Info.plist", f"<plist>{version}</plist>")
        zf.writestr("AI 비서실.app/Contents/MacOS/AI 비서실", b"FAKEBIN")
    return buf.getvalue()


def test_mac_release_upload_latest_download_and_auth(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    # Create a family room so we can test logged-in family access
    r_room = client.post("/api/admin/rooms", json={"owner_email": "wife@gmail.com"}, headers=admin_hdr)
    assert r_room.status_code == 200
    owner_hdr = {"X-API-Key": r_room.json()["owner_api_key"]}
    fam_tok = auth.make_session_token("wife@gmail.com")
    fam_hdr = {"Authorization": f"Bearer {fam_tok}"}

    # Unauthenticated cannot check or download
    assert client.get("/api/app/mac/latest").status_code == 401
    assert client.get("/api/app/mac/download").status_code == 401

    # Before upload -> available: False
    r0 = client.get("/api/app/mac/latest", headers=owner_hdr)
    assert r0.status_code == 200
    assert r0.json()["available"] is False

    # Non-admin cannot upload
    zip_bytes = _make_fake_app_zip("2026.12.27-1")
    r_forbid = client.post(
        "/api/admin/app-release/mac",
        data={"version": "2026.12.27-1", "notes": "업데이트"},
        files={"file": ("AI-Office-Mac.zip", io.BytesIO(zip_bytes), "application/zip")},
        headers=fam_hdr,
    )
    assert r_forbid.status_code == 403

    # Invalid zip rejected
    r_bad = client.post(
        "/api/admin/app-release/mac",
        data={"version": "2026.12.27-1", "notes": "bad"},
        files={"file": ("bad.zip", io.BytesIO(b"NOT_A_ZIP"), "application/zip")},
        headers=admin_hdr,
    )
    assert r_bad.status_code == 422

    # Admin upload succeeds
    r_up = client.post(
        "/api/admin/app-release/mac",
        data={"version": "2026.12.27-1", "notes": "원버튼 자동 업데이트 추가"},
        files={"file": ("AI-Office-Mac.zip", io.BytesIO(zip_bytes), "application/zip")},
        headers=admin_hdr,
    )
    assert r_up.status_code == 200, r_up.text
    meta = r_up.json()
    expected_sha = hashlib.sha256(zip_bytes).hexdigest()
    assert meta["ok"] is True
    assert meta["version"] == "2026.12.27-1"
    assert meta["sha256"] == expected_sha

    # Both owner key (native app) and Google session (web app) can check & download
    for hdr in (owner_hdr, fam_hdr):
        r_lat = client.get("/api/app/mac/latest", headers=hdr)
        assert r_lat.status_code == 200
        j = r_lat.json()
        assert j["available"] is True
        assert j["version"] == "2026.12.27-1"
        assert j["notes"] == "원버튼 자동 업데이트 추가"
        assert j["sha256"] == expected_sha
        assert j["download_path"] == "/api/app/mac/download"

        r_dl = client.get("/api/app/mac/download", headers=hdr)
        assert r_dl.status_code == 200
        assert r_dl.content == zip_bytes


def test_windows_and_android_releases_are_separate_and_checked(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    hdr = {"X-API-Key": "test-admin-key-123456"}
    apk = io.BytesIO()
    with zipfile.ZipFile(apk, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"x")
        zf.writestr("classes.dex", b"dex")
    files = {"windows": b"MZ" + b"\0" * 64, "android": apk.getvalue(), "mac": _make_fake_app_zip()}

    def upload(platform, raw):
        return client.post(f"/api/admin/app-release/{platform}", data={"version": "1.0"},
                           files={"file": ("f", io.BytesIO(raw))}, headers=hdr)

    for platform in files:
        for other, raw in files.items():
            if other != platform:
                assert upload(platform, raw).status_code == 422, (platform, other)
    assert client.get("/api/app/windows/latest", headers=hdr).json() == {"available": False}
    assert client.get("/api/app/windows/download", headers=hdr).status_code == 404

    for platform, raw in files.items():
        assert upload(platform, raw).status_code == 200
    for platform, raw in files.items():
        assert client.get(f"/api/app/{platform}/download").status_code == 401
        latest = client.get(f"/api/app/{platform}/latest", headers=hdr).json()
        assert latest["sha256"] == hashlib.sha256(raw).hexdigest()
        got = client.get(latest["download_path"], headers=hdr)
        assert got.content == raw
        assert latest["filename"] in got.headers["content-disposition"]

    assert upload("linux", b"MZ").status_code == 422
    assert client.get("/api/app/..%2Fmac/latest", headers=hdr).status_code in (404, 422)
