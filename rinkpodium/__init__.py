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
from .service import MedalRequestSubmission, TimingService
from .solver import CalibrationSystem, build_calibration_system

__version__ = "1.2.0"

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
    "HandedPair",
    "Interpretation",
    "MAX_ATHLETES_PER_ROUND",
    "MAX_ENTRIES_PER_BATCH",
    "MAX_PHOTOS_PER_BATCH",
    "MedalRequestSubmission",
    "Photo",
    "PodiumReceiver",
    "QualificationEngine",
    "Race",
    "RaceReport",
    "RawPhoto",
    "ReceiptNotFound",
    "RoundSnapshot",
    "SessionSpec",
    "TimingService",
    "analyze_batch",
    "build_calibration_system",
    "evaluate_race",
    "result_expression",
]
