"""Exact integer/rational solving for the small difference-constraint systems.

The calibration rules are difference constraints with integer endpoints.  The
LP relaxation has a totally unimodular constraint matrix, so a finite LP
optimum is attained at an integer offset vector.  Equality-with-tie is checked
with an exact branch-and-bound ILP feasibility solver backed by a rational
two-phase simplex implementation.  No third-party packages are required.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Mapping, Sequence

from .model import Affine, Calibration, GATE_ONE


class SolverLimit(RuntimeError):
    """Raised when an internal exact search exceeds its conservative node bound."""


@dataclass(frozen=True)
class LinCon:
    """An inequality ``sum(coeffs[i] * x[i]) <= rhs``."""

    coeffs: Mapping[int, int]
    rhs: int

    def as_tuple(self) -> tuple[tuple[int, int], ...]:
        return tuple(sorted((int(i), int(c)) for i, c in self.coeffs.items() if c))


@dataclass
class LPResult:
    status: str  # "optimal", "infeasible", "unbounded"
    value: Fraction | None = None
    values: list[Fraction] = field(default_factory=list)


def _pivot(tableau: list[list[Fraction]], row: int, col: int, basis: list[int]) -> None:
    pivot_value = tableau[row][col]
    if pivot_value == 0:
        raise ValueError("cannot pivot on zero")
    tableau[row] = [value / pivot_value for value in tableau[row]]
    for r in range(len(tableau)):
        if r == row:
            continue
        factor = tableau[r][col]
        if factor != 0:
            tableau[r] = [a - factor * b for a, b in zip(tableau[r], tableau[row])]
    basis[row] = col


def _optimize(
    tableau: list[list[Fraction]],
    objective_row: int,
    basis: list[int],
    candidate_cols: range | list[int],
) -> str:
    """Run maximization with Bland's rule.  Tableau last column is RHS."""
    while True:
        entering: int | None = None
        for col in candidate_cols:
            if tableau[objective_row][col] < 0:
                entering = col
                break
        if entering is None:
            return "optimal"

        pivot_row: int | None = None
        best_ratio: Fraction | None = None
        for row in range(len(basis)):
            coefficient = tableau[row][entering]
            if coefficient <= 0:
                continue
            ratio = tableau[row][-1] / coefficient
            if (
                best_ratio is None
                or ratio < best_ratio
                or (ratio == best_ratio and (pivot_row is None or row < pivot_row))
            ):
                best_ratio = ratio
                pivot_row = row
        if pivot_row is None:
            return "unbounded"
        _pivot(tableau, pivot_row, entering, basis)


def solve_lp(
    n_variables: int,
    objective: Sequence[int],
    constraints: Sequence[LinCon],
    sense: str = "max",
) -> LPResult:
    """Solve a linear program over free integer-indexed variables.

    Variables are free (they may be negative); each is split as ``p - q`` with
    ``p, q >= 0``.  All arithmetic is :class:`Fraction`.
    """
    if sense not in ("max", "min"):
        raise ValueError("sense must be 'max' or 'min'")
    n = int(n_variables)
    m = len(constraints)
    objective_coeff = [int(objective[i]) if i < len(objective) else 0 for i in range(n)]
    if sense == "min":
        objective_coeff = [-c for c in objective_coeff]

    # Columns: n positive parts, n negative parts, m slacks, m artificials, RHS.
    real_cols = 2 * n + m
    artificial_start = real_cols
    total_cols = real_cols + m + 1
    rhs_col = total_cols - 1

    tableau: list[list[Fraction]] = [
        [Fraction(0) for _ in range(total_cols)] for _ in range(m + 1)
    ]

    for i, constraint in enumerate(constraints):
        row = tableau[i]
        for var, coefficient in constraint.coeffs.items():
            if not 0 <= var < n:
                raise ValueError(f"constraint references unknown variable {var}")
            coefficient = int(coefficient)
            row[2 * var] += Fraction(coefficient)
            row[2 * var + 1] -= Fraction(coefficient)
        row[2 * n + i] = Fraction(1)  # slack
        row[rhs_col] = Fraction(constraint.rhs)

        # Phase I needs a nonnegative RHS and one artificial per row.
        if row[rhs_col] < 0:
            tableau[i] = [-value for value in row]
        tableau[i][artificial_start + i] = Fraction(1)

    basis = [artificial_start + i for i in range(m)]
    objective_row = m

    if m:
        obj = tableau[objective_row]
        # Maximize -sum(artificial variables).  In z - c*x = 0 form the
        # objective-row coefficient for an artificial with c=-1 is +1.
        for i in range(m):
            obj[artificial_start + i] = Fraction(1)
        for i in range(m):
            factor = obj[basis[i]]
            if factor:
                obj = [a - factor * b for a, b in zip(obj, tableau[i])]
                tableau[objective_row] = obj

        phase1 = _optimize(
            tableau,
            objective_row,
            basis,
            range(artificial_start + m),  # all non-RHS columns
        )
        if phase1 == "unbounded":
            # Phase I objective is bounded above by zero; reaching here means
            # the tableau construction is invalid rather than the LP being free.
            raise SolverLimit("phase I simplex reported unbounded")
        if tableau[objective_row][rhs_col] != 0:
            return LPResult(status="infeasible")

        # Remove basic artificials at zero, pivoting them into real columns.
        kept_rows: list[int] = []
        kept_basis: list[int] = []
        for i in range(m):
            if basis[i] >= artificial_start:
                if tableau[i][rhs_col] != 0:
                    return LPResult(status="infeasible")
                pivot_col = next(
                    (col for col in range(real_cols) if tableau[i][col] != 0),
                    None,
                )
                if pivot_col is None:
                    continue  # Redundant zero row.
                _pivot(tableau, i, pivot_col, basis)
            kept_rows.append(i)
            kept_basis.append(basis[i])

        m2 = len(kept_rows)
        phase2: list[list[Fraction]] = [
            [tableau[i][col] for col in range(real_cols)] + [tableau[i][rhs_col]]
            for i in kept_rows
        ]
        phase2.append([Fraction(0) for _ in range(real_cols + 1)])
        basis2 = kept_basis

        obj2 = phase2[m2]
        for var in range(n):
            c = objective_coeff[var]
            obj2[2 * var] = Fraction(-c)
            obj2[2 * var + 1] = Fraction(c)

        # Make the objective row canonical with respect to the initial basis.
        for i, basic_col in enumerate(basis2):
            factor = obj2[basic_col]
            if factor:
                obj2 = [a - factor * b for a, b in zip(obj2, phase2[i])]
                phase2[m2] = obj2

        status = _optimize(phase2, m2, basis2, range(real_cols))
        if status == "unbounded":
            return LPResult(status="unbounded")
        max_transformed = phase2[m2][-1]
        objective_value = max_transformed if sense == "max" else -max_transformed

        values = [Fraction(0) for _ in range(n)]
        for i, basic_col in enumerate(basis2):
            basic_value = phase2[i][-1]
            if basic_col < 2 * n:
                var = basic_col // 2
                if basic_col % 2 == 0:
                    values[var] += basic_value
                else:
                    values[var] -= basic_value
        return LPResult(status="optimal", value=objective_value, values=values)

    # No constraints: the only feasible point is the split representation at
    # zero; a nonzero objective is unbounded in a free variable.
    if any(objective_coeff):
        return LPResult(status="unbounded")
    return LPResult(status="optimal", value=Fraction(0), values=[Fraction(0) for _ in range(n)])


def integer_feasible(
    n_variables: int,
    constraints: Sequence[LinCon],
    *,
    node_limit: int = 20_000,
) -> tuple[bool, list[int] | None, int]:
    """Exact feasibility for integer variables and linear inequalities.

    Uses branch-and-bound on fractional LP-relaxation solutions.  Returns
    ``(feasible, assignment, nodes_used)``.
    """
    stack: list[list[LinCon]] = [list(constraints)]
    nodes = 0
    while stack:
        current = stack.pop()
        nodes += 1
        if nodes > node_limit:
            raise SolverLimit(f"integer feasibility search exceeded {node_limit} nodes")

        relaxation = solve_lp(n_variables, [0] * n_variables, current, "max")
        if relaxation.status == "infeasible":
            continue
        if relaxation.status == "unbounded":
            # A zero objective should never be unbounded; treat the LP point
            # extraction as unavailable and branch from a zero point?  In
            # practice the zero objective tableau is optimal.
            values = [Fraction(0) for _ in range(n_variables)]
        else:
            values = relaxation.values

        fractional = [i for i, value in enumerate(values) if value.denominator != 1]
        if not fractional:
            assignment = [int(value) for value in values]
            # Defensive exact check; the LP constraints are already satisfied
            # by the returned basic solution, but verify integer domain too.
            if all(_satisfies(assignment, constraint) for constraint in current):
                return True, assignment, nodes
            # Should not happen; branch anyway by treating all as fractional.
            fractional = list(range(n_variables))

        def branch_score(var: int) -> Fraction:
            value = values[var]
            fraction_part = value - math.floor(value)
            return min(fraction_part, 1 - fraction_part)

        chosen = max(fractional, key=lambda var: (branch_score(var), -var))
        value = values[chosen]
        floor_value = math.floor(value)
        ceil_value = floor_value + 1

        lower_branch = current + [LinCon({chosen: -1}, -ceil_value)]  # x >= ceil(v)
        upper_branch = current + [LinCon({chosen: 1}, floor_value)]     # x <= floor(v)
        # Push lower first so the tighter/upper branch is explored first.
        stack.append(lower_branch)
        stack.append(upper_branch)

    return False, None, nodes


def _satisfies(assignment: Sequence[int], constraint: LinCon) -> bool:
    return sum(coef * assignment[var] for var, coef in constraint.coeffs.items()) <= constraint.rhs


@dataclass
class CalibrationSystem:
    gates: tuple[int, ...]
    gate_index: dict[int, int]
    constraints: tuple[LinCon, ...]
    feasible: bool
    unbounded_offsets: bool
    upper_bounds: dict[int, int]
    lower_bounds: dict[int, int]
    conflict_cycle: tuple[tuple[int, int, int, str], ...] = ()
    unbounded_components: tuple[frozenset[int], ...] = ()

    def constraint_for_expression(self, expression: Affine, sign: int = 1) -> LinCon:
        """Return ``sign * expression <= 0`` as a solver constraint."""
        coefficients: dict[int, int] = {}
        for gate, coef in expression.coefficients.items():
            idx = self.gate_index[gate]
            coefficients[idx] = sign * coef
        # sign*(constant + w*x) <= 0  =>  sign*w*x <= -sign*constant
        return LinCon(coefficients, -sign * expression.constant)

    def extreme(self, expression: Affine, sense: str) -> LPResult:
        objective = [0] * len(self.gates)
        for gate, coef in expression.coefficients.items():
            objective[self.gate_index[gate]] = coef
        result = solve_lp(len(self.gates), objective, self.constraints, sense)
        if result.status == "optimal" and result.value is not None:
            # The simplex optimizes only the variable part; restore the constant.
            result.value = result.value + Fraction(expression.constant)
        return result

    def zero_feasible(self, expression: Affine) -> tuple[bool, list[int] | None, int]:
        """Whether an integer offset assignment makes ``expression == 0``."""
        constraints = list(self.constraints)
        # Add tight graph-derived domains where the anchor component is bounded.
        for gate, idx in self.gate_index.items():
            if gate in self.upper_bounds:
                constraints.append(LinCon({idx: 1}, self.upper_bounds[gate]))
                constraints.append(LinCon({idx: -1}, -self.lower_bounds[gate]))
        constraints.append(self.constraint_for_expression(expression, 1))   # expr <= 0
        constraints.append(self.constraint_for_expression(expression, -1))  # -expr <= 0
        return integer_feasible(len(self.gates), constraints)


def _bellman_ford_negative_cycle(
    nodes: Sequence[int],
    edges: Sequence[tuple[int, int, int, str]],
) -> tuple[tuple[int, int, int, str], ...] | None:
    """Detect a negative cycle using an implicit super-source at distance 0."""
    dist = {node: 0 for node in nodes}
    predecessor: dict[int, tuple[int, int, int, str]] = {}
    n = len(nodes)
    for iteration in range(n):
        changed = False
        for source, target, weight, label in edges:
            candidate = dist[source] + weight
            if candidate < dist[target]:
                dist[target] = candidate
                predecessor[target] = (source, target, weight, label)
                changed = True
        if not changed:
            return None
        if iteration == n - 1:
            # Reconstruct one cycle by following predecessors from a relaxed node.
            start = next(target for _, target, _, _ in edges if predecessor.get(target))
            seen: dict[int, int] = {}
            path: list[tuple[int, int, int, str]] = []
            current = start
            while current not in seen:
                seen[current] = len(path)
                edge = predecessor.get(current)
                if edge is None:
                    return tuple(edges[-1:])
                path.append(edge)
                current = edge[0]
            cycle_start = seen[current]
            return tuple(path[cycle_start:])
    return None


def build_calibration_system(
    calibrations: Sequence[Calibration],
    extra_gates: Sequence[int] = (),
) -> CalibrationSystem:
    """Build the exact offset constraint system and its graph properties."""
    gate_set = {GATE_ONE, *extra_gates}
    for calibration in calibrations:
        if calibration.active:
            gate_set.add(calibration.a)
            gate_set.add(calibration.b)
    gates = tuple(sorted(gate_set))
    gate_index = {gate: i for i, gate in enumerate(gates)}

    constraints: list[LinCon] = [
        LinCon({gate_index[GATE_ONE]: 1}, 0),   # offset[1] <= 0
        LinCon({gate_index[GATE_ONE]: -1}, 0),  # offset[1] >= 0
    ]
    graph_edges: list[tuple[int, int, int, str]] = []
    undirected: dict[int, set[int]] = {gate: set() for gate in gates}

    for calibration in calibrations:
        if not calibration.active:
            continue
        a, b = calibration.a, calibration.b
        # offset[b] - offset[a] <= high
        constraints.append(LinCon({gate_index[a]: -1, gate_index[b]: 1}, calibration.high))
        graph_edges.append((a, b, calibration.high, calibration.id))
        # offset[a] - offset[b] <= -low
        constraints.append(LinCon({gate_index[a]: 1, gate_index[b]: -1}, -calibration.low))
        graph_edges.append((b, a, -calibration.low, calibration.id))
        undirected[a].add(b)
        undirected[b].add(a)

    cycle = _bellman_ford_negative_cycle(gates, graph_edges)
    feasible = cycle is None

    # Connected components of the calibration graph.  A component not
    # containing gate 1 has one unrestricted common translation.
    visited: set[int] = set()
    free_components: list[frozenset[int]] = []
    for gate in gates:
        if gate in visited:
            continue
        stack = [gate]
        component: set[int] = set()
        while stack:
            node = stack.pop()
            if node in component:
                continue
            component.add(node)
            visited.add(node)
            stack.extend(undirected[node] - component)
        if GATE_ONE not in component:
            free_components.append(frozenset(component))

    unbounded_offsets = bool(free_components)

    upper_bounds: dict[int, int] = {}
    lower_bounds: dict[int, int] = {}
    if feasible:
        # Tight upper bounds from gate 1 using shortest paths on original edges.
        upper = {gate: None for gate in gates}  # type: ignore[dict-item]
        upper[GATE_ONE] = 0
        for _ in range(len(gates)):
            changed = False
            for source, target, weight, _ in graph_edges:
                if upper[source] is None:
                    continue
                candidate = upper[source] + weight
                if upper[target] is None or candidate < upper[target]:
                    upper[target] = candidate
                    changed = True
            if not changed:
                break
        for gate, value in upper.items():
            if value is not None:
                upper_bounds[gate] = int(value)

        # Lower bounds are -shortest paths from gate 1 on the reversed graph.
        reversed_edges = [(target, source, weight, label) for source, target, weight, label in graph_edges]
        rev_dist = {gate: None for gate in gates}  # type: ignore[dict-item]
        rev_dist[GATE_ONE] = 0
        for _ in range(len(gates)):
            changed = False
            for source, target, weight, _ in reversed_edges:
                if rev_dist[source] is None:
                    continue
                candidate = rev_dist[source] + weight
                if rev_dist[target] is None or candidate < rev_dist[target]:
                    rev_dist[target] = candidate
                    changed = True
            if not changed:
                break
        for gate, value in rev_dist.items():
            if value is not None:
                lower_bounds[gate] = -int(value)

    return CalibrationSystem(
        gates=gates,
        gate_index=gate_index,
        constraints=tuple(constraints),
        feasible=feasible,
        unbounded_offsets=unbounded_offsets,
        upper_bounds=upper_bounds,
        lower_bounds=lower_bounds,
        conflict_cycle=cycle or (),
        unbounded_components=tuple(free_components),
    )
