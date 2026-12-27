"""Workspace-scoped brand discovery for the scheduler.

The scheduler is a platform process, but brand discovery must remain
tenant-scoped. It enumerates concrete workspace roots and then asks the brand
repository for each workspace separately. It never calls a global
``BrandRepository.find_all()`` for tenant-sensitive brand rows.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Sequence

from services.content_routing import (
    concrete_workspace_id,
    normalize_brand_status,
)

log = logging.getLogger("kanyoza.scheduler.brand_discovery")


class WorkspaceBrandDiscoveryError(RuntimeError):
    """A workspace's brand set could not be read completely.

    Callers must not interpret a partial result as authoritative absence: doing
    so could stop schedulers for brands hidden by a transient repository error.
    """


def resolve_workspace_ids(
    brand_repo: Any,
    workspace_repo: Any | None = None,
) -> list[str]:
    """Return concrete workspace ids from the authoritative tenant roots.

    ``WorkspaceRepository.find_all`` enumerates tenant roots, not brand rows.
    When that repository is unavailable, a metadata-only projection of distinct
    ``brands.workspace_id`` values is used. Neither path reads tenant brand rows
    globally.
    """
    if workspace_repo is not None:
        try:
            workspaces = workspace_repo.find_all() or []
        except Exception as exc:
            log.error(
                "scheduler.discovery.workspace_enumeration_failed error_type=%s",
                type(exc).__name__,
            )
            workspaces = []
        ids = sorted({
            workspace_id
            for workspace_id in (
                concrete_workspace_id(getattr(workspace, "id", None))
                for workspace in workspaces
            )
            if workspace_id
        })
        if ids:
            return ids

    list_ids = getattr(brand_repo, "list_workspace_ids", None)
    if callable(list_ids):
        try:
            raw_ids: Iterable[Any] = list_ids() or []
        except Exception as exc:
            log.error(
                "scheduler.discovery.workspace_projection_failed error_type=%s",
                type(exc).__name__,
            )
            return []
        return sorted({
            workspace_id
            for workspace_id in (concrete_workspace_id(value) for value in raw_ids)
            if workspace_id
        })
    return []


def discover_workspace_brands(
    brand_repo: Any,
    workspace_ids: Sequence[str],
) -> tuple[list[Any], list[str]]:
    """Return ``(brands, active_brand_ids)`` for the supplied workspace roots.

    A row whose ``workspace_id`` does not match the workspace it was queried
    for is dropped and reported, so a repository or RLS fault cannot leak one
    tenant's brand into another tenant's scheduler.

    A failed workspace query invalidates the whole discovery snapshot. Returning
    a partial set would make the manager mistake brands in the failed workspace
    for deleted/inactive brands and stop their existing schedulers.
    """
    brands: list[Any] = []
    active_ids: list[str] = []
    seen: set[str] = set()

    for workspace_id in workspace_ids:
        scoped = concrete_workspace_id(workspace_id)
        if not scoped:
            continue
        try:
            rows = brand_repo.find_by_workspace(scoped) or []
        except Exception as exc:
            log.error(
                "scheduler.discovery.workspace_query_failed workspace_id=%s error_type=%s",
                scoped,
                type(exc).__name__,
            )
            raise WorkspaceBrandDiscoveryError(
                f"scheduler_workspace_brand_discovery_incomplete:{scoped}"
            ) from exc
        for brand in rows:
            brand_id = str(getattr(brand, "id", "") or "").strip()
            brand_workspace = concrete_workspace_id(getattr(brand, "workspace_id", None))
            if brand_workspace != scoped:
                log.error(
                    "scheduler.discovery.cross_tenant_row_rejected workspace_id=%s brand_id=%s row_workspace_id=%s",
                    scoped,
                    brand_id or "missing",
                    brand_workspace or "missing",
                )
                raise WorkspaceBrandDiscoveryError(
                    f"scheduler_workspace_brand_discovery_scope_mismatch:{scoped}"
                )
            if not brand_id or brand_id in seen:
                continue
            seen.add(brand_id)
            brands.append(brand)
            if normalize_brand_status(brand) == "active":
                active_ids.append(brand_id)

    return brands, active_ids


__all__ = [
    "WorkspaceBrandDiscoveryError",
    "discover_workspace_brands",
    "resolve_workspace_ids",
]
