"""Bounded process-local prompt cache regression tests."""
from __future__ import annotations

import threading
import time

from services.content_engine import ContentEngine


def test_prompt_cache_expires_entries():
    engine = ContentEngine(prompt_cache_max_entries=8, prompt_cache_ttl_seconds=0.01)
    engine._prompt_cache_put("k", "v")
    assert engine._prompt_cache_get("k") == "v"
    time.sleep(0.03)
    assert engine._prompt_cache_get("k") is None
    assert len(engine._prompt_cache) == 0


def test_prompt_cache_evicts_oldest_entry():
    engine = ContentEngine(prompt_cache_max_entries=2, prompt_cache_ttl_seconds=60)
    engine._prompt_cache_put("a", "1")
    engine._prompt_cache_put("b", "2")
    assert engine._prompt_cache_get("a") == "1"
    engine._prompt_cache_put("c", "3")
    assert len(engine._prompt_cache) == 2
    assert engine._prompt_cache_get("b") is None
    assert engine._prompt_cache_get("a") == "1"
    assert engine._prompt_cache_get("c") == "3"


def test_prompt_cache_is_concurrency_safe_and_bounded():
    engine = ContentEngine(prompt_cache_max_entries=16, prompt_cache_ttl_seconds=60)

    def worker(start: int) -> None:
        for index in range(start, start + 100):
            engine._prompt_cache_put(f"k{index}", f"v{index}")
            engine._prompt_cache_get(f"k{index - 1}")

    threads = [threading.Thread(target=worker, args=(i * 100,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(engine._prompt_cache) <= 16
