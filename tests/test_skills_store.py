"""Tests for per-room GitHub Skills & MCP store (catalog, GitHub SKILL.md fetch, toggle, delete, pending propagation)."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import db  # noqa: E402
import fastapi  # noqa: E402
import skills  # noqa: E402
import storage  # noqa: E402
import skill_catalog  # noqa: E402


def _make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-admin-key-123456")
    monkeypatch.setenv("ALLOWED_EMAILS", "lee@gmail.com")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    db.store.path = tmp_path / "state.json"
    db.store.state = storage._ensure_state({})
    return TestClient(main.app)


def test_skills_catalog_install_toggle_delete_and_isolation(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    # Create wife room to verify per-room isolation & agent-key blocking
    r_room = client.post("/api/admin/rooms", json={"owner_email": "wife@gmail.com"}, headers=admin_hdr)
    assert r_room.status_code == 200
    wife_owner = {"X-API-Key": r_room.json()["owner_api_key"]}
    wife_agent = {"X-API-Key": r_room.json()["agent_api_key"]}

    # Unauthenticated rejected
    assert client.get("/api/chat/skills").status_code == 401

    # Catalog lists curated skills & MCPs
    r0 = client.get("/api/chat/skills", headers=admin_hdr)
    assert r0.status_code == 200
    body0 = r0.json()
    assert len(body0["catalog"]) >= 8
    assert any(item["kind"] == "skill" for item in body0["catalog"])
    assert any(item["kind"] == "mcp" for item in body0["catalog"])
    assert body0["installed"] == []

    # Agent key cannot install skills
    assert client.post(
        "/api/chat/skills/install",
        json={"catalog_id": body0["catalog"][0]["id"]},
        headers=wife_agent,
    ).status_code == 403

    # Mock GitHub SKILL.md fetcher so tests run offline deterministically
    async def fake_fetch(url_or_repo: str) -> dict:
        if "evil.example" in url_or_repo:
            raise fastapi.HTTPException(status_code=422, detail="GitHub 주소만 허용됩니다")
        return {
            "id": "gh-owner-cool-skill",
            "name": "Cool Research Skill",
            "description": "심층 리서치 요약 스킬",
            "instructions": "항상 3단계 근거와 출처를 정리해 답한다.",
            "source_url": "https://github.com/owner/cool-skill",
            "kind": "skill",
        }

    monkeypatch.setattr(skills, "fetch_github_skill", fake_fetch)

    # Install curated skill in wife room
    curated_skill_id = next(item["id"] for item in body0["catalog"] if item["kind"] == "skill")
    r_cat = client.post(
        "/api/chat/skills/install",
        json={"catalog_id": curated_skill_id},
        headers=wife_owner,
    )
    assert r_cat.status_code == 200, r_cat.text
    assert r_cat.json()["skill"]["enabled"] is True

    # Install custom GitHub URL in wife room
    r_gh = client.post(
        "/api/chat/skills/install",
        json={"github_url": "https://github.com/owner/cool-skill"},
        headers=wife_owner,
    )
    assert r_gh.status_code == 200, r_gh.text
    assert r_gh.json()["skill"]["name"] == "Cool Research Skill"

    # Lee room stays isolated (still 0 installed)
    assert client.get("/api/chat/skills", headers=admin_hdr).json()["installed"] == []
    assert len(client.get("/api/chat/skills", headers=wife_owner).json()["installed"]) == 2

    # Pending items in wife room carry enabled skills
    send_r = client.post(
        "/api/chat/send",
        json={"message": "@안티그래비티 조사해줘", "participants": ["muse", "antigravity"], "mode": "free", "mention_only": True},
        headers=wife_owner,
    )
    assert send_r.status_code == 200
    pend = client.get("/api/chat/pending?source=antigravity", headers=admin_hdr)
    assert pend.status_code == 200
    items = pend.json()["items"]
    assert len(items) == 1
    active_names = [sk["name"] for sk in items[0].get("active_skills", [])]
    assert "Cool Research Skill" in active_names

    # Toggle off removes from active_skills
    r_tog = client.post(
        "/api/chat/skills/toggle",
        json={"id": "gh-owner-cool-skill", "enabled": False},
        headers=wife_owner,
    )
    assert r_tog.status_code == 200
    assert r_tog.json()["enabled"] is False
    pend2 = client.get("/api/chat/pending?source=antigravity", headers=admin_hdr)
    active_names2 = [sk["name"] for sk in pend2.json()["items"][0].get("active_skills", [])]
    assert "Cool Research Skill" not in active_names2

    # Delete removes from installed
    r_del = client.delete("/api/chat/skills/gh-owner-cool-skill", headers=wife_owner)
    assert r_del.status_code == 200
    assert len(client.get("/api/chat/skills", headers=wife_owner).json()["installed"]) == 1


def test_parse_github_skill_urls_rejects_non_github():
    urls = skill_catalog._candidate_github_raw_urls("https://github.com/anthropics/skills/blob/main/skills/pdf/SKILL.md")
    assert urls[0] == "https://raw.githubusercontent.com/anthropics/skills/main/skills/pdf/SKILL.md"

    repo_urls = skill_catalog._candidate_github_raw_urls("obra/superpowers")
    assert any("raw.githubusercontent.com/obra/superpowers/main/SKILL.md" in u for u in repo_urls)

    for bad in ("http://127.0.0.1:8000/secret", "https://evil.example.com/SKILL.md", "file:///etc/passwd"):
        try:
            skill_catalog._candidate_github_raw_urls(bad)
            raise AssertionError(f"Should reject {bad}")
        except fastapi.HTTPException as exc:
            assert exc.status_code == 422


def test_flow_nano_banana_curated_skill_and_prompt_budget(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    catalog = client.get("/api/chat/skills", headers=admin_hdr).json()["catalog"]
    flow_skill = next((item for item in catalog if item["id"] == "skill-flow-nano-banana"), None)
    assert flow_skill is not None
    assert flow_skill["kind"] == "skill"
    assert len(flow_skill["instructions"]) <= 500
    assert "Nano Banana 3" in flow_skill["instructions"]
    assert "브라우저 봇" in flow_skill["instructions"]

    r_inst = client.post(
        "/api/chat/skills/install",
        json={"catalog_id": "skill-flow-nano-banana"},
        headers=admin_hdr,
    )
    assert r_inst.status_code == 200, r_inst.text
    assert r_inst.json()["skill"]["id"] == "skill-flow-nano-banana"

    send_r = client.post(
        "/api/chat/send",
        json={"message": "@안티그래비티 Flow 프롬프트 팩 만들어줘", "participants": ["antigravity"], "mode": "free", "mention_only": True},
        headers=admin_hdr,
    )
    assert send_r.status_code == 200
    pend = client.get("/api/chat/pending?source=antigravity", headers=admin_hdr).json()["items"]
    assert any(sk["id"] == "skill-flow-nano-banana" for sk in pend[0].get("active_skills", []))



def test_every_enabled_skill_reaches_the_assistant(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}
    ids = [item["id"] for item in skill_catalog.CURATED_SKILLS_CATALOG]
    assert len(ids) > 8
    for sid in ids:
        assert client.post("/api/chat/skills/install", json={"catalog_id": sid}, headers=admin_hdr).status_code == 200
    client.post(
        "/api/chat/send",
        json={"message": "@클로드 안녕", "participants": ["claude"], "mode": "free", "mention_only": True},
        headers=admin_hdr,
    )
    item = client.get("/api/chat/pending?source=claude", headers=admin_hdr).json()["items"][0]
    assert [sk["id"] for sk in item["active_skills"]] == ids
