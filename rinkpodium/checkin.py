"""Finals check-in (决赛检录): qualification under calibration uncertainty.

One check-in *round* snapshots, at open time, several preliminary sessions of
one calibration scope (the athletes and their start/finish photos — the
"底稿"), together with each session's direct-qualification slots, one shared
replacement-slot count and one saved calibration version.  Later ordinary
race entry never changes the snapshot.  The result convention is the same as
the rest of the project::

    corrected_local_time = local_time + gate_offset[gate]

and ONE integer offset vector is applied to all preliminary sessions.

For every integer offset vector satisfying the round's current calibration
version and every consistent tie order (one "解释"):

1. each session takes its non-withdrawn athletes by ascending result, first
   ``direct_slots`` of them qualify directly;
2. all remaining non-withdrawn athletes compete across sessions for the
   shared ``replacement_slots``;
3. vacated direct slots never convert into replacement slots, and withdrawn
   athletes join neither ranking.

An athlete is *definitely in* (必定入围) when every interpretation qualifies
them, *never in* (不能入围) when none does, and *possibly in* (可能入围)
otherwise; the query also lists withdrawn athletes and confirmed arrivals.
Only definitely-in athletes may be confirmed present (the qualifying channel
may vary per interpretation).  Arrival records survive later withdrawals.

Exactness
---------
Let the target athlete be ``A``, ``s_X`` the direct slots of session ``X``
and ``r`` the replacement slots.  For an offset vector ``x`` write

* ``cnt_X(x)``  = # non-withdrawn athletes of session ``X`` strictly faster
  than ``A`` (``result < result_A``),
* ``cnt'_X(x)`` = # non-withdrawn athletes of session ``X`` not slower than
  ``A`` (``result <= result_A``; for ``A``'s own session this includes ``A``).

Because direct qualification takes the top ``s_X`` of each session by
(result, tie-break), the *number* of non-direct athletes inside any
equal-result group is tie-break independent, which gives closed forms for
the best/worst tie order:

* ``A`` qualifies under some interpretation  ⟺  ``∃x ∈ S`` with
  ``cnt_SA(x) <= s_A - 1``  (direct)  or
  ``sum_X max(0, cnt_X(x) - s_X) <= r - 1``  (replacement pool: the sum is
  exactly the minimum number of pool members ahead of ``A``);
* ``A`` misses under some interpretation  ⟺  ``∃x ∈ S`` with
  ``cnt'_SA(x) >= s_A + 1``  (``A`` can be pushed out of direct)  and
  ``sum_X max(0, cnt'_X(x) - s_X) >= r + 1``  (the sum minus ``A`` itself is
  the maximum number of pool members ahead of ``A``).

Both conditions are cardinality constraints on the sign pattern of the
pairwise result differences.  They are decided exactly by a backtracking
search over the per-athlete fast/slow signs (at most 11 others): rational LP
feasibility prunes inner nodes, and the exact integer branch-and-bound from
:mod:`.solver` certifies a node and yields an integer offset witness.  The
witness offsets plus a canonical friendly/hostile tie order produce the
example qualified rosters returned by the query.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .attribution import AttributionError
from .model import Affine, Calibration, _as_int
from .schedule import guard_published_schedule
from .solver import (
    CalibrationSystem,
    LinCon,
    SolverLimit,
    build_calibration_system,
    integer_feasible,
    solve_lp,
)
from .timing_store import TimingStore

MAX_ATHLETES_PER_ROUND = 12

STATUS_WITHDRAWN = "withdrawn"
STATUS_DEFINITELY_IN = "definitely_in"
STATUS_POSSIBLY_IN = "possibly_in"
STATUS_NEVER_IN = "never_in"

STATUS_TEXT = {
    STATUS_WITHDRAWN: "已弃赛",
    STATUS_DEFINITELY_IN: "必定入围",
    STATUS_POSSIBLY_IN: "可能入围",
    STATUS_NEVER_IN: "不能入围",
}

CHANNEL_DIRECT = "direct"
CHANNEL_REPLACEMENT = "replacement"

_SEARCH_NODE_LIMIT = 60_000
_ILP_NODE_LIMIT = 40_000


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CheckinError(AttributionError):
    code = "CHECKIN_ERROR"


class RoundNotFound(CheckinError):
    code = "ROUND_NOT_FOUND"


class RoundExists(CheckinError):
    code = "ROUND_EXISTS"


class CheckinSessionNotFound(CheckinError):
    code = "SESSION_NOT_FOUND"


class AthleteNotFound(CheckinError):
    code = "ATHLETE_NOT_FOUND"


class AthleteWithdrawn(CheckinError):
    code = "ATHLETE_WITHDRAWN"


class NotGuaranteedIn(CheckinError):
    code = "NOT_GUARANTEED_IN"


class CalibrationVersionNotFound(CheckinError):
    code = "CALIBRATION_VERSION_NOT_FOUND"


class ContradictoryCalibration(CheckinError):
    code = "CALIBRATION_CONTRADICTION"


class VersionSwitchBlocked(CheckinError):
    code = "VERSION_SWITCH_BLOCKED"


class InvalidSlots(CheckinError):
    code = "SLOT_INVALID"


class TooManyAthletes(CheckinError):
    code = "TOO_MANY_ATHLETES"


class DuplicateAthleteId(CheckinError):
    code = "ATHLETE_ID_DUPLICATE"


class DuplicateSessionId(CheckinError):
    code = "SESSION_ID_DUPLICATE"


class CheckinSolverLimit(CheckinError):
    code = "CHECKIN_SOLVER_LIMIT"


# ---------------------------------------------------------------------------
# Snapshot domain model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoundAthlete:
    id: str
    session_id: str
    name: str | None
    start_gate: int
    start_time: int
    finish_gate: int
    finish_time: int

    def result_expression(self) -> Affine:
        """Result as an affine function of gate offsets (local + offset)."""
        coefficients: dict[int, int] = {self.start_gate: -1}
        coefficients[self.finish_gate] = coefficients.get(self.finish_gate, 0) + 1
        coefficients.pop(1, None)  # gate 1 is the fixed zero reference
        return Affine(self.finish_time - self.start_time, coefficients)

    def result_at(self, offsets: Mapping[int, int]) -> int:
        return (
            self.finish_time
            + int(offsets.get(self.finish_gate, 0))
            - self.start_time
            - int(offsets.get(self.start_gate, 0))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "athlete_id": self.id,
            "session_id": self.session_id,
            "name": self.name,
            "start": {"gate": self.start_gate, "time": self.start_time},
            "finish": {"gate": self.finish_gate, "time": self.finish_time},
        }


@dataclass(frozen=True)
class RoundSession:
    id: str
    direct_slots: int
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "name": self.name,
            "direct_slots": self.direct_slots,
        }


@dataclass(frozen=True)
class RoundSnapshot:
    round_id: str
    scope_id: str
    name: str | None
    sessions: tuple[RoundSession, ...]
    athletes: tuple[RoundAthlete, ...]
    replacement_slots: int
    calibration_version: int
    opened_calibration_version: int

    def athlete(self, athlete_id: str) -> RoundAthlete | None:
        for athlete in self.athletes:
            if athlete.id == athlete_id:
                return athlete
        return None


# ---------------------------------------------------------------------------
# Exact qualification engine
# ---------------------------------------------------------------------------


def _le_constraint(diff: Affine, gate_index: Mapping[int, int], bound: int) -> LinCon:
    """``diff <= bound`` as a solver constraint."""
    return LinCon(
        {gate_index[g]: c for g, c in diff.coefficients.items()},
        bound - diff.constant,
    )


def _ge_constraint(diff: Affine, gate_index: Mapping[int, int], bound: int) -> LinCon:
    """``diff >= bound`` as a solver constraint (``-diff <= -bound``)."""
    return LinCon(
        {gate_index[g]: -c for g, c in diff.coefficients.items()},
        diff.constant - bound,
    )


class _QualificationSearch:
    """Backtracking search for one offset witness against one target athlete.

    ``mode="in"`` searches an offset vector where the target qualifies under
    the friendly tie order; ``mode="out"`` searches one where the target
    misses under the hostile tie order.  See the module docstring for the
    exact cardinality conditions.

    ``others`` rows are ``(athlete_id, session_id, diff, min_diff, max_diff)``
    where ``diff = result_other - result_target`` and the bounds are the exact
    extrema of ``diff`` over the calibration system (``None`` = unbounded).
    Because the calibration constraints form a difference-constraint system
    with integer bounds, bounded extrema are attained at integer offsets, so a
    sign choice is forced exactly when its bound excludes the alternative.
    """

    def __init__(
        self,
        system: CalibrationSystem,
        snapshot: RoundSnapshot,
        withdrawn: frozenset[str],
        target_id: str,
        mode: str,
        others: list[tuple[str, str, Affine, Any, Any]],
        node_limit: int = _SEARCH_NODE_LIMIT,
    ) -> None:
        if mode not in ("in", "out"):
            raise ValueError(f"bad search mode {mode!r}")
        self.system = system
        self.mode = mode
        self.node_limit = node_limit
        self.nodes = 0

        self.target_session = snapshot.athlete(target_id).session_id  # type: ignore[union-attr]
        self.slots = {s.id: s.direct_slots for s in snapshot.sessions}
        self.replacement = snapshot.replacement_slots
        self.session_order = [s.id for s in snapshot.sessions]

        gi = system.gate_index
        self.base_constraints = list(system.constraints)
        self.n_vars = len(system.gates)

        # Split the others into forced signs (folded into the base system)
        # and free ones (branching).  mode "in":  fast = diff <= -1,
        # slow = diff >= 0.  mode "out": fast = diff <= 0, slow = diff >= 1.
        self.initial_cnt = {sid: 0 for sid in self.session_order}
        self.others: list[tuple[str, str]] = []  # (athlete_id, session_id)
        self.fast_con: list[LinCon] = []
        self.slow_con: list[LinCon] = []
        for aid, sess, diff, min_d, max_d in others:
            if aid in withdrawn:
                continue
            if mode == "in":
                can_fast = min_d is None or min_d <= -1
                can_slow = max_d is None or max_d >= 0
                fast = _le_constraint(diff, gi, -1)
                slow = _ge_constraint(diff, gi, 0)
            else:
                can_fast = min_d is None or min_d <= 0
                can_slow = max_d is None or max_d >= 1
                fast = _le_constraint(diff, gi, 0)
                slow = _ge_constraint(diff, gi, 1)
            if not can_slow:
                self.base_constraints.append(fast)
                self.initial_cnt[sess] += 1
            elif not can_fast:
                self.base_constraints.append(slow)
            else:
                self.others.append((aid, sess))
                self.fast_con.append(fast)
                self.slow_con.append(slow)

    # -- count conditions --------------------------------------------------

    def _in_satisfied(self, cnt: Mapping[str, int]) -> bool:
        if cnt.get(self.target_session, 0) <= self.slots[self.target_session] - 1:
            return True
        total = sum(
            max(0, cnt.get(sid, 0) - self.slots[sid]) for sid in self.session_order
        )
        return total <= self.replacement - 1

    def _out_satisfied(self, cnt: Mapping[str, int]) -> bool:
        if cnt.get(self.target_session, 0) < self.slots[self.target_session]:
            return False
        total = 0
        for sid in self.session_order:
            prime = cnt.get(sid, 0) + (1 if sid == self.target_session else 0)
            total += max(0, prime - self.slots[sid])
        return total >= self.replacement + 1

    def _out_achievable(self, cnt: Mapping[str, int], remaining: Mapping[str, int]) -> bool:
        potential = {sid: cnt.get(sid, 0) + remaining.get(sid, 0) for sid in self.session_order}
        if potential.get(self.target_session, 0) < self.slots[self.target_session]:
            return False
        total = 0
        for sid in self.session_order:
            prime = potential[sid] + (1 if sid == self.target_session else 0)
            total += max(0, prime - self.slots[sid])
        return total >= self.replacement + 1

    # -- solver helpers ----------------------------------------------------

    def _lp_feasible(self, constraints: list[LinCon]) -> bool:
        result = solve_lp(self.n_vars, [0] * self.n_vars, constraints, "max")
        return result.status != "infeasible"

    def _integer_witness(self, constraints: list[LinCon]) -> dict[int, int] | None:
        try:
            feasible, assignment, _nodes = integer_feasible(
                self.n_vars, constraints, node_limit=_ILP_NODE_LIMIT
            )
        except SolverLimit as exc:
            raise CheckinSolverLimit(
                f"integer feasibility search exceeded its node limit: {exc}",
                details={"mode": self.mode},
            ) from exc
        if not feasible or assignment is None:
            return None
        return {gate: int(assignment[i]) for i, gate in enumerate(self.system.gates)}

    # -- search --------------------------------------------------------------

    def run(self) -> dict[int, int] | None:
        """Return a witness offset vector, or ``None`` when none exists."""
        cnt = dict(self.initial_cnt)
        remaining = {sid: 0 for sid in self.session_order}
        for _aid, sess in self.others:
            remaining[sess] += 1
        return self._dfs(0, list(self.base_constraints), cnt, remaining, True)

    def _dfs(
        self,
        idx: int,
        constraints: list[LinCon],
        cnt: dict[str, int],
        remaining: dict[str, int],
        completion_changed: bool,
    ) -> dict[int, int] | None:
        self.nodes += 1
        if self.nodes > self.node_limit:
            raise CheckinSolverLimit(
                f"qualification search exceeded node limit {self.node_limit}",
                details={"mode": self.mode},
            )

        if self.mode == "in":
            if not self._in_satisfied(cnt):
                return None  # counts only grow: condition is unrecoverable
            # Try the all-slow completion of the current partial pattern.
            # It only differs from the parent's completion right after a
            # "fast" assignment, so unchanged completions are not re-solved.
            if completion_changed:
                completion = constraints + [
                    self.slow_con[i] for i in range(idx, len(self.others))
                ]
                witness = self._integer_witness(completion)
                if witness is not None:
                    return witness
        else:
            if self._out_satisfied(cnt):
                # Unassigned athletes stay unconstrained; under the witness
                # their actual signs can only enlarge the (lower-bounded)
                # counts, so the conditions still hold.
                witness = self._integer_witness(constraints)
                if witness is not None:
                    return witness
                return None  # partial system infeasible: prune the subtree
            if not self._out_achievable(cnt, remaining):
                return None

        if idx >= len(self.others):
            return None
        if not self._lp_feasible(constraints):
            return None

        _aid, sess = self.others[idx]
        remaining = dict(remaining)
        remaining[sess] -= 1

        # Preferred sign first: "in" keeps counts low (slow first), "out"
        # needs to reach thresholds (fast first).
        order = (
            ((self.slow_con, False), (self.fast_con, True))
            if self.mode == "in"
            else ((self.fast_con, True), (self.slow_con, False))
        )
        for con_list, is_fast in order:
            new_cnt = cnt
            if is_fast:
                new_cnt = dict(cnt)
                new_cnt[sess] = new_cnt.get(sess, 0) + 1
            witness = self._dfs(
                idx + 1,
                constraints + [con_list[idx]],
                new_cnt,
                remaining,
                is_fast,
            )
            if witness is not None:
                return witness
        return None


def simulate_roster(
    snapshot: RoundSnapshot,
    withdrawn: frozenset[str],
    offsets: Mapping[int, int],
    tie_key,
) -> list[dict[str, Any]]:
    """Qualified roster for one offset vector and one tie-break order.

    ``tie_key(athlete)`` must produce a total order consistent for both the
    direct and the replacement ranking (same order used everywhere).
    """
    results = {
        athlete.id: athlete.result_at(offsets)
        for athlete in snapshot.athletes
        if athlete.id not in withdrawn
    }
    qualified: list[dict[str, Any]] = []
    pool: list[RoundAthlete] = []
    for session in snapshot.sessions:
        members = [
            athlete
            for athlete in snapshot.athletes
            if athlete.session_id == session.id and athlete.id not in withdrawn
        ]
        members.sort(key=lambda a: (results[a.id], tie_key(a)))
        for rank, athlete in enumerate(members):
            if rank < session.direct_slots:
                qualified.append(
                    {
                        "athlete_id": athlete.id,
                        "session_id": session.id,
                        "channel": CHANNEL_DIRECT,
                        "result": results[athlete.id],
                        "rank": rank + 1,
                    }
                )
            else:
                pool.append(athlete)
    pool.sort(key=lambda a: (results[a.id], tie_key(a)))
    for rank, athlete in enumerate(pool):
        if rank >= snapshot.replacement_slots:
            break
        qualified.append(
            {
                "athlete_id": athlete.id,
                "session_id": athlete.session_id,
                "channel": CHANNEL_REPLACEMENT,
                "result": results[athlete.id],
                "rank": rank + 1,
            }
        )
    return qualified


class QualificationEngine:
    """Reusable exact classifier for one round snapshot and calibration set."""

    def __init__(
        self,
        snapshot: RoundSnapshot,
        calibrations: Sequence[Calibration],
        *,
        node_limit: int = _SEARCH_NODE_LIMIT,
    ) -> None:
        gates = {1}
        for athlete in snapshot.athletes:
            gates.add(athlete.start_gate)
            gates.add(athlete.finish_gate)
        self.system = build_calibration_system(
            tuple(calibrations), extra_gates=sorted(gates)
        )
        self.snapshot = snapshot
        self.node_limit = node_limit
        # Exact extrema of every pairwise result difference, computed once
        # and shared by the "in"/"out" searches of every target athlete.
        self._diff_bounds: dict[tuple[str, str], tuple[Any, Any]] = {}

    @property
    def feasible(self) -> bool:
        return self.system.feasible

    def contradiction_details(self) -> dict[str, Any]:
        cycle = [
            {"a": a, "b": b, "weight": w, "calibration_id": label}
            for a, b, w, label in self.system.conflict_cycle
        ]
        return {
            "message": "该版标定的有效约束构成负权环，不存在满足标定的整数门偏移。",
            "negative_cycle": cycle,
            "calibration_ids": sorted({edge["calibration_id"] for edge in cycle}),
        }

    def _others_with_bounds(
        self, target_id: str
    ) -> list[tuple[str, str, Affine, Any, Any]]:
        target = self.snapshot.athlete(target_id)
        assert target is not None
        target_expr = target.result_expression()
        rows = []
        for athlete in self.snapshot.athletes:
            if athlete.id == target_id:
                continue
            key = (target_id, athlete.id)
            bounds = self._diff_bounds.get(key)
            if bounds is None:
                diff = athlete.result_expression() - target_expr
                min_result = self.system.extreme(diff, "min")
                max_result = self.system.extreme(diff, "max")
                bounds = (
                    None if min_result.status == "unbounded" else min_result.value,
                    None if max_result.status == "unbounded" else max_result.value,
                )
                self._diff_bounds[key] = bounds
            rows.append(
                (athlete.id, athlete.session_id,
                 athlete.result_expression() - target_expr, *bounds)
            )
        return rows

    def _search(
        self, withdrawn: frozenset[str], target_id: str, mode: str
    ) -> dict[int, int] | None:
        search = _QualificationSearch(
            self.system,
            self.snapshot,
            withdrawn,
            target_id,
            mode,
            self._others_with_bounds(target_id),
            node_limit=self.node_limit,
        )
        return search.run()

    def possibly_out_witness(
        self, withdrawn: frozenset[str], target_id: str
    ) -> dict[int, int] | None:
        return self._search(withdrawn, target_id, "out")

    def possibly_in_witness(
        self, withdrawn: frozenset[str], target_id: str
    ) -> dict[int, int] | None:
        return self._search(withdrawn, target_id, "in")

    def definitely_in(self, withdrawn: frozenset[str], target_id: str) -> bool:
        """Whether the target qualifies under every interpretation."""
        return self.possibly_out_witness(withdrawn, target_id) is None

    def example(
        self,
        withdrawn: frozenset[str],
        target_id: str,
        kind: str,
        offsets: Mapping[int, int],
    ) -> dict[str, Any]:
        """Build the qualified-roster example for one witness offset vector."""
        if kind == "in":
            # Friendly tie order: the target wins every tie.
            tie_key = lambda a: (0 if a.id == target_id else 1, a.id)  # noqa: E731
            tie_label = "target_first"
        else:
            # Hostile tie order: the target loses every tie.
            tie_key = lambda a: (1 if a.id == target_id else 0, a.id)  # noqa: E731
            tie_label = "target_last"
        roster = simulate_roster(self.snapshot, withdrawn, offsets, tie_key)
        qualified_ids = {entry["athlete_id"] for entry in roster}
        if kind == "in" and target_id not in qualified_ids:
            raise CheckinSolverLimit(
                "internal inconsistency: in-witness does not qualify the target",
                details={"target_id": target_id},
            )
        if kind == "out" and target_id in qualified_ids:
            raise CheckinSolverLimit(
                "internal inconsistency: out-witness still qualifies the target",
                details={"target_id": target_id},
            )
        return {
            "offsets": {str(g): int(v) for g, v in sorted(offsets.items())},
            "tie_break": tie_label,
            "qualified": roster,
        }

    def classify_athlete(
        self, withdrawn: frozenset[str], target_id: str
    ) -> dict[str, Any]:
        """Full status for one non-withdrawn athlete, with examples."""
        in_witness = self.possibly_in_witness(withdrawn, target_id)
        out_witness = self.possibly_out_witness(withdrawn, target_id)
        if out_witness is None:
            status = STATUS_DEFINITELY_IN
        elif in_witness is None:
            status = STATUS_NEVER_IN
        else:
            status = STATUS_POSSIBLY_IN
        result: dict[str, Any] = {"status": status}
        if status == STATUS_POSSIBLY_IN:
            result["examples"] = {
                "in": self.example(withdrawn, target_id, "in", in_witness),
                "out": self.example(withdrawn, target_id, "out", out_witness),
            }
        return result

    def classify_all(self, withdrawn: frozenset[str]) -> dict[str, dict[str, Any]]:
        return {
            athlete.id: self.classify_athlete(withdrawn, athlete.id)
            for athlete in self.snapshot.athletes
            if athlete.id not in withdrawn
        }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def _non_negative_int(value: Any, name: str) -> int:
    try:
        number = _as_int(value, name)
    except ValueError as exc:
        raise InvalidSlots(str(exc), details={"field": name, "value": value})
    if number < 0:
        raise InvalidSlots(
            f"{name} must be a non-negative integer, got {number}",
            details={"field": name, "value": number},
        )
    return number


class CheckinService:
    """Finals check-in rounds on top of the shared ``timing.db`` state."""

    def __init__(self, root: str | Path, scope_id: str = "default") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.default_scope = scope_id
        self.store = TimingStore(self.root / "timing.db")

    # ------------------------------------------------------------------
    # Loading helpers
    # ------------------------------------------------------------------

    def _snapshot(self, round_row: Mapping[str, Any], conn=None) -> RoundSnapshot:
        round_id = round_row["round_id"]
        sessions = tuple(
            RoundSession(
                id=row["session_id"],
                direct_slots=int(row["direct_slots"]),
                name=row.get("name"),
            )
            for row in self.store.list_checkin_sessions(round_id, conn)
        )
        athletes = tuple(
            RoundAthlete(
                id=row["athlete_id"],
                session_id=row["session_id"],
                name=row.get("name"),
                start_gate=int(row["start_gate"]),
                start_time=int(row["start_time"]),
                finish_gate=int(row["finish_gate"]),
                finish_time=int(row["finish_time"]),
            )
            for row in self.store.list_checkin_athletes(round_id, conn)
        )
        return RoundSnapshot(
            round_id=round_id,
            scope_id=round_row["scope_id"],
            name=round_row.get("name"),
            sessions=sessions,
            athletes=athletes,
            replacement_slots=int(round_row["replacement_slots"]),
            calibration_version=int(round_row["calibration_version"]),
            opened_calibration_version=int(round_row["opened_calibration_version"]),
        )

    def _load_round(self, round_id: str, conn=None) -> tuple[dict[str, Any], RoundSnapshot]:
        row = self.store.get_checkin_round(round_id, conn)
        if row is None:
            raise RoundNotFound(
                f"unknown check-in round: {round_id}",
                details={"round_id": round_id},
            )
        return row, self._snapshot(row, conn)

    def _version_or_raise(self, scope_id: str, version_number: int):
        version = self.store.get_version(version_number, scope_id)
        if version is None:
            raise CalibrationVersionNotFound(
                f"calibration version v{version_number} is not saved in scope "
                f"{scope_id!r}",
                details={"scope_id": scope_id, "calibration_version": version_number},
            )
        return version

    @staticmethod
    def _engine_or_raise(snapshot: RoundSnapshot, calibrations) -> QualificationEngine:
        engine = QualificationEngine(snapshot, calibrations)
        if not engine.feasible:
            raise ContradictoryCalibration(
                "the selected calibration version is contradictory: its active "
                "constraints form a negative cycle, so no integer gate offsets "
                "satisfy it",
                details=engine.contradiction_details(),
            )
        return engine

    def _engine_for_version(self, snapshot: RoundSnapshot, version_number: int):
        version = self._version_or_raise(snapshot.scope_id, version_number)
        return self._engine_or_raise(snapshot, version.active_calibrations), version

    # ------------------------------------------------------------------
    # Open a round
    # ------------------------------------------------------------------

    def open_round(
        self,
        data: Mapping[str, Any] | None = None,
        *,
        scope_id: str | None = None,
        round_id: str | None = None,
        name: str | None = None,
        calibration_version: Any = None,
        replacement_slots: Any = None,
        sessions: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = dict(data or {})
        scope = scope_id or payload.get("scope_id") or self.default_scope
        round_id = round_id or payload.get("round_id") or payload.get("id")
        name = name if name is not None else payload.get("name")
        if calibration_version is None:
            calibration_version = payload.get("calibration_version", payload.get("version"))
        if replacement_slots is None:
            replacement_slots = payload.get(
                "replacement_slots", payload.get("replacement"))
        if sessions is None:
            sessions = payload.get("sessions")

        if calibration_version is None:
            raise InvalidSlots(
                "open requires a saved calibration version",
                details={"field": "calibration_version"},
            )
        version_number = _non_negative_int(calibration_version, "calibration_version")
        if replacement_slots is None:
            raise InvalidSlots(
                "open requires the shared replacement slot count",
                details={"field": "replacement_slots"},
            )
        replacement = _non_negative_int(replacement_slots, "replacement_slots")
        if not sessions:
            raise InvalidSlots(
                "open requires at least one preliminary session",
                details={"field": "sessions"},
            )

        # Normalize and validate the session slot list.
        normalized_sessions: list[dict[str, Any]] = []
        seen_sessions: set[str] = set()
        for item in sessions:
            if not isinstance(item, Mapping):
                raise InvalidSlots(
                    f"session spec must be an object, got {item!r}",
                    details={"field": "sessions"},
                )
            sid = (
                item.get("session_id")
                or item.get("id")
                or item.get("race_id")
                or item.get("race")
            )
            if sid is None or not str(sid).strip():
                raise InvalidSlots(
                    "session spec missing session_id",
                    details={"field": "sessions"},
                )
            sid = str(sid)
            if sid in seen_sessions:
                raise DuplicateSessionId(
                    f"session {sid!r} listed twice in one check-in round",
                    details={"session_id": sid},
                )
            seen_sessions.add(sid)
            raw_slots = item.get(
                "direct_slots", item.get("direct", item.get("slots")))
            if raw_slots is None:
                raise InvalidSlots(
                    f"session {sid!r} missing direct_slots",
                    details={"session_id": sid},
                )
            normalized_sessions.append(
                {
                    "session_id": sid,
                    "direct_slots": _non_negative_int(
                        raw_slots, f"session {sid} direct_slots"),
                }
            )

        version = self._version_or_raise(scope, version_number)

        # Snapshot the preliminary races (the round's 底稿).
        athletes: list[dict[str, Any]] = []
        seen_athletes: set[str] = set()
        session_names: dict[str, str | None] = {}
        for spec in normalized_sessions:
            sid = spec["session_id"]
            race = self.store.get_race(sid, scope)
            if race is None:
                raise CheckinSessionNotFound(
                    f"preliminary session {sid!r} is not entered in calibration "
                    f"scope {scope!r}",
                    details={"scope_id": scope, "session_id": sid},
                )
            session_names[sid] = race.name
            for athlete in race.athletes:
                if athlete.id in seen_athletes:
                    raise DuplicateAthleteId(
                        f"athlete id {athlete.id!r} appears in more than one "
                        f"session of the round; ids must be unique per round",
                        details={"athlete_id": athlete.id, "session_id": sid},
                    )
                seen_athletes.add(athlete.id)
                athletes.append(
                    {
                        "athlete_id": athlete.id,
                        "session_id": sid,
                        "name": athlete.name,
                        "start_gate": athlete.start.gate,
                        "start_time": athlete.start.time,
                        "finish_gate": athlete.finish.gate,
                        "finish_time": athlete.finish.time,
                    }
                )
        if len(athletes) > MAX_ATHLETES_PER_ROUND:
            raise TooManyAthletes(
                f"round covers {len(athletes)} athletes; limit is "
                f"{MAX_ATHLETES_PER_ROUND}",
                details={
                    "limit": MAX_ATHLETES_PER_ROUND,
                    "actual": len(athletes),
                },
            )

        for spec in normalized_sessions:
            spec["name"] = session_names.get(spec["session_id"])

        if round_id is None:
            sequence = self.store.next_sequence("checkin-round-id")
            round_id = f"ROUND-{sequence:06d}"
        round_id = str(round_id)
        if self.store.get_checkin_round(round_id) is not None:
            raise RoundExists(
                f"check-in round {round_id!r} already exists",
                details={"round_id": round_id},
            )

        snapshot = RoundSnapshot(
            round_id=round_id,
            scope_id=scope,
            name=None if name is None else str(name),
            sessions=tuple(
                RoundSession(
                    id=spec["session_id"],
                    direct_slots=spec["direct_slots"],
                    name=spec.get("name"),
                )
                for spec in normalized_sessions
            ),
            athletes=tuple(
                RoundAthlete(
                    id=row["athlete_id"],
                    session_id=row["session_id"],
                    name=row.get("name"),
                    start_gate=row["start_gate"],
                    start_time=row["start_time"],
                    finish_gate=row["finish_gate"],
                    finish_time=row["finish_time"],
                )
                for row in athletes
            ),
            replacement_slots=replacement,
            calibration_version=version_number,
            opened_calibration_version=version_number,
        )
        # Opening rejects a contradictory calibration version.
        self._engine_or_raise(snapshot, version.active_calibrations)

        with self.store.immediate() as connection:
            # Re-check inside the serialized transaction: a concurrent open
            # with the same id must not produce a duplicate round.
            if self.store.get_checkin_round(round_id, connection) is not None:
                raise RoundExists(
                    f"check-in round {round_id!r} already exists",
                    details={"round_id": round_id},
                )
            self.store.insert_checkin_round(
                connection,
                round_id=round_id,
                scope_id=scope,
                name=snapshot.name,
                calibration_version=version_number,
                replacement_slots=replacement,
                sessions=normalized_sessions,
                athletes=athletes,
            )
        return {
            "status": "opened",
            "round_id": round_id,
            "scope_id": scope,
            "name": snapshot.name,
            "calibration_version": version_number,
            "replacement_slots": replacement,
            "sessions": [dict(spec) for spec in normalized_sessions],
            "athlete_count": len(athletes),
            "max_athletes": MAX_ATHLETES_PER_ROUND,
        }

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def list_rounds(self, scope_id: str | None = None) -> list[dict[str, Any]]:
        rounds = []
        for row in self.store.list_checkin_rounds(scope_id):
            snapshot = self._snapshot(row)
            arrivals = self.store.list_checkin_arrivals(snapshot.round_id)
            withdrawals = self.store.list_checkin_withdrawals(snapshot.round_id)
            rounds.append(
                {
                    "round_id": snapshot.round_id,
                    "scope_id": snapshot.scope_id,
                    "name": snapshot.name,
                    "calibration_version": snapshot.calibration_version,
                    "opened_calibration_version": snapshot.opened_calibration_version,
                    "replacement_slots": snapshot.replacement_slots,
                    "session_count": len(snapshot.sessions),
                    "athlete_count": len(snapshot.athletes),
                    "arrival_count": len(arrivals),
                    "withdrawn_count": len(withdrawals),
                    "created_sequence": row["created_sequence"],
                }
            )
        return rounds

    def status(self, round_id: str) -> dict[str, Any]:
        # All mutable round state is read through one connection so the view
        # is consistent even while other operations commit concurrently.
        with self.store.connect() as connection:
            row, snapshot = self._load_round(round_id, connection)
            withdrawals = self.store.list_checkin_withdrawals(round_id, connection)
            arrivals = {
                item["athlete_id"]: item
                for item in self.store.list_checkin_arrivals(round_id, connection)
            }
            version_log = self.store.list_checkin_version_log(round_id, connection)
        version = self._version_or_raise(snapshot.scope_id, snapshot.calibration_version)
        engine = self._engine_or_raise(snapshot, version.active_calibrations)
        withdrawn = frozenset(item["athlete_id"] for item in withdrawals)
        classification = engine.classify_all(withdrawn)

        athletes_view: list[dict[str, Any]] = []
        summary: dict[str, list[str]] = {
            STATUS_DEFINITELY_IN: [],
            STATUS_POSSIBLY_IN: [],
            STATUS_NEVER_IN: [],
            STATUS_WITHDRAWN: [],
        }
        for athlete in snapshot.athletes:
            arrival = arrivals.get(athlete.id)
            entry: dict[str, Any] = {
                **athlete.to_dict(),
                "withdrawn": athlete.id in withdrawn,
                "arrival": None
                if arrival is None
                else {
                    "arrival_id": arrival["arrival_id"],
                    "calibration_version": arrival["calibration_version"],
                    "created_sequence": arrival["created_sequence"],
                },
            }
            if athlete.id in withdrawn:
                entry["status"] = STATUS_WITHDRAWN
                entry["status_text"] = STATUS_TEXT[STATUS_WITHDRAWN]
            else:
                result = classification[athlete.id]
                entry["status"] = result["status"]
                entry["status_text"] = STATUS_TEXT[result["status"]]
                if "examples" in result:
                    entry["examples"] = result["examples"]
            summary[entry["status"]].append(athlete.id)
            athletes_view.append(entry)

        return {
            "round_id": snapshot.round_id,
            "scope_id": snapshot.scope_id,
            "name": snapshot.name,
            "calibration_version": snapshot.calibration_version,
            "opened_calibration_version": snapshot.opened_calibration_version,
            "active_calibration_ids": [c.id for c in version.active_calibrations],
            "replacement_slots": snapshot.replacement_slots,
            "sessions": [session.to_dict() for session in snapshot.sessions],
            "athletes": athletes_view,
            "summary": summary,
            "arrivals": [
                {
                    "athlete_id": item["athlete_id"],
                    "arrival_id": item["arrival_id"],
                    "calibration_version": item["calibration_version"],
                    "withdrawn": item["athlete_id"] in withdrawn,
                }
                for item in sorted(
                    arrivals.values(), key=lambda item: item["created_sequence"]
                )
            ],
            "version_log": version_log,
        }

    # ------------------------------------------------------------------
    # Confirm arrival
    # ------------------------------------------------------------------

    def confirm(self, round_id: str, athlete_id: str) -> dict[str, Any]:
        with self.store.immediate() as connection:
            row, snapshot = self._load_round(round_id, connection)
            if snapshot.athlete(athlete_id) is None:
                raise AthleteNotFound(
                    f"athlete {athlete_id!r} is not part of round {round_id}",
                    details={"round_id": round_id, "athlete_id": athlete_id},
                )
            existing = self.store.get_checkin_arrival(round_id, athlete_id, connection)
            if existing is not None:
                # Idempotent: a repeated confirmation never creates a second
                # arrival record; the original one is returned.
                return {
                    "status": "already_confirmed",
                    "replayed": True,
                    "round_id": round_id,
                    "athlete_id": athlete_id,
                    "arrival": {
                        "arrival_id": existing["arrival_id"],
                        "calibration_version": existing["calibration_version"],
                        "created_sequence": existing["created_sequence"],
                    },
                }
            if self.store.get_checkin_withdrawal(round_id, athlete_id, connection):
                raise AthleteWithdrawn(
                    f"athlete {athlete_id} has withdrawn from round {round_id}; "
                    "a withdrawn athlete cannot be confirmed present",
                    details={"round_id": round_id, "athlete_id": athlete_id},
                )

            version = self._version_or_raise(
                snapshot.scope_id, snapshot.calibration_version)
            engine = self._engine_or_raise(snapshot, version.active_calibrations)
            withdrawn = frozenset(
                item["athlete_id"]
                for item in self.store.list_checkin_withdrawals(round_id, connection)
            )
            out_witness = engine.possibly_out_witness(withdrawn, athlete_id)
            if out_witness is not None:
                status = (
                    STATUS_POSSIBLY_IN
                    if engine.possibly_in_witness(withdrawn, athlete_id) is not None
                    else STATUS_NEVER_IN
                )
                raise NotGuaranteedIn(
                    f"athlete {athlete_id} is not guaranteed a finals slot under "
                    f"calibration v{snapshot.calibration_version} "
                    f"({STATUS_TEXT[status]}); only athletes who qualify under "
                    "every interpretation may be confirmed present",
                    details={
                        "round_id": round_id,
                        "athlete_id": athlete_id,
                        "status": status,
                        "calibration_version": snapshot.calibration_version,
                        "counterexample": engine.example(
                            withdrawn, athlete_id, "out", out_witness),
                    },
                )

            sequence = self.store.next_sequence_conn(
                connection, f"checkin-arrival:{round_id}")
            arrival_id = f"ARR-{sequence:06d}"
            self.store.insert_checkin_arrival(
                connection,
                round_id=round_id,
                athlete_id=athlete_id,
                arrival_id=arrival_id,
                calibration_version=snapshot.calibration_version,
                sequence=sequence,
            )
        return {
            "status": "confirmed",
            "replayed": False,
            "round_id": round_id,
            "athlete_id": athlete_id,
            "arrival": {
                "arrival_id": arrival_id,
                "calibration_version": snapshot.calibration_version,
                "created_sequence": sequence,
            },
        }

    # ------------------------------------------------------------------
    # Withdraw
    # ------------------------------------------------------------------

    def withdraw(self, round_id: str, athlete_id: str) -> dict[str, Any]:
        with self.store.immediate() as connection:
            row, snapshot = self._load_round(round_id, connection)
            if snapshot.athlete(athlete_id) is None:
                raise AthleteNotFound(
                    f"athlete {athlete_id!r} is not part of round {round_id}",
                    details={"round_id": round_id, "athlete_id": athlete_id},
                )
            existing = self.store.get_checkin_withdrawal(round_id, athlete_id, connection)
            if existing is not None:
                return {
                    "status": "already_withdrawn",
                    "replayed": True,
                    "round_id": round_id,
                    "athlete_id": athlete_id,
                    "withdrawn_sequence": existing["created_sequence"],
                }
            arrival = self.store.get_checkin_arrival(round_id, athlete_id, connection)
            sequence = self.store.insert_checkin_withdrawal(
                connection, round_id=round_id, athlete_id=athlete_id
            )
            # Schedule protection: the withdrawal is visible inside this
            # transaction; if it would create a same-coach clash in the
            # published slots, raise and roll the withdrawal back.
            guard_published_schedule(self.store, round_id, connection)
        return {
            "status": "withdrawn",
            "replayed": False,
            "round_id": round_id,
            "athlete_id": athlete_id,
            "withdrawn_sequence": sequence,
            # The slot is released for the rankings, but the arrival record
            # itself is kept and stays queryable.
            "released_arrival": None
            if arrival is None
            else {
                "arrival_id": arrival["arrival_id"],
                "calibration_version": arrival["calibration_version"],
            },
        }

    # ------------------------------------------------------------------
    # Activate another saved calibration version
    # ------------------------------------------------------------------

    def activate(self, round_id: str, calibration_version: Any) -> dict[str, Any]:
        version_number = _non_negative_int(calibration_version, "calibration_version")
        with self.store.immediate() as connection:
            row, snapshot = self._load_round(round_id, connection)
            version = self._version_or_raise(snapshot.scope_id, version_number)
            # Activating rejects a contradictory calibration version.
            engine = self._engine_or_raise(snapshot, version.active_calibrations)

            if version_number == snapshot.calibration_version:
                return {
                    "status": "already_active",
                    "replayed": True,
                    "round_id": round_id,
                    "calibration_version": version_number,
                }

            withdrawn = frozenset(
                item["athlete_id"]
                for item in self.store.list_checkin_withdrawals(round_id, connection)
            )
            arrivals = self.store.list_checkin_arrivals(round_id, connection)
            affected: list[dict[str, Any]] = []
            for item in arrivals:
                athlete_id = item["athlete_id"]
                if athlete_id in withdrawn:
                    continue  # withdrawn arrivals released their slots already
                out_witness = engine.possibly_out_witness(withdrawn, athlete_id)
                if out_witness is not None:
                    affected.append(
                        {
                            "athlete_id": athlete_id,
                            "arrival_id": item["arrival_id"],
                            "counterexample": engine.example(
                                withdrawn, athlete_id, "out", out_witness),
                        }
                    )
            if affected:
                raise VersionSwitchBlocked(
                    f"activating calibration v{version_number} would no longer "
                    f"guarantee a finals slot for {len(affected)} confirmed "
                    "arrival(s); the switch is rejected and the original "
                    f"version v{snapshot.calibration_version} is kept",
                    details={
                        "round_id": round_id,
                        "kept_calibration_version": snapshot.calibration_version,
                        "rejected_calibration_version": version_number,
                        "affected_athletes": affected,
                    },
                )

            # Schedule protection against the *prospective* calibration version:
            # if the switch would make the published slots coach-conflicting,
            # reject before any version/log write (the tx rolls back nothing
            # was written yet) and keep the current version.
            guard_published_schedule(
                self.store, round_id, connection, version_override=version_number)

            self.store.update_checkin_round_version(
                connection,
                round_id=round_id,
                from_version=snapshot.calibration_version,
                to_version=version_number,
            )
        return {
            "status": "activated",
            "replayed": False,
            "round_id": round_id,
            "from_calibration_version": snapshot.calibration_version,
            "calibration_version": version_number,
            "checked_arrivals": [
                item["athlete_id"]
                for item in arrivals
                if item["athlete_id"] not in withdrawn
            ],
        }
