from pathlib import Path


def test_in_process_verifier_installs_before_director_consumers_start():
    """Consumers may lazily construct and cache the Director mission runtime."""
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(
        encoding="utf-8"
    )

    verifier_install = source.index(
        "app.state.verification_integration = install_in_process_verification(app)"
    )
    dream_consumer_start = source.index(
        "await _start_dream_system(app, container)"
    )
    ooda_consumer_start = source.index(
        "await _start_ooda_consumers(app, container)"
    )

    assert verifier_install < dream_consumer_start
    assert verifier_install < ooda_consumer_start
