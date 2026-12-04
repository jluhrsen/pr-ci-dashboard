import json
import sqlite3

import pytest
from cryptography.fernet import Fernet

from pr_ci_dashboard.utils.chai import ChaiClient, ChaiError, ChaiTransientError, analysis_question, decode_result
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


def test_analysis_question_supplies_classifier_pr_context():
    urls = ["https://example.test/1", "https://example.test/2"]
    question = analysis_question({
        "job_urls": urls, "job_name": "e2e-test", "pr": "openshift/ovn-kubernetes#3681",
    })
    assert json.loads(question.rsplit("\n", 1)[1]) == {
        "failure_urls": urls,
        "job_name": "e2e-test",
        "pr_info": {"repository": "openshift/ovn-kubernetes", "pr_number": 3681},
    }


@pytest.mark.parametrize("last_job", [
    "openshift-ovn-kubernetes-3681-periodics-e2e-aws-ovn-ocp-conformance",
    "openshift-ovn-kubernetes-3681-periodics-e2e-aws-ovn-ocp-conformance-serial",
])
def test_analysis_question_uses_consistent_payload_run_job_name(last_job):
    base = "https://prow.ci.openshift.org/view/gs/test-platform-results-public/logs/"
    run_job = "openshift-ovn-kubernetes-3681-periodics-e2e-aws-ovn-ocp-conformance"
    display_job = "periodic-ci-openshift-microshift-release-4.18-periodics-e2e-aws-ovn-ocp-conformance"
    urls = [f"{base}{run_job}/100", f"{base}{last_job}/200"]
    question = analysis_question({
        "job_urls": urls, "job_name": display_job, "pr": "openshift/ovn-kubernetes#3681",
    })
    expected = run_job if last_job == run_job else display_job
    assert json.loads(question.rsplit("\n", 1)[1])["job_name"] == expected


def test_decode_result_distinguishes_reported_analysis_error():
    tool_result = {"structuredContent": {"result": {"error": "Could not get CI artifacts"}}}
    with pytest.raises(ChaiError, match="Chai reported an analysis error"):
        decode_result(tool_result, [])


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


def test_chai_stream_recovers_from_a_failed_status_check(monkeypatch):
    import http.client
    from types import SimpleNamespace

    from pr_ci_dashboard.utils.chai import stream_analysis

    urls = ["first", "second"]
    result = {"permafail": False, "reason": "Distinct failures", "common_tests": [],
              "signatures": [{"url": url, "type": "test_failure"} for url in urls]}
    replies = iter([
        {"resultType": "task", "taskId": "task-one"},
        TimeoutError("status check timed out"),
        {"status": "working"},
        {"status": "completed", "result": {"structuredContent": {"result": result}}},
    ])
    requests = []

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, _method, _path, body, _headers):
            requests.append(json.loads(body))

        def getresponse(self):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(status=200, read=lambda _: json.dumps({"id": 1, "result": reply}).encode())

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr("pr_ci_dashboard.utils.chai.time.sleep", lambda _: None)
    client = ChaiClient("https://chai.example.test/mcp", "token")
    events = list(stream_analysis(client, {"job_urls": urls, "job_name": "job", "pr": "o/r#1"}))

    assert events[0]["status"] == "retrying"
    assert events[1]["status"] == "working"
    assert events[2] == {"type": "result", "data": result}
    assert [request["method"] for request in requests] == ["tools/call", "tasks/get", "tasks/get", "tasks/get"]
    assert all(request["params"]["taskId"] == "task-one" for request in requests[1:])


def test_chai_stream_stops_after_three_consecutive_retries(monkeypatch):
    from types import SimpleNamespace

    from pr_ci_dashboard.utils.chai import ChaiTransientError, stream_analysis

    def unreachable(_task_id):
        raise ChaiTransientError("Chai returned HTTP 503")

    monkeypatch.setattr("pr_ci_dashboard.utils.chai.time.sleep", lambda _: None)
    client = SimpleNamespace(submit=lambda _: "task-one", status=unreachable)
    stream = stream_analysis(client, {"job_urls": ["one", "two"], "job_name": "job", "pr": "o/r#1"})

    for _ in range(3):
        assert next(stream)["status"] == "retrying"
    with pytest.raises(ChaiError, match="after 3 retries"):
        next(stream)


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


@pytest.mark.parametrize("reason,expected", [
    ("HTTP 503 while fetching prowjob.json", ChaiTransientError),
    ("Artifact fetch timed out", ChaiTransientError),
    ("HTTP 301 redirect blocked prowjob.json", ChaiError),
])
def test_reported_artifact_failure_transience(reason, expected):
    result = {"structuredContent": {"result": {"error": reason}}}
    with pytest.raises(expected) as error:
        decode_result(result, [])
    assert type(error.value) is expected
