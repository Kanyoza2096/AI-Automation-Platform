import threading
import time

from core.event_consumer import EventConsumer


class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def gte(self, *_args, **_kwargs):
        return self

    def or_(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        return _Result(self.rows)


class _Supabase:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "events"
        return _Query(self.rows)


def test_director_mission_events_do_not_block_polling_or_other_event_types():
    slow_events = [
        {
            "id": f"director-{index}",
            "event_type": "director.scheduled_content_mission.requested",
            "source_service": "manual_intake",
            "payload": {"request_id": f"request-{index}"},
            "created_at": "2027-01-01T10:00:00+00:00",
        }
        for index in range(3)
    ]
    heartbeat = {
        "id": "heartbeat-1",
        "event_type": "service_heartbeat",
        "source_service": "health_monitor",
        "payload": {"service": "health_monitor"},
        "created_at": "2027-01-01T10:00:01+00:00",
    }
    consumer = EventConsumer(supabase_client=_Supabase(slow_events + [heartbeat]))

    start_gate = threading.Event()
    release_gate = threading.Event()
    finished = threading.Event()
    lock = threading.Lock()
    started = []
    completed = []
    released = []
    active = 0
    maximum_active = 0

    consumer._claim_event = lambda _event_id: True
    consumer._release_event_claim = lambda event_id: released.append(event_id)

    def fake_process(event):
        nonlocal active, maximum_active
        event_id = event["id"]
        if event["event_name"] != "director.scheduled_content_mission.requested":
            with lock:
                completed.append(event_id)
            return
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
            started.append(event_id)
            if len(started) == 2:
                start_gate.set()
        release_gate.wait(timeout=2)
        with lock:
            active -= 1
            completed.append(event_id)
            if len(completed) == 3:
                finished.set()

    consumer._process_event = fake_process
    try:
        before = time.monotonic()
        dispatched = consumer._poll_events()
        elapsed = time.monotonic() - before

        assert elapsed < 0.5
        assert dispatched == 3  # Two enqueued Director events plus heartbeat.
        assert start_gate.wait(timeout=1)
        assert set(started) == {"director-0", "director-1"}
        assert "heartbeat-1" in completed
        assert released == ["director-2"]
        assert maximum_active <= EventConsumer.DIRECTOR_MISSION_EVENT_WORKERS

        release_gate.set()
        assert finished.wait(timeout=1)
        assert set(completed) == {"director-0", "director-1", "heartbeat-1"}
    finally:
        release_gate.set()
        consumer.stop()
