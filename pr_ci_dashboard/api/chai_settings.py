"""Settings and credential selection for Chai analysis."""
import os
import re
import sqlite3
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from ..utils import session_store
from ..utils.chai import ChaiAuthError, ChaiClient, ChaiError
from ..utils.chai_tokens import ChaiTokens
from ..utils.db import DB_PATH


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


def user_client(db_path):
    subject = google_subject()
    if not subject:
        raise ChaiAuthError("Sign in with Google to use Chai")
    try:
        token = token_store(db_path).get(subject)
    except sqlite3.Error:
        raise ChaiError("Chai credential storage is unavailable") from None
    if not token:
        raise ChaiAuthError("Connect your personal Chai token in Settings")
    return ChaiClient(os.environ["CHAI_MCP_ENDPOINT"], token)


def public_monitor_record(record):
    record.pop("ai_enabled_subject", None)
    record.pop("ai_paused_at", None)
    if not chai_enabled():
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
