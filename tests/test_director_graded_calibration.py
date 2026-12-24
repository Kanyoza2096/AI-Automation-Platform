from services.director.cognition.engine import DirectorCognitionEngine
from services.director.cognition.graded_calibration import GradedCalibration
from services.director.ooda_learning import OODALearner


def _grade(**overrides):
    base = {
        "grade_id": "grade:" + "a" * 32,
        "workspace_id": "ws-1",
        "mission_id": "m-1",
        "task_id": "t-1",
        "capability": "research",
        "grade": "usable",
        "usable_for_calibration": True,
        "raw_confidence": 0.8,
        "verification_status": "not_verified",
        "grants_publish_authority": False,
    }
    base.update(overrides)
    return base


def test_usable_grade_is_ingested():
    series = GradedCalibration()
    assert series.record_grade(_grade()) is True
    summary = series.summary()
    assert summary["ingested"] == 1
    assert summary["authority"] == "advisory_only"
    assert summary["counts_as_verification"] is False


def test_weak_grade_is_not_ingested():
    series = GradedCalibration()
    assert series.record_grade(_grade(usable_for_calibration=False, grade="weak")) is False
    assert series.summary()["ingested"] == 0


def test_missing_confidence_is_not_ingested():
    series = GradedCalibration()
    assert series.record_grade(_grade(raw_confidence=None)) is False


def test_missing_confidence_falls_back_to_explicit_argument():
    series = GradedCalibration()
    assert series.record_grade(_grade(raw_confidence=None), raw_confidence=0.5) is True


def test_ingest_is_idempotent_per_grade_id():
    series = GradedCalibration()
    assert series.record_grade(_grade()) is True
    assert series.record_grade(_grade()) is False
    assert series.summary()["ingested"] == 1


def test_non_mapping_payload_is_ignored():
    series = GradedCalibration()
    assert series.record_grade(None) is False
    assert series.record_grade("nope") is False


def test_out_of_range_confidence_is_rejected():
    series = GradedCalibration()
    assert series.record_grade(_grade(raw_confidence=1.7)) is False


def test_engine_exposes_graded_calibration_summary():
    engine = DirectorCognitionEngine()
    assert engine.summary()["graded_calibration"]["series"] == "graded"
    assert engine.record_graded_grade(_grade()) is True
    assert engine.summary()["graded_calibration"]["ingested"] == 1


def test_verified_calibration_is_untouched_by_graded_samples():
    engine = DirectorCognitionEngine()
    before = engine.scoped_calibrator.summary()
    engine.record_graded_grade(_grade())
    assert engine.scoped_calibrator.summary() == before


def test_learner_sink_receives_the_grade_payload():
    received = []
    learner = OODALearner(on_grade=received.append)
    payload = learner.record_grade(
        workspace_id="ws-1", mission_id="m", task_id="t", cycle_id="c",
        checks={"summary_present": True, "capability_bound": True},
        raw_confidence=0.7, capability="research",
    )
    assert received and received[0]["grade_id"] == payload["grade_id"]
    assert received[0]["raw_confidence"] == 0.7
    assert received[0]["capability"] == "research"


def test_a_failing_sink_never_breaks_grading():
    def boom(_payload):
        raise RuntimeError("sink down")

    learner = OODALearner(on_grade=boom)
    payload = learner.record_grade(
        workspace_id="ws-1", mission_id="m", task_id="t", cycle_id="c",
        checks={"summary_present": True},
    )
    assert payload["verification_status"] == "not_verified"


def test_director_feeds_grades_into_platform_cognition():
    from services.director.core import Director

    director = Director(supabase_client=None)
    assert director.calibrate_from_grade(_grade(workspace_id="")) is True
    assert director.cognition.summary()["graded_calibration"]["ingested"] == 1


def test_director_ignores_unknown_workspace_engine():
    from services.director.core import Director

    director = Director(supabase_client=None)
    assert director.calibrate_from_grade(_grade(workspace_id="ws-unseen")) is False
