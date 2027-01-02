from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main  # noqa: E402
import a2a  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402


def _setup_relay(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-shared-key")
    monkeypatch.setenv("ROOM_API_KEYS", "alpha:alpha-key,beta:beta-key")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    db.store.path = tmp_path / "state.json"
    db.store.state = {"items": [], "meetings": {}}
    storage._ensure_state(db.store.state)
    db.store.save()
    return TestClient(main.app)


def test_a2a_agent_card_public_discovery_and_no_secrets(tmp_path: Path, monkeypatch) -> None:
    client = _setup_relay(tmp_path, monkeypatch)
    for path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
        resp = client.get(path)
        assert resp.status_code == 200
        card = resp.json()
        assert card["name"] == "AI Office Multi-Agent Relay"
        assert card["url"].endswith("/a2a")
        assert card["capabilities"]["streaming"] is False  # /a2a has no message/stream
        assert any(s["id"] == "grounded-doc-extract" for s in card["skills"])
        dumped = json.dumps(card)
        assert "test-shared-key" not in dumped
        assert "alpha-key" not in dumped
        assert "beta-key" not in dumped


def test_a2a_requires_api_key(tmp_path: Path, monkeypatch) -> None:
    client = _setup_relay(tmp_path, monkeypatch)
    resp = client.post("/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "agent/getCard"})
    assert resp.status_code == 401


def test_a2a_message_send_worker_reply_tasks_get_and_cancel(tmp_path: Path, monkeypatch) -> None:
    client = _setup_relay(tmp_path, monkeypatch)
    headers = {"X-API-Key": "alpha-key"}

    # 1) agent/getCard
    card_res = client.post(
        "/a2a",
        headers=headers,
        json={"jsonrpc": "2.0", "id": "c1", "method": "agent/getCard"},
    )
    assert card_res.status_code == 200
    assert card_res.json()["result"]["protocolVersion"] == a2a.A2A_PROTOCOL_VERSION

    # 2) message/send targeted to gemini
    send_res = client.post(
        "/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "m1",
            "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "A2A 테스트 요청입니다"}],
                },
                "metadata": {"target": "gemini"},
            },
        },
    )
    assert send_res.status_code == 200
    task = send_res.json()["result"]
    task_id = task["id"]
    assert task["status"]["state"] == "submitted"
    assert task["metadata"]["room"] == "alpha"

    # 3) Cross-room isolation check (beta key must NOT read or cancel alpha's task)
    cross_get = client.post(
        "/a2a",
        headers={"X-API-Key": "beta-key"},
        json={"jsonrpc": "2.0", "id": "x1", "method": "tasks/get", "params": {"id": task_id}},
    )
    assert cross_get.status_code == 200
    assert cross_get.json()["error"]["code"] == -32003

    cross_cancel = client.post(
        "/a2a",
        headers={"X-API-Key": "beta-key"},
        json={"jsonrpc": "2.0", "id": "x2", "method": "tasks/cancel", "params": {"id": task_id}},
    )
    assert cross_cancel.status_code == 200
    assert cross_cancel.json()["error"]["code"] == -32003

    # 4) Worker fetches pending item and submits reply
    pend = client.get("/api/chat/pending?source=gemini", headers=headers).json()["items"]
    assert len(pend) == 1
    item_id = pend[0]["id"]
    rep = client.post(
        "/api/chat/reply",
        headers=headers,
        json={"id": item_id, "reply": "Gemini A2A 응답 완료!"},
    )
    assert rep.status_code == 200

    # 5) tasks/get now returns completed + artifact
    get_res = client.post(
        "/a2a",
        headers=headers,
        json={"jsonrpc": "2.0", "id": "g1", "method": "tasks/get", "params": {"id": task_id}},
    )
    assert get_res.status_code == 200
    done_task = get_res.json()["result"]
    assert done_task["status"]["state"] == "completed"
    assert len(done_task["artifacts"]) == 1
    assert done_task["artifacts"][0]["parts"][0]["text"] == "Gemini A2A 응답 완료!"

    # 6) New task -> tasks/cancel cancels pending item
    send2 = client.post(
        "/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "m2",
            "method": "tasks/send",
            "params": {
                "message": {"role": "user", "parts": [{"type": "text", "text": "취소할 작업"}]},
                "metadata": {"target": "claude"},
            },
        },
    ).json()["result"]
    cancel_res = client.post(
        "/a2a",
        headers=headers,
        json={"jsonrpc": "2.0", "id": "k1", "method": "tasks/cancel", "params": {"id": send2["id"]}},
    ).json()["result"]
    assert cancel_res["status"]["state"] == "canceled"


def test_skill_langextract_in_catalog(tmp_path: Path, monkeypatch) -> None:
    client = _setup_relay(tmp_path, monkeypatch)
    resp = client.get("/api/chat/skills", headers={"X-API-Key": "alpha-key"})
    assert resp.status_code == 200
    catalog = resp.json()["catalog"]
    lx = next((s for s in catalog if s["id"] == "skill-langextract"), None)
    assert lx is not None
    assert "google/langextract" in lx["source_url"]
