from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from routes import command_center_routes


@pytest.mark.asyncio
async def test_command_center_sources_run_outside_asgi_event_loop(monkeypatch):
    event_loop_thread = threading.get_ident()
    observed = {}

    def synchronous_sources(request):
        observed["thread_id"] = threading.get_ident()
        observed["request"] = request
        return {"workforce": {"state": "LIVE"}}

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(command_center_routes, "_sources", synchronous_sources)

    result = await command_center_routes._sources_async(request)

    assert result == {"workforce": {"state": "LIVE"}}
    assert observed["request"] is request
    assert observed["thread_id"] != event_loop_thread


@pytest.mark.asyncio
async def test_command_center_sources_preserve_read_failures(monkeypatch):
    def synchronous_sources(_request):
        raise RuntimeError("read_source_failed")

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(command_center_routes, "_sources", synchronous_sources)

    with pytest.raises(RuntimeError, match="read_source_failed"):
        await command_center_routes._sources_async(request)
