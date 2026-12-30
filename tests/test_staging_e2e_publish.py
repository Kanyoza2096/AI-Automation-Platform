from __future__ import annotations

import pytest

from scripts.staging_e2e_publish import Config, load_config, run


def test_staging_e2e_requires_explicit_live_flag():
    cfg = Config("https://staging.example", "token", "ws", "brand")
    report = run(cfg, live=False, prefix="test", wait_seconds=0)
    assert report["status"] == "blocked"


def test_staging_e2e_requires_workspace_and_brand(monkeypatch):
    for key in (
        "KANYOZA_STAGING_BASE_URL",
        "KANYOZA_STAGING_TOKEN",
        "KANYOZA_STAGING_WORKSPACE_ID",
        "KANYOZA_STAGING_BRAND_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KANYOZA_STAGING_BASE_URL", "https://staging.example")
    monkeypatch.setenv("KANYOZA_STAGING_TOKEN", "token")
    with pytest.raises(SystemExit, match="workspace_id, brand_id"):
        load_config()
