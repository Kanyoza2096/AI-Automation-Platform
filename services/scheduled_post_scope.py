"""Workspace-scope predicates for durable scheduled-post intents."""
from __future__ import annotations

from typing import Any


def brand_belongs_to_workspace(brand: Any, workspace_id: str) -> bool:
    """Return True only when the brand is owned by the authenticated workspace."""
    if brand is None:
        return False
    brand_workspace = str(getattr(brand, "workspace_id", "") or "").strip()
    requested_workspace = str(workspace_id or "").strip()
    return bool(brand_workspace) and brand_workspace == requested_workspace


__all__ = ["brand_belongs_to_workspace"]
