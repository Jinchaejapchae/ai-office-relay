"""설치 가이드 PDF 다운로드 수.

로그인 없이 읽고 올릴 수 있는 공개 집계이며, 대화 상태와 같은 저장소에 보존된다.
"""

from fastapi import APIRouter, Depends

import db
from auth import rate_limit
from common import kst_day
from storage import _ensure_state

router = APIRouter()


def guide_download_stats() -> dict:
    downloads = db.store.state["guide_downloads"]
    days = downloads.get("days") or {}
    day = kst_day()
    return {"total": int(downloads.get("total") or 0),
            "today": int(days.get(day) or 0), "day": day}


@router.get("/api/public/guide-downloads")
def guide_downloads_get():
    """설치 가이드 다운로드 누적·오늘 수 (공개, 인증 없음)."""
    with db.store.lock:
        _ensure_state(db.store.state)
        return {"ok": True, **guide_download_stats()}


@router.post("/api/public/guide-downloads", dependencies=[Depends(rate_limit)])
def guide_downloads_hit():
    """다운로드 1회 집계. 누적과 KST 날짜별로 1씩 올린다."""
    with db.store.lock:
        _ensure_state(db.store.state)
        downloads = db.store.state["guide_downloads"]
        day = kst_day()
        days = downloads.setdefault("days", {})
        downloads["total"] = int(downloads.get("total") or 0) + 1
        days[day] = int(days.get(day) or 0) + 1
        if len(days) > 400:
            for old in sorted(days)[:-400]:
                days.pop(old, None)
        db.store.save()
        return {"ok": True, **guide_download_stats()}
