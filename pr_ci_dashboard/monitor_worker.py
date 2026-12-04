"""Single-worker coordinator for shared retests and Chai analyses."""
import json
import logging
import os
import threading
import time

from .api.chai_settings import chai_enabled, token_store
from .api.jobs import get_pr_jobs
from .utils import github_app, validation
from .utils.chai import ChaiAuthError, ChaiClient, ChaiError, ChaiTransientError, analysis_question, decode_result
from .utils.db import get_auto_retest_state, get_permafail_status, record_audit
from .utils.job_executor import get_pr_state
from .utils.monitor_work import MonitorWork


LOG = logging.getLogger(__name__)
POLL_SECONDS = 30
TASK_MAX_AGE = 24 * 60 * 60


def enabled():
    return os.getenv("DASHBOARD_SERVER_MONITORS", "").lower() in ("1", "true", "yes", "on")


class MonitorWorker:
    def __init__(self, db_path, dispatch_retest):
        self.db_path = db_path
        self.dispatch_retest = dispatch_retest
        self.work = MonitorWork(db_path)
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self.run, name="monitor-worker", daemon=True)
            self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)

    def run(self):
        self.work.recover_submissions()
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception("Monitor tick failed")
            self.stop_event.wait(POLL_SECONDS)

    def tick(self):
        if chai_enabled():
            for row in self.work.pending_analyses():
                if self.stop_event.is_set():
                    return
                try:
                    self.poll_analysis(row)
                except Exception:
                    LOG.exception("Monitor analysis poll failed for %s", row["pr_key"])

        bot = github_app.get_bot_token()
        if not bot:
            return
        records = get_auto_retest_state(self.db_path, include_subjects=True)
        for pr_key, record in records.items():
            if self.stop_event.is_set():
                return
            if record["enabled"] or (chai_enabled() and record["ai_enabled"]):
                try:
                    self.evaluate(pr_key, record, bot)
                except Exception:
                    LOG.exception("Monitor evaluation failed for %s", pr_key)

    def evaluate(self, pr_key, settings, bot):
        owner, repo, number = pr_key.split("/")
        if not validation.valid_name(owner) or not validation.valid_name(repo) or not number.isascii() or not number.isdigit():
            return
        pr = int(number)
        if not validation.valid_pr_number(pr):
            return
        initial = get_pr_state(f"{owner}/{repo}", pr, token=bot)
        if initial.get("state") != "OPEN" or not initial.get("head_sha"):
            return
        result = get_pr_jobs(owner, repo, pr, token=bot)
        head = result["pr"].get("head_sha")
        if result["pr"].get("state") != "OPEN" or head != initial["head_sha"]:
            return
        if any(result[section].get("error") for section in ("e2e", "payload")):
            return
        running = {job["name"] for section in ("e2e", "payload") for job in result[section]["running"]}
        for section in ("e2e", "payload"):
            run_keys = {}
            for job in result[section]["failed"]:
                if self.stop_event.is_set():
                    return
                if job["name"] in running or not validation.valid_job_name(job["name"]):
                    continue
                run_key = self.evaluate_job(pr_key, settings, bot, head, job)
                if run_key:
                    run_keys[job["name"]] = run_key
            if run_keys and not self.stop_event.is_set():
                self.dispatch_retest(
                    owner, repo, pr, list(run_keys), section, token=bot,
                    actor=settings["enabled_by"] or "Unknown", db_path=self.db_path, auto=True,
                    expected_head=head, run_keys=run_keys, expected_settings=settings,
                )

    def evaluate_job(self, pr_key, settings, bot, head, job):
        owner, repo, number = pr_key.split("/")
        pr = int(number)
        urls = list(dict.fromkeys(job.get("urls") or []))[:10]
        if not urls or not validation.valid_job_urls(urls):
            return
        run_key = f"{head}:{urls[0]}"
        self.work.reconcile_retest(pr_key, job["name"], run_key)
        cached = get_permafail_status(urls, db_path=self.db_path)
        complete_cache = all(url in cached and not cached[url].get("error") for url in urls)
        if complete_cache and settings["ai_enabled"]:
            self.work.reconcile_analysis(pr_key, settings["ai_enabled_at"], job["name"], urls)
        if any(run.get("permafail") and not run.get("override") for run in cached.values()):
            return
        count = max(job.get("consecutive") or 0, len(urls))
        if count >= settings["failure_threshold"]:
            if not settings["ai_enabled"]:
                return
            if len(urls) < 2:
                return
            # A complete negative cache result (or explicit overrides) allows another retest.
            if not complete_cache:
                if chai_enabled() and not settings["ai_needs_reconnect"]:
                    data = {"job_name": job["name"], "job_urls": urls, "head_sha": head,
                            "pr": f"{owner}/{repo}#{pr}", "repo": f"{owner}/{repo}"}
                    state = get_pr_state(data["repo"], pr, token=bot)
                    if state.get("state") == "OPEN" and state.get("head_sha") == head:
                        self.submit_analysis(pr_key, settings, data)
                return

        return run_key if settings["enabled"] else None

    def submit_analysis(self, pr_key, settings, data):
        subject = settings["ai_enabled_subject"]
        if not subject:
            return
        store = token_store(self.db_path)
        token, ciphertext = store.snapshot(subject)
        if not token:
            store.pause_analysis(pr_key, subject, ciphertext, enabled_at=settings["ai_enabled_at"])
            return
        key = self.work.claim_analysis(pr_key, settings, data)
        if not key:
            return
        try:
            task_id = ChaiClient(os.environ["CHAI_MCP_ENDPOINT"], token).submit(analysis_question(data))
        except ChaiAuthError:
            store.pause_analysis(pr_key, subject, ciphertext, enabled_at=settings["ai_enabled_at"])
            self.work.finish_analysis(key, "auth-rejected")
            return
        except ChaiError:
            # A lost response may hide acceptance. Keep the claim and avoid spending twice.
            self.work.finish_analysis(key, "uncertain")
            record_audit(settings["ai_enabled_by"], "chai-analysis-uncertain", pr_key,
                         "Chai submission outcome needs reconciliation", db_path=self.db_path)
            return
        self.work.save_task(key, task_id)

    def poll_analysis(self, row):
        if time.time() - row["created"] > TASK_MAX_AGE:
            self.work.finish_analysis(row["work_key"], "expired")
            return
        store = token_store(self.db_path)
        token, ciphertext = store.snapshot(row["subject"])
        if not token:
            store.pause_analysis(row["pr_key"], row["subject"], ciphertext, enabled_at=row["enabled_at"])
            return
        try:
            result = ChaiClient(os.environ["CHAI_MCP_ENDPOINT"], token).status(row["task_id"])
        except ChaiAuthError:
            store.pause_analysis(row["pr_key"], row["subject"], ciphertext, enabled_at=row["enabled_at"])
            return
        except ChaiError:
            # HTTP/read errors may be transient; the known handle can be polled safely.
            return
        if result.get("status") == "working":
            return
        if result.get("status") != "completed":
            self.work.fail_analysis(row, "Chai ended the task without a verdict")
            return
        data = json.loads(row["data"])
        try:
            analysis = decode_result(result.get("result"), data["job_urls"])
        except ChaiError as exc:
            self.work.fail_analysis(row, str(exc), transient=isinstance(exc, ChaiTransientError))
            return

        self.work.complete_analysis(row, data, analysis)
