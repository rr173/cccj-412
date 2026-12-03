"""Batch photo attribution: exact interpretation and session handover.

A *batch* groups several roller-skating sessions that share one timing
calibration scope.  Each batch has at most 12 participation records and 48
raw photos.  Every participation record (entry) owns two positions: a start
position and a finish position.

A legal interpretation chooses, for every entry in the whole batch, one
start photo and one finish photo such that:

* the chosen photo lists the entry among its OCR candidates (or the choice is
  forced by a manual confirmation / an already handed-over pairing);
* manual confirmations and handed-over pairings are respected exactly;
* no photo is used twice anywhere in the batch (unused photos are allowed);
* under ONE common integer gate-offset vector satisfying the batch's latest
  calibration version, every chosen corrected result lies in that entry's
  integer closed result interval.

The correction convention is fixed by the feature specification::

    corrected_local_time = local_time + gate_offset[gate]

so for a start photo ``(gs, ts)`` and finish photo ``(gf, tf)`` the result is

    C + offset[gf] - offset[gs],   C = tf - ts.

Both the calibration rules and every result interval are difference
constraints with integer bounds.  A fixed photo assignment is therefore
feasible exactly when its difference-constraint graph has no negative cycle
(Bellman-Ford), and the shortest-path distances give an integer offset
witness.  The combinatorial photo choice is solved with a small exact
backtracking CSP (MRV + all-different + monotone numeric pruning).  To answer
"which photos may each position use", every domain value is tested with a
complete feasibility query, so the reported possible sets are exact rather
than sample-based.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from .model import GATE_ONE, Calibration, _as_int

START = "start"
FINISH = "finish"
ROLES = (START, FINISH)

MAX_ENTRIES_PER_BATCH = 12
MAX_PHOTOS_PER_BATCH = 48

ROLE_ALIASES: dict[str, str] = {
    "start": START,
    "starting": START,
    "start_gate": START,
    "startphoto": START,
    "s": START,
    "1": START,
    "起点": START,
    "出发": START,
    "开始": START,
    "finish": FINISH,
    "finishing": FINISH,
    "finish_gate": FINISH,
    "end": FINISH,
    "f": FINISH,
    "2": FINISH,
    "终点": FINISH,
    "结束": FINISH,
}

# Reason codes surfaced to CLI / API callers.
REASON_CALIBRATION_CONTRADICTION = "CALIBRATION_CONTRADICTION"
REASON_FORCED_CONFLICT = "FORCED_CONSTRAINT_CONFLICT"
REASON_NO_INTERPRETATION = "NO_LEGAL_INTERPRETATION"
STATUS_PAIRABLE = "PAIRABLE"
STATUS_UNPAIRABLE = "UNPAIRABLE"


class AttributionError(ValueError):
    """Base class for attribution handover domain errors."""

    code = "ATTRIBUTION_ERROR"

    def __init__(self, message: str, *, code: str | None = None,
                 details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message,
                "details": self.details}


class BatchNotFound(AttributionError):
    code = "BATCH_NOT_FOUND"


class BatchExistsDifferent(AttributionError):
    code = "BATCH_EXISTS_DIFFERENT"


class BatchLimitExceeded(AttributionError):
    code = "BATCH_LIMIT_EXCEEDED"


class RegistrationError(AttributionError):
    code = "REGISTRATION_INVALID"


class PhotoIdConflict(AttributionError):
    code = "PHOTO_ID_CONFLICT"


class PhotoLimitExceeded(AttributionError):
    code = "PHOTO_LIMIT_EXCEEDED"


class PhotoValidationError(AttributionError):
    code = "PHOTO_INVALID"


class ConfirmConflict(AttributionError):
    code = "CONFIRM_CONFLICT"


class ConfirmNotFound(AttributionError):
    code = "CONFIRM_NOT_FOUND"


class SessionNotFound(AttributionError):
    code = "SESSION_NOT_FOUND"


class SessionAlreadyEntered(AttributionError):
    code = "SESSION_ALREADY_ENTERED"


class SessionNotStable(AttributionError):
    code = "SESSION_NOT_STABLE"


class NoLegalInterpretation(AttributionError):
    code = "NO_LEGAL_INTERPRETATION"


class RequestIdContentConflict(AttributionError):
    code = "REQUEST_ID_CONTENT_CONFLICT"


class RaceHandoverLocked(AttributionError):
    code = "RACE_LOCKED_BY_HANDOVER"


class AttributionSolverLimit(AttributionError):
    code = "ATTRIBUTION_SOLVER_LIMIT"


def normalize_role(value: Any) -> str:
    """Normalize a role label (English or Chinese) to ``start``/``finish``."""
    if not isinstance(value, str):
        raise RegistrationError(f"role must be a string, got {value!r}",
                                code="ROLE_INVALID")
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    role = ROLE_ALIASES.get(key)
    if role is None:
        # Also accept the raw Chinese labels without normalization side effects.
        role = ROLE_ALIASES.get(value.strip())
    if role is None:
        raise RegistrationError(
            f"role must be 'start'/'finish' or '起点'/'终点', got {value!r}",
            code="ROLE_INVALID",
        )
    return role


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SessionSpec:
    id: str
    name: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SessionSpec":
        sid = data.get("id") or data.get("session_id") or data.get("race_id")
        if sid is None or not str(sid).strip():
            raise RegistrationError("session missing id", code="SESSION_ID_REQUIRED")
        name = data.get("name") or data.get("title")
        return cls(id=str(sid), name=None if name is None else str(name))

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name}


@dataclass(frozen=True)
class EntryRecord:
    """One participation record inside a batch session."""

    id: str
    session_id: str
    result_low: int
    result_high: int
    name: str | None = None

    def __post_init__(self) -> None:
        if not self.id:
            raise RegistrationError("entry id is required", code="ENTRY_ID_REQUIRED")
        if not self.session_id:
            raise RegistrationError(f"entry {self.id} missing session_id",
                                    code="ENTRY_SESSION_REQUIRED")
        if self.result_low > self.result_high:
            raise RegistrationError(
                f"entry {self.id}: result_low {self.result_low} > "
                f"result_high {self.result_high}",
                code="RESULT_INTERVAL_INVALID",
            )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], session_ids: set[str] | None = None) -> "EntryRecord":
        eid = data.get("id") or data.get("entry_id") or data.get("record_id") or data.get("athlete_id")
        if eid is None or not str(eid).strip():
            raise RegistrationError("entry missing id", code="ENTRY_ID_REQUIRED")
        sid = data.get("session_id") or data.get("session") or data.get("race_id")
        if sid is None:
            raise RegistrationError(f"entry {eid} missing session_id",
                                   code="ENTRY_SESSION_REQUIRED")
        interval = data.get("interval")
        low = data.get("result_low", data.get("low", data.get("min")))
        high = data.get("result_high", data.get("high", data.get("max")))
        if isinstance(interval, (list, tuple)) and len(interval) == 2:
            low = interval[0] if low is None else low
            high = interval[1] if high is None else high
        if low is None or high is None:
            raise RegistrationError(
                f"entry {eid} requires integer result interval "
                "(result_low/result_high or interval:[low,high])",
                code="RESULT_INTERVAL_REQUIRED",
            )
        entry = cls(
            id=str(eid),
            session_id=str(sid),
            result_low=_as_int(low, f"entry {eid} result_low"),
            result_high=_as_int(high, f"entry {eid} result_high"),
            name=None if data.get("name") is None else str(data["name"]),
        )
        if session_ids is not None and entry.session_id not in session_ids:
            raise RegistrationError(
                f"entry {entry.id} references unknown session {entry.session_id!r}",
                code="ENTRY_UNKNOWN_SESSION",
            )
        return entry

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "name": self.name,
            "result_low": self.result_low,
            "result_high": self.result_high,
        }

    def interval_edges(self, start_gate: int, finish_gate: int,
                        start_time: int, finish_time: int) -> tuple[tuple[int, int, int], ...]:
        """Difference edges for ``low <= C + x[gf] - x[gs] <= high``.

        Edge ``u -> v`` with weight ``w`` encodes ``x[v] - x[u] <= w``.
        """
        constant = finish_time - start_time
        # Upper bound: x[gf] - x[gs] <= high - C  => edge gs -> gf.
        upper = (start_gate, finish_gate, self.result_high - constant)
        # Lower bound: x[gs] - x[gf] <= C - low     => edge gf -> gs.
        lower = (finish_gate, start_gate, constant - self.result_low)
        return (upper, lower)


@dataclass(frozen=True)
class BatchRegistration:
    batch_id: str
    sessions: tuple[SessionSpec, ...]
    entries: tuple[EntryRecord, ...]
    name: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BatchRegistration":
        if not isinstance(data, Mapping):
            raise RegistrationError("batch registration must be a JSON object",
                                    code="BATCH_PAYLOAD_INVALID")
        batch_id = data.get("batch_id") or data.get("id") or data.get("batch")
        if batch_id is None or not str(batch_id).strip():
            raise RegistrationError("batch missing batch_id", code="BATCH_ID_REQUIRED")
        batch_id = str(batch_id)

        raw_sessions = data.get("sessions") or data.get("races") or []
        if not isinstance(raw_sessions, (list, tuple)) or not raw_sessions:
            raise RegistrationError("batch must contain at least one session",
                                    code="SESSIONS_REQUIRED")
        sessions = tuple(SessionSpec.from_dict(item) for item in raw_sessions)
        session_ids = [s.id for s in sessions]
        if len(set(session_ids)) != len(session_ids):
            raise RegistrationError("session ids must be unique within a batch",
                                    code="SESSION_ID_DUPLICATE")

        raw_entries = data.get("entries") or data.get("records") or data.get("participants") or []
        if not isinstance(raw_entries, (list, tuple)) or not raw_entries:
            raise RegistrationError("batch must contain at least one participation record",
                                    code="ENTRIES_REQUIRED")
        if len(raw_entries) > MAX_ENTRIES_PER_BATCH:
            raise BatchLimitExceeded(
                f"batch {batch_id} has {len(raw_entries)} records, limit is "
                f"{MAX_ENTRIES_PER_BATCH}",
                code="TOO_MANY_ENTRIES",
                details={"limit": MAX_ENTRIES_PER_BATCH, "actual": len(raw_entries)},
            )
        entries = tuple(EntryRecord.from_dict(item, set(session_ids)) for item in raw_entries)
        entry_ids = [e.id for e in entries]
        if len(set(entry_ids)) != len(entry_ids):
            raise RegistrationError("participation record ids must be unique within a batch",
                                    code="ENTRY_ID_DUPLICATE")
        for session_id in session_ids:
            if not any(e.session_id == session_id for e in entries):
                raise RegistrationError(
                    f"session {session_id} has no participation records",
                    code="SESSION_EMPTY",
                )
        name = data.get("name") or data.get("title")
        return cls(batch_id=batch_id, sessions=sessions, entries=entries,
                   name=None if name is None else str(name))

    def content_value(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "name": self.name,
            "sessions": [s.to_dict() for s in self.sessions],
            "entries": [e.to_dict() for e in self.entries],
        }

    def content_hash(self) -> str:
        return content_hash(self.content_value())

    def to_dict(self) -> dict[str, Any]:
        return self.content_value()


@dataclass(frozen=True)
class RawPhoto:
    """One raw photograph with OCR candidate record ids."""

    id: str
    role: str
    gate: int
    time: int
    candidates: tuple[str, ...] = ()
    ordinal: int = 0

    def __post_init__(self) -> None:
        if not self.id:
            raise PhotoValidationError("photo id is required", code="PHOTO_ID_REQUIRED")
        if self.role not in ROLES:
            raise PhotoValidationError(f"photo {self.id} bad role {self.role!r}",
                                       code="ROLE_INVALID")
        object.__setattr__(self, "candidates", tuple(sorted(set(str(c) for c in self.candidates))))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, ordinal: int = 0,
                  known_entry_ids: Iterable[str] | None = None) -> "RawPhoto":
        if not isinstance(data, Mapping):
            raise PhotoValidationError("photo must be a JSON object", code="PHOTO_PAYLOAD_INVALID")
        pid = data.get("id") or data.get("photo_id") or data.get("photo_no")
        if pid is None or not str(pid).strip():
            raise PhotoValidationError("photo missing id", code="PHOTO_ID_REQUIRED")
        role = normalize_role(data.get("role") or data.get("side") or data.get("position_role"))
        gate = _as_int(data.get("gate", data.get("gate_number", data.get("door"))),
                       f"photo {pid} gate")
        time = _as_int(data.get("time", data.get("local_time", data.get("local_time_seconds"))),
                       f"photo {pid} time")
        raw_candidates = (
            data.get("candidates")
            or data.get("candidate_entries")
            or data.get("possible_entries")
            or data.get("possible_records")
            or data.get("candidate_ids")
            or []
        )
        if isinstance(raw_candidates, str):
            raw_candidates = [part.strip() for part in raw_candidates.replace("，", ",").split(",") if part.strip()]
        if not isinstance(raw_candidates, (list, tuple)):
            raise PhotoValidationError(f"photo {pid} candidates must be a list",
                                       code="CANDIDATES_INVALID")
        candidates = tuple(str(c).strip() for c in raw_candidates if str(c).strip())
        photo = cls(id=str(pid), role=role, gate=gate, time=time,
                    candidates=candidates, ordinal=ordinal)
        if known_entry_ids is not None:
            known = set(known_entry_ids)
            unknown = [c for c in photo.candidates if c not in known]
            if unknown:
                raise PhotoValidationError(
                    f"photo {photo.id} references unknown participation record(s): {unknown}",
                    code="PHOTO_CANDIDATE_UNKNOWN",
                    details={"photo_id": photo.id, "unknown": unknown},
                )
        return photo

    def content_value(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "gate": self.gate,
            "time": self.time,
            "candidates": list(self.candidates),
        }

    def content_hash(self) -> str:
        return content_hash(self.content_value())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "gate": self.gate,
            "time": self.time,
            "candidates": list(self.candidates),
            "ordinal": self.ordinal,
        }


@dataclass(frozen=True)
class Confirmation:
    entry_id: str
    role: str
    photo_id: str
    sequence: int = 0

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise AttributionError(f"bad confirmation role {self.role!r}", code="ROLE_INVALID")

    def slot(self) -> "SlotKey":
        return (self.entry_id, self.role)


@dataclass(frozen=True)
class HandedPair:
    batch_id: str
    session_id: str
    entry_id: str
    role: str
    photo_id: str
    request_id: str
    receipt_id: str
    calibration_version: int | None = None
    sequence: int = 0

    def slot(self) -> "SlotKey":
        return (self.entry_id, self.role)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "session_id": self.session_id,
            "entry_id": self.entry_id,
            "role": self.role,
            "photo_id": self.photo_id,
            "request_id": self.request_id,
            "receipt_id": self.receipt_id,
            "calibration_version": self.calibration_version,
        }


SlotKey = tuple[str, str]


@dataclass(frozen=True)
class BatchState:
    """Read model of one batch used by the pure interpreter."""

    batch_id: str
    sessions: tuple[SessionSpec, ...]
    entries: tuple[EntryRecord, ...]
    photos: tuple[RawPhoto, ...]
    confirmations: tuple[Confirmation, ...] = ()
    handed: tuple[HandedPair, ...] = ()
    calibration_version: int | None = None
    active_calibrations: tuple[Calibration, ...] = ()

    def entry(self, entry_id: str) -> EntryRecord:
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        raise KeyError(entry_id)

    def photo(self, photo_id: str) -> RawPhoto:
        for photo in self.photos:
            if photo.id == photo_id:
                return photo
        raise KeyError(photo_id)

    def fingerprint(self) -> str:
        return content_hash({
            "batch_id": self.batch_id,
            "sessions": [s.to_dict() for s in self.sessions],
            "entries": [e.to_dict() for e in self.entries],
            "photos": [p.content_value() for p in self.photos],
            "confirmations": sorted(
                (c.entry_id, c.role, c.photo_id) for c in self.confirmations
            ),
            "handed": sorted(
                (h.session_id, h.entry_id, h.role, h.photo_id, h.request_id,
                 h.calibration_version)
                for h in self.handed
            ),
            "calibration_version": self.calibration_version,
            "active_calibrations": [
                c.to_dict() for c in sorted(
                    self.active_calibrations, key=lambda c: (c.sequence, c.id)
                )
            ],
        })


# ---------------------------------------------------------------------------
# Difference-constraint feasibility
# ---------------------------------------------------------------------------

Edge = tuple[int, int, int]


def difference_feasible(edges: Sequence[Edge], nodes: Sequence[int]) -> bool:
    """Whether ``x[v] - x[u] <= w`` edges admit integer offsets.

    Difference constraints with integer constants are feasible iff the graph
    has no negative cycle; Bellman-Ford with every distance initialized to 0
    acts as an implicit super-source and also detects cycles in components
    disconnected from gate 1.
    """
    if not nodes:
        return True
    dist = {node: 0 for node in nodes}
    count = len(nodes)
    for iteration in range(count):
        changed = False
        for u, v, weight in edges:
            candidate = dist[u] + weight
            if candidate < dist[v]:
                dist[v] = candidate
                changed = True
        if not changed:
            return True
        if iteration == count - 1:
            return False  # relaxation on the n-th pass => negative cycle
    return True


def difference_witness(edges: Sequence[Edge], nodes: Sequence[int]) -> dict[int, int] | None:
    """Return a feasible integer offset vector normalized with offset[1]=0.

    Returns ``None`` when the system has a negative cycle.
    """
    if not nodes:
        return {GATE_ONE: 0}
    dist = {node: 0 for node in nodes}
    count = len(nodes)
    converged = False
    for iteration in range(count):
        changed = False
        for u, v, weight in edges:
            candidate = dist[u] + weight
            if candidate < dist[v]:
                dist[v] = candidate
                changed = True
        if not changed:
            converged = True
            break
        if iteration == count - 1:
            return None
    if not converged:
        return None
    anchor = dist.get(GATE_ONE, 0)
    return {gate: int(dist[gate] - anchor) for gate in nodes}


def calibration_edges(calibrations: Sequence[Calibration]) -> list[Edge]:
    edges: list[Edge] = []
    for cal in calibrations:
        if not cal.active:
            continue
        # low <= x[b] - x[a] <= high
        edges.append((cal.a, cal.b, cal.high))   # x[b] - x[a] <= high
        edges.append((cal.b, cal.a, -cal.low))    # x[a] - x[b] <= -low
    return edges


def assignment_edges(state: BatchState, assignment: Mapping[SlotKey, str]) -> list[Edge]:
    """Build interval edges once per entry whose two photos are assigned."""
    edges: list[Edge] = []
    for entry in state.entries:
        start_id = assignment.get((entry.id, START))
        finish_id = assignment.get((entry.id, FINISH))
        if start_id is None or finish_id is None:
            continue
        start = state.photo(start_id)
        finish = state.photo(finish_id)
        edges.extend(
            entry.interval_edges(start.gate, finish.gate, start.time, finish.time)
        )
    return edges


# ---------------------------------------------------------------------------
# Exact CSP search
# ---------------------------------------------------------------------------

@dataclass
class SlotAnalysis:
    entry_id: str
    session_id: str
    role: str
    possible_photo_ids: tuple[str, ...]
    forced_photo_id: str | None
    forced_by: str | None  # "manual" | "handed" | None
    stable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "role": self.role,
            "possible_photo_ids": list(self.possible_photo_ids),
            "forced_photo_id": self.forced_photo_id,
            "forced_by": self.forced_by,
            "stable": self.stable,
        }


@dataclass
class SessionAnalysis:
    session_id: str
    name: str | None
    entry_ids: tuple[str, ...]
    slots: tuple[SlotAnalysis, ...]
    stable: bool
    resolved: dict[str, dict[str, str]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "name": self.name,
            "entry_ids": list(self.entry_ids),
            "stable": self.stable,
            "resolved": self.resolved,
            "slots": [slot.to_dict() for slot in self.slots],
        }


@dataclass
class Interpretation:
    status: str
    reason_code: str | None
    reason_message: str | None
    calibration_version: int | None
    fingerprint: str
    slots: tuple[SlotAnalysis, ...]
    sessions: tuple[SessionAnalysis, ...]
    first_assignment: dict[SlotKey, str]
    witness_offsets: dict[int, int] | None
    nodes_used: int
    legal_count_known: bool = True

    @property
    def pairable(self) -> bool:
        return self.status == STATUS_PAIRABLE

    def slot_map(self) -> dict[SlotKey, SlotAnalysis]:
        return {(s.entry_id, s.role): s for s in self.slots}

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "pairable": self.pairable,
            "reason_code": self.reason_code,
            "reason_message": self.reason_message,
            "calibration_version": self.calibration_version,
            "fingerprint": self.fingerprint,
            "nodes_used": self.nodes_used,
            "sessions": [session.to_dict() for session in self.sessions],
            "slots": [slot.to_dict() for slot in self.slots],
            "first_assignment": {
                f"{entry_id}:{role}": photo_id
                for (entry_id, role), photo_id in sorted(self.first_assignment.items())
            },
            "witness_offsets": None if self.witness_offsets is None
            else {str(g): value for g, value in sorted(self.witness_offsets.items())},
        }


class _CspSearcher:
    """Backtracking solver for one batch state."""

    def __init__(self, state: BatchState, node_limit: int = 200_000) -> None:
        self.state = state
        self.node_limit = node_limit
        self.photos_by_id = {p.id: p for p in state.photos}
        self.entry_by_id = {e.id: e for e in state.entries}

        self.slot_order: list[SlotKey] = []
        for entry in state.entries:
            self.slot_order.append((entry.id, START))
            self.slot_order.append((entry.id, FINISH))
        self.slot_index = {slot: i for i, slot in enumerate(self.slot_order)}

        self.role_photos: dict[str, list[RawPhoto]] = {role: [] for role in ROLES}
        for photo in state.photos:
            self.role_photos[photo.role].append(photo)

        self.base_forced: dict[SlotKey, tuple[str, str]] = {}
        conflicts: list[dict[str, Any]] = []
        for conf in state.confirmations:
            slot = conf.slot()
            if slot in self.base_forced and self.base_forced[slot][0] != conf.photo_id:
                conflicts.append({"kind": "confirmation_conflict", "slot": list(slot)})
            self.base_forced[slot] = (conf.photo_id, "manual")
        for pair in state.handed:
            slot = pair.slot()
            if slot in self.base_forced and self.base_forced[slot][0] != pair.photo_id:
                conflicts.append({"kind": "handed_conflict", "slot": list(slot)})
            self.base_forced[slot] = (pair.photo_id, "handed")

        self.domains: dict[SlotKey, list[str]] = {}
        self.structural_conflicts = conflicts
        for slot in self.slot_order:
            entry_id, role = slot
            candidate_ids = [
                photo.id for photo in self.role_photos[role]
                if entry_id in photo.candidates
            ]
            forced = self.base_forced.get(slot)
            if forced is None:
                self.domains[slot] = candidate_ids
                continue
            photo_id, source = forced
            photo = self.photos_by_id.get(photo_id)
            if photo is None:
                self.structural_conflicts.append({
                    "kind": "forced_photo_missing", "slot": list(slot),
                    "photo_id": photo_id, "source": source,
                })
                self.domains[slot] = []
                continue
            if photo.role != role:
                self.structural_conflicts.append({
                    "kind": "forced_role_mismatch", "slot": list(slot),
                    "photo_id": photo_id, "photo_role": photo.role, "source": source,
                })
            if photo_id not in candidate_ids:
                self.structural_conflicts.append({
                    "kind": "forced_not_candidate", "slot": list(slot),
                    "photo_id": photo_id, "source": source,
                    "candidate_photos": candidate_ids,
                })
            self.domains[slot] = [photo_id]

        self.cal_edges = calibration_edges(state.active_calibrations)
        gate_nodes = {GATE_ONE}
        for cal in state.active_calibrations:
            gate_nodes.add(cal.a)
            gate_nodes.add(cal.b)
        for photo in state.photos:
            gate_nodes.add(photo.gate)
        self.gate_nodes = tuple(sorted(gate_nodes))
        self.nodes_used = 0

        # A photo may not be forced into two different slots.
        forced_photo_slots: dict[str, SlotKey] = {}
        for slot, (photo_id, _source) in self.base_forced.items():
            previous = forced_photo_slots.setdefault(photo_id, slot)
            if previous != slot:
                self.structural_conflicts.append({
                    "kind": "forced_photo_reused",
                    "photo_id": photo_id,
                    "slots": [list(previous), list(slot)],
                })

    def _seed(self, extra_fixed: Mapping[SlotKey, str]) -> tuple[
        dict[SlotKey, str], set[str]
    ] | None:
        assign: dict[SlotKey, str] = {}
        used: set[str] = set()
        for slot, (photo_id, _source) in self.base_forced.items():
            photo = self.photos_by_id.get(photo_id)
            if photo is None or photo.role != slot[1]:
                return None
            if photo_id in used:
                return None  # two forced slots share one photo
            assign[slot] = photo_id
            used.add(photo_id)
        for slot, photo_id in extra_fixed.items():
            if slot not in self.domains:
                return None
            if slot in assign and assign[slot] != photo_id:
                return None
            photo = self.photos_by_id.get(photo_id)
            if photo is None or photo.role != slot[1]:
                return None
            if photo_id in used and assign.get(slot) != photo_id:
                return None
            assign[slot] = photo_id
            used.add(photo_id)
        return assign, used

    def solve(self, extra_fixed: Mapping[SlotKey, str] | None = None) -> dict[SlotKey, str] | None:
        """Find one complete legal assignment, or ``None``.

        ``extra_fixed`` adds temporary fixed slots (used by the per-value
        possible-photo queries) on top of confirmations and handed pairs.
        """
        self.nodes_used = 0
        seed = self._seed(extra_fixed or {})
        if seed is None:
            return None
        assign, used = seed

        # Seed interval edges for entries whose two positions are already fixed.
        edges: list[Edge] = list(self.cal_edges)
        edges.extend(assignment_edges(self.state, assign))

        def add_edges_for(slot: SlotKey, photo_id: str) -> int:
            before = len(edges)
            self._add_pair_edges(assign, edges, slot, photo_id)
            return len(edges) - before

        def dfs() -> bool:
            self.nodes_used += 1
            if self.nodes_used > self.node_limit:
                raise AttributionSolverLimit(
                    f"interpretation search exceeded node limit {self.node_limit}",
                    code="SOLVER_LIMIT",
                )
            if not difference_feasible(edges, self.gate_nodes):
                return False
            if len(assign) == len(self.slot_order):
                return True

            chosen_slot: SlotKey | None = None
            chosen_live: list[str] | None = None
            for slot in self.slot_order:
                if slot in assign:
                    continue
                live = [pid for pid in self.domains[slot] if pid not in used]
                if not live:
                    return False
                if chosen_live is None or len(live) < len(chosen_live) or (
                    len(live) == len(chosen_live)
                    and self.slot_index[slot] < self.slot_index[chosen_slot]  # type: ignore[arg-type]
                ):
                    chosen_slot = slot
                    chosen_live = live
            assert chosen_slot is not None and chosen_live is not None

            for photo_id in chosen_live:
                assign[chosen_slot] = photo_id
                used.add(photo_id)
                added = add_edges_for(chosen_slot, photo_id)
                if dfs():
                    return True
                del edges[len(edges) - added:]
                used.discard(photo_id)
                del assign[chosen_slot]
            return False

        if dfs():
            return dict(assign)
        return None

    def _add_pair_edges(self, assign: Mapping[SlotKey, str], edges: list[Edge],
                        slot: SlotKey, photo_id: str) -> None:
        """Add interval edges for an entry once both its photos are assigned."""
        entry_id, role = slot
        entry = self.entry_by_id[entry_id]
        photo = self.photos_by_id[photo_id]
        start_id = assign.get((entry_id, START))
        finish_id = assign.get((entry_id, FINISH))
        if start_id is None or finish_id is None:
            return
        start = self.photos_by_id[start_id]
        finish = self.photos_by_id[finish_id]
        # Remove previously added edges for this entry? The DFS only calls this
        # when the second endpoint lands, and each entry pair is added once:
        # the first assigned endpoint adds nothing; the second adds the pair.
        edges.extend(entry.interval_edges(
            start.gate, finish.gate, start.time, finish.time))


def analyze_batch(state: BatchState, *, node_limit: int = 200_000) -> Interpretation:
    """Compute legality and exact per-position possible photos for a batch."""
    fingerprint = state.fingerprint()
    searcher = _CspSearcher(state, node_limit=node_limit)
    total_nodes = 0

    # 1) Calibration alone must be consistent under the latest version.
    cal_system = None
    try:
        from .solver import build_calibration_system

        extra_gates = {p.gate for p in state.photos}
        cal_system = build_calibration_system(state.active_calibrations, extra_gates=extra_gates)
    except Exception:  # pragma: no cover - defensive; BF below is authoritative
        cal_system = None
    if cal_system is not None and not cal_system.feasible:
        cycle = [
            {"a": a, "b": b, "weight": w, "calibration_id": label}
            for a, b, w, label in cal_system.conflict_cycle
        ]
        return Interpretation(
            status=STATUS_UNPAIRABLE,
            reason_code=REASON_CALIBRATION_CONTRADICTION,
            reason_message="本批最新标定版自身存在负权环，不存在满足标定的整数门偏移。",
            calibration_version=state.calibration_version,
            fingerprint=fingerprint,
            slots=(), sessions=(), first_assignment={}, witness_offsets=None,
            nodes_used=0,
        )

    # 2) Structural conflicts between forced choices and candidate/role data.
    if searcher.structural_conflicts:
        return Interpretation(
            status=STATUS_UNPAIRABLE,
            reason_code=REASON_FORCED_CONFLICT,
            reason_message="人工确认或已交接配对与照片候选/角色不一致，无法形成合法解释。",
            calibration_version=state.calibration_version,
            fingerprint=fingerprint,
            slots=(), sessions=(), first_assignment={}, witness_offsets=None,
            nodes_used=0,
        )

    # 3) At least one complete legal interpretation must exist.
    first = searcher.solve()
    total_nodes += searcher.nodes_used
    if first is None:
        return Interpretation(
            status=STATUS_UNPAIRABLE,
            reason_code=REASON_NO_INTERPRETATION,
            reason_message=(
                "整批不存在同时满足候选、人工确认、已交接配对、照片不重复与成绩区间的"
                "整数偏移解释；显示不可配对。"
            ),
            calibration_version=state.calibration_version,
            fingerprint=fingerprint,
            slots=(), sessions=(), first_assignment={}, witness_offsets=None,
            nodes_used=total_nodes,
        )

    # 4) Exact possible-photo sets via one feasibility query per domain value.
    possible: dict[SlotKey, set[str]] = {slot: set() for slot in searcher.slot_order}
    for slot, photo_id in first.items():
        possible[slot].add(photo_id)

    for slot in searcher.slot_order:
        forced = searcher.base_forced.get(slot)
        domain = searcher.domains[slot]
        if forced is not None:
            possible[slot] = {forced[0]}
            continue
        for photo_id in domain:
            if photo_id in possible[slot]:
                continue
            probe = _CspSearcher(state, node_limit=node_limit)
            solution = probe.solve({slot: photo_id})
            total_nodes += probe.nodes_used
            if solution is not None:
                possible[slot].add(photo_id)

    witness_edges = assignment_edges(state, first)
    witness_nodes = tuple(sorted({GATE_ONE, *(c.a for c in state.active_calibrations),
                                  *(c.b for c in state.active_calibrations),
                                  *(p.gate for p in state.photos)}))
    witness = difference_witness(
        list(searcher.cal_edges) + witness_edges, witness_nodes
    )

    # 5) Assemble per-slot and per-session views in registration order.
    slots_out: list[SlotAnalysis] = []
    slots_by_session: dict[str, list[SlotAnalysis]] = {s.id: [] for s in state.sessions}
    entry_session = {e.id: e.session_id for e in state.entries}
    for entry in state.entries:
        for role in ROLES:
            key = (entry.id, role)
            ids = tuple(
                pid for pid in searcher.domains[key] if pid in possible[key]
            )
            # Keep deterministic domain ordering; possible is a set above.
            forced = searcher.base_forced.get(key)
            analysis = SlotAnalysis(
                entry_id=entry.id,
                session_id=entry.session_id,
                role=role,
                possible_photo_ids=ids,
                forced_photo_id=forced[0] if forced else None,
                forced_by=forced[1] if forced else None,
                stable=len(ids) == 1,
            )
            slots_out.append(analysis)
            slots_by_session[entry.session_id].append(analysis)

    sessions_out: list[SessionAnalysis] = []
    for session in state.sessions:
        session_slots = tuple(slots_by_session[session.id])
        stable = all(slot.stable for slot in session_slots)
        resolved: dict[str, dict[str, str]] = {}
        if stable:
            for slot in session_slots:
                resolved.setdefault(slot.entry_id, {})[slot.role] = slot.possible_photo_ids[0]
        sessions_out.append(SessionAnalysis(
            session_id=session.id,
            name=session.name,
            entry_ids=tuple(e.id for e in state.entries if e.session_id == session.id),
            slots=session_slots,
            stable=stable,
            resolved=resolved,
        ))

    return Interpretation(
        status=STATUS_PAIRABLE,
        reason_code=None,
        reason_message=None,
        calibration_version=state.calibration_version,
        fingerprint=fingerprint,
        slots=tuple(slots_out),
        sessions=tuple(sessions_out),
        first_assignment=first,
        witness_offsets=witness,
        nodes_used=total_nodes,
    )


def session_is_handoffable(interpretation: Interpretation, session_id: str) -> SessionAnalysis | None:
    for session in interpretation.sessions:
        if session.session_id == session_id:
            return session
    return None
