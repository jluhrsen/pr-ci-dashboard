import json
import sqlite3

import pytest
from cryptography.fernet import Fernet

from pr_ci_dashboard.utils.chai import ChaiClient, ChaiError, decode_result
from pr_ci_dashboard.utils.chai_tokens import ChaiTokens
from pr_ci_dashboard.utils.db import init_db


def test_encrypted_token_store_is_per_identity_and_rotatable(tmp_path):
    path = tmp_path / "dashboard.db"
    init_db(str(path))
    old, new = (Fernet.generate_key().decode() for _ in range(2))
    store = ChaiTokens(path, old)
    store.put("google-one", "private-token")
    with sqlite3.connect(path) as conn:
        assert b"private-token" not in conn.execute("SELECT ciphertext FROM chai_tokens").fetchone()[0]
    assert store.get("google-two") is None
    rotated = ChaiTokens(path, f"{new},{old}")
    assert rotated.get("google-one") == "private-token"
    rotated.rotate()
    assert ChaiTokens(path, new).get("google-one") == "private-token"
    rotated.delete("google-one")
    assert rotated.get("google-one") is None


def test_decode_result_validates_and_orders_signatures():
    urls = ["https://example.test/1", "https://example.test/2"]
    result = {
        "permafail": False, "reason": "Different failures", "common_tests": [],
        "signatures": [{"url": url, "type": "infra_failure", "error": "failure"}
                       for url in reversed(urls)],
    }
    tool_result = {"structuredContent": {"result": json.dumps(result)}}
    assert [s["url"] for s in decode_result(tool_result, urls)["signatures"]] == urls
    for bad in ({"permafail": "false"}, {"signatures": result["signatures"][:1]},
                {"reason": ""}, {"verdict": "PERMAFAIL", "permafail": "no"}):
        with pytest.raises(ChaiError):
            decode_result({"structuredContent": {"result": json.dumps(result | bad)}}, urls)


def test_chai_task_has_configured_endpoint_and_rejects_invalid_responses(monkeypatch):
    client = ChaiClient("https://chai.example.test/personas/test/mcp", "secret")
    calls = []

    def rpc(method, params):
        calls.append((method, params))
        return {"resultType": "task", "taskId": "task-one"} if method == "tools/call" else {"status": "working"}

    monkeypatch.setattr(client, "rpc", rpc)
    assert client.submit("question") == "task-one"
    assert client.status("task-one") == {"status": "working"}
    assert calls == [
        ("tools/call", {"name": "ask_persona", "arguments": {"question": "question"}}),
        ("tasks/get", {"taskId": "task-one"}),
    ]
    with pytest.raises(ChaiError):
        ChaiClient("http://chai.example.test", "secret")


def test_dashboard_settings_and_analysis_use_only_requesters_token(tmp_path, monkeypatch):
    from pr_ci_dashboard.api import analysis
    from pr_ci_dashboard.server import app

    path = tmp_path / "dashboard.db"
    init_db(str(path))
    monkeypatch.setitem(app.config, "DB_PATH", str(path))
    monkeypatch.setitem(app.config, "CSRF_ENABLED", False)
    monkeypatch.setenv("CHAI_MCP_ENDPOINT", "https://chai.example.test/mcp")
    monkeypatch.setenv("CHAI_TOKEN_KEYS", Fernet.generate_key().decode())
    from pr_ci_dashboard.utils import session_store
    subject = {"sub": "google-one", "email": "first@example.test"}
    monkeypatch.setattr(session_store, "get_session_google", lambda: subject)
    monkeypatch.setattr(analysis, "_analyze_rate_limited", lambda: False)
    data = {
        "pr": "openshift/ovn-kubernetes#3681", "repo": "openshift/ovn-kubernetes",
        "job_name": "e2e-aws", "job_urls": [
            f"https://prow.ci.openshift.org/view/gs/test-platform-results/pr-logs/{n}"
            for n in (1, 2)
        ],
    }

    def stream(client, _data):
        assert client.token == "private-token"
        yield {"type": "result", "data": {
            "permafail": False, "reason": "Distinct failures", "signatures": [{}, {}], "common_tests": [],
        }}

    monkeypatch.setattr(analysis, "stream_analysis", stream)
    with app.test_client() as browser:
        assert browser.post("/api/chai/token", json={"token": "private-token"}).status_code == 200
        assert browser.get("/api/chai/token").get_json() == {"enabled": True, "connected": True}
        assert browser.post("/api/jobs/analyze", json=data).get_json()["permafail"] is False
        subject["sub"] = "google-two"
        assert browser.get("/api/chai/token").get_json()["connected"] is False
        assert browser.post("/api/jobs/analyze", json=data).status_code == 409
        subject["sub"] = "google-one"
        assert browser.delete("/api/chai/token").status_code == 200
        assert browser.get("/api/chai/token").get_json()["connected"] is False


def test_unattended_claim_in_browser_cannot_use_another_owners_token(tmp_path, monkeypatch):
    from pr_ci_dashboard.api import chai_settings
    from pr_ci_dashboard.utils.chai import ChaiAuthError
    from pr_ci_dashboard.utils.db import set_auto_retest_state

    path = tmp_path / "dashboard.db"
    init_db(str(path))
    store = ChaiTokens(path, Fernet.generate_key().decode())
    store.put("owner-sub", "owner-token")
    store.put("other-sub", "other-token")
    set_auto_retest_state("o/r/1", ai_enabled=True, db_path=path,
                          actor="owner@example.test", subject="owner-sub")
    monkeypatch.setattr(chai_settings, "token_store", lambda _: store)
    monkeypatch.setenv("CHAI_MCP_ENDPOINT", "https://chai.example.test/mcp")
    data = {"repo": "o/r", "automatic": True}
    monkeypatch.setattr(chai_settings, "google_subject", lambda: "other-sub")
    with pytest.raises(ChaiAuthError):
        chai_settings.user_client(data, 1, path)
    monkeypatch.setattr(chai_settings, "google_subject", lambda: "owner-sub")
    assert chai_settings.user_client(data, 1, path)[0].token == "owner-token"


def test_chai_distinguishes_http_and_rpc_credential_rejection(monkeypatch):
    from types import SimpleNamespace
    from pr_ci_dashboard.utils.chai import ChaiAuthError

    client = ChaiClient("https://chai.example.test/mcp", "secret")

    def reply(status, body):
        response = SimpleNamespace(status=status, read=lambda _: json.dumps(body).encode())
        connection = SimpleNamespace(request=lambda *args: None, getresponse=lambda: response, close=lambda: None)
        monkeypatch.setattr("pr_ci_dashboard.utils.chai.http.client.HTTPSConnection", lambda *a, **kw: connection)

    reply(401, {})
    with pytest.raises(ChaiAuthError):
        client.status("task-one")
    reply(200, {"id": 1, "error": {"code": -32010}})
    with pytest.raises(ChaiAuthError):
        client.status("task-one")
    reply(200, {"id": 1, "result": {"content": [{"text": "Authentication failed: expired"}]}})
    with pytest.raises(ChaiAuthError):
        client.submit("question")


def test_chai_poll_loop_times_out(monkeypatch):
    from types import SimpleNamespace
    from pr_ci_dashboard.utils.chai import stream_analysis

    clock = iter([0, 1201])
    monkeypatch.setattr("pr_ci_dashboard.utils.chai.time.monotonic", lambda: next(clock))
    client = SimpleNamespace(submit=lambda _: "task-one")
    with pytest.raises(ChaiError, match="timed out"):
        list(stream_analysis(client, {"job_urls": ["first", "second"], "job_name": "job", "pr": "o/r#1"}))


def test_reconnect_pause_is_audited_and_stale_rejection_cannot_pause_replacement(tmp_path):
    from pr_ci_dashboard.utils.db import get_audit_log, get_auto_retest_state, set_auto_retest_state

    path = tmp_path / "dashboard.db"
    init_db(str(path))
    tokens = ChaiTokens(path, Fernet.generate_key().decode())
    key, owner = "o/r/1", "owner-sub"
    tokens.put(owner, "expired")
    set_auto_retest_state(key, ai_enabled=True, db_path=path, actor="Owner", subject=owner)
    _, expired = tokens.snapshot(owner)
    assert tokens.pause_analysis(key, owner, expired) is True
    assert tokens.pause_analysis(key, owner, expired) is False
    state = get_auto_retest_state(path)[key]
    assert "ai_enabled_subject" not in state
    assert state["ai_enabled"] is True and state["ai_enabled_by"] == "Owner"
    assert state["ai_needs_reconnect"] is True
    assert [event["action"] for event in get_audit_log(db_path=path)].count("chai-analysis-paused") == 1

    tokens.put(owner, "replacement")
    assert get_auto_retest_state(path)[key]["ai_needs_reconnect"] is False
    assert tokens.pause_analysis(key, owner, expired) is False
