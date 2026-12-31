"""Startup health: liveness must not depend on readiness.

A process that cannot reach its dependencies still has to answer a liveness
probe, otherwise the platform kills and restarts it in a crash loop while the
real fault is external. Readiness is the probe that tells the truth.

This is asserted against the real application object, not a stub: the app is
built with ``create_app()`` and the health routes are called without running the
lifespan, which is exactly the state of a process that is up but not yet booted.
"""

from __future__ import annotations

import pytest

# The frozen route count. The simplification freeze says no new endpoints land
# until the retirement phases exit, so a change here is a deliberate decision that
# must update the freeze record as well.
#
# Measured with the full runtime dependency set installed (requirements.txt, minus
# pycairo which needs system cairo): 477 routes at the pre-mission head, 478 here.
# The delta is -5 retired `/council/*` routes, +2 Director governance-plane routes
# (`/api/v1/director/governance/{lenses,status}`) and +4 `/webhook*` routes that
# only mount now that the retired news scraper no longer imports `bs4`, which
# requirements.txt never declared. See docs/KDO_ARCHITECTURE_FREEZE.md invariant 7.
FROZEN_ROUTE_COUNT = 478


@pytest.fixture(scope="module")
def app():
    import main

    return main.create_app()


@pytest.fixture(scope="module")
def client(app):
    from fastapi.testclient import TestClient

    # No context manager on purpose: lifespan (and therefore infrastructure boot)
    # does not run, so this is the "process up, boot not finished" state.
    return TestClient(app)


def test_app_constructs_with_the_frozen_route_count(app):
    assert len(app.routes) == FROZEN_ROUTE_COUNT, (
        "The endpoint surface changed. That is a freeze decision, not a test fix: "
        "update docs/KDO_ARCHITECTURE_FREEZE.md and this constant together."
    )


def test_liveness_is_independent_of_infrastructure(client):
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json()["status"] == "alive"


def test_readiness_reports_not_ready_before_boot(client):
    response = client.get("/health/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body.get("reason")


def test_liveness_and_readiness_are_distinct_probes(client):
    """A single probe cannot serve both purposes without lying to one of them."""
    live = client.get("/health/live")
    ready = client.get("/health/ready")
    assert live.status_code != ready.status_code
