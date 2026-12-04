"""Exact uncertain-timing leaderboard, persistent podium, and batch photo
attribution handover for roller-skating timing."""

from .attribution import (
    MAX_ENTRIES_PER_BATCH,
    MAX_PHOTOS_PER_BATCH,
    AttributionError,
    BatchRegistration,
    BatchState,
    Confirmation,
    EntryRecord,
    HandedPair,
    Interpretation,
    RawPhoto,
    SessionSpec,
    analyze_batch,
)
from .checkin import (
    MAX_ATHLETES_PER_ROUND,
    CheckinService,
    QualificationEngine,
    RoundSnapshot,
)
from .handover import AttributionService, ReceiptNotFound
from .leaderboard import RaceReport, evaluate_race
from .model import (
    Affine,
    Athlete,
    Calibration,
    CalibrationVersion,
    Photo,
    Race,
    result_expression,
)
from .podium import PodiumReceiver
from .queue import FileQueue
from .schedule import (
    MAX_CANDIDATES_PER_FINAL,
    MAX_FINALS,
    MAX_SEATS,
    FinalSpec,
    ScheduleArrangement,
    ScheduleCoachConflict,
    ScheduleService,
    SlotChoice,
    configured_seats,
    fill_seats,
    normalize_arrangement,
    pair_risk_witness,
    solve_plan,
)
from .service import MedalRequestSubmission, TimingService
from .solver import CalibrationSystem, build_calibration_system

__version__ = "1.3.0"

__all__ = [
    "Affine",
    "Athlete",
    "AttributionError",
    "AttributionService",
    "BatchRegistration",
    "BatchState",
    "Calibration",
    "CalibrationVersion",
    "CheckinService",
    "Confirmation",
    "EntryRecord",
    "FileQueue",
    "FinalSpec",
    "HandedPair",
    "Interpretation",
    "MAX_ATHLETES_PER_ROUND",
    "MAX_CANDIDATES_PER_FINAL",
    "MAX_ENTRIES_PER_BATCH",
    "MAX_FINALS",
    "MAX_PHOTOS_PER_BATCH",
    "MAX_SEATS",
    "MedalRequestSubmission",
    "Photo",
    "PodiumReceiver",
    "QualificationEngine",
    "Race",
    "RaceReport",
    "RawPhoto",
    "ReceiptNotFound",
    "RoundSnapshot",
    "ScheduleArrangement",
    "ScheduleCoachConflict",
    "ScheduleService",
    "SessionSpec",
    "SlotChoice",
    "TimingService",
    "analyze_batch",
    "build_calibration_system",
    "configured_seats",
    "evaluate_race",
    "fill_seats",
    "normalize_arrangement",
    "pair_risk_witness",
    "result_expression",
    "solve_plan",
]
