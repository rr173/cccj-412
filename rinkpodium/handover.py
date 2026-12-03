"""Attribution handover service: batch intake, confirmations, interpretation,
and atomic handover into the existing timing board (``races`` table).

The service is the application-facing API used by the CLI and by tests.  All
persistent state lives in the same ``timing.db`` as the existing timing
backend; a successful handover writes the board race, the locked pairing
records and the idempotent receipt in one SQLite transaction.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .attribution import (
    FINISH,
    MAX_PHOTOS_PER_BATCH,
    START,
    AttributionError,
    BatchExistsDifferent,
    BatchNotFound,
    BatchRegistration,
    BatchState,
    ConfirmConflict,
    ConfirmNotFound,
    Confirmation,
    HandedPair,
    Interpretation,
    NoLegalInterpretation,
    PhotoIdConflict,
    PhotoLimitExceeded,
    RawPhoto,
    RequestIdContentConflict,
    SessionAlreadyEntered,
    SessionNotFound,
    SessionNotStable,
    analyze_batch,
    content_hash,
    normalize_role,
)
from .model import Athlete, Photo, Race
from .timing_store import TimingStore


class ReceiptNotFound(AttributionError):
    code = "RECEIPT_NOT_FOUND"


class AttributionService:
    """Batch photo attribution and session handover."""

    def __init__(self, root: str | Path, scope_id: str = "default") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.default_scope = scope_id
        self.store = TimingStore(self.root / "timing.db")

    # ------------------------------------------------------------------
    # Batch registration
    # ------------------------------------------------------------------

    def register_batch(
        self, data: Mapping[str, Any], *, scope_id: str | None = None
    ) -> dict[str, Any]:
        registration = BatchRegistration.from_dict(data)
        scope = scope_id or self.default_scope
        existing = self.store.get_attrib_batch(registration.batch_id)
        if existing is not None:
            if existing["content_hash"] == registration.content_hash():
                return {
                    "status": "duplicate_ignored",
                    "created": False,
                    "replayed": True,
                    "batch_id": registration.batch_id,
                    "scope_id": existing["scope_id"],
                    "entry_count": self.store.count_attrib_entries(registration.batch_id),
                    "photo_count": self.store.count_attrib_photos(registration.batch_id),
                }
            raise BatchExistsDifferent(
                f"batch {registration.batch_id} already registered with different "
                "content; re-sending the same batch id with changed content is rejected",
                details={"batch_id": registration.batch_id},
            )

        self.store.insert_attrib_batch(
            batch_id=registration.batch_id,
            scope_id=scope,
            name=registration.name,
            payload=registration.content_value(),
            content_hash_value=registration.content_hash(),
            sessions=[s.to_dict() for s in registration.sessions],
            entries=[e.to_dict() for e in registration.entries],
        )
        return {
            "status": "registered",
            "created": True,
            "replayed": False,
            "batch_id": registration.batch_id,
            "scope_id": scope,
            "name": registration.name,
            "session_count": len(registration.sessions),
            "entry_count": len(registration.entries),
            "limit_entries": 12,
            "limit_photos": MAX_PHOTOS_PER_BATCH,
        }

    def list_batches(self, scope_id: str | None = None) -> list[dict[str, Any]]:
        batches = self.store.list_attrib_batches(scope_id)
        result = []
        for batch in batches:
            result.append({
                "batch_id": batch["batch_id"],
                "scope_id": batch["scope_id"],
                "name": batch.get("name"),
                "entry_count": self.store.count_attrib_entries(batch["batch_id"]),
                "photo_count": self.store.count_attrib_photos(batch["batch_id"]),
                "created_sequence": batch["created_sequence"],
            })
        return result

    def batch_view(self, batch_id: str) -> dict[str, Any]:
        batch = self.store.get_attrib_batch(batch_id)
        if batch is None:
            raise BatchNotFound(f"unknown batch: {batch_id}",
                                details={"batch_id": batch_id})
        sessions = self.store.list_attrib_sessions(batch_id)
        entries = self.store.list_attrib_entries(batch_id)
        photos = self.store.list_attrib_photos(batch_id)
        confirmations = self.store.list_confirmations(batch_id)
        handed = self.store.list_handed_pairs(batch_id=batch_id)
        requests = self.store.list_handover_requests(batch_id=batch_id)
        version = self.store.latest_version(batch["scope_id"])
        return {
            "batch_id": batch_id,
            "scope_id": batch["scope_id"],
            "name": batch.get("name"),
            "registered_content_hash": batch["content_hash"],
            "calibration_version": version.version if version else None,
            "sessions": sessions,
            "entries": entries,
            "photos": photos,
            "confirmations": confirmations,
            "handed_pairs": handed,
            "receipts": [r["receipt"] for r in requests],
            "counts": {
                "entries": len(entries),
                "photos": len(photos),
                "confirmations": len(confirmations),
                "handed_pairs": len(handed),
                "receipts": len(requests),
            },
            "limits": {"entries": 12, "photos": MAX_PHOTOS_PER_BATCH},
        }

    # ------------------------------------------------------------------
    # Photo intake
    # ------------------------------------------------------------------

    def add_photo(self, batch_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        batch = self.store.get_attrib_batch(batch_id)
        if batch is None:
            raise BatchNotFound(f"unknown batch: {batch_id}",
                                details={"batch_id": batch_id})
        entries = self.store.list_attrib_entries(batch_id)
        known_ids = {entry["entry_id"] for entry in entries}
        photo = RawPhoto.from_dict(data, known_entry_ids=known_ids)

        existing = self.store.get_attrib_photo(batch_id, photo.id)
        if existing is not None:
            if existing["content_hash"] == photo.content_hash():
                return {
                    "status": "duplicate_ignored",
                    "created": False,
                    "batch_id": batch_id,
                    "photo": photo.to_dict(),
                    "photo_count": self.store.count_attrib_photos(batch_id),
                }
            raise PhotoIdConflict(
                f"photo {photo.id} already exists in batch {batch_id} with different "
                "content; same id re-sent with changed content is rejected",
                details={"batch_id": batch_id, "photo_id": photo.id},
            )

        current_count = self.store.count_attrib_photos(batch_id)
        if current_count >= MAX_PHOTOS_PER_BATCH:
            raise PhotoLimitExceeded(
                f"batch {batch_id} already has {current_count} photos; limit is "
                f"{MAX_PHOTOS_PER_BATCH}",
                details={"limit": MAX_PHOTOS_PER_BATCH, "actual": current_count},
            )
        ordinal = self.store.next_attrib_photo_ordinal(batch_id)
        self.store.insert_attrib_photo(
            batch_id=batch_id,
            photo_id=photo.id,
            role=photo.role,
            gate=photo.gate,
            local_time=photo.time,
            candidates=list(photo.candidates),
            content_hash_value=photo.content_hash(),
            ordinal=ordinal,
        )
        return {
            "status": "added",
            "created": True,
            "batch_id": batch_id,
            "photo": photo.to_dict(),
            "photo_count": current_count + 1,
            "photo_limit": MAX_PHOTOS_PER_BATCH,
        }

    # ------------------------------------------------------------------
    # Manual confirmations / withdrawals
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_position(
        *, entry_id: str | None, role: str | None, position: str | None
    ) -> tuple[str, str]:
        if position:
            text = str(position).strip()
            for sep in (":", "：", "/", "|", "-"):
                if sep in text:
                    left, right = text.split(sep, 1)
                    entry_id = entry_id or left.strip()
                    role = role or right.strip()
                    break
            else:
                raise ConfirmConflict(
                    f"position must look like 'ENTRY_ID:start', got {position!r}",
                    code="POSITION_INVALID",
                )
        if not entry_id or not str(entry_id).strip():
            raise ConfirmConflict("confirm requires --entry and --role (or --position)",
                                   code="ENTRY_REQUIRED")
        if not role:
            raise ConfirmConflict("confirm requires --role start/finish (or --position)",
                                 code="ROLE_REQUIRED")
        return str(entry_id).strip(), normalize_role(role)

    def confirm(
        self,
        batch_id: str,
        *,
        photo_id: str,
        entry_id: str | None = None,
        role: str | None = None,
        position: str | None = None,
    ) -> dict[str, Any]:
        if not photo_id or not str(photo_id).strip():
            raise ConfirmConflict("confirm requires --photo", code="PHOTO_REQUIRED")
        photo_id = str(photo_id).strip()
        entry_id, normalized_role = self._parse_position(
            entry_id=entry_id, role=role, position=position)

        batch = self.store.get_attrib_batch(batch_id)
        if batch is None:
            raise BatchNotFound(f"unknown batch: {batch_id}",
                                details={"batch_id": batch_id})
        entries = {e["entry_id"]: e for e in self.store.list_attrib_entries(batch_id)}
        if entry_id not in entries:
            raise ConfirmConflict(
                f"entry {entry_id!r} is not a participation record of batch {batch_id}",
                code="ENTRY_NOT_IN_BATCH",
                details={"batch_id": batch_id, "entry_id": entry_id},
            )
        photo = self.store.get_attrib_photo(batch_id, photo_id)
        if photo is None:
            raise ConfirmConflict(
                f"photo {photo_id!r} is not registered in batch {batch_id}",
                code="PHOTO_NOT_IN_BATCH",
                details={"batch_id": batch_id, "photo_id": photo_id},
            )
        if photo["role"] != normalized_role:
            raise ConfirmConflict(
                f"photo {photo_id} is a {photo['role']} photo but the target "
                f"position is {normalized_role}; role mismatch",
                code="PHOTO_ROLE_MISMATCH",
                details={"photo_role": photo["role"], "position_role": normalized_role},
            )

        handed_slot = self.store.get_handed_slot(batch_id, entry_id, normalized_role)
        if handed_slot is not None:
            raise ConfirmConflict(
                f"position {entry_id}:{normalized_role} is already fixed by handed "
                f"pairing {handed_slot['photo_id']} (request {handed_slot['request_id']}); "
                "confirmation conflicts with an already handed-over pairing",
                code="SLOT_ALREADY_HANDED",
                details={"handed": handed_slot},
            )
        handed_photo = self.store.get_handed_photo(batch_id, photo_id)
        if handed_photo is not None:
            raise ConfirmConflict(
                f"photo {photo_id} is already used by handed pairing "
                f"{handed_photo['entry_id']}:{handed_photo['role']} "
                f"(request {handed_photo['request_id']})",
                code="PHOTO_ALREADY_HANDED",
                details={"handed": handed_photo},
            )

        existing_slot = self.store.get_confirmation(batch_id, entry_id, normalized_role)
        if existing_slot is not None:
            if existing_slot["photo_id"] == photo_id:
                return {
                    "status": "already_confirmed",
                    "created": False,
                    "batch_id": batch_id,
                    "confirmation": {
                        "entry_id": entry_id,
                        "role": normalized_role,
                        "photo_id": photo_id,
                    },
                }
            raise ConfirmConflict(
                f"position {entry_id}:{normalized_role} already has manual "
                f"confirmation photo {existing_slot['photo_id']}; withdraw it first",
                code="CONFIRM_SLOT_EXISTS",
                details={"existing_photo_id": existing_slot["photo_id"]},
            )

        existing_photo = self.store.get_confirmation_by_photo(batch_id, photo_id)
        if existing_photo is not None and (
            existing_photo["entry_id"] != entry_id
            or existing_photo["role"] != normalized_role
        ):
            raise ConfirmConflict(
                f"photo {photo_id} is already manually confirmed to "
                f"{existing_photo['entry_id']}:{existing_photo['role']}; "
                "one photo can only be confirmed to one position",
                code="PHOTO_ALREADY_CONFIRMED",
                details={
                    "existing_entry_id": existing_photo["entry_id"],
                    "existing_role": existing_photo["role"],
                },
            )

        sequence = self.store.insert_confirmation(
            batch_id=batch_id, entry_id=entry_id, role=normalized_role, photo_id=photo_id
        )
        return {
            "status": "confirmed",
            "created": True,
            "batch_id": batch_id,
            "confirmation": {
                "entry_id": entry_id,
                "role": normalized_role,
                "photo_id": photo_id,
                "sequence": sequence,
            },
        }

    def unconfirm(
        self,
        batch_id: str,
        *,
        entry_id: str | None = None,
        role: str | None = None,
        photo_id: str | None = None,
        position: str | None = None,
    ) -> dict[str, Any]:
        if photo_id and not (entry_id or position):
            existing_photo = self.store.get_confirmation_by_photo(batch_id, str(photo_id))
            if existing_photo is None:
                raise ConfirmNotFound(
                    f"no manual confirmation for photo {photo_id} in batch {batch_id}",
                    details={"batch_id": batch_id, "photo_id": photo_id},
                )
            entry_id = existing_photo["entry_id"]
            role = existing_photo["role"]
        else:
            entry_id, normalized_role = self._parse_position(
                entry_id=entry_id, role=role, position=position)
            role = normalized_role

        assert entry_id is not None and role is not None
        handed_slot = self.store.get_handed_slot(batch_id, entry_id, role)
        if handed_slot is not None:
            raise ConfirmConflict(
                f"confirmation for {entry_id}:{role} belongs to a handed-over session "
                f"(request {handed_slot['request_id']}); it cannot be withdrawn",
                code="CONFIRMATION_HANDED_LOCKED",
                details={"handed": handed_slot},
            )

        existing = self.store.get_confirmation(batch_id, entry_id, role)
        if existing is None:
            raise ConfirmNotFound(
                f"no manual confirmation at position {entry_id}:{role} in batch {batch_id}",
                details={"batch_id": batch_id, "entry_id": entry_id, "role": role},
            )
        self.store.delete_confirmation(batch_id, entry_id, role)
        return {
            "status": "withdrawn",
            "removed": True,
            "batch_id": batch_id,
            "confirmation": {
                "entry_id": entry_id,
                "role": role,
                "photo_id": existing["photo_id"],
            },
        }

    # ------------------------------------------------------------------
    # Interpretation
    # ------------------------------------------------------------------

    def load_state(self, batch_id: str) -> tuple[BatchState, dict[str, Any], Any]:
        batch = self.store.get_attrib_batch(batch_id)
        if batch is None:
            raise BatchNotFound(f"unknown batch: {batch_id}",
                                details={"batch_id": batch_id})
        session_rows = self.store.list_attrib_sessions(batch_id)
        entries = tuple(_entry_from_row(row) for row in self.store.list_attrib_entries(batch_id))
        photos = tuple(
            RawPhoto(
                id=row["photo_id"],
                role=row["role"],
                gate=int(row["gate"]),
                time=int(row.get("time", row.get("local_time"))),
                candidates=tuple(row.get("candidates", [])),
                ordinal=int(row["ordinal"]),
            )
            for row in self.store.list_attrib_photos(batch_id)
        )
        confirmations = tuple(
            Confirmation(
                entry_id=row["entry_id"],
                role=row["role"],
                photo_id=row["photo_id"],
                sequence=int(row["created_sequence"]),
            )
            for row in self.store.list_confirmations(batch_id)
        )
        handed = tuple(
            HandedPair(
                batch_id=row["batch_id"],
                session_id=row["session_id"],
                entry_id=row["entry_id"],
                role=row["role"],
                photo_id=row["photo_id"],
                request_id=row["request_id"],
                receipt_id=row["receipt_id"],
                calibration_version=row.get("calibration_version"),
                sequence=int(row["created_sequence"]),
            )
            for row in self.store.list_handed_pairs(batch_id=batch_id)
        )
        version = self.store.latest_version(batch["scope_id"])
        state = BatchState(
            batch_id=batch_id,
            sessions=tuple(_session_from_row(row) for row in session_rows),
            entries=entries,
            photos=photos,
            confirmations=confirmations,
            handed=handed,
            calibration_version=version.version if version else None,
            active_calibrations=tuple(version.active_calibrations) if version else (),
        )
        return state, batch, version

    def analyze(self, batch_id: str) -> Interpretation:
        state, _batch, _version = self.load_state(batch_id)
        return analyze_batch(state)

    def interpret(self, batch_id: str) -> dict[str, Any]:
        state, batch, version = self.load_state(batch_id)
        interpretation = analyze_batch(state)
        payload = interpretation.to_dict()
        payload["batch"] = {
            "batch_id": batch_id,
            "name": batch.get("name"),
            "scope_id": batch["scope_id"],
        }
        payload["calibration"] = {
            "version": version.version if version else None,
            "active_calibration_ids": [c.id for c in (version.active_calibrations if version else ())],
            "calibrations": [c.to_dict() for c in (version.calibrations if version else ())],
        }
        payload["photos"] = [photo.to_dict() for photo in state.photos]
        payload["photo_index"] = {photo.id: photo.to_dict() for photo in state.photos}
        payload["entries"] = [entry.to_dict() for entry in state.entries]
        payload["sessions_registration"] = [s.to_dict() for s in state.sessions]
        payload["confirmations"] = [
            {
                "entry_id": c.entry_id,
                "role": c.role,
                "photo_id": c.photo_id,
                "sequence": c.sequence,
            }
            for c in state.confirmations
        ]
        payload["handed_pairs"] = [h.to_dict() for h in state.handed]
        payload["counts"] = {
            "entries": len(state.entries),
            "photos": len(state.photos),
            "confirmations": len(state.confirmations),
            "handed_pairs": len(state.handed),
        }
        return payload

    # ------------------------------------------------------------------
    # Handover
    # ------------------------------------------------------------------

    def handover(
        self,
        batch_id: str,
        session_id: str,
        request_id: str,
        content: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not request_id or not str(request_id).strip():
            raise AttributionError("handover requires --request-id",
                                   code="REQUEST_ID_REQUIRED")
        request_id = str(request_id).strip()
        intent = content if content is not None else {
            "batch_id": batch_id,
            "session_id": session_id,
        }
        content_hash_value = content_hash(dict(intent))

        prior = self.store.get_handover_request(request_id)
        if prior is not None:
            if prior["content_hash"] == content_hash_value:
                receipt = dict(prior["receipt"])
                receipt["replayed"] = True
                return receipt
            raise RequestIdContentConflict(
                f"request id {request_id!r} was already used with different content; "
                "same request id with different content is rejected",
                details={
                    "request_id": request_id,
                    "original_batch_id": prior["batch_id"],
                    "original_session_id": prior["session_id"],
                },
            )

        batch = self.store.get_attrib_batch(batch_id)
        if batch is None:
            raise BatchNotFound(f"unknown batch: {batch_id}",
                                details={"batch_id": batch_id})
        sessions = {row["session_id"]: row for row in self.store.list_attrib_sessions(batch_id)}
        if session_id not in sessions:
            raise SessionNotFound(
                f"session {session_id!r} is not registered in batch {batch_id}",
                details={"batch_id": batch_id, "session_id": session_id},
            )
        scope_id = batch["scope_id"]

        existing_session_request = self.store.get_handover_request_for_session(
            scope_id, session_id)
        if existing_session_request is not None:
            raise SessionAlreadyEntered(
                f"session {session_id!r} in scope {scope_id!r} has already been handed "
                f"over under request {existing_session_request['request_id']}",
                details={"scope_id": scope_id, "session_id": session_id,
                         "request_id": existing_session_request["request_id"]},
            )
        if self.store.get_race(session_id, scope_id) is not None:
            raise SessionAlreadyEntered(
                f"session number {session_id!r} already has an entry in calibration "
                f"scope {scope_id!r}; handover refused",
                details={"scope_id": scope_id, "session_id": session_id},
            )

        # Always re-interpret from the current photos/confirmations/handovers/
        # latest calibration version; the referee's earlier view is not cached.
        state, _batch, version = self.load_state(batch_id)
        interpretation = analyze_batch(state)
        if not interpretation.pairable:
            raise NoLegalInterpretation(
                interpretation.reason_message or "batch has no legal interpretation",
                details={
                    "reason_code": interpretation.reason_code,
                    "fingerprint": interpretation.fingerprint,
                    "calibration_version": interpretation.calibration_version,
                },
            )
        session_analysis = next(
            (s for s in interpretation.sessions if s.session_id == session_id), None)
        if session_analysis is None:
            raise SessionNotFound(f"session {session_id!r} missing from interpretation")
        if not session_analysis.stable:
            ambiguous = [
                {"entry_id": slot.entry_id, "role": slot.role,
                 "possible_photo_ids": list(slot.possible_photo_ids)}
                for slot in session_analysis.slots
                if not slot.stable
            ]
            raise SessionNotStable(
                f"session {session_id} is not yet handover-ready: "
                f"{len(ambiguous)} position(s) still differ across legal interpretations",
                details={"session_id": session_id, "ambiguous_positions": ambiguous,
                         "fingerprint": interpretation.fingerprint},
            )

        resolved = session_analysis.resolved
        entries = [
            row for row in self.store.list_attrib_entries(batch_id)
            if row["session_id"] == session_id
        ]
        photos_by_id = {p.id: p for p in state.photos}

        athletes: list[Athlete] = []
        pairs: list[dict[str, Any]] = []
        used_photos: list[dict[str, Any]] = []
        for row in entries:
            entry_id = row["entry_id"]
            start_pid = resolved[entry_id][START]
            finish_pid = resolved[entry_id][FINISH]
            start_photo = photos_by_id[start_pid]
            finish_photo = photos_by_id[finish_pid]
            athletes.append(Athlete(
                id=entry_id,
                name=row.get("name"),
                start=Photo(gate=start_photo.gate, time=start_photo.time),
                finish=Photo(gate=finish_photo.gate, time=finish_photo.time),
            ))
            for role, pid, photo in (
                (START, start_pid, start_photo),
                (FINISH, finish_pid, finish_photo),
            ):
                pairs.append({
                    "entry_id": entry_id,
                    "role": role,
                    "photo_id": pid,
                })
                used_photos.append({
                    "entry_id": entry_id,
                    "role": role,
                    **photo.to_dict(),
                })

        race = Race(
            id=session_id,
            athletes=tuple(athletes),
            name=sessions[session_id].get("name"),
        )

        sequence = self.store.next_sequence("handover")
        receipt_id = f"RCP-{sequence:06d}"
        receipt = {
            "receipt_id": receipt_id,
            "request_id": request_id,
            "status": "HANDED_OVER",
            "batch_id": batch_id,
            "session_id": session_id,
            "session_name": sessions[session_id].get("name"),
            "scope_id": scope_id,
            "created_sequence": sequence,
            "handed_at": datetime.now().replace(microsecond=0).isoformat(),
            "calibration_version": interpretation.calibration_version,
            "calibration": {
                "version": interpretation.calibration_version,
                "active_calibration_ids": [
                    c.id for c in state.active_calibrations
                ],
            },
            "interpretation_fingerprint": interpretation.fingerprint,
            "assignment": resolved,
            "pairs": pairs,
            "used_photos": used_photos,
            "offset_witness": None
            if interpretation.witness_offsets is None
            else {str(g): v for g, v in sorted(interpretation.witness_offsets.items())},
            "race": race.to_dict(),
            "replayed": False,
        }

        # Atomic commit: board race + locked pairs + request/receipt together.
        self.store.commit_handover(
            request_id=request_id,
            receipt_id=receipt_id,
            sequence=sequence,
            batch_id=batch_id,
            session_id=session_id,
            scope_id=scope_id,
            content_hash_value=content_hash_value,
            receipt=receipt,
            race=race,
            pairs=pairs,
            calibration_version=interpretation.calibration_version,
        )
        return receipt

    def get_receipt(self, request_id: str) -> dict[str, Any]:
        row = self.store.get_handover_request(request_id)
        if row is None:
            raise ReceiptNotFound(
                f"no handover receipt for request {request_id!r}",
                details={"request_id": request_id},
            )
        return dict(row["receipt"])

    def list_receipts(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.store.list_handover_requests(batch_id=batch_id)
        return [dict(row["receipt"]) for row in rows]


def _session_from_row(row: Mapping[str, Any]) -> Any:
    from .attribution import SessionSpec

    return SessionSpec(id=row["session_id"], name=row.get("name"))


def _entry_from_row(row: Mapping[str, Any]) -> Any:
    from .attribution import EntryRecord

    return EntryRecord(
        id=row["entry_id"],
        session_id=row["session_id"],
        result_low=int(row["result_low"]),
        result_high=int(row["result_high"]),
        name=row.get("name"),
    )
