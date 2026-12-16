from pr_ci_dashboard.utils.db import init_db, set_auto_retest_state
from pr_ci_dashboard.utils.monitor_work import MonitorWork


def test_retest_cooldown_survives_restart_and_new_run(tmp_path):
    path = tmp_path / "worker.db"
    init_db(str(path))
    work = MonitorWork(path)
    assert work.reserve_retests("o/r/1", ["job"], now=100, run_keys={"job": "first"}) == ["job"]
    work.finish_retests("o/r/1", ["job"], now=105, confirmed=True)
    restarted = MonitorWork(path)
    assert restarted.reserve_retests("o/r/1", ["job"], now=250, run_keys={"job": "second"}) == []
    assert restarted.reserve_retests("o/r/1", ["job"], now=406, run_keys={"job": "second"}) == ["job"]
    # A process died after reserving a dispatch. Its outcome is unknown.
    assert MonitorWork(path).reserve_retests("o/r/1", ["job"], now=900, run_keys={"job": "second"}) == []


def test_analysis_task_handle_and_claim_survive_restart(tmp_path):
    path = tmp_path / "worker.db"
    init_db(str(path))
    settings = set_auto_retest_state("o/r/1", ai_enabled=True, db_path=path,
                                     actor="Owner", subject="owner")
    data = {"job_name": "job", "job_urls": ["first", "second"], "head_sha": "head"}
    work = MonitorWork(path)
    key = work.claim_analysis("o/r/1", settings, data, now=100)
    assert key
    assert MonitorWork(path).claim_analysis("o/r/1", settings, data, now=101) is None
    work.save_task(key, "chai-task")
    assert MonitorWork(path).pending_analyses()[0]["task_id"] == "chai-task"
    work.finish_analysis(key, "completed")
    assert MonitorWork(path).pending_analyses() == []


def test_reservation_rechecks_retest_switch_after_settings_snapshot(tmp_path):
    path = tmp_path / "worker.db"
    init_db(str(path))
    key = "o/r/1"
    settings = set_auto_retest_state(key, enabled=True, db_path=path, actor="Owner")
    set_auto_retest_state(key, enabled=False, db_path=path, actor="Teammate")
    assert MonitorWork(path).reserve_retests(key, ["job"], run_keys={"job": "first"}, expected_settings=settings) == []


def test_worker_polls_saved_task_and_does_not_retest_when_only_ai_is_on(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pr_ci_dashboard import monitor_worker
    from pr_ci_dashboard.utils.db import get_permafail_status

    path = tmp_path / "worker.db"
    init_db(str(path))
    key = "o/r/1"
    head = "a" * 40
    urls = [f"https://prow.ci.openshift.org/view/gs/test-platform-results/pr-logs/{n}" for n in (2, 1)]
    snapshot = {
        "pr": {"state": "OPEN", "head_sha": head},
        "e2e": {"failed": [{"name": "job", "consecutive": 2, "urls": urls}], "running": []},
        "payload": {"failed": [], "running": []},
    }
    set_auto_retest_state(key, ai_enabled=True, failure_threshold=2, db_path=path,
                          actor="Owner", subject="owner")
    monkeypatch.setenv("CHAI_MCP_ENDPOINT", "https://chai.example.test/mcp")
    monkeypatch.setattr(monitor_worker.github_app, "get_bot_token", lambda: "bot-token")
    monkeypatch.setattr(monitor_worker, "get_pr_jobs", lambda *a, **kw: snapshot)
    monkeypatch.setattr(monitor_worker, "get_pr_state", lambda *a, **kw: snapshot["pr"])
    monkeypatch.setattr(monitor_worker, "token_store", lambda _: SimpleNamespace(snapshot=lambda _: ("token", b"ct")))
    submissions, polls, retests = [], [], []
    result = {"permafail": False, "reason": "different failures", "common_tests": [],
              "signatures": [{"url": url, "type": "infra_failure"} for url in urls]}

    def chai_client(_endpoint, _token):
        return SimpleNamespace(
            submit=lambda question: submissions.append(question) or "task-id",
            status=lambda handle: polls.append(handle) or {
                "status": "completed", "result": {"structuredContent": {"result": result}},
            },
        )

    monkeypatch.setattr(monitor_worker, "ChaiClient", chai_client)
    monitor_worker.MonitorWorker(path, lambda *a, **kw: retests.append(a)).tick()
    assert len(submissions) == 1
    # A new worker resumes from SQLite with the same task ID.
    monitor_worker.MonitorWorker(path, lambda *a, **kw: retests.append(a)).tick()
    assert polls == ["task-id"]
    assert len(submissions) == 1
    assert retests == []
    assert set(get_permafail_status(urls, path)) == set(urls)


def test_worker_skips_jobs_if_head_changes_during_fetch(tmp_path, monkeypatch):
    from pr_ci_dashboard import monitor_worker

    path = tmp_path / "worker.db"
    init_db(str(path))
    key = "o/r/1"
    settings = set_auto_retest_state(key, enabled=True, db_path=path, actor="Owner")
    monkeypatch.setattr(monitor_worker, "get_pr_state", lambda *a, **kw: {"state": "OPEN", "head_sha": "a"})
    monkeypatch.setattr(monitor_worker, "get_pr_jobs", lambda *a, **kw: {"pr": {"state": "OPEN", "head_sha": "b"}})
    worker = monitor_worker.MonitorWorker(path, lambda *a, **kw: None)
    evaluated = []
    monkeypatch.setattr(worker, "evaluate_job", lambda *args: evaluated.append(args))
    worker.evaluate(key, settings, "bot")
    assert evaluated == []


def test_manual_retest_can_recover_ambiguous_dispatch_after_cooldown(tmp_path):
    path = tmp_path / "worker.db"
    init_db(str(path))
    work = MonitorWork(path)
    assert work.reserve_retests("o/r/1", ["job"], now=100, run_keys={"job": "run"}) == ["job"]
    assert work.reserve_retests("o/r/1", ["job"], now=390) == []
    assert work.reserve_retests("o/r/1", ["job"], now=401) == ["job"]
    work.finish_retests("o/r/1", ["job"], confirmed=True, now=403)
    assert work.reserve_retests("o/r/1", ["job"], now=900, run_keys={"job": "run"}) == []


def test_startup_exposes_unacknowledged_chai_submission_without_resubmitting(tmp_path):
    path = tmp_path / "worker.db"
    init_db(str(path))
    settings = set_auto_retest_state("o/r/1", ai_enabled=True, db_path=path,
                                     actor="Owner", subject="owner")
    data = {"job_name": "job", "job_urls": ["first", "second"], "head_sha": "head"}
    work = MonitorWork(path)
    assert work.claim_analysis("o/r/1", settings, data)
    restarted = MonitorWork(path)
    restarted.recover_submissions()
    assert restarted.analysis_issues() == {"o/r/1": "Check Chai task status"}
    assert restarted.claim_analysis("o/r/1", settings, data) is None


def test_worker_batches_retests_by_type_with_individual_run_keys(tmp_path, monkeypatch):
    from pr_ci_dashboard import monitor_worker

    path = tmp_path / "worker.db"
    init_db(str(path))
    settings = set_auto_retest_state("o/r/1", enabled=True, db_path=path, actor="Owner")
    head = "a" * 40
    state = {"state": "OPEN", "head_sha": head}
    urls = [f"https://prow.ci.openshift.org/view/gs/test-platform-results/pr-logs/{n}" for n in (1, 2)]
    snapshot = {
        "pr": state,
        "e2e": {"failed": [{"name": job, "urls": [url]} for job, url in zip(("x", "y"), urls)], "running": []},
        "payload": {"failed": [], "running": []},
    }
    monkeypatch.setattr(monitor_worker, "get_pr_state", lambda *a, **kw: state)
    monkeypatch.setattr(monitor_worker, "get_pr_jobs", lambda *a, **kw: snapshot)
    calls = []
    worker = monitor_worker.MonitorWorker(path, lambda *a, **kw: calls.append((a, kw)))
    worker.evaluate("o/r/1", settings, "bot")
    assert len(calls) == 1
    assert calls[0][0] == ("o", "r", 1, ["x", "y"], "e2e")
    assert calls[0][1]["run_keys"] == {job: f"{head}:{url}" for job, url in zip(("x", "y"), urls)}


def test_confirmed_transient_analysis_failure_retries_twice(tmp_path):
    path = tmp_path / "worker.db"
    init_db(str(path))
    pr = "o/r/1"
    settings = set_auto_retest_state(pr, ai_enabled=True, db_path=path,
                                     actor="Owner", subject="owner")
    data = {"job_name": "job", "job_urls": ["first", "second"], "head_sha": "head"}
    work = MonitorWork(path)
    key = work.claim_analysis(pr, settings, data, now=100)
    for now in (100, 220, 340):
        work.save_task(key, "chai-task")
        row = work.pending_analyses()[0]
        work.fail_analysis(row, "Artifact fetch timed out", transient=True, now=now)
        assert work.claim_analysis(pr, settings, data, now=now + 1) is None
        if now != 340:
            assert work.analysis_jobs()[pr]["job"]["status"] == "retrying"
            work = MonitorWork(path)
            assert work.claim_analysis(pr, settings, data, now=now + 120) == key
    assert work.claim_analysis(pr, settings, data, now=1000) is None
    state = work.analysis_jobs()[pr]["job"]
    assert state["status"] == "failed"
    assert state["message"] == "Artifact fetch timed out"
    assert state["url"] == "first"
