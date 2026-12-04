import sqlite3
import os
import json
from datetime import datetime, UTC

# Use persistent database location in user's home directory
# This ensures the database survives server restarts when using run.sh
DB_PATH = os.environ.get('PR_CI_DASHBOARD_DB',
                         os.path.expanduser('~/.local/share/pr-ci-dashboard/dashboard.db'))

# Consecutive failures that stop auto-retest (and trigger AI analysis when it is on)
DEFAULT_FAILURE_THRESHOLD = 3
MIN_FAILURE_THRESHOLD = 1
MAX_FAILURE_THRESHOLD = 10


def is_permafail_result(permafail_result):
    """Return the permafail verdict from current or legacy analysis result shapes.

    Handles multiple schema formats:
    - {permafail: bool, ...}
    - {is_permafail: bool, ...}
    - {verdict: "PERMAFAIL"|"NOT_PERMAFAIL", ...}
    """
    if not isinstance(permafail_result, dict):
        return False

    # Check verdict field first (semantic truth)
    verdict = permafail_result.get("verdict")
    if isinstance(verdict, str):
        if verdict.upper() in ("PERMAFAIL", "PERM"):
            return True
        if verdict.upper() in ("NOT_PERMAFAIL", "NOT PERMAFAIL", "OK", "PASS"):
            return False

    # Fall back to boolean flags
    if "permafail" in permafail_result:
        return bool(permafail_result.get("permafail"))
    return bool(permafail_result.get("is_permafail", False))


def normalize_permafail_result(permafail_result):
    """Ensure analysis result dicts always expose the UI/API `permafail` key and reason.

    Synthesizes a reason if missing but verdict indicates permafail.
    """
    if not isinstance(permafail_result, dict):
        return {"permafail": False, "reason": ""}

    normalized = dict(permafail_result)
    normalized["permafail"] = is_permafail_result(permafail_result)

    # Synthesize reason if missing and result is permafail
    if normalized["permafail"] and not normalized.get("reason"):
        parts = []

        # Include verdict
        verdict = normalized.get("verdict")
        if verdict:
            parts.append(f"Verdict: {verdict}")

        # Include match statistics
        matching = normalized.get("matching_runs")
        comparable = normalized.get("comparable_runs")
        if matching is not None and comparable is not None:
            parts.append(f"{matching}/{comparable} runs matched")

        # Include confidence
        confidence = normalized.get("confidence")
        if confidence is not None:
            try:
                parts.append(f"Confidence: {float(confidence):.0%}")
            except (TypeError, ValueError):
                parts.append(f"Confidence: {confidence}")

        # Include failure type
        failure_type = normalized.get("failure_type")
        if failure_type:
            parts.append(f"Type: {failure_type}")

        # Include common tests or signature
        common_tests = normalized.get("permafail_tests") or normalized.get("all_common_tests")
        if common_tests and isinstance(common_tests, list) and len(common_tests) > 0:
            parts.append(f"Common test(s): {', '.join(common_tests[:3])}")
        elif "common_signature" in normalized:
            parts.append("Common signature detected")

        normalized["reason"] = "; ".join(parts) if parts else "Permafail detected (no details available)"

    return normalized


def init_db(db_path=None):
    """Initialize database and create tables if they don't exist

    Args:
        db_path: Optional path to database file. Defaults to ~/.local/share/pr-ci-dashboard/dashboard.db

    Raises:
        RuntimeError: If database initialization fails.
    """
    path = db_path or DB_PATH

    # Ensure directory exists
    db_dir = os.path.dirname(path)
    if db_dir and not os.path.exists(db_dir):
        try:
            os.makedirs(db_dir, exist_ok=True)
        except OSError as e:
            raise RuntimeError(f"Failed to initialize database at {path}: Cannot create directory {db_dir}: {e}")

    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS job_analyses (
                job_url TEXT PRIMARY KEY,
                pr_number INTEGER,
                repo TEXT,
                job_name TEXT,
                signature TEXT,
                analyzed_at TIMESTAMP,
                permafail_result TEXT,
                override BOOLEAN DEFAULT 0 CHECK (override IN (0, 1))
            )
        """)

        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS auto_retest (
                pr_key TEXT PRIMARY KEY,
                enabled BOOLEAN NOT NULL CHECK (enabled IN (0, 1)),
                updated_at TIMESTAMP,
                ai_enabled BOOLEAN NOT NULL DEFAULT 0 CHECK (ai_enabled IN (0, 1)),
                failure_threshold INTEGER NOT NULL DEFAULT {DEFAULT_FAILURE_THRESHOLD}
            )
        """)

        # Migrate databases created before the per-PR AI switch and threshold
        existing_columns = {row[1] for row in cursor.execute("PRAGMA table_info(auto_retest)")}
        if 'ai_enabled' not in existing_columns:
            cursor.execute("ALTER TABLE auto_retest ADD COLUMN "
                           "ai_enabled BOOLEAN NOT NULL DEFAULT 0 CHECK (ai_enabled IN (0, 1))")
        if 'failure_threshold' not in existing_columns:
            cursor.execute("ALTER TABLE auto_retest ADD COLUMN failure_threshold "
                           f"INTEGER NOT NULL DEFAULT {DEFAULT_FAILURE_THRESHOLD}")

        for column in ("enabled_by", "enabled_at", "ai_enabled_by", "ai_enabled_at", "ai_enabled_subject", "ai_paused_at"):
            if column not in existing_columns:
                cursor.execute(f"ALTER TABLE auto_retest ADD COLUMN {column} TEXT")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS monitor_retests (
                pr_key TEXT NOT NULL, job TEXT NOT NULL, until REAL NOT NULL,
                pending INTEGER NOT NULL, run_key TEXT, PRIMARY KEY (pr_key, job)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS monitor_analyses (
                work_key TEXT PRIMARY KEY, pr_key TEXT NOT NULL, subject TEXT NOT NULL,
                actor TEXT, enabled_at TEXT NOT NULL, data TEXT NOT NULL,
                status TEXT NOT NULL, created REAL NOT NULL, task_id TEXT
            )
        """)
        analysis_columns = {row[1] for row in cursor.execute("PRAGMA table_info(monitor_analyses)")}
        for column, definition in (
            ("attempts", "INTEGER NOT NULL DEFAULT 1"),
            ("retry_at", "REAL"),
            ("error", "TEXT"),
        ):
            if column not in analysis_columns:
                cursor.execute(f"ALTER TABLE monitor_analyses ADD COLUMN {column} {definition}")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chai_tokens (
                subject TEXT PRIMARY KEY,
                ciphertext BLOB NOT NULL
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP,
                actor TEXT,
                action TEXT,
                target TEXT,
                result TEXT
            )
        """)

        conn.commit()
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to initialize database at {path}: {e}")
    finally:
        if conn:
            conn.close()


def store_analysis(job_url, pr_number, repo, job_name, signature, permafail_result, db_path=None):
    """
    Store permafail analysis result in database

    Args:
        job_url: Prow job URL (primary key)
        pr_number: PR number
        repo: Repository (e.g., "openshift/ovn-kubernetes")
        job_name: Job name (e.g., "e2e-aws-ovn")
        signature: Failure signature dict
        permafail_result: Analysis result dict
        db_path: Optional database path (defaults to DB_PATH)

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    permafail_result = normalize_permafail_result(permafail_result)
    conn = None
    try:
        conn = sqlite3.connect(path)
        _insert_analysis(conn, job_url, pr_number, repo, job_name, signature, permafail_result)

        conn.commit()
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to store analysis for {job_url}: {e}")
    finally:
        if conn:
            conn.close()


def _insert_analysis(conn, job_url, pr_number, repo, job_name, signature, permafail_result):
    conn.execute("""
        INSERT OR REPLACE INTO job_analyses
        (job_url, pr_number, repo, job_name, signature, analyzed_at, permafail_result, override)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0)
    """, (
        job_url,
        pr_number,
        repo,
        job_name,
        json.dumps(signature),
        datetime.now(UTC).isoformat(),
        json.dumps(permafail_result)
    ))


def get_permafail_status(job_urls, db_path=None):
    """
    Get permafail status for multiple job URLs

    Args:
        job_urls: List of Prow job URLs to check
        db_path: Optional database path (defaults to DB_PATH)

    Returns:
        dict: Map of job_url -> {permafail: bool, reason: str, override: bool}
              Only includes URLs that have cached analysis

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()

        # Handle empty list case
        if not job_urls:
            return {}

        # Use parameterized query with IN clause
        placeholders = ','.join('?' * len(job_urls))
        query = f"SELECT job_url, permafail_result, override FROM job_analyses WHERE job_url IN ({placeholders})"

        cursor.execute(query, job_urls)
        rows = cursor.fetchall()

        result = {}
        for row in rows:
            job_url = row[0]
            try:
                permafail_result = json.loads(row[1])
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Invalid JSON in database for job {job_url}: {e}")
            permafail_result = normalize_permafail_result(permafail_result)
            override = bool(row[2])

            full = dict(permafail_result)
            full["permafail"] = is_permafail_result(permafail_result)
            full["override"] = override
            result[job_url] = full

        return result
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to get permafail status: {e}")
    finally:
        if conn:
            conn.close()


def get_pr_permafail_status(repo, pr_number, db_path=None):
    """
    Get permafail status for all jobs in a PR

    Args:
        repo: Repository (e.g., "openshift/ovn-kubernetes")
        pr_number: PR number
        db_path: Optional database path (defaults to DB_PATH)

    Returns:
        dict: Map of job_name -> {permafail: bool, reason: str, override: bool, job_urls: list}
              Groups all URLs for the same job_name together
              Only includes jobs that have at least one cached permafail=True result

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()

        # Query all analyses for this PR
        query = """
            SELECT job_name, job_url, permafail_result, override
            FROM job_analyses
            WHERE repo = ? AND pr_number = ?
        """

        cursor.execute(query, (repo, pr_number))
        rows = cursor.fetchall()

        # Group by job_name
        jobs = {}
        for row in rows:
            job_name = row[0]
            job_url = row[1]
            try:
                permafail_result = json.loads(row[2])
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Invalid JSON in database for job {job_url}: {e}")
            permafail_result = normalize_permafail_result(permafail_result)
            override = bool(row[3])

            # Only include if permafail=True (ignore non-permafail cached results)
            if is_permafail_result(permafail_result) and not override:
                if job_name not in jobs:
                    full = dict(permafail_result)
                    full["permafail"] = True
                    full["override"] = False
                    full["job_urls"] = []
                    jobs[job_name] = full
                jobs[job_name]["job_urls"].append(job_url)

        return jobs
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to get PR permafail status: {e}")
    finally:
        if conn:
            conn.close()


def set_override(job_url, db_path=None):
    """
    Set override flag for a job URL to mark it as acknowledged/overridden

    Args:
        job_url: Prow job URL
        db_path: Optional database path (defaults to DB_PATH)

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()

        cursor.execute(
            "UPDATE job_analyses SET override = 1 WHERE job_url = ?",
            (job_url,)
        )

        conn.commit()
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to set override for {job_url}: {e}")
    finally:
        if conn:
            conn.close()


def clear_override(job_url, db_path=None):
    """
    Clear override flag for a job URL

    Args:
        job_url: Prow job URL
        db_path: Optional database path (defaults to DB_PATH)

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()

        cursor.execute(
            "UPDATE job_analyses SET override = 0 WHERE job_url = ?",
            (job_url,)
        )

        conn.commit()
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to clear override for {job_url}: {e}")
    finally:
        if conn:
            conn.close()


def delete_cached_analyses(job_urls, db_path=None):
    """
    Delete cached analysis for multiple job URLs

    Args:
        job_urls: List of Prow job URLs to delete
        db_path: Optional database path (defaults to DB_PATH)

    Returns:
        int: Number of records deleted

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()

        deleted_count = 0
        for url in job_urls:
            cursor.execute("DELETE FROM job_analyses WHERE job_url = ?", (url,))
            deleted_count += cursor.rowcount

        conn.commit()
        return deleted_count
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to delete cached analyses: {e}")
    finally:
        if conn:
            conn.close()


_MONITOR_FIELDS = (
    "enabled", "ai_enabled", "failure_threshold",
    "enabled_by", "enabled_at", "ai_enabled_by", "ai_enabled_at", "ai_enabled_subject", "ai_paused_at",
)
_MONITOR_DEFAULTS = dict.fromkeys(_MONITOR_FIELDS)
_MONITOR_DEFAULTS.update(enabled=False, ai_enabled=False, failure_threshold=DEFAULT_FAILURE_THRESHOLD,
                         ai_needs_reconnect=False)
_MONITOR_SELECT = f"SELECT pr_key, {', '.join(_MONITOR_FIELDS)} FROM auto_retest"


def _monitor_record(row):
    if row is None:
        return _MONITOR_DEFAULTS.copy()
    result = dict(zip(_MONITOR_FIELDS, row[1:]))
    for field in ("enabled", "ai_enabled"):
        result[field] = bool(result[field])
    result["ai_needs_reconnect"] = bool(result["ai_enabled"] and (
        result["ai_paused_at"] or not result["ai_enabled_subject"]
    ))
    if result["failure_threshold"] is None:
        result["failure_threshold"] = DEFAULT_FAILURE_THRESHOLD
    return result


def get_auto_retest_state(db_path=None, *, include_subjects=False):
    """Get shared monitor settings and attribution keyed by PR."""
    conn = None
    try:
        conn = sqlite3.connect(db_path or DB_PATH)
        state = {row[0]: _monitor_record(row) for row in conn.execute(_MONITOR_SELECT)}
        if not include_subjects:
            for record in state.values():
                record.pop("ai_enabled_subject")
                record.pop("ai_paused_at")
        return state
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to get auto-retest state: {e}") from e
    finally:
        if conn is not None:
            conn.close()


def set_auto_retest_state(pr_key, enabled=None, ai_enabled=None, failure_threshold=None,
                          db_path=None, *, actor=None, reason=None, subject=None):
    """Patch specified fields and audit actual changes in one write transaction."""
    conn = None
    try:
        conn = sqlite3.connect(db_path or DB_PATH)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"{_MONITOR_SELECT} WHERE pr_key = ?", (pr_key,)).fetchone()
            state = _monitor_record(row)
            now = datetime.now(UTC).isoformat()
            changes = {}
            for field, value in (
                ("enabled", enabled), ("ai_enabled", ai_enabled),
                ("failure_threshold", failure_threshold),
            ):
                if value is not None and value != state[field]:
                    changes[field] = value
                    state[field] = value
                    if field != "failure_threshold":
                        state[f"{field}_by"] = actor
                        state[f"{field}_at"] = now if actor else None

            if "ai_enabled" in changes:
                state["ai_enabled_subject"] = subject if ai_enabled else None
                state["ai_paused_at"] = None
                state["ai_needs_reconnect"] = bool(ai_enabled and not subject)

            if changes or (row is None and actor is None):
                conn.execute("""
                    INSERT INTO auto_retest (
                        pr_key, updated_at, enabled, ai_enabled, failure_threshold,
                        enabled_by, enabled_at, ai_enabled_by, ai_enabled_at, ai_enabled_subject, ai_paused_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pr_key) DO UPDATE SET
                        updated_at = excluded.updated_at,
                        enabled = excluded.enabled,
                        ai_enabled = excluded.ai_enabled,
                        failure_threshold = excluded.failure_threshold,
                        enabled_by = excluded.enabled_by,
                        enabled_at = excluded.enabled_at,
                        ai_enabled_by = excluded.ai_enabled_by,
                        ai_enabled_at = excluded.ai_enabled_at,
                        ai_enabled_subject = excluded.ai_enabled_subject,
                        ai_paused_at = excluded.ai_paused_at
                """, (pr_key, now, *(state[field] for field in _MONITOR_FIELDS)))

            if actor is not None:
                if "enabled" in changes:
                    action = "auto-retest-enable" if enabled else "auto-retest-disable"
                    _insert_audit(conn, actor, action, pr_key, reason or "no reason given", now)
                config_changes = [
                    f"{key}={changes[key]}" for key in ("ai_enabled", "failure_threshold") if key in changes
                ]
                if config_changes:
                    _insert_audit(conn, actor, "auto-retest-config", pr_key, "; ".join(config_changes), now)
            return state
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to set auto-retest state for {pr_key}: {e}") from e
    finally:
        if conn is not None:
            conn.close()


def _insert_audit(conn, actor, action, target, result, timestamp):
    conn.execute("""
        INSERT INTO audit_log (timestamp, actor, action, target, result)
        VALUES (?, ?, ?, ?, ?)
    """, (timestamp, str(actor)[:200], str(action)[:50], str(target)[:500], str(result)[:500]))


def record_audit(actor, action, target, result, db_path=None):
    """
    Append an audit log entry. Never raises: audit failures are printed but
    must not break the audited operation.

    Args:
        actor: Identity string (google email, github login, or "anonymous")
        action: What happened (e.g. "retest", "analyze", "override")
        target: What it happened to (e.g. "openshift/origin#123 [e2e-aws]")
        result: Outcome (e.g. "success", "error: ...")
        db_path: Optional database path (defaults to DB_PATH)
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        _insert_audit(conn, actor, action, target, result, datetime.now(UTC).isoformat())
        conn.commit()
    except sqlite3.Error as e:
        print(f"[ERROR] Failed to record audit entry ({action} by {actor}): {e}")
    finally:
        if conn:
            conn.close()


def get_audit_log(limit=100, db_path=None):
    """
    Fetch the most recent audit entries, newest first.

    Returns:
        list of dicts: {id, timestamp, actor, action, target, result}

    Raises:
        RuntimeError: If database operation fails
    """
    path = db_path or DB_PATH
    conn = None
    try:
        conn = sqlite3.connect(path)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, timestamp, actor, action, target, result
            FROM audit_log ORDER BY id DESC LIMIT ?
        """, (max(1, min(int(limit), 1000)),))
        return [
            {"id": r[0], "timestamp": r[1], "actor": r[2],
             "action": r[3], "target": r[4], "result": r[5]}
            for r in cursor.fetchall()
        ]
    except sqlite3.Error as e:
        raise RuntimeError(f"Failed to read audit log: {e}")
    finally:
        if conn:
            conn.close()
