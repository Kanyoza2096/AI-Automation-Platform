from __future__ import annotations

from types import SimpleNamespace

import pytest

from middleware.request_context_middleware import _is_director_dpop_workload_request


def _request(*, method="POST", path="/director/missions/mission-a/orchestration/swarm/assess",
             authorization="DPoP header.payload.signature", dpop="proof.header.signature"):
    return SimpleNamespace(
        method=method,
        url=SimpleNamespace(path=path),
        headers={"authorization": authorization, "dpop": dpop},
    )


@pytest.mark.parametrize(
    "path",
    [
        "/director/missions/mission-a/orchestration/swarm/assess",
        "/director/missions/mission-a/orchestration/worker-wave",
        "/director/missions/mission_123456789/orchestration/swarm/assess",
        "/director/missions/mission-a/orchestration/advisory/finalize",
        "/director/missions/mission-a/orchestration/publish/handoff",
    ],
)
def test_exact_director_dpop_swarm_routes_bypass_outer_human_auth(path):
    assert _is_director_dpop_workload_request(_request(path=path)) is True


@pytest.mark.parametrize(
    "request",
    [
        _request(method="GET"),
        _request(path="/director/missions/mission-a/orchestration/tasks/task-a/execute"),
        _request(path="/director/missions/mission-a/orchestration/worker-waves"),
        _request(path="/director/missions/mission-a/orchestration/swarm/assess/extra"),
        _request(path="/director/missions/mission-a/orchestration/advisory/finalize/extra"),
        _request(path="/director/missions/mission-a/orchestration/advisory/finalize/approve"),
        _request(path="/director/missions/a/b/orchestration/swarm/assess"),
        _request(authorization="Bearer header.payload.signature"),
        _request(authorization="DPoP not-a-compact-token"),
        _request(dpop=""),
    ],
)
def test_outer_human_auth_bypass_rejects_nonexact_or_incomplete_dpop_requests(request):
    assert _is_director_dpop_workload_request(request) is False
