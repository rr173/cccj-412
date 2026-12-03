"""Independent, persistent podium receiver.

The podium owns its own SQLite ledger and consumes durable queue messages.  It
re-evaluates the calibration snapshot carried by a medal request rather than
trusting the timing side's decision, and it enforces the immutable one-medal-
per-race rule.  Calibration updates are also durably stored so the receiver
can be offline when the timing side changes calibrations.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from .leaderboard import evaluate_race
from .model import Calibration, Race
from .queue import FileQueue


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


class PodiumReceiver:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "podium.db"
        self.outcomes_dir = self.root / "outcomes"
        self.outcomes_dir.mkdir(parents=True, exist_ok=True)
        self.queue = FileQueue(self.root / "queue")
        self.queue.recover_processing()
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_schema(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS issuances (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    race_id TEXT NOT NULL UNIQUE,
                    request_id TEXT NOT NULL,
                    message_id TEXT,
                    athlete_id TEXT NOT NULL,
                    calibration_version INTEGER,
                    calibration_snapshot_json TEXT NOT NULL,
                    race_snapshot_json TEXT NOT NULL,
                    report_json TEXT NOT NULL,
                    issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL UNIQUE,
                    message_id TEXT,
                    race_id TEXT NOT NULL,
                    scope_id TEXT,
                    status TEXT NOT NULL,
                    executed INTEGER NOT NULL,
                    reason TEXT,
                    calibration_version INTEGER,
                    champion TEXT,
                    outcome_json TEXT NOT NULL,
                    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS calibration_versions (
                    scope_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    message_id TEXT,
                    snapshot_json TEXT NOT NULL,
                    received_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(scope_id, version)
                );
                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )

    def process_once(self, limit: int | None = None) -> list[dict[str, Any]]:
        outcomes: list[dict[str, Any]] = []
        processed = 0
        while limit is None or processed < limit:
            message = self.queue.claim()
            if message is None:
                break
            message_id = str(message.get("id") or "")
            try:
                outcome = self.handle_message(message)
                self.queue.complete(message_id)
                with self.connect() as connection:
                    connection.execute(
                        "INSERT OR IGNORE INTO processed_messages(message_id, kind) VALUES(?,?)",
                        (message_id, str(message.get("kind", "UNKNOWN"))),
                    )
                outcomes.append(outcome)
                processed += 1
            except Exception:
                self.queue.fail(message_id)
                raise
        return outcomes

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any]:
        kind = message.get("kind")
        if kind == "CALIBRATION_UPDATE":
            return self._store_calibration_update(message)
        if kind == "MEDAL_REQUEST":
            return self._handle_medal_request(message)
        raise ValueError(f"unknown podium message kind: {kind!r}")

    def _store_calibration_update(self, message: dict[str, Any]) -> dict[str, Any]:
        payload = message.get("payload", {})
        scope_id = str(payload.get("scope_id", "default"))
        version = int(payload.get("calibration_version", payload.get("version", 0)))
        calibrations = payload.get("calibrations", [])
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO calibration_versions(scope_id,version,message_id,snapshot_json)
                VALUES(?,?,?,?)
                ON CONFLICT(scope_id,version) DO UPDATE SET
                    message_id=excluded.message_id,
                    snapshot_json=excluded.snapshot_json
                """,
                (scope_id, version, message.get("id"),
                 json.dumps(calibrations, ensure_ascii=False, sort_keys=True)),
            )
        outcome = {
            "status": "CALIBRATION_VERSION_STORED",
            "executed": False,
            "message_id": message.get("id"),
            "scope_id": scope_id,
            "calibration_version": version,
            "calibration_count": len(calibrations),
        }
        atomic_write_json(self.outcomes_dir / f"calibration-{scope_id}-v{version}.json", outcome)
        return outcome

    def _handle_medal_request(self, message: dict[str, Any]) -> dict[str, Any]:
        payload = message.get("payload", {})
        request_id = str(payload["request_id"])
        race_data = payload["race"]
        race_id = str(race_data["id"])
        scope_id = str(payload.get("scope_id", "default"))
        version = payload.get("calibration_version")
        correction_sign = int(payload.get("correction_sign", 1))
        calibration_data = payload.get("calibrations", [])
        calibrations = [Calibration.from_dict(item) for item in calibration_data]
        race = Race.from_dict(race_data)
        report = evaluate_race(
            race,
            calibrations,
            calibration_version=int(version) if version is not None else None,
            correction_sign=correction_sign,
        )

        with self.connect() as connection:
            existing_decision = connection.execute(
                "SELECT outcome_json FROM decisions WHERE request_id=?", (request_id,)
            ).fetchone()
            if existing_decision:
                return json.loads(existing_decision["outcome_json"])

            existing_issuance_row = connection.execute(
                "SELECT * FROM issuances WHERE race_id=?", (race_id,)
            ).fetchone()

            if existing_issuance_row is not None:
                existing = self._issuance_from_row(existing_issuance_row)
                outcome = {
                    "request_id": request_id,
                    "message_id": message.get("id"),
                    "scope_id": scope_id,
                    "race_id": race_id,
                    "status": "REJECTED_DUPLICATE",
                    "executed": False,
                    "reason": (
                        f"Race {race_id} already has an actual medal issuance "
                        f"{existing['id']} for {existing['athlete_id']} at calibration "
                        f"version {existing.get('calibration_version')}; no second medal."
                    ),
                    "calibration_version": version,
                    "champion": report.guaranteed_champion,
                    "current_report_status": report.status,
                    "existing_issuance": existing,
                }
                self._insert_decision(connection, request_id, message, race_id, scope_id,
                                      outcome, report)
                atomic_write_json(self.outcomes_dir / f"{request_id}.json", outcome)
                return outcome

            if not report.medal_allowed or report.guaranteed_champion is None:
                outcome = {
                    "request_id": request_id,
                    "message_id": message.get("id"),
                    "scope_id": scope_id,
                    "race_id": race_id,
                    "status": "REJECTED_NOT_ELIGIBLE",
                    "executed": False,
                    "reason": (
                        "No athlete is strictly faster than every other athlete under "
                        "every feasible integer offset truth."
                    ),
                    "calibration_version": version,
                    "champion": None,
                    "current_report_status": report.status,
                    "report": report.to_dict(),
                }
                self._insert_decision(connection, request_id, message, race_id, scope_id,
                                      outcome, report)
                atomic_write_json(self.outcomes_dir / f"{request_id}.json", outcome)
                return outcome

            champion = report.guaranteed_champion
            issuance_id = f"MEDAL-{race_id}"
            issuance = {
                "id": issuance_id,
                "race_id": race_id,
                "request_id": request_id,
                "message_id": message.get("id"),
                "athlete_id": champion,
                "calibration_version": version,
                "calibration_snapshot": calibration_data,
                "race_snapshot": race_data,
                "report": report.to_dict(),
            }
            try:
                connection.execute(
                    """
                    INSERT INTO issuances
                        (id,race_id,request_id,message_id,athlete_id,calibration_version,
                         calibration_snapshot_json,race_snapshot_json,report_json)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        issuance_id, race_id, request_id, message.get("id"), champion,
                        version,
                        json.dumps(calibration_data, ensure_ascii=False, sort_keys=True),
                        json.dumps(race_data, ensure_ascii=False, sort_keys=True),
                        json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True),
                    ),
                )
            except sqlite3.IntegrityError:
                row = connection.execute(
                    "SELECT * FROM issuances WHERE race_id=?", (race_id,)
                ).fetchone()
                existing = self._issuance_from_row(row)
                outcome = {
                    "request_id": request_id,
                    "message_id": message.get("id"),
                    "scope_id": scope_id,
                    "race_id": race_id,
                    "status": "REJECTED_DUPLICATE",
                    "executed": False,
                    "reason": f"Concurrent issuance already exists: {existing['id']}.",
                    "calibration_version": version,
                    "champion": champion,
                    "existing_issuance": existing,
                }
                self._insert_decision(connection, request_id, message, race_id, scope_id,
                                      outcome, report)
                atomic_write_json(self.outcomes_dir / f"{request_id}.json", outcome)
                return outcome

            outcome = {
                "request_id": request_id,
                "message_id": message.get("id"),
                "scope_id": scope_id,
                "race_id": race_id,
                "status": "ISSUED",
                "executed": True,
                "reason": "Unique universal strict champion verified by podium.",
                "calibration_version": version,
                "champion": champion,
                "issuance": issuance,
                "report_status": report.status,
            }
            self._insert_decision(connection, request_id, message, race_id, scope_id,
                                  outcome, report)
            atomic_write_json(self.outcomes_dir / f"{request_id}.json", outcome)
            return outcome

    @staticmethod
    def _insert_decision(
        connection: sqlite3.Connection,
        request_id: str,
        message: dict[str, Any],
        race_id: str,
        scope_id: str,
        outcome: dict[str, Any],
        report: Any,
    ) -> None:
        connection.execute(
            """
            INSERT INTO decisions
                (request_id,message_id,race_id,scope_id,status,executed,reason,
                 calibration_version,champion,outcome_json)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(request_id) DO UPDATE SET
                status=excluded.status, executed=excluded.executed, reason=excluded.reason,
                outcome_json=excluded.outcome_json
            """,
            (
                request_id,
                message.get("id"),
                race_id,
                scope_id,
                outcome["status"],
                1 if outcome.get("executed") else 0,
                outcome.get("reason"),
                outcome.get("calibration_version"),
                outcome.get("champion"),
                json.dumps(outcome, ensure_ascii=False, sort_keys=True),
            ),
        )

    @staticmethod
    def _issuance_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "race_id": row["race_id"],
            "request_id": row["request_id"],
            "message_id": row["message_id"],
            "athlete_id": row["athlete_id"],
            "calibration_version": row["calibration_version"],
            "calibration_snapshot": json.loads(row["calibration_snapshot_json"]),
            "race_snapshot": json.loads(row["race_snapshot_json"]),
            "report": json.loads(row["report_json"]),
            "issued_at": row["issued_at"],
        }

    def list_issuances(self, race_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM issuances"
        params: tuple[Any, ...] = ()
        if race_id:
            sql += " WHERE race_id=?"
            params = (race_id,)
        sql += " ORDER BY seq"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [self._issuance_from_row(row) for row in rows]

    def list_decisions(self, race_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM decisions"
        params: tuple[Any, ...] = ()
        if race_id:
            sql += " WHERE race_id=?"
            params = (race_id,)
        sql += " ORDER BY seq"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["outcome"] = json.loads(item.pop("outcome_json"))
            result.append(item)
        return result

    def latest_calibration_version(self, scope_id: str = "default") -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM calibration_versions WHERE scope_id=? ORDER BY version DESC LIMIT 1",
                (scope_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "scope_id": row["scope_id"],
            "version": row["version"],
            "message_id": row["message_id"],
            "calibrations": json.loads(row["snapshot_json"]),
        }
