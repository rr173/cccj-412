"""Exact uncertain-timing leaderboard and persistent medal podium simulation."""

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

__version__ = "1.0.0"

__all__ = [
    "Affine",
    "Athlete",
    "Calibration",
    "CalibrationVersion",
    "FileQueue",
    "MedalRequestSubmission",
    "Photo",
    "PodiumReceiver",
    "Race",
    "RaceReport",
    "TimingService",
    "build_calibration_system",
    "evaluate_race",
    "result_expression",
]
