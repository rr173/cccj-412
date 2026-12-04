"""SQLite-backed persistent state for the timing/calibration side."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .attribution import RaceHandoverLocked, SessionAlreadyEntered
from .model import Calibration, CalibrationVersion, Race


class TimingStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def immediate(self) -> Iterator[sqlite3.Connection]:
        """One ``BEGIN IMMEDIATE`` transaction: read+write is serialized.

        Concurrent check-in mutations (confirm / withdraw / activate) each run
        inside this single transaction, so any interleaving is equivalent to
        some complete sequential order of the operations.
        """
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def _borrow(self, conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        if conn is not None:
            yield conn
        else:
            with self.connect() as owned:
                yield owned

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
                CREATE TABLE IF NOT EXISTS attrib_batches (
                    batch_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    name TEXT,
                    payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_sequence INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attrib_sessions (
                    batch_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    name TEXT,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY (batch_id, session_id)
                );
                CREATE TABLE IF NOT EXISTS attrib_entries (
                    batch_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    name TEXT,
                    result_low INTEGER NOT NULL,
                    result_high INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY (batch_id, entry_id)
                );
                CREATE TABLE IF NOT EXISTS attrib_photos (
                    batch_id TEXT NOT NULL,
                    photo_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    gate INTEGER NOT NULL,
                    local_time INTEGER NOT NULL,
                    candidates_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    PRIMARY KEY (batch_id, photo_id)
                );
                CREATE INDEX IF NOT EXISTS idx_attrib_photos_batch
                    ON attrib_photos(batch_id, ordinal);
                CREATE TABLE IF NOT EXISTS attrib_confirmations (
                    batch_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    photo_id TEXT NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    PRIMARY KEY (batch_id, entry_id, role),
                    UNIQUE (batch_id, photo_id)
                );
                CREATE TABLE IF NOT EXISTS attrib_handed_pairs (
                    batch_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    photo_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    receipt_id TEXT NOT NULL,
                    calibration_version INTEGER,
                    created_sequence INTEGER NOT NULL,
                    PRIMARY KEY (batch_id, entry_id, role),
                    UNIQUE (batch_id, photo_id)
                );
                CREATE TABLE IF NOT EXISTS attrib_handover_requests (
                    request_id TEXT PRIMARY KEY,
                    receipt_id TEXT NOT NULL UNIQUE,
                    batch_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    created_sequence INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_attrib_requests_scope_session
                    ON attrib_handover_requests(scope_id, session_id);
                CREATE TABLE IF NOT EXISTS checkin_rounds (
                    round_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    name TEXT,
                    calibration_version INTEGER NOT NULL,
                    opened_calibration_version INTEGER NOT NULL,
                    replacement_slots INTEGER NOT NULL,
                    created_sequence INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkin_sessions (
                    round_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    name TEXT,
                    direct_slots INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY (round_id, session_id)
                );
                CREATE TABLE IF NOT EXISTS checkin_athletes (
                    round_id TEXT NOT NULL,
                    athlete_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    name TEXT,
                    start_gate INTEGER NOT NULL,
                    start_time INTEGER NOT NULL,
                    finish_gate INTEGER NOT NULL,
                    finish_time INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY (round_id, athlete_id)
                );
                CREATE TABLE IF NOT EXISTS checkin_arrivals (
                    round_id TEXT NOT NULL,
                    athlete_id TEXT NOT NULL,
                    arrival_id TEXT NOT NULL,
                    calibration_version INTEGER NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    PRIMARY KEY (round_id, athlete_id),
                    UNIQUE (round_id, arrival_id)
                );
                CREATE TABLE IF NOT EXISTS checkin_withdrawals (
                    round_id TEXT NOT NULL,
                    athlete_id TEXT NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    PRIMARY KEY (round_id, athlete_id)
                );
                CREATE TABLE IF NOT EXISTS checkin_version_log (
                    round_id TEXT NOT NULL,
                    from_version INTEGER NOT NULL,
                    to_version INTEGER NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    PRIMARY KEY (round_id, created_sequence)
                );
                CREATE TABLE IF NOT EXISTS schedule_arrangements (
                    round_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_sequence INTEGER NOT NULL,
                    updated_sequence INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS schedule_publications (
                    publication_id TEXT PRIMARY KEY,
                    round_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    arrangement_json TEXT NOT NULL,
                    selection_json TEXT NOT NULL,
                    analysis_json TEXT NOT NULL,
                    calibration_version INTEGER NOT NULL,
                    created_sequence INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_schedule_publications_round
                    ON schedule_publications(round_id, created_sequence);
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
            locked = connection.execute(
                "SELECT request_id FROM attrib_handover_requests "
                "WHERE scope_id=? AND session_id=?",
                (scope_id, race.id),
            ).fetchone()
            if locked is not None:
                raise RaceHandoverLocked(
                    f"race {race.id} in scope {scope_id!r} is locked by handover "
                    f"receipt request {locked['request_id']}; normal entry cannot overwrite it",
                    details={"scope_id": scope_id, "race_id": race.id,
                             "request_id": locked["request_id"]},
                )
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

    # ------------------------------------------------------------------
    # Batch attribution (photo handover) persistence
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def _next_sequence_conn(self, connection: sqlite3.Connection, key: str) -> int:
        connection.execute(
            "INSERT INTO meta(key, value) VALUES (?, 1) "
            "ON CONFLICT(key) DO UPDATE SET value = value + 1",
            (key,),
        )
        row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return int(row["value"])

    def next_sequence_conn(self, connection: sqlite3.Connection, key: str) -> int:
        """Public in-transaction sequence allocator (for service layers)."""
        return self._next_sequence_conn(connection, key)

    def get_attrib_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def list_attrib_batches(self, scope_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM attrib_batches"
        params: list[Any] = []
        if scope_id is not None:
            sql += " WHERE scope_id=?"
            params.append(scope_id)
        sql += " ORDER BY created_sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def insert_attrib_batch(
        self,
        *,
        batch_id: str,
        scope_id: str,
        name: str | None,
        payload: dict[str, Any],
        content_hash_value: str,
        sessions: list[dict[str, Any]],
        entries: list[dict[str, Any]],
    ) -> int:
        with self.connect() as connection:
            sequence = self._next_sequence_conn(connection, f"attrib-batch:{batch_id}")
            connection.execute(
                "INSERT INTO attrib_batches"
                "(batch_id,scope_id,name,payload_json,content_hash,created_sequence) "
                "VALUES(?,?,?,?,?,?)",
                (batch_id, scope_id, name,
                 json.dumps(payload, ensure_ascii=False), content_hash_value, sequence),
            )
            for ordinal, session in enumerate(sessions):
                connection.execute(
                    "INSERT INTO attrib_sessions(batch_id,session_id,name,ordinal) "
                    "VALUES(?,?,?,?)",
                    (batch_id, session["id"], session.get("name"), ordinal),
                )
            for ordinal, entry in enumerate(entries):
                connection.execute(
                    "INSERT INTO attrib_entries"
                    "(batch_id,entry_id,session_id,name,result_low,result_high,ordinal) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (batch_id, entry["id"], entry["session_id"], entry.get("name"),
                     int(entry["result_low"]), int(entry["result_high"]), ordinal),
                )
        return sequence

    def list_attrib_sessions(self, batch_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT session_id,name,ordinal FROM attrib_sessions "
                "WHERE batch_id=? ORDER BY ordinal",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_attrib_entries(self, batch_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT entry_id,session_id,name,result_low,result_high,ordinal "
                "FROM attrib_entries WHERE batch_id=? ORDER BY ordinal",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_attrib_entries(self, batch_id: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM attrib_entries WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        return int(row["n"])

    def get_attrib_photo(self, batch_id: str, photo_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_photos WHERE batch_id=? AND photo_id=?",
                (batch_id, photo_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["candidates"] = json.loads(item.pop("candidates_json"))
        return item

    def count_attrib_photos(self, batch_id: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM attrib_photos WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        return int(row["n"])

    def next_attrib_photo_ordinal(self, batch_id: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(ordinal), -1) + 1 AS next_ord "
                "FROM attrib_photos WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        return int(row["next_ord"])

    def insert_attrib_photo(
        self,
        *,
        batch_id: str,
        photo_id: str,
        role: str,
        gate: int,
        local_time: int,
        candidates: list[str],
        content_hash_value: str,
        ordinal: int,
    ) -> int:
        with self.connect() as connection:
            sequence = self._next_sequence_conn(connection, f"attrib-photo:{batch_id}")
            connection.execute(
                "INSERT INTO attrib_photos"
                "(batch_id,photo_id,role,gate,local_time,candidates_json,content_hash,"
                "ordinal,created_sequence) VALUES(?,?,?,?,?,?,?,?,?)",
                (batch_id, photo_id, role, gate, local_time,
                 json.dumps(candidates, ensure_ascii=False), content_hash_value,
                 ordinal, sequence),
            )
        return sequence

    def list_attrib_photos(self, batch_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT photo_id,role,gate,local_time,candidates_json,content_hash,"
                "ordinal,created_sequence FROM attrib_photos "
                "WHERE batch_id=? ORDER BY ordinal, photo_id",
                (batch_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["candidates"] = json.loads(item.pop("candidates_json"))
            item["time"] = item.pop("local_time")
            result.append(item)
        return result

    def get_confirmation(self, batch_id: str, entry_id: str, role: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_confirmations "
                "WHERE batch_id=? AND entry_id=? AND role=?",
                (batch_id, entry_id, role),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_confirmation_by_photo(self, batch_id: str, photo_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_confirmations WHERE batch_id=? AND photo_id=?",
                (batch_id, photo_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_confirmations(self, batch_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM attrib_confirmations WHERE batch_id=? "
                "ORDER BY created_sequence",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def insert_confirmation(
        self, *, batch_id: str, entry_id: str, role: str, photo_id: str
    ) -> int:
        with self.connect() as connection:
            sequence = self._next_sequence_conn(
                connection, f"attrib-confirm:{batch_id}")
            connection.execute(
                "INSERT INTO attrib_confirmations"
                "(batch_id,entry_id,role,photo_id,created_sequence) VALUES(?,?,?,?,?)",
                (batch_id, entry_id, role, photo_id, sequence),
            )
        return sequence

    def delete_confirmation(self, batch_id: str, entry_id: str, role: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM attrib_confirmations "
                "WHERE batch_id=? AND entry_id=? AND role=?",
                (batch_id, entry_id, role),
            )
            return cursor.rowcount > 0

    def list_handed_pairs(
        self, batch_id: str | None = None, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM attrib_handed_pairs WHERE 1=1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id=?"
            params.append(batch_id)
        if session_id is not None:
            sql += " AND session_id=?"
            params.append(session_id)
        sql += " ORDER BY created_sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def get_handed_slot(self, batch_id: str, entry_id: str, role: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_handed_pairs "
                "WHERE batch_id=? AND entry_id=? AND role=?",
                (batch_id, entry_id, role),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_handed_photo(self, batch_id: str, photo_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_handed_pairs WHERE batch_id=? AND photo_id=?",
                (batch_id, photo_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_handover_request(self, request_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_handover_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["receipt"] = json.loads(item.pop("receipt_json"))
        return item

    def get_handover_request_for_session(
        self, scope_id: str, session_id: str
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM attrib_handover_requests "
                "WHERE scope_id=? AND session_id=? ORDER BY created_sequence LIMIT 1",
                (scope_id, session_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["receipt"] = json.loads(item.pop("receipt_json"))
        return item

    def list_handover_requests(
        self, batch_id: str | None = None, scope_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM attrib_handover_requests WHERE 1=1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id=?"
            params.append(batch_id)
        if scope_id is not None:
            sql += " AND scope_id=?"
            params.append(scope_id)
        sql += " ORDER BY created_sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["receipt"] = json.loads(item.pop("receipt_json"))
            result.append(item)
        return result

    def commit_handover(
        self,
        *,
        request_id: str,
        receipt_id: str,
        sequence: int,
        batch_id: str,
        session_id: str,
        scope_id: str,
        content_hash_value: str,
        receipt: dict[str, Any],
        race: Race,
        pairs: list[dict[str, Any]],
        calibration_version: int | None,
    ) -> None:
        """Atomically publish the board race, handed pairs and receipt.

        All writes happen in one transaction: a failure leaves no session,
        pairing or receipt behind.  Re-checks the scope/session uniqueness
        inside the transaction as the final guard.
        """
        with self.connect() as connection:
            existing_race = connection.execute(
                "SELECT request_id FROM attrib_handover_requests "
                "WHERE scope_id=? AND session_id=?",
                (scope_id, session_id),
            ).fetchone()
            if existing_race is not None:
                raise SessionAlreadyEntered(
                    f"session {session_id!r} in scope {scope_id!r} already has a "
                    f"handover receipt {existing_race['request_id']}",
                    details={"scope_id": scope_id, "session_id": session_id},
                )
            ordinary = connection.execute(
                "SELECT 1 FROM races WHERE scope_id=? AND id=?",
                (scope_id, session_id),
            ).fetchone()
            if ordinary is not None:
                raise SessionAlreadyEntered(
                    f"session number {session_id!r} already entered in calibration "
                    f"scope {scope_id!r}; handover refused",
                    details={"scope_id": scope_id, "session_id": session_id},
                )

            race_sequence = self._next_sequence_conn(
                connection, f"race:{scope_id}:{session_id}")
            connection.execute(
                "INSERT INTO races(scope_id,id,sequence,data_json) VALUES(?,?,?,?)",
                (scope_id, session_id, race_sequence,
                 json.dumps(race.to_dict(), ensure_ascii=False)),
            )
            for pair in pairs:
                connection.execute(
                    "INSERT INTO attrib_handed_pairs"
                    "(batch_id,session_id,entry_id,role,photo_id,request_id,receipt_id,"
                    "calibration_version,created_sequence) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (batch_id, session_id, pair["entry_id"], pair["role"],
                     pair["photo_id"], request_id, receipt_id, calibration_version,
                     sequence),
                )
            connection.execute(
                "INSERT INTO attrib_handover_requests"
                "(request_id,receipt_id,batch_id,session_id,scope_id,content_hash,"
                "receipt_json,created_sequence) VALUES(?,?,?,?,?,?,?,?)",
                (request_id, receipt_id, batch_id, session_id, scope_id,
                 content_hash_value,
                 json.dumps(receipt, ensure_ascii=False), sequence),
            )

    # ------------------------------------------------------------------
    # Finals check-in persistence
    # ------------------------------------------------------------------

    def insert_checkin_round(
        self,
        connection: sqlite3.Connection,
        *,
        round_id: str,
        scope_id: str,
        name: str | None,
        calibration_version: int,
        replacement_slots: int,
        sessions: list[dict[str, Any]],
        athletes: list[dict[str, Any]],
    ) -> int:
        """Insert the round and its snapshot rows inside ``connection``'s tx."""
        sequence = self._next_sequence_conn(connection, f"checkin-round:{round_id}")
        connection.execute(
            "INSERT INTO checkin_rounds"
            "(round_id,scope_id,name,calibration_version,opened_calibration_version,"
            "replacement_slots,created_sequence) VALUES(?,?,?,?,?,?,?)",
            (round_id, scope_id, name, calibration_version, calibration_version,
             replacement_slots, sequence),
        )
        for ordinal, session in enumerate(sessions):
            connection.execute(
                "INSERT INTO checkin_sessions"
                "(round_id,session_id,name,direct_slots,ordinal) VALUES(?,?,?,?,?)",
                (round_id, session["session_id"], session.get("name"),
                 int(session["direct_slots"]), ordinal),
            )
        for ordinal, athlete in enumerate(athletes):
            connection.execute(
                "INSERT INTO checkin_athletes"
                "(round_id,athlete_id,session_id,name,start_gate,start_time,"
                "finish_gate,finish_time,ordinal) VALUES(?,?,?,?,?,?,?,?,?)",
                (round_id, athlete["athlete_id"], athlete["session_id"],
                 athlete.get("name"), int(athlete["start_gate"]),
                 int(athlete["start_time"]), int(athlete["finish_gate"]),
                 int(athlete["finish_time"]), ordinal),
            )
        return sequence

    def get_checkin_round(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any] | None:
        with self._borrow(conn) as connection:
            row = connection.execute(
                "SELECT * FROM checkin_rounds WHERE round_id=?", (round_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def list_checkin_rounds(self, scope_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM checkin_rounds"
        params: list[Any] = []
        if scope_id is not None:
            sql += " WHERE scope_id=?"
            params.append(scope_id)
        sql += " ORDER BY created_sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def list_checkin_sessions(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        with self._borrow(conn) as connection:
            rows = connection.execute(
                "SELECT session_id,name,direct_slots,ordinal FROM checkin_sessions "
                "WHERE round_id=? ORDER BY ordinal",
                (round_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_checkin_athletes(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        with self._borrow(conn) as connection:
            rows = connection.execute(
                "SELECT athlete_id,session_id,name,start_gate,start_time,"
                "finish_gate,finish_time,ordinal FROM checkin_athletes "
                "WHERE round_id=? ORDER BY ordinal",
                (round_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_checkin_arrival(
        self, round_id: str, athlete_id: str, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any] | None:
        with self._borrow(conn) as connection:
            row = connection.execute(
                "SELECT * FROM checkin_arrivals WHERE round_id=? AND athlete_id=?",
                (round_id, athlete_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_checkin_arrivals(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        with self._borrow(conn) as connection:
            rows = connection.execute(
                "SELECT * FROM checkin_arrivals WHERE round_id=? "
                "ORDER BY created_sequence",
                (round_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def insert_checkin_arrival(
        self,
        connection: sqlite3.Connection,
        *,
        round_id: str,
        athlete_id: str,
        arrival_id: str,
        calibration_version: int,
        sequence: int,
    ) -> int:
        connection.execute(
            "INSERT INTO checkin_arrivals"
            "(round_id,athlete_id,arrival_id,calibration_version,created_sequence) "
            "VALUES(?,?,?,?,?)",
            (round_id, athlete_id, arrival_id, calibration_version, sequence),
        )
        return sequence

    def get_checkin_withdrawal(
        self, round_id: str, athlete_id: str, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any] | None:
        with self._borrow(conn) as connection:
            row = connection.execute(
                "SELECT * FROM checkin_withdrawals WHERE round_id=? AND athlete_id=?",
                (round_id, athlete_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_checkin_withdrawals(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        with self._borrow(conn) as connection:
            rows = connection.execute(
                "SELECT * FROM checkin_withdrawals WHERE round_id=? "
                "ORDER BY created_sequence",
                (round_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def insert_checkin_withdrawal(
        self, connection: sqlite3.Connection, *, round_id: str, athlete_id: str
    ) -> int:
        sequence = self._next_sequence_conn(
            connection, f"checkin-withdraw:{round_id}")
        connection.execute(
            "INSERT INTO checkin_withdrawals(round_id,athlete_id,created_sequence) "
            "VALUES(?,?,?)",
            (round_id, athlete_id, sequence),
        )
        return sequence

    def update_checkin_round_version(
        self,
        connection: sqlite3.Connection,
        *,
        round_id: str,
        from_version: int,
        to_version: int,
    ) -> int:
        sequence = self._next_sequence_conn(
            connection, f"checkin-version:{round_id}")
        connection.execute(
            "UPDATE checkin_rounds SET calibration_version=? WHERE round_id=?",
            (to_version, round_id),
        )
        connection.execute(
            "INSERT INTO checkin_version_log"
            "(round_id,from_version,to_version,created_sequence) VALUES(?,?,?,?)",
            (round_id, from_version, to_version, sequence),
        )
        return sequence

    def list_checkin_version_log(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        with self._borrow(conn) as connection:
            rows = connection.execute(
                "SELECT * FROM checkin_version_log WHERE round_id=? "
                "ORDER BY created_sequence",
                (round_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Final schedule arrangement / published schedule persistence
    # ------------------------------------------------------------------

    def upsert_schedule_arrangement(
        self,
        connection: sqlite3.Connection,
        *,
        round_id: str,
        payload: dict[str, Any],
        content_hash_value: str,
    ) -> int:
        """Insert or replace the one draft arrangement of a round in tx."""
        sequence = self._next_sequence_conn(
            connection, f"schedule-arrangement:{round_id}")
        existing = connection.execute(
            "SELECT created_sequence FROM schedule_arrangements WHERE round_id=?",
            (round_id,),
        ).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO schedule_arrangements"
                "(round_id,payload_json,content_hash,created_sequence,updated_sequence) "
                "VALUES(?,?,?,?,?)",
                (round_id, json.dumps(payload, ensure_ascii=False), content_hash_value,
                 sequence, sequence),
            )
        else:
            connection.execute(
                "UPDATE schedule_arrangements SET payload_json=?, content_hash=?, "
                "updated_sequence=? WHERE round_id=?",
                (json.dumps(payload, ensure_ascii=False), content_hash_value,
                 sequence, round_id),
            )
        return sequence

    def get_schedule_arrangement(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any] | None:
        with self._borrow(conn) as connection:
            row = connection.execute(
                "SELECT * FROM schedule_arrangements WHERE round_id=?", (round_id,)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def list_schedule_arrangements(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM schedule_arrangements ORDER BY updated_sequence"
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def insert_schedule_publication(
        self,
        connection: sqlite3.Connection,
        *,
        publication_id: str,
        round_id: str,
        content_hash_value: str,
        arrangement: dict[str, Any],
        selection: dict[str, Any],
        analysis: dict[str, Any],
        calibration_version: int,
        sequence: int,
    ) -> None:
        connection.execute(
            "INSERT INTO schedule_publications"
            "(publication_id,round_id,content_hash,arrangement_json,selection_json,"
            "analysis_json,calibration_version,created_sequence) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (publication_id, round_id, content_hash_value,
             json.dumps(arrangement, ensure_ascii=False),
             json.dumps(selection, ensure_ascii=False),
             json.dumps(analysis, ensure_ascii=False),
             int(calibration_version), sequence),
        )

    def get_schedule_publication(
        self, round_id: str, conn: sqlite3.Connection | None = None
    ) -> dict[str, Any] | None:
        """The current (latest) published schedule for a round, JSON parsed."""
        with self._borrow(conn) as connection:
            row = connection.execute(
                "SELECT * FROM schedule_publications WHERE round_id=? "
                "ORDER BY created_sequence DESC LIMIT 1",
                (round_id,),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["arrangement_json"] = json.loads(item["arrangement_json"])
        item["selection_json"] = json.loads(item["selection_json"])
        item["analysis_json"] = json.loads(item["analysis_json"])
        return item

    def list_schedule_publications(self, round_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM schedule_publications"
        params: list[Any] = []
        if round_id is not None:
            sql += " WHERE round_id=?"
            params.append(round_id)
        sql += " ORDER BY created_sequence"
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["arrangement_json"] = json.loads(item["arrangement_json"])
            item["selection_json"] = json.loads(item["selection_json"])
            item["analysis_json"] = json.loads(item["analysis_json"])
            result.append(item)
        return result
