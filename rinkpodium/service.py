"""High-level timing service tying the durable store to the file queue."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .leaderboard import RaceReport, evaluate_race
from .model import Calibration, CalibrationVersion, Race
from .queue import FileQueue
from .timing_store import TimingStore


@dataclass(frozen=True)
class MedalRequestSubmission:
    request_id: str
    message_id: str
    status: str
    report: RaceReport
    queued: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "message_id": self.message_id,
            "status": self.status,
            "queued": self.queued,
            "report": self.report.to_dict(),
        }


class TimingService:
    """Timing/calibration side.

    State is persisted in SQLite and all cross-component messages are written
    to a durable queue.  Constructing or using this service never requires the
    podium receiver process to be online.
    """

    def __init__(self, root: str | Path, scope_id: str = "default", correction_sign: int = 1):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.scope_id = scope_id
        self.correction_sign = correction_sign
        self.store = TimingStore(self.root / "timing.db")
        self.queue = FileQueue(self.root / "queue")

    def add_race(self, race: Race) -> None:
        self.store.upsert_race(race, self.scope_id)

    def get_race(self, race_id: str) -> Race:
        race = self.store.get_race(race_id, self.scope_id)
        if race is None:
            raise KeyError(f"unknown race: {race_id}")
        return race

    def current_version(self) -> CalibrationVersion:
        version = self.store.latest_version(self.scope_id)
        if version is None:
            version = self.store.create_version(self.scope_id)
        return version

    def submit_calibration(
        self,
        calibration_id: str,
        gate_a: int,
        gate_b: int,
        low: int,
        high: int,
        note: str | None = None,
    ) -> tuple[CalibrationVersion, str]:
        sequence = self.store.next_calibration_sequence(self.scope_id)
        calibration = Calibration(
            id=calibration_id,
            a=int(gate_a),
            b=int(gate_b),
            low=int(low),
            high=int(high),
            active=True,
            sequence=sequence,
            note=note,
        )
        self.store.upsert_calibration(calibration, self.scope_id)
        version = self.store.create_version(self.scope_id)
        message_id = self._publish_calibration_update(version)
        return version, message_id

    def revoke_calibration(self, calibration_id: str) -> tuple[CalibrationVersion, str | None]:
        calibration = self.store.get_calibration(calibration_id, self.scope_id)
        if calibration is None:
            raise KeyError(f"unknown calibration: {calibration_id}")
        if not calibration.active:
            return self.current_version(), None
        revoked = Calibration(
            id=calibration.id,
            a=calibration.a,
            b=calibration.b,
            low=calibration.low,
            high=calibration.high,
            active=False,
            sequence=calibration.sequence,
            note=calibration.note,
        )
        self.store.upsert_calibration(revoked, self.scope_id)
        version = self.store.create_version(self.scope_id)
        message_id = self._publish_calibration_update(version)
        return version, message_id

    def _publish_calibration_update(self, version: CalibrationVersion) -> str:
        sequence = self.store.next_sequence("message")
        message_id = f"MSG-{sequence:06d}"
        message = {
            "kind": "CALIBRATION_UPDATE",
            "payload": {
                "scope_id": self.scope_id,
                "calibration_version": version.version,
                "calibrations": [c.to_dict() for c in version.calibrations],
            },
        }
        self.queue.publish(message, message_id)
        return message_id

    def board(self, race_id: str, calibration_version: int | None = None) -> RaceReport:
        race = self.get_race(race_id)
        if calibration_version is None:
            version = self.current_version()
        else:
            version = self.store.get_version(calibration_version, self.scope_id)
            if version is None:
                raise KeyError(f"unknown calibration version: {calibration_version}")
        return evaluate_race(
            race,
            version,
            calibration_version=version.version,
            correction_sign=self.correction_sign,
        )

    def request_medal(self, race_id: str) -> MedalRequestSubmission:
        race = self.get_race(race_id)
        version = self.current_version()
        report = evaluate_race(
            race,
            version,
            calibration_version=version.version,
            correction_sign=self.correction_sign,
        )

        sequence = self.store.next_sequence("message")
        request_id = f"REQ-{sequence:06d}"
        message_id = f"MSG-{sequence:06d}"
        payload = {
            "scope_id": self.scope_id,
            "request_id": request_id,
            "race": race.to_dict(),
            "calibration_version": version.version,
            "calibrations": [c.to_dict() for c in version.calibrations],
            "correction_sign": self.correction_sign,
            "requested_champion": report.guaranteed_champion,
        }
        self.queue.publish(
            {"kind": "MEDAL_REQUEST", "payload": payload},
            message_id=message_id,
        )
        self.store.create_request(
            request_id=request_id,
            scope_id=self.scope_id,
            race_id=race_id,
            message_id=message_id,
            calibration_version=version.version,
            predicted_champion=report.guaranteed_champion,
            status="QUEUED",
            data={"report": report.to_dict(), "payload": payload},
            reason=None if report.medal_allowed else report.status,
        )
        return MedalRequestSubmission(
            request_id=request_id,
            message_id=message_id,
            status="QUEUED",
            report=report,
            queued=True,
        )

    def sync_podium_outcomes(self) -> list[dict[str, Any]]:
        return self.store.sync_outcome_files(self.root / "outcomes")
