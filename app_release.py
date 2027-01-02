"""맥·윈도우·안드로이드 앱의 새 버전을 올리고 내려받는다."""

import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

import db
from auth import rate_limit, require_admin, require_session_or_api_key
from common import env, now_iso

router = APIRouter()


APP_RELEASE_MAX_BYTES = 60 * 1024 * 1024
# 플랫폼별 (저장 확장자, 받을 때 파일 이름, 파일 형식)
APP_PLATFORMS = {
    "mac": ("zip", "AI-Office-Mac.zip", "application/zip"),
    "windows": ("exe", "AI-Office-Windows-Setup.exe", "application/octet-stream"),
    "android": ("apk", "AI-Office-Android.apk", "application/vnd.android.package-archive"),
}
AppPlatform = Literal["mac", "windows", "android"]


def _app_release_dir() -> Path:
    custom = env("APP_RELEASE_DIR")
    if custom:
        return Path(custom)
    base = getattr(db.store, "path", None)
    if base:
        return Path(base).resolve().parent / "app-releases"
    return Path("/tmp/ai-office-releases")


def _app_release_paths(platform: str) -> tuple[Path, Path]:
    ext = APP_PLATFORMS[platform][0]
    rel_dir = _app_release_dir()
    return rel_dir / f"{platform}-latest.json", rel_dir / f"{platform}-latest.{ext}"


def _read_app_release_meta(platform: str) -> Optional[dict]:
    meta_path, file_path = _app_release_paths(platform)
    if not meta_path.is_file() or not file_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") and data.get("sha256"):
            return data
    except Exception:
        return None
    return None


def _check_app_package(platform: str, raw: bytes) -> None:
    """다른 플랫폼의 파일이나 깨진 파일을 올리지 못하게 막는다."""
    if platform == "windows":
        if raw[:2] != b"MZ":
            raise HTTPException(status_code=422, detail="올바른 윈도우 설치 파일(.exe)이 아닙니다")
        return
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = zf.namelist()
    except zipfile.BadZipFile:
        raise HTTPException(status_code=422, detail="올바른 앱 파일이 아닙니다")
    if platform == "mac" and not any(n.endswith(".app/Contents/Info.plist") for n in names):
        raise HTTPException(status_code=422, detail="zip 안에 .app/Contents/Info.plist가 없습니다")
    if platform == "android" and not {"AndroidManifest.xml", "classes.dex"} <= set(names):
        raise HTTPException(status_code=422, detail="올바른 안드로이드 앱(.apk)이 아닙니다")


def _replace_file(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@router.post("/api/admin/app-release/{platform}", dependencies=[Depends(rate_limit), Depends(require_admin)])
async def admin_upload_app_release(
    platform: AppPlatform,
    file: UploadFile = File(...),
    version: str = Form(...),
    notes: str = Form(default=""),
):
    ver = version.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", ver):
        raise HTTPException(status_code=422, detail="버전 형식 오류 (영문·숫자·._- 최대 40자)")
    raw = await file.read()
    if not raw or len(raw) > APP_RELEASE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="앱 파일 크기가 비어 있거나 60MB를 초과했습니다")
    _check_app_package(platform, raw)

    meta_path, file_path = _app_release_paths(platform)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(file_path, raw)
    meta = {
        "version": ver,
        "notes": notes.strip()[:400],
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
        "filename": APP_PLATFORMS[platform][1],
        "updated_at": now_iso(),
    }
    _replace_file(meta_path, json.dumps(meta, ensure_ascii=False).encode("utf-8"))
    return {"ok": True, **meta, "download_path": f"/api/app/{platform}/download"}


@router.get("/api/app/{platform}/latest", dependencies=[Depends(rate_limit)])
def get_latest_app_release(platform: AppPlatform, _email: str = Depends(require_session_or_api_key)):
    meta = _read_app_release_meta(platform)
    if not meta:
        return {"available": False}
    return {"available": True, **meta, "download_path": f"/api/app/{platform}/download"}


@router.get("/api/app/{platform}/download", dependencies=[Depends(rate_limit)])
def download_latest_app_release(platform: AppPlatform, _email: str = Depends(require_session_or_api_key)):
    meta = _read_app_release_meta(platform)
    if not meta:
        raise HTTPException(status_code=404, detail="등록된 앱 최신판이 없습니다")
    _ext, filename, media_type = APP_PLATFORMS[platform]
    return Response(
        content=_app_release_paths(platform)[1].read_bytes(),
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-App-Version": str(meta["version"]),
            "X-App-SHA256": str(meta["sha256"]),
        },
    )
