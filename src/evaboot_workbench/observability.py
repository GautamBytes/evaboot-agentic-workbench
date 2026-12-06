"""SQLite-backed local trace & evaluation store using a Langfuse-compatible JSON schema.

Stores traces, hierarchical observations (span, generation, tool, event), and scores
locally so every run across Audience Policy Tests, Export Review & Resume, and
Memory-Backed Outreach Drafts is inspectable in the local trace viewer and exportable
as Langfuse-compatible JSON without requiring a running Langfuse server.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import time
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ObservationHandle:
    obs_id: str
    trace_id: str
    started_perf: float
    output: dict[str, Any] | None = None
    status: str = "OK"
    level: str = "DEFAULT"
    model: str | None = None
    usage: dict[str, int] | None = None


class TraceStore:
    """Durable SQLite trace store with Langfuse-compatible trace/observation/score schema."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        if str(self.db_path) != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS traces (
                    trace_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    session_id TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    status TEXT NOT NULL DEFAULT 'RUNNING',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    outcome_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS observations (
                    obs_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    parent_obs_id TEXT,
                    obs_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    latency_ms REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OK',
                    level TEXT NOT NULL DEFAULT 'DEFAULT',
                    model TEXT,
                    input_json TEXT NOT NULL DEFAULT '{}',
                    output_json TEXT NOT NULL DEFAULT '{}',
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY (trace_id) REFERENCES traces(trace_id)
                );

                CREATE TABLE IF NOT EXISTS scores (
                    score_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    obs_id TEXT,
                    name TEXT NOT NULL,
                    value REAL NOT NULL,
                    data_type TEXT NOT NULL DEFAULT 'NUMERIC',
                    comment TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (trace_id) REFERENCES traces(trace_id)
                );
                """
            )

    def start_trace(
        self,
        name: str,
        *,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO traces (trace_id, name, session_id, started_at, status, metadata_json)
                VALUES (?, ?, ?, ?, 'RUNNING', ?)
                """,
                (trace_id, name, session_id, utc_now_iso(), json.dumps(metadata or {})),
            )
        return trace_id

    def finish_trace(
        self,
        trace_id: str,
        *,
        status: str = "OK",
        outcome: dict[str, Any] | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE traces
                SET ended_at = ?, status = ?, outcome_json = ?
                WHERE trace_id = ?
                """,
                (utc_now_iso(), status, json.dumps(outcome or {}), trace_id),
            )

    @contextmanager
    def observe(
        self,
        trace_id: str,
        name: str,
        *,
        obs_type: str = "span",
        parent_obs_id: str | None = None,
        input_data: dict[str, Any] | None = None,
        model: str | None = None,
    ) -> Iterator[ObservationHandle]:
        obs_id = f"obs_{uuid.uuid4().hex[:12]}"
        started_at = utc_now_iso()
        handle = ObservationHandle(
            obs_id=obs_id,
            trace_id=trace_id,
            started_perf=time.perf_counter(),
            model=model,
        )
        try:
            yield handle
        except Exception as exc:
            handle.status = "ERROR"
            handle.level = "ERROR"
            handle.output = {"error": str(exc)}
            raise
        finally:
            ended_at = utc_now_iso()
            latency_ms = round((time.perf_counter() - handle.started_perf) * 1000.0, 2)
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO observations (
                        obs_id, trace_id, parent_obs_id, obs_type, name,
                        started_at, ended_at, latency_ms, status, level,
                        model, input_json, output_json, usage_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        obs_id,
                        trace_id,
                        parent_obs_id,
                        obs_type,
                        name,
                        started_at,
                        ended_at,
                        latency_ms,
                        handle.status,
                        handle.level,
                        handle.model,
                        json.dumps(input_data or {}, default=str),
                        json.dumps(handle.output or {}, default=str),
                        json.dumps(handle.usage or {}, default=str),
                    ),
                )

    def record_score(
        self,
        trace_id: str,
        name: str,
        value: float,
        *,
        comment: str = "",
        obs_id: str | None = None,
        data_type: str = "NUMERIC",
    ) -> str:
        score_id = f"sc_{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scores (score_id, trace_id, obs_id, name, value, data_type, comment, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (score_id, trace_id, obs_id, name, float(value), data_type, comment, utc_now_iso()),
            )
        return score_id

    def list_traces(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*,
                       (SELECT COUNT(*) FROM observations o WHERE o.trace_id = t.trace_id) AS observation_count,
                       (SELECT COUNT(*) FROM scores s WHERE s.trace_id = t.trace_id) AS score_count
                FROM traces t
                ORDER BY t.started_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "trace_id": r["trace_id"],
                "name": r["name"],
                "session_id": r["session_id"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "status": r["status"],
                "metadata": json.loads(r["metadata_json"]),
                "outcome": json.loads(r["outcome_json"]),
                "observation_count": r["observation_count"],
                "score_count": r["score_count"],
            }
            for r in rows
        ]

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            t_row = conn.execute(
                "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
            ).fetchone()
            if not t_row:
                return None
            obs_rows = conn.execute(
                "SELECT * FROM observations WHERE trace_id = ? ORDER BY rowid ASC",
                (trace_id,),
            ).fetchall()
            score_rows = conn.execute(
                "SELECT * FROM scores WHERE trace_id = ? ORDER BY rowid ASC",
                (trace_id,),
            ).fetchall()

        return {
            "schema": "langfuse-compatible-v1",
            "viewer_mode": "local_sqlite_trace_viewer",
            "trace": {
                "id": t_row["trace_id"],
                "name": t_row["name"],
                "sessionId": t_row["session_id"],
                "timestamp": t_row["started_at"],
                "endedAt": t_row["ended_at"],
                "status": t_row["status"],
                "metadata": json.loads(t_row["metadata_json"]),
                "output": json.loads(t_row["outcome_json"]),
            },
            "observations": [
                {
                    "id": o["obs_id"],
                    "traceId": o["trace_id"],
                    "parentObservationId": o["parent_obs_id"],
                    "type": o["obs_type"].upper(),
                    "name": o["name"],
                    "startTime": o["started_at"],
                    "endTime": o["ended_at"],
                    "latencyMs": o["latency_ms"],
                    "status": o["status"],
                    "level": o["level"],
                    "model": o["model"],
                    "input": json.loads(o["input_json"]),
                    "output": json.loads(o["output_json"]),
                    "usage": json.loads(o["usage_json"]),
                }
                for o in obs_rows
            ],
            "scores": [
                {
                    "id": s["score_id"],
                    "traceId": s["trace_id"],
                    "observationId": s["obs_id"],
                    "name": s["name"],
                    "value": s["value"],
                    "dataType": s["data_type"],
                    "comment": s["comment"],
                    "timestamp": s["created_at"],
                }
                for s in score_rows
            ],
        }


def build_langfuse_ingestion_batch(exported_trace: dict[str, Any]) -> dict[str, Any]:
    """Convert an exported local trace document into a Langfuse /api/public/ingestion batch."""
    trace = exported_trace["trace"]
    batch: list[dict[str, Any]] = [
        {
            "id": f"evt_trace_{trace['id']}",
            "type": "trace-create",
            "timestamp": trace["timestamp"],
            "body": {
                "id": trace["id"],
                "name": trace["name"],
                "sessionId": trace.get("sessionId"),
                "metadata": trace.get("metadata", {}),
                "output": trace.get("output", {}),
            },
        }
    ]
    for obs in exported_trace.get("observations", []):
        obs_type = str(obs.get("type", "SPAN")).upper()
        event_type = "generation-create" if obs_type == "GENERATION" else "span-create"
        batch.append(
            {
                "id": f"evt_obs_{obs['id']}",
                "type": event_type,
                "timestamp": obs["startTime"],
                "body": {
                    "id": obs["id"],
                    "traceId": obs["traceId"],
                    "parentObservationId": obs.get("parentObservationId"),
                    "name": obs["name"],
                    "startTime": obs["startTime"],
                    "endTime": obs["endTime"],
                    "level": obs.get("level", "DEFAULT"),
                    "model": obs.get("model"),
                    "input": obs.get("input", {}),
                    "output": obs.get("output", {}),
                    "usage": obs.get("usage", {}),
                },
            }
        )
    for score in exported_trace.get("scores", []):
        batch.append(
            {
                "id": f"evt_score_{score['id']}",
                "type": "score-create",
                "timestamp": score["timestamp"],
                "body": {
                    "id": score["id"],
                    "traceId": score["traceId"],
                    "observationId": score.get("observationId"),
                    "name": score["name"],
                    "value": score["value"],
                    "dataType": score.get("dataType", "NUMERIC"),
                    "comment": score.get("comment", ""),
                },
            }
        )
    return {"batch": batch}


class LangfuseHttpExporter:
    """Optional Langfuse HTTP ingestion sink; stays completely inactive unless configured."""

    def __init__(
        self,
        *,
        public_key: str | None = None,
        secret_key: str | None = None,
        host: str | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.public_key = public_key or os.getenv("LANGFUSE_PUBLIC_KEY")
        self.secret_key = secret_key or os.getenv("LANGFUSE_SECRET_KEY")
        self.host = (host or os.getenv("LANGFUSE_HOST") or "https://cloud.langfuse.com").rstrip("/")
        self.timeout_seconds = timeout_seconds

    @property
    def enabled(self) -> bool:
        return bool(self.public_key and self.secret_key)

    def send_trace(self, exported_trace: dict[str, Any]) -> dict[str, Any]:
        payload = build_langfuse_ingestion_batch(exported_trace)
        if not self.enabled:
            return {"sent": False, "reason": "langfuse_credentials_not_configured", "events": len(payload["batch"])}

        token = base64.b64encode(f"{self.public_key}:{self.secret_key}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            f"{self.host}/api/public/ingestion",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            return {
                "sent": True,
                "status_code": resp.status,
                "events": len(payload["batch"]),
            }
