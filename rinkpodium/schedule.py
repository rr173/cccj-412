"""Final schedule arrangement (决赛赛程安排) on top of a check-in round.

One check-in *round* may register one final arrangement::

* the coach id (or ``null`` = no coach) of every round athlete;
* the source seats received by each final session — every configured seat of
  the round (the ``k``-th direct seat of a preliminary, or the ``k``-th
  whole-round replacement seat) is assigned to exactly one final;
* each final's positive duration in minutes and up to eight candidate
  ``(track, start_minute)`` slots; start minutes are non-negative integers
  relative to the event start and track occupancy is the half-open interval
  ``[start, start + duration)``.

The arrangement solver picks one candidate slot per final so that

1. two sessions on the same track never occupy overlapping intervals
   (different tracks may run simultaneously);
2. for **every** integer gate-offset vector allowed by the round's current
   calibration version and **every** consistent tie-break order, the seats are
   filled by the existing direct / replacement / withdrawal rules; and there is
   no single interpretation under which two time-overlapping finals each have
   an occupied seat whose athlete is led by the same coach.

The second condition is a *joint* interpretation question: a coach may be
possible in either of two finals in different interpretations and the schedule
is still usable when the two situations cannot happen together.

Exactness strategy
-------------------
What the seat fill depends on is the regime of pairwise result comparisons
(strictly faster / tied / strictly slower) induced by an offset vector.  The
search enumerates those regimes with a backtracking 3-way branching over all
pairwise result differences, prunes partial systems with the rational LP
feasibility check and certifies a concrete integer offset witness at each
complete regime with the exact integer branch-and-bound solver from
:mod:`.solver`.  Within a regime the equal-result groups are fixed and only the
within-group tie permutations remain; those are enumerated (the round has at
most 12 athletes) and each concrete tie order is run through the same
:func:`fill_seats` rule implementation used by the check-in engine.  Every
reported conflict witness is therefore a genuine interpretation.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .attribution import AttributionError, content_hash
from .model import _as_int
from .solver import LinCon, SolverLimit, integer_feasible, solve_lp
from .timing_store import TimingStore

# ---------------------------------------------------------------------------
# Limits (the task's supported envelope)
# ---------------------------------------------------------------------------

MAX_SEATS = 12
MAX_FINALS = 8
MAX_CANDIDATES_PER_FINAL = 8

SEARCH_NODE_LIMIT = 120_000
ILP_NODE_LIMIT = 40_000
TIE_EVALUATION_LIMIT = 1_000_000

STATUS_PLAN_FOUND = "PLAN_FOUND"
STATUS_NO_PLAN = "NO_USABLE_PLAN"
PUBLICATION_CURRENT = "current"

DIRECT_PREFIX = "direct:"
REPLACEMENT_PREFIX = "replacement:"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ScheduleError(AttributionError):
    code = "SCHEDULE_ERROR"


class ScheduleRoundNotFound(ScheduleError):
    code = "ROUND_NOT_FOUND"


class ScheduleNotRegistered(ScheduleError):
    code = "SCHEDULE_NOT_REGISTERED"


class ScheduleLimit(ScheduleError):
    code = "SCHEDULE_LIMIT"


class ScheduleValidation(ScheduleError):
    code = "SCHEDULE_INVALID"


class ScheduleSeatError(ScheduleError):
    code = "SCHEDULE_SEAT_INVALID"


class ScheduleCandidateError(ScheduleError):
    code = "SCHEDULE_CANDIDATE_INVALID"


class SchedulePlanInvalid(ScheduleError):
    code = "SCHEDULE_PLAN_INVALID"


class ScheduleTrackOverlap(ScheduleError):
    code = "SCHEDULE_TRACK_OVERLAP"


class ScheduleCoachConflict(ScheduleError):
    code = "SCHEDULE_COACH_CONFLICT"


class ScheduleSolverLimit(ScheduleError):
    code = "SCHEDULE_SOLVER_LIMIT"


# ---------------------------------------------------------------------------
# Source seat identifiers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeatRef:
    """A configured source seat of a check-in round."""

    seat_id: str
    kind: str  # "direct" | "replacement"
    session_id: str | None
    ordinal: int  # 1-based rank slot within its source ordering

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "kind": self.kind,
            "session_id": self.session_id,
            "ordinal": self.ordinal,
        }


def direct_seat_id(session_id: str, ordinal: int) -> str:
    return f"{DIRECT_PREFIX}{session_id}:{ordinal}"


def replacement_seat_id(ordinal: int) -> str:
    return f"{REPLACEMENT_PREFIX}{ordinal}"


def parse_seat_id(value: Any) -> SeatRef:
    """Parse the canonical string form (or a structured seat object)."""
    if isinstance(value, Mapping):
        if value.get("seat_id") or value.get("id") or value.get("source"):
            raw = value.get("seat_id") or value.get("id") or value.get("source")
            ref = parse_seat_id(raw)
            return ref
        kind = str(value.get("kind") or value.get("channel") or value.get("type") or "").lower()
        ordinal = _as_int(value.get("ordinal", value.get("index", value.get("n"))), "seat.ordinal")
        if kind in ("direct", "直通"):
            sid = value.get("session_id") or value.get("session") or value.get("race_id")
            if sid is None or not str(sid).strip():
                raise ScheduleSeatError("direct seat requires session_id",
                                        details={"seat": value})
            return SeatRef(direct_seat_id(str(sid), ordinal), "direct", str(sid), ordinal)
        if kind in ("replacement", "repl", "递补"):
            return SeatRef(replacement_seat_id(ordinal), "replacement", None, ordinal)
        raise ScheduleSeatError(f"cannot parse seat reference: {value!r}",
                                details={"seat": value})
    if not isinstance(value, str):
        raise ScheduleSeatError(f"seat reference must be a string/object, got {value!r}")
    text = value.strip()
    if text.startswith(DIRECT_PREFIX):
        rest = text[len(DIRECT_PREFIX):]
        sid, _, ordinal_text = rest.rpartition(":")
        if not sid or not ordinal_text.isdigit() or int(ordinal_text) < 1:
            raise ScheduleSeatError(
                f"malformed direct seat id {text!r}; expected direct:<session>:<n>",
                details={"seat_id": text})
        return SeatRef(text, "direct", sid, int(ordinal_text))
    if text.startswith(REPLACEMENT_PREFIX):
        ordinal_text = text[len(REPLACEMENT_PREFIX):]
        if not ordinal_text.isdigit() or int(ordinal_text) < 1:
            raise ScheduleSeatError(
                f"malformed replacement seat id {text!r}; expected replacement:<n>",
                details={"seat_id": text})
        return SeatRef(text, "replacement", None, int(ordinal_text))
    raise ScheduleSeatError(
        f"unknown seat source {text!r}; use direct:<session>:<n> or replacement:<n>",
        details={"seat_id": text})


def configured_seats(snapshot: Any) -> tuple[SeatRef, ...]:
    """All source seats configured by a round, in rule order."""
    seats: list[SeatRef] = []
    for session in snapshot.sessions:
        for ordinal in range(1, int(session.direct_slots) + 1):
            seats.append(SeatRef(
                direct_seat_id(session.id, ordinal), "direct", session.id, ordinal))
    for ordinal in range(1, int(snapshot.replacement_slots) + 1):
        seats.append(SeatRef(replacement_seat_id(ordinal), "replacement", None, ordinal))
    return tuple(seats)


# ---------------------------------------------------------------------------
# Arrangement domain model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotChoice:
    """One candidate schedule slot: a track and an integer start minute."""

    track: str
    start: int

    def key(self) -> tuple[str, int]:
        return (self.track, self.start)

    def to_dict(self) -> dict[str, Any]:
        return {"track": self.track, "start": self.start}

    @classmethod
    def from_dict(cls, data: Any) -> "SlotChoice":
        if isinstance(data, str):
            # Convenience form "TRACK:START".
            track, _, start_text = data.rpartition(":")
            if not track or not start_text.strip().lstrip("-").isdigit():
                raise ScheduleCandidateError(
                    f"slot string must be TRACK:START, got {data!r}")
            try:
                start = int(start_text.strip())
            except ValueError as exc:
                raise ScheduleCandidateError(str(exc)) from exc
            if start < 0:
                raise ScheduleCandidateError(
                    f"slot start minute must be non-negative, got {start}")
            return cls(str(track), start)
        if not isinstance(data, Mapping):
            raise ScheduleCandidateError(f"slot must be an object, got {data!r}")
        track = data.get("track", data.get("lane", data.get("track_id", data.get("赛道"))))
        if track is None or not str(track).strip():
            raise ScheduleCandidateError("slot missing track", details={"slot": data})
        start_raw = data.get("start", data.get("start_minute",
                             data.get("minute", data.get("start_at", data.get("开赛分钟")))))
        if start_raw is None:
            raise ScheduleCandidateError("slot missing start minute", details={"slot": data})
        try:
            start = _as_int(start_raw, "slot.start")
        except ValueError as exc:
            raise ScheduleCandidateError(str(exc), details={"slot": data}) from exc
        if start < 0:
            raise ScheduleCandidateError(
                f"slot start minute must be a non-negative integer, got {start}",
                details={"slot": data})
        return cls(str(track).strip(), start)


@dataclass(frozen=True)
class FinalSpec:
    id: str
    duration: int
    candidates: tuple[SlotChoice, ...]
    seat_ids: tuple[str, ...]
    name: str | None = None

    def candidate(self, track: str, start: int) -> SlotChoice | None:
        for slot in self.candidates:
            if slot.track == track and slot.start == start:
                return slot
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "duration": self.duration,
            "seats": list(self.seat_ids),
            "candidates": [slot.to_dict() for slot in self.candidates],
        }


@dataclass(frozen=True)
class ScheduleArrangement:
    round_id: str
    finals: tuple[FinalSpec, ...]
    coaches: Mapping[str, str | None]
    name: str | None = None

    def final_map(self) -> dict[str, FinalSpec]:
        return {final.id: final for final in self.finals}

    def seat_owner(self) -> dict[str, str]:
        """seat_id -> final id."""
        owner: dict[str, str] = {}
        for final in self.finals:
            for seat_id in final.seat_ids:
                owner[seat_id] = final.id
        return owner

    def content_value(self) -> dict[str, Any]:
        return {
            "round_id": self.round_id,
            "name": self.name,
            "coaches": dict(sorted(self.coaches.items())),
            "finals": [final.to_dict() for final in self.finals],
        }

    def fingerprint(self) -> str:
        return content_hash(self.content_value())

    def to_dict(self) -> dict[str, Any]:
        return self.content_value()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], snapshot: Any | None = None) -> "ScheduleArrangement":
        return normalize_arrangement(data, snapshot)


def _nonneg_int(value: Any, name: str) -> int:
    try:
        number = _as_int(value, name)
    except ValueError as exc:
        raise ScheduleValidation(str(exc), details={"field": name, "value": value}) from exc
    if number < 0:
        raise ScheduleValidation(f"{name} must be a non-negative integer, got {number}",
                                 details={"field": name, "value": number})
    return number


def _positive_int(value: Any, name: str) -> int:
    number = _nonneg_int(value, name)
    if number == 0:
        raise ScheduleValidation(f"{name} must be a positive integer, got {number}",
                                 details={"field": name, "value": number})
    return number


def normalize_coaches(raw: Any, snapshot: Any) -> dict[str, str | None]:
    if not isinstance(raw, Mapping):
        raise ScheduleValidation("arrangement requires a coaches mapping of athlete id -> coach id "
                                 "(or null for no coach)", details={"field": "coaches"})
    expected = {athlete.id for athlete in snapshot.athletes} if snapshot is not None else None
    coaches: dict[str, str | None] = {}
    for athlete_id, coach in raw.items():
        aid = str(athlete_id)
        if expected is not None and aid not in expected:
            raise ScheduleValidation(
                f"coach mapping references unknown round athlete {aid!r}",
                details={"athlete_id": aid})
        if coach is None or coach == "" or coach == "none" or coach == "无":
            coaches[aid] = None
            continue
        if isinstance(coach, bool):
            raise ScheduleValidation(f"coach id for {aid!r} must be a string or null",
                                     details={"athlete_id": aid, "value": coach})
        if isinstance(coach, int):
            coach_id = str(coach)
        else:
            coach_id = str(coach).strip()
        if not coach_id:
            coaches[aid] = None
        else:
            coaches[aid] = coach_id
    if expected is not None and set(coaches) != expected:
        missing = sorted(expected - set(coaches))
        raise ScheduleValidation(
            "coaches mapping must cover every round athlete (use null for no coach); "
            f"missing: {missing}",
            details={"missing_athlete_ids": missing})
    return coaches


def normalize_arrangement(data: Mapping[str, Any], snapshot: Any | None = None) -> ScheduleArrangement:
    """Validate and normalize an arrangement payload against the round snapshot."""
    if not isinstance(data, Mapping):
        raise ScheduleValidation("arrangement must be a JSON object")
    round_id = str(data.get("round_id") or data.get("round") or "")
    if not round_id.strip():
        raise ScheduleValidation("arrangement missing round_id", details={"field": "round_id"})
    name = data.get("name")
    name = None if name is None else str(name)

    coaches = normalize_coaches(data.get("coaches"), snapshot)

    raw_finals = data.get("finals", data.get("sessions"))
    if not isinstance(raw_finals, Sequence) or isinstance(raw_finals, (str, bytes)):
        raise ScheduleValidation("arrangement requires a 'finals' list",
                                 details={"field": "finals"})
    if not raw_finals:
        raise ScheduleLimit("at least one final session is required",
                            code="SCHEDULE_LIMIT", details={"limit": MAX_FINALS, "actual": 0})
    if len(raw_finals) > MAX_FINALS:
        raise ScheduleLimit(
            f"at most {MAX_FINALS} final sessions per arrangement, got {len(raw_finals)}",
            code="SCHEDULE_LIMIT", details={"limit": MAX_FINALS, "actual": len(raw_finals)})

    configured = configured_seats(snapshot) if snapshot is not None else ()
    configured_map = {ref.seat_id: ref for ref in configured}
    if len(configured) > MAX_SEATS:
        raise ScheduleLimit(
            f"round configures {len(configured)} seats; the schedule envelope supports at most "
            f"{MAX_SEATS} seats",
            code="SCHEDULE_LIMIT",
            details={"limit": MAX_SEATS, "actual": len(configured)})

    finals: list[FinalSpec] = []
    seen_final_ids: set[str] = set()
    assigned: dict[str, str] = {}  # seat_id -> final id
    for index, item in enumerate(raw_finals):
        if not isinstance(item, Mapping):
            raise ScheduleValidation(f"final #{index + 1} must be an object",
                                     details={"index": index})
        fid = item.get("id") or item.get("final_id") or item.get("final") or item.get("session_id")
        if fid is None or not str(fid).strip():
            raise ScheduleValidation(f"final #{index + 1} missing id", details={"index": index})
        fid = str(fid).strip()
        if fid in seen_final_ids:
            raise ScheduleValidation(f"duplicate final id {fid!r}",
                                     details={"final_id": fid})
        seen_final_ids.add(fid)
        final_name = item.get("name")
        final_name = None if final_name is None else str(final_name)
        duration = _positive_int(
            item.get("duration", item.get("duration_minutes", item.get("minutes", item.get("时长")))),
            f"final {fid} duration")

        raw_slots = item.get("candidates", item.get("slots", item.get("options", item.get("档期"))))
        if not isinstance(raw_slots, Sequence) or isinstance(raw_slots, (str, bytes)):
            raise ScheduleCandidateError(f"final {fid} requires a candidates list")
        if not raw_slots:
            raise ScheduleCandidateError(
                f"final {fid} must offer at least one candidate slot",
                details={"final_id": fid})
        if len(raw_slots) > MAX_CANDIDATES_PER_FINAL:
            raise ScheduleLimit(
                f"final {fid} offers {len(raw_slots)} candidate slots; at most "
                f"{MAX_CANDIDATES_PER_FINAL} are supported",
                code="SCHEDULE_LIMIT",
                details={"final_id": fid, "limit": MAX_CANDIDATES_PER_FINAL,
                         "actual": len(raw_slots)})
        candidates: list[SlotChoice] = []
        seen_keys: set[tuple[str, int]] = set()
        for raw_slot in raw_slots:
            slot = SlotChoice.from_dict(raw_slot)
            if slot.key() in seen_keys:
                continue  # identical re-sent candidate is the same option
            seen_keys.add(slot.key())
            candidates.append(slot)

        raw_seats = item.get("seats", item.get("seat_ids", item.get("席位", ())))
        if raw_seats is None:
            raw_seats = ()
        if not isinstance(raw_seats, Sequence) or isinstance(raw_seats, (str, bytes)):
            raise ScheduleSeatError(f"final {fid} seats must be a list of seat references")
        seat_ids: list[str] = []
        for raw_seat in raw_seats:
            ref = parse_seat_id(raw_seat)
            if snapshot is not None and ref.seat_id not in configured_map:
                raise ScheduleSeatError(
                    f"final {fid} references seat {ref.seat_id!r} which is not configured by "
                    "this check-in round",
                    details={"final_id": fid, "seat_id": ref.seat_id,
                             "configured_seat_ids": list(configured_map)})
            if ref.seat_id in assigned:
                raise ScheduleSeatError(
                    f"seat {ref.seat_id!r} is assigned to both final "
                    f"{assigned[ref.seat_id]!r} and {fid!r}; each seat belongs to exactly one final",
                    details={"seat_id": ref.seat_id,
                             "final_ids": [assigned[ref.seat_id], fid]})
            assigned[ref.seat_id] = fid
            seat_ids.append(ref.seat_id)

        finals.append(FinalSpec(
            id=fid, duration=duration, candidates=tuple(candidates),
            seat_ids=tuple(seat_ids), name=final_name))

    if snapshot is not None:
        missing = [ref.seat_id for ref in configured if ref.seat_id not in assigned]
        if missing:
            raise ScheduleSeatError(
                "every configured round seat must be assigned to exactly one final; "
                f"unassigned: {missing}",
                details={"missing_seat_ids": missing,
                         "configured_seat_ids": [ref.seat_id for ref in configured]})
        if len(assigned) != len(configured_map):
            raise ScheduleSeatError(
                "assigned seat count does not match configured seat count",
                details={"assigned": len(assigned), "configured": len(configured_map)})

    return ScheduleArrangement(round_id=round_id, finals=tuple(finals),
                               coaches=coaches, name=name)


def normalize_selection(
    arrangement: ScheduleArrangement,
    raw_selection: Mapping[str, Any] | None,
) -> dict[str, SlotChoice]:
    """Validate a full per-final selection against the arrangement candidates."""
    if raw_selection is None:
        raise SchedulePlanInvalid("publish requires a complete slot selection")
    if isinstance(raw_selection, Mapping) and "selection" in raw_selection and isinstance(
            raw_selection["selection"], Mapping):
        raw_selection = raw_selection["selection"]  # accept a preview/publish envelope
    if not isinstance(raw_selection, Mapping):
        raise SchedulePlanInvalid("selection must be a mapping final_id -> {track, start}")
    finals = arrangement.final_map()
    selection: dict[str, SlotChoice] = {}
    for fid, spec in finals.items():
        if fid not in raw_selection:
            raise SchedulePlanInvalid(f"selection missing chosen slot for final {fid!r}",
                                      details={"final_id": fid})
        raw_slot = raw_selection[fid]
        slot = SlotChoice.from_dict(raw_slot)
        match = spec.candidate(slot.track, slot.start)
        if match is None:
            raise SchedulePlanInvalid(
                f"chosen slot {slot.track}@{slot.start} for final {fid!r} is not one of its "
                "registered candidate slots",
                details={"final_id": fid, "chosen": slot.to_dict(),
                         "candidates": [c.to_dict() for c in spec.candidates]})
        selection[fid] = match
    extra = sorted(set(raw_selection) - set(finals))
    if extra:
        raise SchedulePlanInvalid(f"selection references unknown final ids: {extra}",
                                  details={"unknown_final_ids": extra})
    return selection


def selection_to_jsonable(selection: Mapping[str, SlotChoice]) -> dict[str, dict[str, Any]]:
    return {fid: slot.to_dict() for fid, slot in selection.items()}


# ---------------------------------------------------------------------------
# Time / track helpers
# ---------------------------------------------------------------------------


def interval_end(start: int, duration: int) -> int:
    return start + duration


def intervals_overlap(start_a: int, duration_a: int, start_b: int, duration_b: int) -> bool:
    """Half-open intervals ``[start, start+duration)`` overlap."""
    return max(start_a, start_b) < min(start_a + duration_a, start_b + duration_b)


def track_conflicts(
    arrangement: ScheduleArrangement,
    selection: Mapping[str, SlotChoice],
) -> list[dict[str, Any]]:
    """Deterministic same-track occupancy overlaps."""
    specs = arrangement.final_map()
    conflicts: list[dict[str, Any]] = []
    finals = arrangement.finals
    for i, spec_a in enumerate(finals):
        slot_a = selection[spec_a.id]
        for spec_b in finals[i + 1:]:
            slot_b = selection[spec_b.id]
            if slot_a.track != slot_b.track:
                continue
            if intervals_overlap(slot_a.start, spec_a.duration,
                                 slot_b.start, spec_b.duration):
                conflicts.append({
                    "session_a": spec_a.id,
                    "session_b": spec_b.id,
                    "track": slot_a.track,
                    "interval_a": [slot_a.start, interval_end(slot_a.start, spec_a.duration)],
                    "interval_b": [slot_b.start, interval_end(slot_b.start, spec_b.duration)],
                })
    return conflicts


def overlapping_pairs(
    arrangement: ScheduleArrangement,
    selection: Mapping[str, SlotChoice],
) -> list[tuple[FinalSpec, FinalSpec, SlotChoice, SlotChoice]]:
    pairs: list[tuple[FinalSpec, FinalSpec, SlotChoice, SlotChoice]] = []
    finals = arrangement.finals
    for i, spec_a in enumerate(finals):
        slot_a = selection[spec_a.id]
        for spec_b in finals[i + 1:]:
            slot_b = selection[spec_b.id]
            if intervals_overlap(slot_a.start, spec_a.duration,
                                 slot_b.start, spec_b.duration):
                pairs.append((spec_a, spec_b, slot_a, slot_b))
    return pairs


# ---------------------------------------------------------------------------
# Seat filling under one interpretation
# ---------------------------------------------------------------------------


@dataclass
class FillOutcome:
    occupancy: dict[str, str | None]          # seat_id -> athlete_id or None
    entries: list[dict[str, Any]]            # one row per occupied configured seat
    results: dict[str, int]                  # athlete_id -> corrected result
    tie_order: tuple[str, ...]


def fill_seats(
    snapshot: Any,
    withdrawn: frozenset[str],
    offsets: Mapping[int, int],
    tie_order: Sequence[str],
    seat_to_final: Mapping[str, str] | None = None,
) -> FillOutcome:
    """Fill every configured source seat under one offset vector and tie order.

    ``tie_order`` is a global total order of active athlete ids; earlier ids win
    equal-result ties, consistently inside every preliminary ranking and the
    cross-session replacement pool.  Unfilled seats (not enough non-withdrawn
    athletes) map to ``None``.
    """
    tie_rank = {athlete_id: index for index, athlete_id in enumerate(tie_order)}
    active = [athlete for athlete in snapshot.athletes if athlete.id not in withdrawn]
    results = {athlete.id: athlete.result_at(offsets) for athlete in active}

    occupancy: dict[str, str | None] = {ref.seat_id: None for ref in configured_seats(snapshot)}
    entries: list[dict[str, Any]] = []

    def row(seat_id: str, athlete: Any, channel: str, rank: int) -> dict[str, Any]:
        return {
            "seat_id": seat_id,
            "final_id": None if seat_to_final is None else seat_to_final.get(seat_id),
            "athlete_id": athlete.id,
            "name": getattr(athlete, "name", None),
            "channel": channel,
            "rank": rank,
            "result": results[athlete.id],
        }

    pool: list[Any] = []
    for session in snapshot.sessions:
        members = [a for a in active if a.session_id == session.id]
        members.sort(key=lambda a: (results[a.id], tie_rank.get(a.id, 1 << 30)))
        for rank, athlete in enumerate(members):
            if rank < int(session.direct_slots):
                seat_id = direct_seat_id(session.id, rank + 1)
                occupancy[seat_id] = athlete.id
                entries.append(row(seat_id, athlete, "direct", rank + 1))
            else:
                pool.append(athlete)

    pool.sort(key=lambda a: (results[a.id], tie_rank.get(a.id, 1 << 30)))
    for rank, athlete in enumerate(pool):
        if rank >= int(snapshot.replacement_slots):
            break
        seat_id = replacement_seat_id(rank + 1)
        occupancy[seat_id] = athlete.id
        entries.append(row(seat_id, athlete, "replacement", rank + 1))

    return FillOutcome(occupancy=occupancy, entries=entries, results=results,
                       tie_order=tuple(tie_order))


# ---------------------------------------------------------------------------
# Exact coach-conflict witness search for one pair of finals
# ---------------------------------------------------------------------------


def _le_con(diff: Any, gate_index: Mapping[int, int], bound: int) -> LinCon:
    return LinCon({gate_index[g]: c for g, c in diff.coefficients.items() if c},
                  bound - diff.constant)


def _ge_con(diff: Any, gate_index: Mapping[int, int], bound: int) -> LinCon:
    return LinCon({gate_index[g]: -c for g, c in diff.coefficients.items() if c},
                  diff.constant - bound)


class PairConflictSearch:
    """Find one joint interpretation making two finals share a coached athlete.

    See the module docstring for the exact regime/tie enumeration.
    """

    def __init__(
        self,
        arrangement: ScheduleArrangement,
        final_a: str,
        final_b: str,
        snapshot: Any,
        withdrawn: frozenset[str],
        engine: Any,
        *,
        node_limit: int = SEARCH_NODE_LIMIT,
        tie_limit: int = TIE_EVALUATION_LIMIT,
    ) -> None:
        self.arrangement = arrangement
        self.final_a = final_a
        self.final_b = final_b
        self.spec_a = arrangement.final_map()[final_a]
        self.spec_b = arrangement.final_map()[final_b]
        self.seats_a = set(self.spec_a.seat_ids)
        self.seats_b = set(self.spec_b.seat_ids)
        self.seat_to_final = arrangement.seat_owner()
        self.coaches = arrangement.coaches
        self.snapshot = snapshot
        self.withdrawn = withdrawn
        self.system = engine.system
        self.gate_index = self.system.gate_index
        self.n_vars = len(self.system.gates)
        self.base_constraints = list(self.system.constraints)
        self.node_limit = node_limit
        self.tie_limit = tie_limit
        self.nodes = 0
        self.tie_evaluations = 0

        active = [a for a in snapshot.athletes if a.id not in withdrawn]
        active.sort(key=lambda a: a.id)
        self.athletes = active
        self.ids = tuple(a.id for a in active)

        # Pairwise result differences d = result_i - result_j.  Pairs whose
        # athletes already share a coach are explored first: they are the only
        # pairs that can directly produce the requested collision.
        pairs: list[tuple[str, str, Any]] = []
        for i in range(len(active)):
            for j in range(i + 1, len(active)):
                ai, aj = active[i], active[j]
                diff = ai.result_expression() - aj.result_expression()
                pairs.append((ai.id, aj.id, diff))
        pairs.sort(key=lambda p: 0 if self.coaches.get(p[0]) and
                   self.coaches.get(p[0]) == self.coaches.get(p[1]) else 1)
        self.pairs = pairs

    # -- public entry ------------------------------------------------------

    def _candidate_coaches(self, seat_ids: set[str]) -> set[str]:
        """Over-approximate coach ids that could ever occupy these seats.

        A direct seat is filled only by its source preliminary's athletes; a
        replacement seat can be filled from the whole cross-session pool.
        Withdrawn athletes are included in this coarse set (it only prunes
        when the two sets are disjoint, which stays sound).
        """
        coaches: set[str] = set()
        for seat_id in seat_ids:
            ref = parse_seat_id(seat_id)
            if ref.kind == "direct":
                members = [a for a in self.snapshot.athletes
                           if a.session_id == ref.session_id]
            else:
                members = list(self.snapshot.athletes)
            for athlete in members:
                coach = self.coaches.get(athlete.id)
                if coach:
                    coaches.add(coach)
        return coaches

    def run(self) -> dict[str, Any] | None:
        if not self.seats_a or not self.seats_b:
            return None
        # Sound necessary condition: without a shared coach id reachable on
        # both sides no joint interpretation can produce a collision.
        if not (self._candidate_coaches(self.seats_a)
                & self._candidate_coaches(self.seats_b)):
            return None
        return self._dfs(0, list(self.base_constraints))

    # -- regime DFS ---------------------------------------------------------

    def _lp_feasible(self, constraints: list[LinCon]) -> bool:
        result = solve_lp(self.n_vars, [0] * self.n_vars, constraints, "max")
        return result.status != "infeasible"

    def _dfs(self, idx: int, constraints: list[LinCon]) -> dict[str, Any] | None:
        self.nodes += 1
        if self.nodes > self.node_limit:
            raise ScheduleSolverLimit(
                f"schedule conflict search exceeded {self.node_limit} regime nodes",
                details={"final_a": self.final_a, "final_b": self.final_b})

        if idx == len(self.pairs):
            return self._leaf(constraints)

        if not self._lp_feasible(constraints):
            return None

        aid, bid, diff = self.pairs[idx]
        # Three exact integer regimes for d = result_a - result_b:
        # a strictly faster  d <= -1 ; tied  d == 0 ; b strictly faster d >= 1.
        branches = (
            [_le_con(diff, self.gate_index, -1)],
            [_le_con(diff, self.gate_index, 0), _ge_con(diff, self.gate_index, 0)],
            [_ge_con(diff, self.gate_index, 1)],
        )
        for extra in branches:
            witness = self._dfs(idx + 1, constraints + extra)
            if witness is not None:
                return witness
        return None

    def _leaf(self, constraints: list[LinCon]) -> dict[str, Any] | None:
        try:
            feasible, assignment, _nodes = integer_feasible(
                self.n_vars, constraints, node_limit=ILP_NODE_LIMIT)
        except SolverLimit as exc:
            raise ScheduleSolverLimit(
                f"schedule conflict integer witness exceeded its node limit: {exc}",
                details={"final_a": self.final_a, "final_b": self.final_b}) from exc
        if not feasible or assignment is None:
            return None
        offsets = {gate: int(assignment[i]) for i, gate in enumerate(self.system.gates)}
        return self._tie_search(offsets)

    # -- tie permutation search inside one result regime --------------------

    def _tie_search(self, offsets: Mapping[int, int]) -> dict[str, Any] | None:
        results = {a.id: a.result_at(offsets) for a in self.athletes}
        groups_map: dict[int, list[str]] = {}
        for aid in self.ids:
            groups_map.setdefault(results[aid], []).append(aid)
        groups = [sorted(groups_map[value]) for value in sorted(groups_map)]

        permutation_pools = [tuple(itertools.permutations(group)) for group in groups]
        for permutation_tuple in itertools.product(*permutation_pools):
            self.tie_evaluations += 1
            if self.tie_evaluations > self.tie_limit:
                raise ScheduleSolverLimit(
                    f"schedule tie-break enumeration exceeded {self.tie_limit} orders",
                    details={"final_a": self.final_a, "final_b": self.final_b})
            tie_order = [aid for perm in permutation_tuple for aid in perm]
            outcome = fill_seats(self.snapshot, self.withdrawn, offsets, tie_order,
                                 self.seat_to_final)
            collision = self._collision(outcome)
            if collision is not None:
                return self._build_witness(offsets, tie_order, outcome, collision)
        return None

    def _collision(self, outcome: FillOutcome) -> list[dict[str, Any]] | None:
        collisions: list[dict[str, Any]] = []
        for seat_a in sorted(self.seats_a):
            athlete_a = outcome.occupancy.get(seat_a)
            if athlete_a is None:
                continue
            coach = self.coaches.get(athlete_a)
            if not coach:
                continue
            for seat_b in sorted(self.seats_b):
                athlete_b = outcome.occupancy.get(seat_b)
                if athlete_b is None or athlete_b == athlete_a:
                    continue
                if self.coaches.get(athlete_b) == coach:
                    collisions.append({
                        "session_a": self.final_a, "seat_a": seat_a,
                        "athlete_a": athlete_a, "session_b": self.final_b,
                        "seat_b": seat_b, "athlete_b": athlete_b, "coach_id": coach,
                    })
                    return collisions
        return None

    def _build_witness(
        self,
        offsets: Mapping[int, int],
        tie_order: Sequence[str],
        outcome: FillOutcome,
        collision: list[dict[str, Any]],
    ) -> dict[str, Any]:
        hit = collision[0]
        collision_rows = []
        for side, final_id, seat_id, athlete_id in (
            ("a", self.final_a, hit["seat_a"], hit["athlete_a"]),
            ("b", self.final_b, hit["seat_b"], hit["athlete_b"]),
        ):
            entry = next((e for e in outcome.entries if e["seat_id"] == seat_id), None)
            collision_rows.append({
                "final_id": final_id,
                "seat_id": seat_id,
                "athlete_id": athlete_id,
                "coach_id": hit["coach_id"],
                "channel": None if entry is None else entry["channel"],
                "rank": None if entry is None else entry["rank"],
                "result": outcome.results.get(athlete_id),
            })
        seat_results = []
        for entry in sorted(outcome.entries, key=lambda e: e["seat_id"]):
            seat_results.append({
                "seat_id": entry["seat_id"],
                "final_id": entry["final_id"],
                "athlete_id": entry["athlete_id"],
                "name": entry["name"],
                "coach_id": self.coaches.get(entry["athlete_id"]),
                "channel": entry["channel"],
                "rank": entry["rank"],
                "result": entry["result"],
            })
        return {
            "status": "COACH_CONFLICT_POSSIBLE",
            "session_a": self.final_a,
            "session_b": self.final_b,
            "coach_id": hit["coach_id"],
            "collision": collision_rows,
            "interpretation": {
                "offsets": {str(gate): int(value) for gate, value in sorted(offsets.items())},
                "tie_break": "consistent_total_order",
                "tie_order": list(tie_order),
            },
            "seat_results": seat_results,
            "search_nodes": self.nodes,
            "tie_evaluations": self.tie_evaluations,
        }


def pair_risk_witness(
    arrangement: ScheduleArrangement,
    final_a: str,
    final_b: str,
    snapshot: Any,
    withdrawn: frozenset[str],
    engine: Any,
    *,
    cache: dict[tuple[str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Exact existential coach-conflict witness for one final pair.

    The answer depends only on the pair's seat groups and the current check-in
    facts, never on the chosen start minutes; results are cached per analyzer.
    """
    key = tuple(sorted((final_a, final_b)))
    if cache is not None and key in cache:
        cached = cache[key]
        return None if cached is None else _reorient_witness(dict(cached), final_a, final_b)
    search = PairConflictSearch(arrangement, key[0], key[1], snapshot, withdrawn, engine)
    witness = search.run()
    if witness is not None:
        witness = _reorient_witness(witness, final_a, final_b)
    if cache is not None:
        cache[key] = None if witness is None else witness
    return witness


def _reorient_witness(witness: dict[str, Any], want_a: str, want_b: str) -> dict[str, Any]:
    """Present the witness with ``want_a`` as session_a and ``want_b`` as session_b."""
    if witness.get("session_a") == want_a and witness.get("session_b") == want_b:
        return witness
    if witness.get("session_a") == want_b and witness.get("session_b") == want_a:
        swapped = dict(witness)
        swapped["session_a"], swapped["session_b"] = witness["session_b"], witness["session_a"]
        collision = [dict(row) for row in witness.get("collision", [])]
        if len(collision) == 2:
            collision[0], collision[1] = collision[1], collision[0]
        swapped["collision"] = collision
        return swapped
    return witness


def find_selection_conflict(
    arrangement: ScheduleArrangement,
    selection: Mapping[str, SlotChoice],
    snapshot: Any,
    withdrawn: frozenset[str],
    engine: Any,
    *,
    cache: dict[tuple[str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """First time-overlapping pair whose seat groups can share a coach."""
    for spec_a, spec_b, slot_a, slot_b in overlapping_pairs(arrangement, selection):
        witness = pair_risk_witness(
            arrangement, spec_a.id, spec_b.id, snapshot, withdrawn, engine, cache=cache)
        if witness is not None:
            witness["chosen_slots"] = {
                spec_a.id: slot_a.to_dict() | {"end": interval_end(slot_a.start, spec_a.duration)},
                spec_b.id: slot_b.to_dict() | {"end": interval_end(slot_b.start, spec_b.duration)},
            }
            witness["overlap_interval"] = [
                max(slot_a.start, slot_b.start),
                min(interval_end(slot_a.start, spec_a.duration),
                    interval_end(slot_b.start, spec_b.duration)),
            ]
            return witness
    return None


# ---------------------------------------------------------------------------
# Plan search: one candidate slot per final under pairwise constraints
# ---------------------------------------------------------------------------


def solve_plan(
    arrangement: ScheduleArrangement,
    snapshot: Any,
    withdrawn: frozenset[str],
    engine: Any,
) -> dict[str, Any]:
    """Find one complete usable selection, or report the impossibility reasons.

    Constraints are pairwise: same-track intervals must be disjoint, and every
    final pair with an exact coach-risk interpretation must be scheduled without
    time overlap.  The DFS is exhaustive over the at-most-8 candidates per
    final with MRV variable ordering, so ``PLAN_FOUND`` is a complete solution
    and ``NO_USABLE_PLAN`` is a definitive no-solution.
    """
    risk_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
    specs = list(arrangement.finals)
    # MRV: sessions with fewer candidates first (ties keep registration order).
    order = sorted(range(len(specs)), key=lambda i: (len(specs[i].candidates), i))
    assignment: dict[str, SlotChoice] = {}
    risk_checked: dict[tuple[str, str], dict[str, Any] | None] = {}

    def pair_is_clean(fid: str, gid: str, slot_f: SlotChoice, slot_g: SlotChoice,
                      dur_f: int, dur_g: int) -> dict[str, Any] | None:
        if slot_f.track == slot_g.track and intervals_overlap(
                slot_f.start, dur_f, slot_g.start, dur_g):
            return {"reason": "track_overlap"}
        if not intervals_overlap(slot_f.start, dur_f, slot_g.start, dur_g):
            return None  # no time overlap -> coach rule does not apply
        witness = pair_risk_witness(
            arrangement, fid, gid, snapshot, withdrawn, engine, cache=risk_cache)
        if witness is not None:
            risk_checked[tuple(sorted((fid, gid)))] = witness
            return {"reason": "coach_conflict", "witness": witness}
        risk_checked.setdefault(tuple(sorted((fid, gid))), None)
        return None

    def dfs(position: int) -> dict[str, SlotChoice] | None:
        if position == len(order):
            return dict(assignment)
        spec = specs[order[position]]
        for slot in spec.candidates:
            blocked: dict[str, Any] | None = None
            for gid, gslot in assignment.items():
                gspec = arrangement.final_map()[gid]
                problem = pair_is_clean(
                    spec.id, gid, slot, gslot, spec.duration, gspec.duration)
                if problem is not None:
                    blocked = problem
                    break
            if blocked is not None:
                continue
            assignment[spec.id] = slot
            result = dfs(position + 1)
            if result is not None:
                return result
            del assignment[spec.id]
        return None

    selection = dfs(0)

    # Materialize the risk matrix for the report (all pairs, cached results).
    risk_pairs: list[dict[str, Any]] = []
    for i, spec_a in enumerate(specs):
        for spec_b in specs[i + 1:]:
            witness = pair_risk_witness(
                arrangement, spec_a.id, spec_b.id, snapshot, withdrawn, engine,
                cache=risk_cache)
            if witness is not None:
                risk_pairs.append({
                    "session_a": spec_a.id,
                    "session_b": spec_b.id,
                    "coach_id": witness["coach_id"],
                    "witness": _witness_summary(witness),
                })

    if selection is None:
        return {
            "status": STATUS_NO_PLAN,
            "reason_code": "NO_USABLE_PLAN",
            "message": "没有任何一种整份档期选择同时满足赛道不重叠与教练跨场保护。",
            "coach_risk_pairs": risk_pairs,
            "explored_risk_checks": len(risk_checked),
        }

    track_conflicts_list = track_conflicts(arrangement, selection)
    coach_witness = find_selection_conflict(
        arrangement, selection, snapshot, withdrawn, engine, cache=risk_cache)
    return {
        "status": STATUS_PLAN_FOUND,
        "reason_code": None,
        "selection": selection_to_jsonable(selection),
        "selection_slots": selection,
        "track_conflicts": track_conflicts_list,
        "coach_conflict": coach_witness,
        "coach_risk_pairs": risk_pairs,
        "risk_cache": risk_cache,
    }


def _witness_summary(witness: dict[str, Any]) -> dict[str, Any]:
    return {
        "coach_id": witness["coach_id"],
        "session_a": witness["session_a"],
        "session_b": witness["session_b"],
        "interpretation": witness["interpretation"],
        "offsets": witness["interpretation"]["offsets"],
        "tie_order": witness["interpretation"]["tie_order"],
        "collision": witness["collision"],
    }


# ---------------------------------------------------------------------------
# Persistence-backed service
# ---------------------------------------------------------------------------


def _snapshot_from_store(store: TimingStore, row: Mapping[str, Any],
                         conn: Any | None) -> Any:
    from .checkin import RoundAthlete, RoundSession, RoundSnapshot

    sessions = tuple(
        RoundSession(id=item["session_id"], direct_slots=int(item["direct_slots"]),
                     name=item.get("name"))
        for item in store.list_checkin_sessions(row["round_id"], conn))
    athletes = tuple(
        RoundAthlete(
            id=item["athlete_id"], session_id=item["session_id"], name=item.get("name"),
            start_gate=int(item["start_gate"]), start_time=int(item["start_time"]),
            finish_gate=int(item["finish_gate"]), finish_time=int(item["finish_time"]))
        for item in store.list_checkin_athletes(row["round_id"], conn))
    return RoundSnapshot(
        round_id=row["round_id"], scope_id=row["scope_id"], name=row.get("name"),
        sessions=sessions, athletes=athletes,
        replacement_slots=int(row["replacement_slots"]),
        calibration_version=int(row["calibration_version"]),
        opened_calibration_version=int(row["opened_calibration_version"]))


def engine_for_snapshot(store: TimingStore, snapshot: Any,
                        version_number: int | None = None) -> tuple[Any, Any]:
    """Build the exact qualification engine for a round's (prospective) version."""
    from .checkin import ContradictoryCalibration, QualificationEngine

    number = int(snapshot.calibration_version if version_number is None else version_number)
    version = store.get_version(number, snapshot.scope_id)
    if version is None:
        from .checkin import CalibrationVersionNotFound
        raise CalibrationVersionNotFound(
            f"calibration version v{number} is not saved in scope {snapshot.scope_id!r}",
            details={"scope_id": snapshot.scope_id, "calibration_version": number})
    engine = QualificationEngine(snapshot, version.active_calibrations)
    if not engine.feasible:
        raise ContradictoryCalibration(
            "the selected calibration version is contradictory: its active constraints "
            "form a negative cycle, so no integer gate offsets satisfy it",
            details=engine.contradiction_details())
    return engine, version


class ScheduleService:
    """Registers arrangements, previews plans and publishes protected schedules."""

    def __init__(self, root: str | Path, scope_id: str = "default") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.default_scope = scope_id
        self.store = TimingStore(self.root / "timing.db")

    # -- loading -------------------------------------------------------------

    def _load_round(self, round_id: str, conn: Any | None = None) -> tuple[dict[str, Any], Any]:
        row = self.store.get_checkin_round(round_id, conn)
        if row is None:
            from .checkin import RoundNotFound
            raise RoundNotFound(
                f"unknown check-in round: {round_id}", details={"round_id": round_id})
        return row, _snapshot_from_store(self.store, row, conn)

    # -- register ------------------------------------------------------------

    def register_arrangement(self, round_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.immediate() as connection:
            row, snapshot = self._load_round(round_id, connection)
            data = dict(payload)
            data["round_id"] = round_id  # the path argument is authoritative
            arrangement = normalize_arrangement(data, snapshot)
            stored = arrangement.to_dict()
            hash_value = content_hash(stored)
            sequence = self.store.upsert_schedule_arrangement(
                connection, round_id=round_id, payload=stored,
                content_hash_value=hash_value)
        return {
            "status": "registered",
            "round_id": round_id,
            "fingerprint": hash_value,
            "final_count": len(arrangement.finals),
            "seat_count": sum(len(f.seat_ids) for f in arrangement.finals),
            "configured_seat_count": len(configured_seats(snapshot)),
            "candidate_counts": {f.id: len(f.candidates) for f in arrangement.finals},
            "coached_athletes": sum(1 for coach in arrangement.coaches.values() if coach),
            "sequence": sequence,
            "arrangement": stored,
        }

    def get_arrangement(self, round_id: str) -> ScheduleArrangement | None:
        row = self.store.get_schedule_arrangement(round_id)
        if row is None:
            return None
        _round, snapshot = self._load_round(round_id)
        return ScheduleArrangement.from_dict(row["payload"], snapshot)

    def list_arrangements(self) -> list[dict[str, Any]]:
        return self.store.list_schedule_arrangements()

    # -- preview -------------------------------------------------------------

    def preview(self, round_id: str) -> dict[str, Any]:
        arrangement_row = self.store.get_schedule_arrangement(round_id)
        if arrangement_row is None:
            raise ScheduleNotRegistered(
                f"round {round_id} has no registered final arrangement; run "
                "`schedule register` first",
                details={"round_id": round_id})
        with self.store.connect() as connection:
            row, snapshot = self._load_round(round_id, connection)
            withdrawn = frozenset(
                item["athlete_id"]
                for item in self.store.list_checkin_withdrawals(round_id, connection))
            engine, version = engine_for_snapshot(self.store, snapshot)
        arrangement = ScheduleArrangement.from_dict(arrangement_row["payload"], snapshot)
        solved = solve_plan(arrangement, snapshot, withdrawn, engine)

        view: dict[str, Any] = {
            "round_id": round_id,
            "scope_id": row["scope_id"],
            "arrangement_fingerprint": arrangement.fingerprint(),
            "calibration_version": int(row["calibration_version"]),
            "active_calibration_ids": [c.id for c in version.active_calibrations],
            "withdrawn": sorted(withdrawn),
            "arrangement": arrangement.to_dict(),
            **{k: v for k, v in solved.items() if k not in ("selection_slots", "risk_cache")},
        }
        if solved["status"] == STATUS_PLAN_FOUND:
            view["publish_plan"] = {
                "round_id": round_id,
                "arrangement_fingerprint": arrangement.fingerprint(),
                "selection": solved["selection"],
            }
            view["schedule"] = self._render_schedule_rows(arrangement, solved["selection_slots"])
        else:
            view["schedule"] = []
        return view

    @staticmethod
    def _render_schedule_rows(
        arrangement: ScheduleArrangement, selection: Mapping[str, SlotChoice]
    ) -> list[dict[str, Any]]:
        rows = []
        for spec in arrangement.finals:
            slot = selection[spec.id]
            rows.append({
                "final_id": spec.id,
                "name": spec.name,
                "track": slot.track,
                "start": slot.start,
                "end": interval_end(slot.start, spec.duration),
                "duration": spec.duration,
                "seats": [
                    {
                        "seat_id": seat_id,
                        "source": _seat_source_label(seat_id),
                    }
                    for seat_id in spec.seat_ids
                ],
            })
        return rows

    # -- publish / replace ---------------------------------------------------

    def publish(
        self,
        round_id: str,
        selection: Mapping[str, Any] | None = None,
        *,
        plan_file: str | Path | None = None,
        picks: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        raw_selection: Mapping[str, Any] | None = selection
        if plan_file is not None:
            raw_selection = json.loads(Path(plan_file).read_text(encoding="utf-8"))
        if picks:
            parsed: dict[str, Any] = {}
            for pick in picks:
                fid, track, start_text = _parse_pick(pick)
                parsed[fid] = {"track": track, "start": _nonneg_int(start_text, "pick.start")}
            raw_selection = parsed if raw_selection is None else {**dict(raw_selection), **parsed}

        with self.store.immediate() as connection:
            row, snapshot = self._load_round(round_id, connection)
            arrangement_row = self.store.get_schedule_arrangement(round_id, connection)
            if arrangement_row is None:
                raise ScheduleNotRegistered(
                    f"round {round_id} has no registered final arrangement",
                    details={"round_id": round_id})
            arrangement = ScheduleArrangement.from_dict(arrangement_row["payload"], snapshot)
            chosen = normalize_selection(arrangement, raw_selection)

            # Deterministic track resource constraint first.
            track_conflicts_list = track_conflicts(arrangement, chosen)
            if track_conflicts_list:
                raise ScheduleTrackOverlap(
                    "the selected slots overlap on the same track; choose disjoint intervals "
                    "or another track",
                    details={"round_id": round_id, "track_conflicts": track_conflicts_list})

            withdrawn = frozenset(
                item["athlete_id"]
                for item in self.store.list_checkin_withdrawals(round_id, connection))
            engine, version = engine_for_snapshot(self.store, snapshot)
            witness = find_selection_conflict(
                arrangement, chosen, snapshot, withdrawn, engine)
            if witness is not None:
                raise ScheduleCoachConflict(
                    "the selected schedule has a possible same-coach clash between "
                    f"{witness['session_a']} and {witness['session_b']} under some allowed "
                    "offset/tie interpretation; publication rejected and the previous schedule "
                    "is kept",
                    details=self._conflict_details(round_id, witness, arrangement, chosen,
                                                   int(row["calibration_version"])))

            selection_json = selection_to_jsonable(chosen)
            content_hash_value = content_hash({
                "arrangement": arrangement.content_value(),
                "selection": selection_json,
            })
            current = self.store.get_schedule_publication(round_id, connection)
            if current is not None and current["content_hash"] == content_hash_value:
                return self._publication_view(current, arrangement, replay=True)

            sequence = self.store.next_sequence_conn(
                connection, f"schedule-publication:{round_id}")
            publication_id = f"SCHED-PUB-{sequence:06d}"
            analysis = {
                "status": "PUBLISHED",
                "calibration_version": int(row["calibration_version"]),
                "active_calibration_ids": [c.id for c in version.active_calibrations],
                "withdrawn": sorted(withdrawn),
                "track_conflicts": [],
                "coach_conflict": None,
                "schedule_rows": self._render_schedule_rows(arrangement, chosen),
                "arrangement_fingerprint": arrangement.fingerprint(),
            }
            self.store.insert_schedule_publication(
                connection,
                publication_id=publication_id,
                round_id=round_id,
                content_hash_value=content_hash_value,
                arrangement=arrangement.to_dict(),
                selection=selection_json,
                analysis=analysis,
                calibration_version=int(row["calibration_version"]),
                sequence=sequence,
            )
            new_row = self.store.get_schedule_publication(round_id, connection)
            assert new_row is not None
            return self._publication_view(new_row, arrangement, replay=False)

    def _conflict_details(self, round_id: str, witness: dict[str, Any],
                          arrangement: ScheduleArrangement,
                          chosen: Mapping[str, SlotChoice],
                          calibration_version: int) -> dict[str, Any]:
        return conflict_details(round_id, witness, arrangement, chosen, calibration_version)

    def _publication_view(self, row: Mapping[str, Any],
                          arrangement: ScheduleArrangement | None = None,
                          *, replay: bool = False) -> dict[str, Any]:
        stored_arrangement = ScheduleArrangement.from_dict(row["arrangement_json"]) \
            if arrangement is None else arrangement
        selection = {fid: SlotChoice.from_dict(slot)
                     for fid, slot in row["selection_json"].items()}
        return {
            "status": "published" if not replay else "already_published",
            "replayed": replay,
            "publication_id": row["publication_id"],
            "round_id": row["round_id"],
            "content_hash": row["content_hash"],
            "calibration_version": row["calibration_version"],
            "published_sequence": row["created_sequence"],
            "arrangement_fingerprint": stored_arrangement.fingerprint(),
            "selection": row["selection_json"],
            "schedule": self._render_schedule_rows(stored_arrangement, selection),
            "analysis": row["analysis_json"],
        }

    # -- queries -------------------------------------------------------------

    def show(self, round_id: str, *, recheck: bool = True) -> dict[str, Any]:
        row = self.store.get_schedule_publication(round_id)
        if row is None:
            raise ScheduleNotRegistered(
                f"round {round_id} has no published schedule",
                details={"round_id": round_id})
        arrangement = ScheduleArrangement.from_dict(row["arrangement_json"])
        view = self._publication_view(row, arrangement)
        if recheck:
            with self.store.connect() as connection:
                _r, snapshot = self._load_round(round_id, connection)
                withdrawn = frozenset(
                    item["athlete_id"]
                    for item in self.store.list_checkin_withdrawals(round_id, connection))
                engine, _version = engine_for_snapshot(self.store, snapshot)
            chosen = {fid: SlotChoice.from_dict(slot)
                      for fid, slot in row["selection_json"].items()}
            current_witness = find_selection_conflict(
                arrangement, chosen, snapshot, withdrawn, engine)
            track_conflicts_list = track_conflicts(arrangement, chosen)
            view["current_check"] = {
                "compatible": current_witness is None and not track_conflicts_list,
                "track_conflicts": track_conflicts_list,
                "coach_conflict": None if current_witness is None
                else _witness_summary(current_witness),
                "withdrawn": sorted(withdrawn),
                "calibration_version": int(snapshot.calibration_version),
            }
        return view

    def list_publications(self) -> list[dict[str, Any]]:
        return self.store.list_schedule_publications()


def conflict_details(round_id: str, witness: dict[str, Any],
                     arrangement: ScheduleArrangement,
                     chosen: Mapping[str, SlotChoice],
                     calibration_version: int) -> dict[str, Any]:
    slots = witness.get("chosen_slots") or {
        fid: chosen[fid].to_dict() | {
            "end": interval_end(chosen[fid].start, arrangement.final_map()[fid].duration)}
        for fid in (witness["session_a"], witness["session_b"])}
    return {
        "round_id": round_id,
        "calibration_version": calibration_version,
        "session_a": {
            "final_id": witness["session_a"],
            **_slot_detail(arrangement, witness["session_a"], slots.get(witness["session_a"])),
        },
        "session_b": {
            "final_id": witness["session_b"],
            **_slot_detail(arrangement, witness["session_b"], slots.get(witness["session_b"])),
        },
        "coach_id": witness["coach_id"],
        "overlap_interval": witness.get("overlap_interval"),
        "interpretation": witness["interpretation"],
        "collision": witness["collision"],
        "seat_results": witness["seat_results"],
    }


def _slot_detail(arrangement: ScheduleArrangement, final_id: str,
                 slot: Mapping[str, Any] | None) -> dict[str, Any]:
    spec = arrangement.final_map()[final_id]
    if slot is None:
        return {"duration": spec.duration}
    start = int(slot["start"])
    track = str(slot["track"])
    return {
        "name": spec.name,
        "track": track,
        "start": start,
        "duration": spec.duration,
        "end": int(slot.get("end", interval_end(start, spec.duration))),
        "seats": list(spec.seat_ids),
    }


def _seat_source_label(seat_id: str) -> str:
    ref = parse_seat_id(seat_id)
    if ref.kind == "direct":
        return f"预赛 {ref.session_id} 第 {ref.ordinal} 个直通席位"
    return f"全轮第 {ref.ordinal} 个递补席位"


def _parse_pick(text: str) -> tuple[str, str, str]:
    """Parse ``FINAL_ID:TRACK:START`` (track/final may contain ':' via rsplit)."""
    try:
        left, _, start_text = text.rpartition(":")
        final_id, _, track = left.partition(":")
        if not final_id or not track or not start_text.strip():
            raise ValueError
        return final_id.strip(), track.strip(), start_text.strip()
    except Exception as exc:  # noqa: BLE001
        raise SchedulePlanInvalid(
            f"--pick 需要形如 FINAL_ID:TRACK:START，得到 {text!r}",
            details={"pick": text}) from exc


# ---------------------------------------------------------------------------
# Guard hook used by the existing check-in withdraw / activate transactions
# ---------------------------------------------------------------------------


def guard_published_schedule(
    store: TimingStore,
    round_id: str,
    conn: Any,
    *,
    version_override: int | None = None,
    withdrawn_ids: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """Raise :class:`ScheduleCoachConflict` if a prospective check-in change
    would make the *published* slot selection coach-conflicting.

    Runs inside the caller's ``BEGIN IMMEDIATE`` transaction so the read sees
    the prospective withdrawal row (already inserted by the caller) and the
    whole check-in mutation + guard decision serialize as one operation order.
    Returns the witness when no conflict exists (for logging/tests).
    """
    pub_row = store.get_schedule_publication(round_id, conn)
    if pub_row is None:
        return None
    row = store.get_checkin_round(round_id, conn)
    if row is None:
        return None
    snapshot = _snapshot_from_store(store, row, conn)
    number = int(row["calibration_version"]) if version_override is None else int(version_override)
    version = store.get_version(number, row["scope_id"])
    if version is None:  # pragma: no cover - callers validate versions first
        from .checkin import CalibrationVersionNotFound
        raise CalibrationVersionNotFound(
            f"calibration version v{number} not found",
            details={"round_id": round_id, "calibration_version": number})
    from .checkin import QualificationEngine
    engine = QualificationEngine(snapshot, version.active_calibrations)
    if not engine.feasible:
        # A contradictory version has no interpretations; the existing
        # activate/open paths reject such versions before reaching the guard.
        return None

    if withdrawn_ids is None:
        withdrawn = frozenset(
            item["athlete_id"]
            for item in store.list_checkin_withdrawals(round_id, conn))
    else:
        withdrawn = frozenset(withdrawn_ids)

    arrangement = ScheduleArrangement.from_dict(pub_row["arrangement_json"])
    chosen = normalize_selection(arrangement, pub_row["selection_json"])
    witness = find_selection_conflict(
        arrangement, chosen, snapshot, withdrawn, engine)
    if witness is None:
        return None

    details = conflict_details(round_id, witness, arrangement, chosen, number)
    raise ScheduleCoachConflict(
        "this check-in change would make the published final schedule contain a possible "
        f"same-coach clash between {witness['session_a']} and {witness['session_b']}; "
        "change the published slots to compatible ones and retry",
        details=details)
