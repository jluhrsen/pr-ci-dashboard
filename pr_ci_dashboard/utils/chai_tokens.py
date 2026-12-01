"""Encrypted, identity-scoped Chai credentials."""
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .chai import ChaiError
from .db import _insert_audit


class ChaiTokens:
    def __init__(self, db_path, key_ring):
        self.db_path = db_path
        self.cipher = MultiFernet([Fernet(key.strip()) for key in key_ring.split(",")])

    def put(self, subject, token):
        ciphertext = self.cipher.encrypt(token.encode())
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO chai_tokens VALUES (?, ?) "
                "ON CONFLICT(subject) DO UPDATE SET ciphertext = excluded.ciphertext",
                (subject, ciphertext),
            )

            conn.execute("UPDATE auto_retest SET ai_paused_at = NULL WHERE ai_enabled_subject = ?", (subject,))

    def snapshot(self, subject):
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute("SELECT ciphertext FROM chai_tokens WHERE subject = ?", (subject,)).fetchone()
        if row is None:
            return None, None
        try:
            return self.cipher.decrypt(row[0]).decode(), row[0]
        except InvalidToken:
            raise ChaiError("Chai credential could not be decrypted") from None

    def get(self, subject):
        return self.snapshot(subject)[0]

    def pause_analysis(self, pr_key, subject, ciphertext, *, enabled_at=None):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC).isoformat()
            row = conn.execute("""
                SELECT ai_enabled_by FROM auto_retest
                WHERE pr_key = ? AND ai_enabled = 1 AND ai_enabled_subject = ?
                    AND ai_paused_at IS NULL
                    AND (? IS NULL OR ai_enabled_at = ?)
                    AND (SELECT ciphertext FROM chai_tokens WHERE subject = ?) IS ?
            """, (pr_key, subject, enabled_at, enabled_at, subject, ciphertext)).fetchone()
            if row is not None:
                conn.execute("UPDATE auto_retest SET ai_paused_at = ? WHERE pr_key = ?", (now, pr_key))
                _insert_audit(conn, row[0] or "Unknown", "chai-analysis-paused", pr_key,
                              "Chai token needs reconnect", now)
            return row is not None

    def delete(self, subject):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("DELETE FROM chai_tokens WHERE subject = ?", (subject,))
            now = datetime.now(UTC).isoformat()
            paused = conn.execute("""
                SELECT pr_key, ai_enabled_by FROM auto_retest
                WHERE ai_enabled = 1 AND ai_enabled_subject = ? AND ai_paused_at IS NULL
            """, (subject,)).fetchall()
            for pr_key, actor in paused:
                conn.execute("UPDATE auto_retest SET ai_paused_at = ? WHERE pr_key = ?", (now, pr_key))
                _insert_audit(conn, actor or "Unknown", "chai-analysis-paused", pr_key,
                              "Chai token removed", now)

    def rotate(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT subject, ciphertext FROM chai_tokens").fetchall()
            conn.executemany(
                "UPDATE chai_tokens SET ciphertext = ? WHERE subject = ?",
                [(self.cipher.rotate(ciphertext), subject) for subject, ciphertext in rows],
            )
