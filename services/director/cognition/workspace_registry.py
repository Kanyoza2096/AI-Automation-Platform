"""Process-local registry for explicitly workspace-bound Director cognition engines.

The registry is an isolated runtime primitive. It does not discover workspaces,
authenticate callers, restore durable memory, schedule cycles, or dispatch work.
Callers must pass a workspace ID obtained from an authenticated workspace context.
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import RLock
from typing import Callable, Dict, Iterator, Optional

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
        self._active_leases: Dict[str, int] = {}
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

    @contextmanager
    def lease(self, workspace_id: str, *, mode: str = "shadow") -> Iterator[DirectorCognitionEngine]:
        """Pin an engine while a request/cycle is using it.

        Lifecycle reconciliation may release idle engines but cannot evict an
        engine while a workspace assessment is in progress.
        """
        normalized = self._normalize_workspace_id(workspace_id)
        with self._lock:
            engine = self.get_or_create(normalized, mode=mode)
            self._active_leases[normalized] = self._active_leases.get(normalized, 0) + 1
        try:
            yield engine
        finally:
            with self._lock:
                remaining = self._active_leases.get(normalized, 0) - 1
                if remaining > 0:
                    self._active_leases[normalized] = remaining
                else:
                    self._active_leases.pop(normalized, None)

    def release(self, workspace_id: str) -> bool:
        """Remove one idle process-local engine; durable memory is persisted separately."""
        normalized = self._normalize_workspace_id(workspace_id)
        with self._lock:
            if self._active_leases.get(normalized, 0):
                return False
            return self._engines.pop(normalized, None) is not None

    def release_inactive(self, active_workspace_ids) -> tuple[str, ...]:
        """Release only engines absent from a complete trusted active-workspace inventory.

        Callers must not invoke this with a truncated inventory page.
        Leased engines are retained until their in-flight assessments finish.
        """
        if isinstance(active_workspace_ids, (str, bytes)):
            raise ValueError("active_workspace_ids_must_be_a_collection")
        active = {
            self._normalize_workspace_id(item)
            for item in active_workspace_ids
        }
        with self._lock:
            stale = [
                workspace_id for workspace_id in self._engines
                if workspace_id not in active
                and not self._active_leases.get(workspace_id, 0)
            ]
            for workspace_id in stale:
                self._engines.pop(workspace_id, None)
            return tuple(sorted(stale))

    def workspace_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._engines))

    def __len__(self) -> int:
        with self._lock:
            return len(self._engines)
