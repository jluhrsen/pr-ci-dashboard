"""Durable claims for work whose remote effects may outlive this process."""
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime

from .db import _MONITOR_SELECT, _insert_analysis, _insert_audit, _monitor_record


RETEST_COOLDOWN_SECONDS = 300
ANALYSIS_RETRY_SECONDS = 120
ANALYSIS_MAX_ATTEMPTS = 3


class MonitorWork:
    def __init__(self, db_path):
        self.db_path = db_path

    def reserve_retests(self, pr_key, jobs, *, now=None, run_keys=None, expected_settings=None):
        """Reserve each job before posting. An unconfirmed post blocks automation."""
        now = time.time() if now is None else now
        reserved = []
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if expected_settings is not None:
                current = conn.execute(f"{_MONITOR_SELECT} WHERE pr_key = ?", (pr_key,)).fetchone()
                if _monitor_record(current) != expected_settings:
                    return []
            for job in dict.fromkeys(jobs):
                run_key = run_keys[job] if run_keys is not None else None
                previous = conn.execute("""
                    SELECT until, pending, run_key FROM monitor_retests WHERE pr_key = ? AND job = ?
                """, (pr_key, job)).fetchone()
                if previous and (previous[0] > now or
                                 (run_key is not None and (previous[1] or previous[2] == run_key))):
                    continue
                conn.execute("""
                    INSERT INTO monitor_retests VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(pr_key, job) DO UPDATE SET
                        until = excluded.until,
                        pending = CASE WHEN excluded.run_key IS NULL THEN monitor_retests.pending
                                       ELSE excluded.pending END,
                        run_key = COALESCE(excluded.run_key, monitor_retests.run_key)
                """, (pr_key, job, now + RETEST_COOLDOWN_SECONDS, int(run_key is not None), run_key))
                reserved.append(job)
        return reserved

    def finish_retests(self, pr_key, jobs, *, confirmed, rejected=False, now=None):
        if not (confirmed or rejected):
            return
        now = time.time() if now is None else now
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany("""
                UPDATE monitor_retests SET pending = 0, until = ?,
                    run_key = CASE WHEN ? THEN NULL ELSE run_key END
                WHERE pr_key = ? AND job = ?
            """, [(now + RETEST_COOLDOWN_SECONDS, rejected, pr_key, job) for job in jobs])

    def claim_analysis(self, pr_key, settings, data, *, now=None):
        now = time.time() if now is None else now
        identity = [pr_key, data["head_sha"], data["job_name"], data["job_urls"], settings["ai_enabled_at"]]
        key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            cursor = conn.execute("""
                INSERT INTO monitor_analyses
                    (work_key, pr_key, subject, actor, enabled_at, data, status, created)
                SELECT ?, ?, ?, ?, ?, ?, 'submitting', ?
                WHERE EXISTS (
                    SELECT 1 FROM auto_retest WHERE pr_key = ? AND ai_enabled = 1
                        AND ai_enabled_subject = ? AND ai_enabled_at = ? AND ai_paused_at IS NULL
                        AND failure_threshold = ?
                )
                ON CONFLICT(work_key) DO UPDATE SET status = 'submitting', created = excluded.created,
                    attempts = monitor_analyses.attempts + (monitor_analyses.status = 'retrying'),
                    retry_at = NULL, task_id = NULL, error = NULL
                    WHERE monitor_analyses.status = 'auth-rejected'
                        OR (monitor_analyses.status = 'retrying' AND monitor_analyses.retry_at <= excluded.created)
            """, (key, pr_key, settings["ai_enabled_subject"], settings["ai_enabled_by"],
                  settings["ai_enabled_at"], json.dumps(data), now,
                  pr_key, settings["ai_enabled_subject"], settings["ai_enabled_at"], settings["failure_threshold"]))
            return key if cursor.rowcount else None

    def recover_submissions(self):
        """After restart, a submission without a handle needs reconciliation."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE monitor_analyses SET status = 'uncertain' WHERE status = 'submitting'")

    def retest_issues(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return {key for key, in conn.execute("SELECT DISTINCT pr_key FROM monitor_retests WHERE pending = 1")}

    def analysis_issues(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("""
                SELECT a.pr_key, a.status FROM monitor_analyses a
                JOIN auto_retest m ON m.pr_key = a.pr_key AND m.ai_enabled = 1
                    AND m.ai_enabled_at = a.enabled_at
                WHERE a.status IN ('uncertain', 'failed', 'expired')
                ORDER BY a.created
            """)
            return {key: ("Check Chai task status" if status == "uncertain" else "Retry analysis manually")
                    for key, status in rows}

    def analysis_jobs(self):
        """Return display state for the current AI configuration without task IDs or credentials."""
        jobs = {}
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("""
                SELECT a.pr_key, a.data, a.status, a.error FROM monitor_analyses a
                JOIN auto_retest m ON m.pr_key = a.pr_key AND m.ai_enabled = 1
                    AND m.ai_enabled_at = a.enabled_at
                ORDER BY a.created, a.rowid
            """)
            for key, raw, status, error in rows:
                data = json.loads(raw)
                jobs.setdefault(key, {})[data["job_name"]] = {
                    "status": status, "message": error, "head": data["head_sha"], "url": data["job_urls"][0],
                }
        return jobs

    def reconcile_analysis(self, pr_key, enabled_at, job_name, urls):
        """A successful manual analysis can resolve a failed automatic claim."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            rows = conn.execute("""
                SELECT work_key, data FROM monitor_analyses
                WHERE pr_key = ? AND enabled_at = ?
                    AND status IN ('uncertain', 'failed', 'expired', 'retrying')
            """, (pr_key, enabled_at)).fetchall()
            for key, raw in rows:
                data = json.loads(raw)
                if data["job_name"] == job_name and data["job_urls"] == urls:
                    conn.execute("UPDATE monitor_analyses SET status = 'reconciled' WHERE work_key = ?", (key,))

    def save_task(self, key, task_id):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                UPDATE monitor_analyses SET task_id = ?, status = 'polling' WHERE work_key = ?
            """, (task_id, key))

    def pending_analyses(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT * FROM monitor_analyses WHERE status = 'polling' ORDER BY created"
            )]

    def finish_analysis(self, key, status):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE monitor_analyses SET status = ? WHERE work_key = ?", (status, key))

    def fail_analysis(self, row, message, *, transient=False, now=None):
        now = time.time() if now is None else now
        retry = transient and row["attempts"] < ANALYSIS_MAX_ATTEMPTS
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                UPDATE monitor_analyses SET status = ?, error = ?, retry_at = ?
                WHERE work_key = ? AND status = 'polling' AND task_id = ?
            """, ("retrying" if retry else "failed", message, now + ANALYSIS_RETRY_SECONDS if retry else None,
                  row["work_key"], row["task_id"]))

    def complete_analysis(self, row, data, result):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(f"{_MONITOR_SELECT} WHERE pr_key = ?", (row["pr_key"],)).fetchone()
            settings = _monitor_record(current)
            status = "superseded"
            if (settings["ai_enabled"] and settings["ai_enabled_at"] == row["enabled_at"]
                    and settings["ai_enabled_subject"] == row["subject"] and not settings["ai_needs_reconnect"]):
                pr = int(row["pr_key"].rsplit("/", 1)[1])
                for url, signature in zip(data["job_urls"], result["signatures"], strict=True):
                    _insert_analysis(conn, url, pr, data["repo"], data["job_name"], signature, result)
                _insert_audit(conn, row["actor"], "analyze", f"{data['pr']} {data['job_name']}",
                              f"permafail={result['permafail']}", datetime.now(UTC).isoformat())
                status = "completed"
            conn.execute("UPDATE monitor_analyses SET status = ? WHERE work_key = ?", (status, row["work_key"]))

    def reconcile_retest(self, pr_key, job, run_key):
        """A different observed run supersedes an unconfirmed prior dispatch."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                UPDATE monitor_retests SET pending = 0
                WHERE pr_key = ? AND job = ? AND pending = 1 AND run_key <> ?
            """, (pr_key, job, run_key))
