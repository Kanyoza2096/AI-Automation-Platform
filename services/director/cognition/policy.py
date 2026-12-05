"""Backward-compatible policy name for the Director cognition engine.

The original Phase 0 slice exposed ``DirectorDecisionPolicy``. The control
plane now lives in ``DirectorCognitionEngine``; this alias keeps existing
imports and tests stable.
"""

from .engine import COGNITION_POLICY_VERSION, DirectorCognitionEngine

DirectorDecisionPolicy = DirectorCognitionEngine

__all__ = [
    "COGNITION_POLICY_VERSION",
    "DirectorDecisionPolicy",
]
