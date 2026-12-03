"""SQLite-backed persistent state for the timing/calibration side."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .model import Calibration, CalibrationVersion, Race


class TimingStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _init_schema(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS calibrations (
                    scope_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    a INTEGER NOT NULL,
                    b INTEGER NOT NULL,
                    low INTEGER NOT NULL,
                    high INTEGER NOT NULL,
                    active INTEGER NOT NULL,
                    note TEXT,
                    data_json TEXT NOT NULL,
                    PRIMARY KEY (scope_id, id)
                );
                CREATE TABLE IF NOT EXISTS calibration_versions (
                    scope_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    PRIMARY KEY (scope_id, version)
                );
                CREATE TABLE IF NOT EXISTS races (
                    scope_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    data_json TEXT NOT NULL,
                    PRIMARY KEY (scope_id, id)
                );
                CREATE TABLE IF NOT EXISTS medal_requests (
                    id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    race_id TEXT NOT NULL,
                    message_id TEXT,
                    calibration_version INTEGER,
                    predicted_champion TEXT,
                    status TEXT NOT NULL,
                    reason TEXT,
                    created_sequence INTEGER NOT NULL,
                    updated_sequence INTEGER NOT NULL,
                    data_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS issuance_mirrors (
                    request_id TEXT PRIMARY KEY,
                    race_id TEXT UNIQUE NOT NULL,
                    athlete_id TEXT NOT NULL,
                    calibration_version INTEGER,
                    outcome_json TEXT NOT NULL,
                    synced_sequence INTEGER NOT NULL
                );
                """
            )

    def next_sequence(self, key: str = "global") -> int:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO meta(key, value) VALUES (?, 1) "
                "ON CONFLICT(key) DO UPDATE SET value = value + 1",
                (key,),
            )
            row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return int(row["value"])

    def upsert_race(self, race: Race, scope_id: str = "default") -> None:
        sequence = self.next_sequence(f"race:{scope_id}:{race.id}")
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO races(scope_id,id,sequence,data_json) VALUES(?,?,?,?) "
                "ON CONFLICT(scope_id,id) DO UPDATE SET data_json=excluded.data_json",
                (scope_id, race.id, sequence, json.dumps(race.to_dict(), ensure_ascii=False)),
            )

    def get_race(self, race_id: str, scope_id: str = "default") -> Race | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT data_json FROM races WHERE scope_id=? AND id=?",
                (scope_id, race_id),
            ).fetchone()
        return Race.from_dict(json.loads(row["data_json"])) if row else None

    def list_races(self, scope_id: str = "default") -> list[Race]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT data_json FROM races WHERE scope_id=? ORDER BY sequence",
                (scope_id,),
            ).fetchall()
        return [Race.from_dict(json.loads(row["data_json"])) for row in rows]

    def next_calibration_sequence(self, scope_id: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_seq "
                "FROM calibrations WHERE scope_id=?",
                (scope_id,),
            ).fetchone()
        return int(row["next_seq"])

    def upsert_calibration(self, calibration: Calibration, scope_id: str = "default") -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO calibrations
                    (scope_id,id,sequence,a,b,low,high,active,note,data_json)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope_id,id) DO UPDATE SET
                    sequence=excluded.sequence, a=excluded.a, b=excluded.b,
                    low=excluded.low, high=excluded.high, active=excluded.active,
                    note=excluded.note, data_json=excluded.data_json
                """,
                (
                    scope_id,
                    calibration.id,
                    calibration.sequence,
                    calibration.a,
                    calibration.b,
                    calibration.low,
                    calibration.high,
                    1 if calibration.active else 0,
                    calibration.note,
                    json.dumps(calibration.to_dict(), ensure_ascii=False),
                ),
            )

    def get_calibration(self, calibration_id: str, scope_id: str = "default") -> Calibration | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT data_json FROM calibrations WHERE scope_id=? AND id=?",
                (scope_id, calibration_id),
            ).fetchone()
        return Calibration.from_dict(json.loads(row["data_json"])) if row else None

    def list_calibrations(self, scope_id: str = "default", *, active_only: bool = False) -> list[Calibration]:
        sql = "SELECT data_json FROM calibrations WHERE scope_id=?"
        if active_only:
            sql += " AND active=1"
        sql += " ORDER BY sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, (scope_id,)).fetchall()
        return [Calibration.from_dict(json.loads(row["data_json"])) for row in rows]

    def create_version(self, scope_id: str = "default") -> CalibrationVersion:
        calibrations = tuple(self.list_calibrations(scope_id))
        with self.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next_version "
                "FROM calibration_versions WHERE scope_id=?",
                (scope_id,),
            ).fetchone()
            version = int(row["next_version"])
            created_sequence = self.next_sequence(f"version:{scope_id}")
            snapshot = CalibrationVersion(version=version, calibrations=calibrations,
                                          created_sequence=created_sequence)
            connection.execute(
                "INSERT INTO calibration_versions(scope_id,version,created_sequence,snapshot_json) "
                "VALUES(?,?,?,?)",
                (scope_id, version, created_sequence,
                 json.dumps(snapshot.to_dict(), ensure_ascii=False)),
            )
        return snapshot

    def get_version(self, version: int, scope_id: str = "default") -> CalibrationVersion | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT snapshot_json FROM calibration_versions WHERE scope_id=? AND version=?",
                (scope_id, version),
            ).fetchone()
        return CalibrationVersion.from_dict(json.loads(row["snapshot_json"])) if row else None

    def latest_version(self, scope_id: str = "default") -> CalibrationVersion | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT version FROM calibration_versions WHERE scope_id=? ORDER BY version DESC LIMIT 1",
                (scope_id,),
            ).fetchone()
        if not row:
            return None
        return self.get_version(int(row["version"]), scope_id)

    def create_request(
        self,
        *,
        request_id: str,
        scope_id: str,
        race_id: str,
        message_id: str,
        calibration_version: int | None,
        predicted_champion: str | None,
        status: str,
        data: dict[str, Any],
        reason: str | None = None,
    ) -> None:
        sequence = self.next_sequence("request")
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO medal_requests
                    (id,scope_id,race_id,message_id,calibration_version,predicted_champion,
                     status,reason,created_sequence,updated_sequence,data_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    request_id, scope_id, race_id, message_id, calibration_version,
                    predicted_champion, status, reason, sequence, sequence,
                    json.dumps(data, ensure_ascii=False),
                ),
            )

    def update_request_outcome(self, request_id: str, status: str, reason: str | None,
                               outcome: dict[str, Any]) -> None:
        sequence = self.next_sequence("request-update")
        with self.connect() as connection:
            connection.execute(
                "UPDATE medal_requests SET status=?, reason=?, updated_sequence=?, "
                "data_json=? WHERE id=?",
                (status, reason, sequence, json.dumps(outcome, ensure_ascii=False), request_id),
            )
            if status == "ISSUED" and outcome.get("issuance"):
                issuance = outcome["issuance"]
                connection.execute(
                    """
                    INSERT INTO issuance_mirrors
                        (request_id,race_id,athlete_id,calibration_version,outcome_json,synced_sequence)
                    VALUES (?,?,?,?,?,?)
                    ON CONFLICT(race_id) DO UPDATE SET
                        request_id=excluded.request_id, athlete_id=excluded.athlete_id,
                        calibration_version=excluded.calibration_version,
                        outcome_json=excluded.outcome_json,
                        synced_sequence=excluded.synced_sequence
                    """,
                    (
                        request_id,
                        issuance["race_id"],
                        issuance["athlete_id"],
                        issuance.get("calibration_version"),
                        json.dumps(outcome, ensure_ascii=False),
                        sequence,
                    ),
                )

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM medal_requests WHERE id=?", (request_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_requests(self, race_id: str | None = None, scope_id: str = "default") -> list[dict[str, Any]]:
        sql = "SELECT * FROM medal_requests WHERE scope_id=?"
        params: list[Any] = [scope_id]
        if race_id:
            sql += " AND race_id=?"
            params.append(race_id)
        sql += " ORDER BY created_sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def sync_outcome_files(self, outcomes_dir: str | Path) -> list[dict[str, Any]]:
        """Read durable podium outcome files and mirror request state."""
        directory = Path(outcomes_dir)
        if not directory.exists():
            return []
        synced: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.json")):
            try:
                outcome = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            request_id = outcome.get("request_id")
            if not request_id or self.get_request(request_id) is None:
                continue
            status = outcome.get("status", "UNKNOWN")
            mapped = {
                "ISSUED": "ISSUED",
                "REJECTED_NOT_ELIGIBLE": "REJECTED_NOT_ELIGIBLE",
                "REJECTED_DUPLICATE": "NOT_EXECUTED_DUPLICATE",
                "CALIBRATION_VERSION_STORED": "CALIBRATION_UPDATE_ACK",
            }.get(status, status)
            self.update_request_outcome(
                request_id, mapped, outcome.get("reason"), outcome
            )
            synced.append(outcome)
        return synced
