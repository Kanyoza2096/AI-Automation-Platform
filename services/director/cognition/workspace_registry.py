"""Process-local registry for explicitly workspace-bound Director cognition engines.

The registry is an isolated runtime primitive. It does not discover workspaces,
authenticate callers, restore durable memory, schedule cycles, or dispatch work.
Callers must pass a workspace ID obtained from an authenticated workspace context.
"""

from __future__ import annotations

from threading import RLock
from typing import Callable, Dict, Optional

from services.director.cognition.engine import DirectorCognitionEngine


_RESERVED_WORKSPACE_IDS = {"platform", "unbound", "legacy_unclassified"}


class WorkspaceCognitionRegistry:
    """Own one cognition engine per concrete workspace, with bounded capacity."""

    def __init__(
        self,
        *,
        engine_factory: Optional[Callable[..., DirectorCognitionEngine]] = None,
        max_engines: int = 64,
    ) -> None:
        if isinstance(max_engines, bool) or int(max_engines) < 1:
            raise ValueError("max_engines must be a positive integer")
        self._engine_factory = engine_factory or DirectorCognitionEngine
        self._max_engines = int(max_engines)
        self._engines: Dict[str, DirectorCognitionEngine] = {}
        self._lock = RLock()

    @staticmethod
    def _normalize_workspace_id(workspace_id: str) -> str:
        normalized = str(workspace_id or "").strip()
        if not normalized or normalized.lower() in _RESERVED_WORKSPACE_IDS:
            raise ValueError("a concrete authenticated workspace_id is required")
        return normalized

    def get(self, workspace_id: str) -> Optional[DirectorCognitionEngine]:
        normalized = self._normalize_workspace_id(workspace_id)
        with self._lock:
            return self._engines.get(normalized)

    def get_or_create(
        self,
        workspace_id: str,
        *,
        mode: str = "shadow",
    ) -> DirectorCognitionEngine:
        normalized = self._normalize_workspace_id(workspace_id)
        with self._lock:
            existing = self._engines.get(normalized)
            if existing is not None:
                return existing
            if len(self._engines) >= self._max_engines:
                raise RuntimeError("workspace cognition registry capacity reached")
            engine = self._engine_factory(workspace_id=normalized, mode=mode)
            if getattr(engine, "workspace_id", None) != normalized:
                raise ValueError("workspace cognition factory returned mismatched ownership")
            self._engines[normalized] = engine
            return engine

    def release(self, workspace_id: str) -> bool:
        """Remove one process-local engine; durable memory must be persisted separately."""
        normalized = self._normalize_workspace_id(workspace_id)
        with self._lock:
            return self._engines.pop(normalized, None) is not None

    def workspace_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._engines))

    def __len__(self) -> int:
        with self._lock:
            return len(self._engines)
