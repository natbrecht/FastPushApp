"""SQLite WAL journal and state transitions for Gallery Slimmer."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .log import get_logger

ALL_STATES = frozenset(
    {
        "PENDING",
        "PULLING",
        "PULLED",
        "SKIPPED",
        "ENCODING",
        "ENCODED",
        "VERIFIED",
        "NEEDS_REVIEW",
        "KEEP_ORIGINAL",
        "PILOT_PUSHED",
        "PUSHING",
        "PUSHED",
        "SWAPPING",
        "SWAPPED",
        "DONE",
        "FAILED",
        "RESTORED",
    }
)

TERMINAL_STATES = frozenset(
    {
        "DONE",
        "SKIPPED",
        "KEEP_ORIGINAL",
        "NEEDS_REVIEW",
        "FAILED",
        "PILOT_PUSHED",
        "RESTORED",
    }
)

LOCAL_BACKLOG_STATES = frozenset({"PULLED", "ENCODING", "ENCODED", "VERIFIED"})

TRIAGE_STATES = ("NEEDS_REVIEW", "FAILED", "KEEP_ORIGINAL", "SKIPPED")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  media_id          INTEGER NOT NULL,
  phone_path        TEXT    NOT NULL,
  name              TEXT    NOT NULL,
  src_size          INTEGER NOT NULL,
  date_taken        INTEGER NOT NULL,
  phone_mtime       TEXT,
  src_sha256        TEXT,
  archive_path      TEXT,
  hdr               TEXT,
  cq                INTEGER,
  cq_override       INTEGER,
  force_accept      INTEGER NOT NULL DEFAULT 0,
  triaged_dismissed INTEGER NOT NULL DEFAULT 0,
  out_path          TEXT,
  out_size          INTEGER,
  out_sha256        TEXT,
  vmaf              REAL,
  state             TEXT    NOT NULL,
  skip_reason       TEXT,
  error             TEXT,
  attempts          INTEGER NOT NULL DEFAULT 0,
  created_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL,
  UNIQUE(phone_path, src_size, date_taken)
);

CREATE INDEX IF NOT EXISTS idx_jobs_state_order ON jobs(state, date_taken ASC, name ASC);
"""


class Journal:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(SCHEMA_SQL)
            self._ensure_columns_locked()
            self._conn.commit()

    def _ensure_columns_locked(self) -> None:
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()}
        migrations = (
            ("cq_override", "INTEGER"),
            ("force_accept", "INTEGER NOT NULL DEFAULT 0"),
            ("triaged_dismissed", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col_name, col_def in migrations:
            if col_name not in cols:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def};")
        if "encode_profile" not in cols:
            # Paradigm marker (2026-11-16, see CHANGES.md): everything already encoded at this
            # point used the old fixed-CQ36 / 40 Mbps / sampled-VMAF settings. New encodes are
            # stamped with cfg.encode_profile ("cq40-ladder") by the pipeline.
            self._conn.execute("ALTER TABLE jobs ADD COLUMN encode_profile TEXT;")
            self._conn.execute(
                "UPDATE jobs SET encode_profile = 'cq36-v1' "
                "WHERE out_size IS NOT NULL OR state IN ('DONE', 'PILOT_PUSHED', 'RESTORED', 'VERIFIED');"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def find_by_identity(self, phone_path: str, src_size: int, date_taken: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE phone_path = ? AND src_size = ? AND date_taken = ?",
                (phone_path, src_size, date_taken),
            ).fetchone()
            return dict(row) if row else None

    def upsert_pending(
        self,
        media_id: int,
        phone_path: str,
        name: str,
        src_size: int,
        date_taken: int,
    ) -> dict[str, Any]:
        """Insert as PENDING if not present; if present and non-terminal, refresh media_id if needed."""
        now = self._now_ms()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM jobs WHERE phone_path = ? AND src_size = ? AND date_taken = ?",
                (phone_path, src_size, date_taken),
            ).fetchone()
            if existing is not None:
                row_dict = dict(existing)
                if row_dict["media_id"] != media_id and row_dict["state"] not in TERMINAL_STATES:
                    self._conn.execute(
                        "UPDATE jobs SET media_id = ?, updated_at = ? WHERE id = ?",
                        (media_id, now, row_dict["id"]),
                    )
                    self._conn.commit()
                    row_dict["media_id"] = media_id
                return row_dict

            cur = self._conn.execute(
                """
                INSERT INTO jobs (
                    media_id, phone_path, name, src_size, date_taken,
                    state, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?)
                """,
                (media_id, phone_path, name, src_size, date_taken, now, now),
            )
            self._conn.commit()
            job_id = cur.lastrowid
            get_logger().info("JOB #%d CREATED -> PENDING (%s, %d bytes)", job_id, name, src_size)
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row)

    def transition(
        self,
        job_id: int,
        new_state: str,
        *,
        expected_state: str | None = None,
        increment_attempts: bool = False,
        **fields: Any,
    ) -> bool:
        """Atomically update a job's state (and optional fields). Returns True if updated."""
        if new_state not in ALL_STATES:
            raise ValueError(f"Invalid state: {new_state}")
        now = self._now_ms()
        with self._lock:
            prev_row = self._conn.execute(
                "SELECT state, name, attempts FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if prev_row is None:
                return False
            prev_state = prev_row["state"]
            name = prev_row["name"]
            if expected_state is not None and prev_state != expected_state:
                return False

            sets = ["state = ?", "updated_at = ?"]
            params: list[Any] = [new_state, now]

            if increment_attempts:
                sets.append("attempts = attempts + 1")

            for k, v in fields.items():
                sets.append(f"{k} = ?")
                params.append(v)

            sql = f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?"
            params.append(job_id)
            if expected_state is not None:
                sql += " AND state = ?"
                params.append(expected_state)

            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            if cur.rowcount != 1:
                return False

            extra_info = ""
            if "skip_reason" in fields and fields["skip_reason"]:
                extra_info += f" reason={fields['skip_reason']}"
            if "error" in fields and fields["error"]:
                extra_info += f" error={fields['error']}"
            get_logger().info(
                "JOB #%d (%s): %s -> %s%s",
                job_id,
                name,
                prev_state,
                new_state,
                extra_info,
            )
            return True

    def claim_next(self, from_states: tuple[str, ...], to_state: str) -> dict[str, Any] | None:
        """Atomically claim the oldest job (date_taken ASC, name ASC) in `from_states`."""
        if to_state not in ALL_STATES:
            raise ValueError(f"Invalid target state: {to_state}")
        placeholders = ",".join("?" for _ in from_states)
        now = self._now_ms()
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE state IN ({placeholders})
                ORDER BY date_taken ASC, name ASC
                LIMIT 1
                """,
                from_states,
            ).fetchone()
            if row is None:
                return None
            job_id = row["id"]
            prev_state = row["state"]
            name = row["name"]
            cur = self._conn.execute(
                "UPDATE jobs SET state = ?, updated_at = ? WHERE id = ? AND state = ?",
                (to_state, now, job_id, prev_state),
            )
            self._conn.commit()
            if cur.rowcount != 1:
                return None
            get_logger().info("JOB #%d (%s): %s -> %s (claimed)", job_id, name, prev_state, to_state)
            updated = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(updated) if updated else None

    def peek_oldest(self, states: tuple[str, ...]) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in states)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE state IN ({placeholders})
                ORDER BY date_taken ASC, name ASC
                LIMIT 1
                """,
                states,
            ).fetchone()
            return dict(row) if row else None

    def list_by_state(self, state: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE state = ? ORDER BY date_taken ASC, name ASC",
                (state,),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_by_states(self, states: set[str] | frozenset[str] | tuple[str, ...]) -> int:
        placeholders = ",".join("?" for _ in states)
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM jobs WHERE state IN ({placeholders})",
                tuple(states),
            ).fetchone()
            return int(row["c"]) if row else 0

    def local_backlog_count(self) -> int:
        return self.count_by_states(LOCAL_BACKLOG_STATES)

    def state_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS c FROM jobs GROUP BY state"
            ).fetchall()
            return {r["state"]: int(r["c"]) for r in rows}

    def set_triaged_dismissed(self, job_id: int, dismissed: bool = True) -> dict[str, Any] | None:
        now = self._now_ms()
        flag = 1 if dismissed else 0
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE jobs SET triaged_dismissed = ?, updated_at = ? WHERE id = ?",
                (flag, now, job_id),
            )
            self._conn.commit()
            get_logger().info("JOB #%d (%s): triaged_dismissed=%d", job_id, row["name"], flag)
            updated = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(updated) if updated else None

    def dismiss_triage_state(self, state: str) -> list[str]:
        if state not in TRIAGE_STATES:
            raise ValueError(f"Unsupported triage state for bulk dismiss: {state}")
        now = self._now_ms()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, name FROM jobs WHERE state = ? AND triaged_dismissed = 0",
                (state,),
            ).fetchall()
            if not rows:
                return []
            self._conn.execute(
                "UPDATE jobs SET triaged_dismissed = 1, updated_at = ? WHERE state = ? AND triaged_dismissed = 0",
                (now, state),
            )
            self._conn.commit()
            names = [str(r["name"]) for r in rows]
            get_logger().info("Dismissed %d triage job(s) in state %s", len(names), state)
            return names

    def triage_preview_paths(self) -> dict[int, tuple[str | None, str | None]]:
        """Return `{job_id: (archive_path, out_path)}` for active triage items."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, archive_path, out_path
                FROM jobs
                WHERE state IN ('NEEDS_REVIEW', 'FAILED', 'KEEP_ORIGINAL', 'SKIPPED')
                  AND triaged_dismissed = 0
                """
            ).fetchall()
            return {int(r["id"]): (r["archive_path"], r["out_path"]) for r in rows}

    def apply_triage_retry(
        self,
        job_id: int,
        target_state: str,
        *,
        cq_override: int | None = None,
        force_accept: bool = False,
    ) -> bool:
        if target_state not in ("PENDING", "PULLED", "SWAPPED"):
            raise ValueError(f"Invalid triage retry target state: {target_state}")
        return self.transition(
            job_id,
            target_state,
            attempts=0,
            error=None,
            skip_reason=None,
            cq_override=cq_override,
            force_accept=1 if force_accept else 0,
            triaged_dismissed=0,
        )

    def summary_stats(self) -> dict[str, Any]:
        """Compute counts and byte totals for status CLI and phone report."""
        with self._lock:
            q_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(src_size), 0) AS total_bytes
                FROM jobs
                WHERE state IN ('PENDING', 'PULLING', 'PULLED', 'ENCODING', 'ENCODED', 'VERIFIED', 'PUSHING', 'PUSHED', 'SWAPPING', 'SWAPPED')
                """
            ).fetchone()
            done_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(src_size), 0) AS before_bytes,
                       COALESCE(SUM(out_size), 0) AS after_bytes
                FROM jobs
                WHERE state IN ('DONE', 'PILOT_PUSHED')
                """
            ).fetchone()
            recent_rows = self._conn.execute(
                """
                SELECT id, name, src_size AS before, out_size AS after, state, CAST(updated_at / 1000 AS INTEGER) AS ts
                FROM jobs
                WHERE state IN ('DONE', 'PILOT_PUSHED', 'RESTORED') AND out_size IS NOT NULL
                ORDER BY updated_at DESC
                """
            ).fetchall()
            error_rows = self._conn.execute(
                """
                SELECT id, name, state, COALESCE(error, skip_reason, state) AS msg
                FROM jobs
                WHERE state IN ('FAILED', 'NEEDS_REVIEW') AND triaged_dismissed = 0
                ORDER BY updated_at DESC
                LIMIT 10
                """
            ).fetchall()

            triage_counts = {st: 0 for st in TRIAGE_STATES}
            tc_rows = self._conn.execute(
                """
                SELECT state, COUNT(*) AS c
                FROM jobs
                WHERE state IN ('NEEDS_REVIEW', 'FAILED', 'KEEP_ORIGINAL', 'SKIPPED')
                  AND triaged_dismissed = 0
                GROUP BY state
                """
            ).fetchall()
            for r in tc_rows:
                triage_counts[str(r["state"])] = int(r["c"])

            triage_rows = self._conn.execute(
                """
                SELECT id, name, state,
                       COALESCE(error, skip_reason, state) AS reason,
                       src_size AS before,
                       out_size AS after,
                       COALESCE(hdr, '') AS hdr,
                       cq,
                       vmaf,
                       attempts,
                       CAST(updated_at / 1000 AS INTEGER) AS ts
                FROM jobs
                WHERE state IN ('NEEDS_REVIEW', 'FAILED', 'KEEP_ORIGINAL', 'SKIPPED')
                  AND triaged_dismissed = 0
                ORDER BY
                    CASE state
                        WHEN 'NEEDS_REVIEW' THEN 0
                        WHEN 'FAILED' THEN 1
                        WHEN 'KEEP_ORIGINAL' THEN 2
                        WHEN 'SKIPPED' THEN 3
                        ELSE 4
                    END,
                    updated_at DESC
                LIMIT 120
                """
            ).fetchall()

            triage_items: list[dict[str, Any]] = []
            for r in triage_rows:
                st = str(r["state"])
                reason = str(r["reason"] or st)
                cq_val = int(r["cq"]) if r["cq"] is not None else None
                vmaf_val = round(float(r["vmaf"]), 2) if r["vmaf"] is not None else None
                is_low_vmaf = st == "NEEDS_REVIEW" and reason.startswith("low_vmaf:")
                can_force_accept = st == "KEEP_ORIGINAL" or is_low_vmaf
                can_lower_cq = is_low_vmaf and (cq_val is None or cq_val > 10)
                can_higher_cq = st == "KEEP_ORIGINAL" and (cq_val is None or cq_val < 50)
                triage_items.append(
                    {
                        "id": int(r["id"]),
                        "name": str(r["name"]),
                        "state": st,
                        "reason": reason,
                        "before": int(r["before"]),
                        "after": int(r["after"]) if r["after"] is not None else None,
                        "hdr": str(r["hdr"] or ""),
                        "cq": cq_val,
                        "vmaf": vmaf_val,
                        "attempts": int(r["attempts"] or 0),
                        "ts": int(r["ts"] or 0),
                        "canForceAccept": can_force_accept,
                        "canRetryLowerCq": can_lower_cq,
                        "canRetryHigherCq": can_higher_cq,
                    }
                )

            return {
                "queueCount": int(q_row["cnt"]) if q_row else 0,
                "queueBytes": int(q_row["total_bytes"]) if q_row else 0,
                "doneCount": int(done_row["cnt"]) if done_row else 0,
                "bytesBefore": int(done_row["before_bytes"]) if done_row else 0,
                "bytesAfter": int(done_row["after_bytes"]) if done_row else 0,
                "recent": [dict(r) for r in recent_rows],
                "errors": [dict(r) for r in error_rows],
                "triageCounts": triage_counts,
                "triage": triage_items,
            }
