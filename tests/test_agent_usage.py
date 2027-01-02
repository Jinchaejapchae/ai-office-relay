"""모델 메뉴 옆 사용량: 비서가 보고하고 피드가 보여 준다."""

from datetime import datetime, timedelta, timezone

import common  # noqa: E402
import db  # noqa: E402
from test_role_keys_limits import ADMIN, client, make_room  # noqa: F401


def feed(client, headers=ADMIN):
    r = client.get("/api/chat/feed?session_id=default", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def future(hours=2):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def test_usage_report_shows_in_feed_and_resets_past_limits(client):
    body = {"source": "claude",
            "today": {"calls": 3, "input_tokens": 1200, "output_tokens": 300},
            "this_month": {"calls": 40, "input_tokens": 90000, "output_tokens": 8000},
            "limits": [{"window": "five_hour", "used_percent": 38.4, "resets_at": future()},
                       {"window": "seven_day", "used_percent": 70, "resets_at": "2020-01-01T00:00:00Z"}]}
    r = client.post("/api/chat/agent-usage", headers=ADMIN, json=body)
    assert r.status_code == 200, r.text
    usage = feed(client)["agent_usage"]["claude"]
    assert usage["today"]["calls"] == 3
    assert [lim["window"] for lim in usage["limits"]] == ["five_hour", "seven_day"]
    assert usage["limits"][0]["used_percent"] == 38.4
    assert usage["limits"][1]["used_percent"] == 0.0 and usage["limits"][1]["resets_at"] is None


def test_usage_is_per_room_and_bound_to_agent_key(client):
    keys = make_room(client, "alice")
    agent = {"X-API-Key": keys["agent_api_key"]}
    owner = {"X-API-Key": keys["owner_api_key"]}
    client.post("/api/chat/agent-usage", headers=ADMIN, json={"source": "claude", "today": {"calls": 9}})
    assert "claude" not in feed(client, owner)["agent_usage"]
    r = client.post("/api/chat/agent-usage", headers=owner, json={"source": "claude"})
    assert r.status_code == 403


def test_usage_rejects_bad_values_and_hides_stale(client):
    bad = client.post("/api/chat/agent-usage", headers=ADMIN,
                      json={"source": "claude", "limits": [{"window": "five_hour", "used_percent": 140}]})
    assert bad.status_code == 422
    client.post("/api/chat/agent-usage", headers=ADMIN, json={"source": "gemini", "today": {"calls": 1}})
    room = common.normalize_room(common.DEFAULT_ROOM)
    db.store.state["agent_usage"][room]["gemini"]["updated_at"] = "2020-01-01T00:00:00+00:00"
    assert "gemini" not in feed(client)["agent_usage"]


def test_usage_keeps_which_model_muse_answered_with(client):
    body = {"source": "muse", "today": {"calls": 1}, "via": "claude",
            "limits": [{"window": "five_hour", "used_percent": 3, "resets_at": future()}]}
    assert client.post("/api/chat/agent-usage", headers=ADMIN, json=body).status_code == 200
    usage = feed(client)["agent_usage"]["muse"]
    assert usage["via"] == "claude" and usage["limits"][0]["used_percent"] == 3
