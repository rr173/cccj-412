"""Domain models for the roller-skating timing and podium simulation.

The offset convention used by the core arithmetic is explicit:

    corrected_local_time = local_time + gate_offset[gate]

Thus a calibration ``B 的偏移比 A 大 low..high`` means
``low <= offset[B] - offset[A] <= high`` and gate 1 has offset zero.

All times and offsets are integers.  Negative corrected results are supported
because the specification explicitly allows them for tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

GATE_ONE = 1


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer: {value!r}") from exc
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError(f"{name} must be an integer, got {value!r}")


@dataclass(frozen=True)
class Photo:
    """One matched start/finish photograph."""

    gate: int
    time: int

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Photo":
        return cls(gate=_as_int(data.get("gate"), "photo.gate"),
                   time=_as_int(data.get("time"), "photo.time"))

    def to_dict(self) -> dict[str, int]:
        return {"gate": self.gate, "time": self.time}


@dataclass(frozen=True)
class Athlete:
    id: str
    start: Photo
    finish: Photo
    name: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Athlete":
        def photo(role: str) -> Photo:
            nested = data.get(role)
            if isinstance(nested, Mapping):
                return Photo.from_dict(nested)
            gate = data.get(f"{role}_gate", data.get(f"{role.capitalize()}Gate"))
            time = data.get(f"{role}_time", data.get(f"{role.capitalize()}Time"))
            if gate is None or time is None:
                raise ValueError(f"athlete {data.get('id')} missing {role} photo")
            return Photo(gate=_as_int(gate, f"{role}_gate"), time=_as_int(time, f"{role}_time"))

        return cls(
            id=str(data["id"]),
            start=photo("start"),
            finish=photo("finish"),
            name=None if data.get("name") is None else str(data["name"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "start": self.start.to_dict(),
            "finish": self.finish.to_dict(),
        }


@dataclass(frozen=True)
class Race:
    id: str
    athletes: tuple[Athlete, ...]
    name: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Race":
        athletes = tuple(Athlete.from_dict(item) for item in data.get("athletes", ()))
        if not athletes:
            raise ValueError("race must contain at least one athlete")
        ids = [a.id for a in athletes]
        if len(set(ids)) != len(ids):
            raise ValueError("athlete ids must be unique within a race")
        return cls(id=str(data["id"]), athletes=athletes,
                   name=None if data.get("name") is None else str(data["name"]))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "athletes": [a.to_dict() for a in self.athletes],
        }

    def gates(self) -> tuple[int, ...]:
        gates: set[int] = set()
        for athlete in self.athletes:
            gates.add(athlete.start.gate)
            gates.add(athlete.finish.gate)
        return tuple(sorted(gates))


@dataclass(frozen=True)
class Calibration:
    """A revocable interval constraint on two gate offsets.

    The constraint is ``low <= offset[b] - offset[a] <= high``.
    """

    id: str
    a: int
    b: int
    low: int
    high: int
    active: bool = True
    sequence: int = 0
    note: str | None = None

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("calibration id is required")
        if self.a == self.b:
            raise ValueError("calibration references two different gates")
        if self.low > self.high:
            raise ValueError(f"calibration {self.id}: low {self.low} > high {self.high}")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Calibration":
        return cls(
            id=str(data["id"]),
            a=_as_int(data.get("a", data.get("source_gate")), "calibration.a"),
            b=_as_int(data.get("b", data.get("target_gate")), "calibration.b"),
            low=_as_int(data.get("low", data.get("min")), "calibration.low"),
            high=_as_int(data.get("high", data.get("max")), "calibration.high"),
            active=bool(data.get("active", True)),
            sequence=_as_int(data.get("sequence", 0), "calibration.sequence"),
            note=data.get("note"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "a": self.a,
            "b": self.b,
            "low": self.low,
            "high": self.high,
            "active": self.active,
            "sequence": self.sequence,
            "note": self.note,
        }


@dataclass(frozen=True)
class CalibrationVersion:
    version: int
    calibrations: tuple[Calibration, ...]
    created_sequence: int = 0

    @property
    def active_calibrations(self) -> tuple[Calibration, ...]:
        return tuple(c for c in self.calibrations if c.active)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "created_sequence": self.created_sequence,
            "calibrations": [c.to_dict() for c in self.calibrations],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CalibrationVersion":
        return cls(
            version=int(data["version"]),
            calibrations=tuple(Calibration.from_dict(c) for c in data.get("calibrations", ())),
            created_sequence=int(data.get("created_sequence", 0)),
        )


@dataclass(frozen=True)
class Affine:
    """An integer affine expression ``constant + sum(coeff[g] * offset[g])``."""

    constant: int = 0
    coefficients: Mapping[int, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Normalize and drop zero coefficients while preserving a frozen hashable shape.
        normalized = {int(g): int(c) for g, c in self.coefficients.items() if c != 0}
        object.__setattr__(self, "coefficients", dict(sorted(normalized.items())))
        object.__setattr__(self, "constant", int(self.constant))

    def __sub__(self, other: "Affine") -> "Affine":
        coeffs = dict(self.coefficients)
        for gate, coef in other.coefficients.items():
            coeffs[gate] = coeffs.get(gate, 0) - coef
        return Affine(self.constant - other.constant, coeffs)

    def __neg__(self) -> "Affine":
        return Affine(-self.constant, {gate: -coef for gate, coef in self.coefficients.items()})

    def evaluate(self, offsets: Mapping[int, int]) -> int:
        return self.constant + sum(coef * int(offsets[gate]) for gate, coef in self.coefficients.items())

    def to_dict(self) -> dict[str, Any]:
        return {
            "constant": self.constant,
            "coefficients": {str(gate): coef for gate, coef in self.coefficients.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Affine":
        raw = data.get("coefficients", {})
        return cls(
            constant=int(data.get("constant", 0)),
            coefficients={int(g): int(c) for g, c in raw.items()},
        )

    def symbol(self, variable_name: str = "delta") -> str:
        parts: list[str] = []
        if self.constant or not self.coefficients:
            parts.append(str(self.constant))
        for gate, coef in self.coefficients.items():
            term = f"gate{gate}.offset" if gate != 1 else "offset_1"
            if coef == 1:
                parts.append(term)
            elif coef == -1:
                parts.append(f"-{term}")
            else:
                parts.append(f"{coef}*{term}")
        if not parts:
            return "0"
        text = " + ".join(parts)
        return text.replace(" + -", " - ")


def result_expression(athlete: Athlete, correction_sign: int = 1) -> Affine:
    """Return corrected result as an affine function of gate offsets.

    ``correction_sign=1`` means corrected time = local time + offset.
    ``correction_sign=-1`` means corrected time = local time - offset (clock error).
    """
    if correction_sign not in (1, -1):
        raise ValueError("correction_sign must be 1 or -1")
    base = athlete.finish.time - athlete.start.time
    coefficients: dict[int, int] = {}
    # corrected = local + sign * offset
    # result = finish_local - start_local + sign*(offset[finish_gate] - offset[start_gate])
    coefficients[athlete.start.gate] = -correction_sign
    coefficients[athlete.finish.gate] = coefficients.get(athlete.finish.gate, 0) + correction_sign
    # Gate 1 is the fixed zero-offset reference, so its coefficient never affects
    # the evaluated expression and is omitted from the symbolic representation.
    coefficients.pop(GATE_ONE, None)
    return Affine(base, coefficients)


def calibration_to_dict_list(calibrations: Iterable[Calibration]) -> list[dict[str, Any]]:
    return [c.to_dict() for c in calibrations]
