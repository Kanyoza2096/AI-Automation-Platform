from services.ai_policy import classify_ai_workload, select_ai_route


def test_independent_review_routes_to_nemotron_with_cloudflare_fallback():
    caller = "verification_reviewer"
    assert classify_ai_workload("structured_json", caller=caller) == "independent_review"
    routes = select_ai_route("independent_review", caller=caller)
    assert [(item.provider, item.model) for item in routes] == [
        ("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b"),
        ("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ]


def test_nemotron_producer_uses_cloudflare_first_for_independent_review():
    caller = "verification_reviewer_cloudflare"
    assert classify_ai_workload("structured_json", caller=caller) == "independent_review_cloudflare"
    routes = select_ai_route("independent_review_cloudflare", caller=caller)
    assert [(item.provider, item.model) for item in routes] == [
        ("cloudflare_ai", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
        ("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b"),
    ]
