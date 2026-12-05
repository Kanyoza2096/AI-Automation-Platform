from __future__ import annotations

import asyncio

import pytest

from core.synapses import SynapseMatrix


@pytest.mark.asyncio
async def test_species_boot_announcement_does_not_block_synapse_wiring():
    publish_started = asyncio.Event()

    class SlowPersistenceBus:
        async def subscribe(self, _event_name, _handler):
            return lambda: None

        async def publish(self, *_args, **_kwargs):
            publish_started.set()
            await asyncio.Future()

    bus = SlowPersistenceBus()
    matrix = SynapseMatrix(event_bus=bus)

    # Wiring must finish independently of the durable event-persistence path.
    await asyncio.wait_for(matrix.wire(bus), timeout=0.5)
    await asyncio.wait_for(publish_started.wait(), timeout=0.5)

    assert matrix.get_stats()["wired"] is True
    assert len(matrix._background_tasks) == 1

    for task in tuple(matrix._background_tasks):
        task.cancel()
    await asyncio.gather(*tuple(matrix._background_tasks), return_exceptions=True)
