import logging

from services.smart_sensor import AdaptiveFrequency, CircuitBreaker


class Resp:
    def __init__(self, data):
        self.data = data


class Table:
    def __init__(self, data):
        self.data = data

    def select(self, *_a): return self
    def eq(self, *_a): return self
    def execute(self): return Resp(self.data)


class DB:
    def __init__(self, sources): self.sources = sources
    def table(self, name):
        return Table(self.sources if name == "trend_sources" else [])


def test_adaptive_frequency_backs_off_and_speeds_up():
    f = AdaptiveFrequency(300, 60, 3600)
    f.on_result(False)
    assert f.current_interval == 600
    f.on_result(False)
    assert f.current_interval == 1200
    f.on_result(True)
    assert f.current_interval == 600


def test_circuit_breaker_opens_after_threshold_and_recovers():
    b = CircuitBreaker(threshold=2, cooldown_seconds=3600)
    assert b.can_attempt()
    b.record_failure()
    assert b.can_attempt()
    b.record_failure()
    assert not b.can_attempt()
    b.record_success()
    assert b.can_attempt()
    assert b.failures == 0
