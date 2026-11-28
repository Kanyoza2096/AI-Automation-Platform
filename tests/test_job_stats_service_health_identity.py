from services.job_stats_service import JobStatsService


def test_job_stats_health_provider_uses_canonical_platform_state_identity():
    service = JobStatsService()

    assert service.service_name == "job_stats_service"


def test_job_stats_health_is_unknown_when_both_stats_queries_fail():
    service = JobStatsService(supabase_client=object())
    service._compute_stats_via_rpc = lambda brand_id: (_ for _ in ()).throw(
        RuntimeError("RPC unavailable")
    )
    service._compute_stats_client_side = lambda brand_id: (_ for _ in ()).throw(
        RuntimeError("database unavailable")
    )

    result = service.health_check()

    assert result["status"] == "unknown"
    assert "database unavailable" in result["error"]
    assert result["stats"] is None


def test_job_stats_health_recovers_after_a_successful_query():
    service = JobStatsService(supabase_client=object())
    service._compute_stats_via_rpc = lambda brand_id: (_ for _ in ()).throw(
        RuntimeError("RPC unavailable")
    )
    service._compute_stats_client_side = lambda brand_id: (_ for _ in ()).throw(
        RuntimeError("database unavailable")
    )

    failed = service.health_check()
    assert failed["status"] == "unknown"

    service._compute_stats_via_rpc = lambda brand_id: {
        "status_counts": {"FAILED": 12, "STALE": 0},
        "active_jobs": 0,
        "oldest_active_minutes": 0,
    }
    recovered = service.health_check()

    assert recovered["status"] == "degraded"
    assert recovered["stats"]["status_counts"]["FAILED"] == 12


def test_job_stats_health_is_unknown_for_malformed_metrics_not_healthy():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"FAILED": "not-a-number", "STALE": 0},
        "active_jobs": 0,
        "oldest_active_minutes": 0,
    }

    result = service.health_check()

    assert result["status"] == "unknown"
    assert result["stats"] is None
    assert "invalid_stats_payload" in result["error"]


def test_failure_intelligence_classifies_evidence_gate_without_retrying():
    diagnosis = JobStatsService._classify_failed_job({
        "job_id": "job-evidence",
        "last_error_code": "WORKFLOW_FAILED",
        "attempt_count": 1,
        "max_attempts": 3,
        "result": {
            "failed_steps": [{
                "step": "generate_content",
                "error_code": "AI_VALIDATION_ERROR",
                "error": "Factual evidence gate rejected content: requires a verified KB source with a stable source ID",
            }]
        },
    })

    assert diagnosis["category"] == "evidence_grounding"
    assert diagnosis["job_id"] == "job-evidence"
    assert "verified knowledge-base source" in diagnosis["recommended_action"]


def test_failure_intelligence_classifies_gateway_caller_policy_before_semantic_validation():
    diagnosis = JobStatsService._classify_failed_job({
        "job_id": "job-gateway-policy",
        "last_error_code": "WORKFLOW_FAILED",
        "attempt_count": 1,
        "max_attempts": 3,
        "result": {
            "failed_steps": [{
                "step": "validate_content",
                "error_code": "AI_VALIDATION_ERROR",
                "error": (
                    "Independent semantic review did not approve publication: "
                    "semantic reviewer returned no valid structured result: "
                    "caller_not_allowed:content_review"
                ),
            }]
        },
    })

    assert diagnosis["category"] == "gateway_caller_policy"
    assert "LLM_ALLOWED_CALLERS" in diagnosis["recommended_action"]
    assert diagnosis["recovery_policy"]["proposal"] == "gateway_caller_policy_alignment"
    assert diagnosis["recovery_policy"]["execution_mode"] == "human_review"
    assert diagnosis["recovery_policy"]["automatic_execution"] is False
    assert diagnosis["recovery_policy"]["publication_replay_allowed"] is False


def test_failure_intelligence_classifies_voice_and_caption_failures():
    voice = JobStatsService._classify_failed_job({
        "result": {"failed_steps": [{"step": "validate_content", "error": "caption_quality: first_person_violation: forbidden first-person pronoun pattern"}]}
    })
    caption = JobStatsService._classify_failed_job({
        "result": {"failed_steps": [{"step": "validate_content", "error": "caption too short: 79 words; minimum 80"}]}
    })

    assert voice["category"] == "voice_compliance"
    assert caption["category"] == "caption_quality"


def test_failure_intelligence_preserves_unknown_failures_for_investigation():
    diagnosis = JobStatsService._classify_failed_job({
        "job_id": "job-unknown",
        "last_error_code": "WORKFLOW_FAILED",
        "result": {"failed_steps": [{"step": "publish", "error": "unrecognized provider response"}]},
    })

    assert diagnosis["category"] == "unclassified"
    assert diagnosis["job_id"] == "job-unknown"
    assert "Inspect" in diagnosis["recommended_action"]



def test_recovery_policy_proposes_bounded_caption_repair_without_execution():
    diagnosis = JobStatsService._classify_failed_job({
        "attempt_count": 1,
        "max_attempts": 3,
        "result": {"failed_steps": [{"step": "validate_content", "error": "caption too short: minimum 80 words"}]},
    })

    policy = diagnosis["recovery_policy"]
    assert policy["proposal"] == "bounded_caption_repair"
    assert policy["execution_mode"] == "proposal_only"
    assert policy["automatic_execution"] is False
    assert policy["publication_replay_allowed"] is False
    assert "semantic_validation" in policy["requires"]


def test_recovery_policy_escalates_evidence_failures_to_human_review():
    diagnosis = JobStatsService._classify_failed_job({
        "result": {"failed_steps": [{"step": "generate_content", "error": "Factual evidence gate requires verified KB source with stable source ID"}]},
    })

    policy = diagnosis["recovery_policy"]
    assert policy["execution_mode"] == "human_review"
    assert policy["automatic_execution"] is False
    assert "verified_source_id_or_claim_removal" in policy["requires"]


def test_provider_retry_policy_requires_budget_and_publish_state_checks():
    retry_candidate = JobStatsService._recovery_policy("provider_availability", 1, 3)
    exhausted = JobStatsService._recovery_policy("provider_availability", 3, 3)

    assert retry_candidate["execution_mode"] == "retry_candidate"
    assert "idempotency_check" in retry_candidate["requires"]
    assert "external_publish_state_check" in retry_candidate["requires"]
    assert exhausted["execution_mode"] == "human_review"
    assert retry_candidate["automatic_execution"] is False


def test_job_stats_query_error_state_is_isolated_between_threads():
    from threading import Thread

    service = JobStatsService(supabase_client=object())
    service._last_error = "main-thread failure"
    observed = []

    def worker():
        observed.append(service._last_error)
        service._last_error = "worker-thread failure"

    thread = Thread(target=worker)
    thread.start()
    thread.join()

    assert observed == [None]
    assert service._last_error == "main-thread failure"


def test_failure_intelligence_classifies_provider_timeout_from_failed_step():
    diagnosis = JobStatsService._classify_failed_job({
        "last_error_code": "WORKFLOW_FAILED",
        "attempt_count": 2,
        "max_attempts": 3,
        "result": {"failed_steps": [{
            "step": "generate_content",
            "error": "AI provider timeout while requesting completion",
        }]},
    })

    assert diagnosis["category"] == "provider_availability"
    assert diagnosis["recovery_policy"]["execution_mode"] == "retry_candidate"
    assert diagnosis["recovery_policy"]["automatic_execution"] is False


def test_job_stats_health_degrades_when_single_active_job_reaches_six_hours():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"STALE": 1, "FAILED": 0},
        "active_jobs": 1,
        "oldest_active_minutes": service.HEALTH_DEGRADED_OLDEST_MINUTES,
    }

    result = service.health_check()

    assert result["status"] == "degraded"
    assert "oldest_active_minutes=360" in result["reason"]


def test_job_stats_health_remains_healthy_below_six_hour_age_warning():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"STALE": 1, "FAILED": 0},
        "active_jobs": 1,
        "oldest_active_minutes": service.HEALTH_DEGRADED_OLDEST_MINUTES - 1,
    }

    result = service.health_check()

    assert result["status"] == "healthy"


def test_job_stats_health_is_unhealthy_at_twenty_four_hours():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"STALE": 1, "FAILED": 0},
        "active_jobs": 1,
        "oldest_active_minutes": service.HEALTH_UNHEALTHY_OLDEST_MINUTES,
    }

    result = service.health_check()

    assert result["status"] == "unhealthy"
    assert "oldest_active_minutes=1440" in result["reason"]


def test_job_stats_dispatches_old_stale_retry_backlog_to_director():
    service = JobStatsService(supabase_client=object())
    captured = []
    service._request_director_job_recovery = lambda failed, intelligence, **kwargs: captured.append(
        (failed, intelligence, kwargs)
    )
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"FAILED": 0, "STALE": 1, "RETRY_PENDING": 1},
        "active_jobs": 2,
        "oldest_active_minutes": 24 * 60,
    }

    result = service.health_check()

    assert result["status"] == "unhealthy"
    assert len(captured) == 1
    assert captured[0][0] == 0
    assert captured[0][2]["stale"] == 1
    assert captured[0][2]["retry_pending"] == 1
    assert captured[0][2]["oldest_active_minutes"] == 24 * 60


def test_job_stats_does_not_dispatch_fresh_retry_pending_backlog():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"FAILED": 0, "STALE": 0, "RETRY_PENDING": 1},
        "active_jobs": 1,
        "oldest_active_minutes": 30,
    }

    result = service.health_check()

    assert result["status"] == "healthy"
    assert service._recovery_dispatch_active is False


def test_job_stats_health_degrades_when_retry_pending_backlog_reaches_threshold():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"STALE": 0, "FAILED": 0, "RETRY_PENDING": service.HEALTH_DEGRADED_RETRY_PENDING},
        "active_jobs": service.HEALTH_DEGRADED_RETRY_PENDING,
        "oldest_active_minutes": 0,
    }
    service.get_failure_intelligence = lambda: None
    service._request_director_job_recovery = lambda *args, **kwargs: None

    result = service.health_check()

    assert result["status"] == "degraded"
    assert "retry_pending=" in result["reason"]


def test_job_stats_health_is_unhealthy_when_retry_pending_backlog_reaches_severe_threshold():
    service = JobStatsService(supabase_client=object())
    service.get_stats = lambda brand_id=None: {
        "status_counts": {"STALE": 0, "FAILED": 0, "RETRY_PENDING": service.HEALTH_UNHEALTHY_RETRY_PENDING},
        "active_jobs": service.HEALTH_UNHEALTHY_RETRY_PENDING,
        "oldest_active_minutes": 0,
    }
    service.get_failure_intelligence = lambda: None
    service._request_director_job_recovery = lambda *args, **kwargs: None

    result = service.health_check()

    assert result["status"] == "unhealthy"
    assert "retry_pending=" in result["reason"]
