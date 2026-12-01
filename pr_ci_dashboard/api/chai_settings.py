"""Settings and credential selection for Chai analysis."""
import os
import re
import sqlite3
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from ..utils import session_store
from ..utils.chai import ChaiAuthError, ChaiClient, ChaiError
from ..utils.chai_tokens import ChaiTokens
from ..utils.db import DB_PATH, get_auto_retest_state


chai_bp = Blueprint("chai", __name__)


def chai_enabled():
    return bool(os.getenv("CHAI_MCP_ENDPOINT"))


def token_store(db_path):
    key_file = os.getenv("CHAI_TOKEN_KEYS_FILE")
    try:
        keys = Path(key_file).read_text().strip() if key_file else os.getenv("CHAI_TOKEN_KEYS", "")
        return ChaiTokens(db_path or DB_PATH, keys)
    except (OSError, ValueError):
        raise ChaiError("Chai credential storage is unavailable") from None


def google_subject():
    return (session_store.get_session_google() or {}).get("sub")


def user_client(data, pr_number, db_path):
    subject = google_subject()
    if not subject:
        raise ChaiAuthError("Sign in with Google to use Chai")
    store = token_store(db_path)
    token, ciphertext = store.snapshot(subject)
    on_rejection = None
    if data.get("automatic"):
        key = f"{data['repo']}/{pr_number}"
        settings = get_auto_retest_state(db_path, include_subjects=True).get(key, {})
        # During the browser transition, only the initiating user's session may run automation.
        if not settings.get("ai_enabled") or settings.get("ai_enabled_subject") != subject:
            raise ChaiAuthError("Automatic analysis can only run for the teammate who enabled it")
        if settings.get("ai_needs_reconnect"):
            raise ChaiAuthError("Reconnect your Chai token in Settings")

        def on_rejection():
            store.pause_analysis(key, subject, ciphertext, enabled_at=settings["ai_enabled_at"])

    if not token:
        if on_rejection:
            on_rejection()
        raise ChaiAuthError("Connect your personal Chai token in Settings")
    return ChaiClient(os.environ["CHAI_MCP_ENDPOINT"], token), on_rejection


def public_monitor_record(record, subject):
    owner = record.pop("ai_enabled_subject", None)
    record.pop("ai_paused_at", None)
    if chai_enabled():
        record["ai_can_run_here"] = bool(subject and owner == subject and not record["ai_needs_reconnect"])
    else:
        record.pop("ai_needs_reconnect", None)
    return record


@chai_bp.route("/api/chai/token", methods=["GET", "POST", "DELETE"])
def chai_token():
    if not chai_enabled() and request.method == "GET":
        return jsonify(enabled=False, connected=False)
    if not chai_enabled():
        return jsonify(error="Chai analysis is disabled"), 503
    subject = google_subject()
    if not subject:
        return jsonify(error="Sign in with Google to manage your Chai token"), 403

    try:
        store = token_store(current_app.config.get("DB_PATH"))
        if request.method == "POST":
            body = request.get_json(silent=True)
            token = body.get("token") if isinstance(body, dict) else None
            token = token.strip() if isinstance(token, str) else ""
            if not re.fullmatch(r"[!-~]{1,8192}", token):
                return jsonify(error="Enter a valid Chai token"), 400
            store.put(subject, token)
        elif request.method == "DELETE":
            store.delete(subject)
        return jsonify(enabled=True, connected=bool(store.get(subject))), 200, {"Cache-Control": "no-store"}
    except (ChaiError, sqlite3.Error):
        return jsonify(error="Chai credential storage is unavailable"), 503
