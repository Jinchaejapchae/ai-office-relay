from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main  # noqa: E402
import conversation  # noqa: E402
import db  # noqa: E402
import sessions  # noqa: E402
from sqlite_store import SQLiteStore  # noqa: E402


def _make_sqlite_client(tmp_path: Path, monkeypatch) -> tuple[TestClient, SQLiteStore]:
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-shared-key")
    monkeypatch.setenv("ROOM_API_KEYS", "alpha:alpha-key,beta:beta-key")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    monkeypatch.setenv("STATE_BACKEND", "sqlite")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    st = db.make_store()
    assert isinstance(st, SQLiteStore)
    monkeypatch.setattr(db, "store", st)
    return TestClient(main.app), st


def test_stage3_sqlite_wal_auto_migration_from_legacy_json(tmp_path: Path, monkeypatch) -> None:
    legacy = tmp_path / "state.json"
    legacy_payload = {
        "items": [
            {
                "id": "old-1",
                "seq": 1,
                "display_seq": 1,
                "message": "기존 대화 보존 테스트",
                "source": "web",
                "status": "done",
                "room": "alpha",
                "session_id": "default",
                "created_at": "2026-12-20T00:00:00+00:00",
            }
        ],
        "meetings": {},
        "next_seq": 2,
    }
    legacy.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")

    client, st = _make_sqlite_client(tmp_path, monkeypatch)
    # Backup of legacy JSON must exist with 0600 permissions
    bak = tmp_path / "state.json.pre-sqlite.bak"
    assert bak.is_file()
    assert oct(bak.stat().st_mode & 0o777) == "0o600"

    # SQLite DB must be in WAL mode with composite indexes
    conn = sqlite3.connect(str(tmp_path / "state.db"))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_items_room_sess_seq" in indexes
        assert "idx_items_room_sess_dseq" in indexes
    finally:
        conn.close()

    # Legacy item is readable via API and indexed query
    resp = client.get("/api/chat/feed?session_id=default", headers={"X-API-Key": "alpha-key"})
    assert resp.status_code == 200
    assert [i["id"] for i in resp.json()["items"]] == ["old-1"]
    queried = st.query_session_items("alpha", "default", limit=10)
    assert [i["id"] for i in queried] == ["old-1"]


def test_stage1_cursor_pagination_before_seq_and_after_seq_delta(tmp_path: Path, monkeypatch) -> None:
    client, st = _make_sqlite_client(tmp_path, monkeypatch)
    headers = {"X-API-Key": "alpha-key"}

    # Seed 12 messages in default session
    with st.lock:
        for idx in range(1, 13):
            st.state["items"].append(
                conversation.new_item(
                    message=f"메시지 #{idx}",
                    source="web",
                    status="done",
                    acked=True,
                    room="alpha",
                    session_id="default",
                )
            )
        st.save()

    # 1) Initial paginated load: limit=5 returns newest 5 (seq 8..12) + has_more=True
    p1 = client.get("/api/chat/feed?session_id=default&limit=5", headers=headers)
    assert p1.status_code == 200
    d1 = p1.json()
    assert d1["total_session_items"] == 12
    assert d1["has_more"] is True
    assert d1["delta"] is False
    assert [i["message"] for i in d1["items"]] == [f"메시지 #{k}" for k in range(8, 13)]
    oldest1 = d1["oldest_seq"]
    newest1 = d1["newest_seq"]

    # 2) Upward pagination: before_seq=oldest1 & limit=5 -> seq 3..7, has_more=True
    p2 = client.get(f"/api/chat/feed?session_id=default&before_seq={oldest1}&limit=5", headers=headers)
    d2 = p2.json()
    assert d2["has_more"] is True
    assert [i["message"] for i in d2["items"]] == [f"메시지 #{k}" for k in range(3, 8)]

    # 3) Final older page -> seq 1..2, has_more=False
    p3 = client.get(f"/api/chat/feed?session_id=default&before_seq={d2['oldest_seq']}&limit=5", headers=headers)
    d3 = p3.json()
    assert d3["has_more"] is False
    assert [i["message"] for i in d3["items"]] == ["메시지 #1", "메시지 #2"]

    # 4) Send new message (creates user item + pending agent item) -> after_seq delta returns ONLY new items
    send_res = client.post(
        "/api/chat/send",
        headers=headers,
        json={"message": "@Gemini 델타 테스트", "participants": ["gemini"], "mode": "free", "mention_only": True},
    )
    assert send_res.status_code == 200
    delta1 = client.get(f"/api/chat/feed?session_id=default&after_seq={newest1}", headers=headers).json()
    assert delta1["delta"] is True
    assert len(delta1["items"]) == 2  # user msg + pending gemini item
    pending_item = next(i for i in delta1["items"] if i["source"] == "gemini")
    mid_newest = delta1["newest_seq"]

    # 5) Worker replies to pending item -> touch_display bumps display_seq -> after_seq delta includes the completed reply
    rep = client.post(
        "/api/chat/reply",
        headers=headers,
        json={"id": pending_item["id"], "reply": "델타 응답 완료!"},
    )
    assert rep.status_code == 200
    delta2 = client.get(f"/api/chat/feed?session_id=default&after_seq={mid_newest}", headers=headers).json()
    assert delta2["delta"] is True
    assert any(i["id"] == pending_item["id"] and i["reply"] == "델타 응답 완료!" for i in delta2["items"])


def test_stage4_html_artifact_offload_compact_feed_and_room_isolation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HTML_ARTIFACT_OFFLOAD_BYTES", "200")
    client, _st = _make_sqlite_client(tmp_path, monkeypatch)
    alpha_h = {"X-API-Key": "alpha-key"}
    beta_h = {"X-API-Key": "beta-key"}

    send_res = client.post(
        "/api/chat/send",
        headers=alpha_h,
        json={"message": "@Gemini 대시보드 그려줘", "participants": ["gemini"], "mode": "free", "mention_only": True},
    )
    assert send_res.status_code == 200
    pend = client.get("/api/chat/pending?source=gemini", headers=alpha_h).json()["items"]
    assert len(pend) == 1

    big_html = "<!DOCTYPE html><html><body><h1>대시보드</h1>" + ("<p>데이터 행</p>" * 40) + "</body></html>"
    reply_md = f"요약입니다.\n\n```html:리포트.html\n{big_html}\n```"
    rep = client.post("/api/chat/reply", headers=alpha_h, json={"id": pend[0]["id"], "reply": reply_md})
    assert rep.status_code == 200

    # Default (legacy) feed keeps full reply intact
    full_feed = client.get("/api/chat/feed?session_id=default", headers=alpha_h).json()
    full_item = next(i for i in full_feed["items"] if i["id"] == pend[0]["id"])
    assert "<h1>대시보드</h1>" in full_item["reply"]
    assert len(full_item["offloaded_html"]) == 1
    art_id = full_item["offloaded_html"][0]["id"]

    # compact_html=1 replaces huge HTML body with lightweight placeholder
    compact_feed = client.get("/api/chat/feed?session_id=default&compact_html=1", headers=alpha_h).json()
    compact_item = next(i for i in compact_feed["items"] if i["id"] == pend[0]["id"])
    assert f"<!-- ai-office-html-artifact:{art_id} -->" in compact_item["reply"]
    assert len(compact_item["reply"]) < len(full_item["reply"]) // 3

    # Alpha room can lazy-fetch full HTML; Beta room gets 403 Forbidden
    ok_art = client.get(f"/api/chat/html-artifact/{art_id}", headers=alpha_h)
    assert ok_art.status_code == 200
    assert ok_art.json()["content"] == big_html
    assert "max-age=86400" in ok_art.headers.get("cache-control", "")

    deny_art = client.get(f"/api/chat/html-artifact/{art_id}", headers=beta_h)
    assert deny_art.status_code == 403


def test_stage4_session_auto_archive_and_manual_toggle(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SESSION_ARCHIVE_DAYS", "30")
    client, st = _make_sqlite_client(tmp_path, monkeypatch)
    headers = {"X-API-Key": "alpha-key"}

    created = client.post("/api/chat/sessions", headers=headers, json={"title": "오래된 세션"}).json()["session"]
    sid = created["id"]

    # Backdate session to 45 days ago -> auto-archived out of default sidebar
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    with st.lock:
        for s in sessions.ensure_room_sessions("alpha"):
            if s["id"] == sid:
                s["updated_at"] = old_ts
        st.save()

    feed_default = client.get("/api/chat/feed?session_id=default", headers=headers).json()
    assert feed_default["archived_sessions_count"] == 1
    assert all(s["id"] != sid for s in feed_default["sessions"])

    # include_archived=1 reveals archived session
    feed_all = client.get("/api/chat/feed?session_id=default&include_archived=1", headers=headers).json()
    arch_entry = next(s for s in feed_all["sessions"] if s["id"] == sid)
    assert arch_entry["archived"] is True

    # Manual unarchive restores it to active sidebar
    unarch = client.post("/api/chat/sessions/archive", headers=headers, json={"id": sid, "archived": False})
    assert unarch.status_code == 200
    assert unarch.json()["archived_sessions_count"] == 0
    assert any(s["id"] == sid for s in unarch.json()["sessions"])
