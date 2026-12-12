import asyncio
from types import SimpleNamespace
from services.business_automation import BusinessAutomationEngine
from services.content_intelligence import ContentIntelligenceEngine, _derive_research_query
from services.web_intelligence.providers import HackerNewsProvider, build_default_providers

def test_condition_evaluator():
    e = BusinessAutomationEngine()
    assert e.evaluate({"field":"score","op":"gte","value":10},{"score":12})
    assert not e.evaluate({"field":"score","op":"lt","value":10},{"score":12})
    assert e.evaluate({"all":[{"field":"ok","op":"truthy"},{"field":"kind","op":"eq","value":"lead"}]},{"ok":True,"kind":"lead"})

def test_automation_rule_workspace_isolation_and_dry_run():
    async def run():
        e=BusinessAutomationEngine()
        r=await e.create_rule("ws1",{"name":"test","condition":{"field":"kind","op":"eq","value":"lead"},"action":"log"})
        assert len(await e.list_rules("ws2"))==0
        out=await e.run("ws1",event={"kind":"lead"},dry_run=True)
        assert out and out[0].status=="dry_run"
    asyncio.run(run())

def test_intelligence_degrades_without_evidence():
    class EmptyWeb:
        async def search_async(self,*a,**k): return []
        async def fetch_async(self,*a,**k): return None
    async def run():
        r=await ContentIntelligenceEngine(web_gateway=EmptyWeb()).analyze("test")
        assert r.mode=="unavailable" and r.confidence==0.0
    asyncio.run(run())

def test_intelligence_synthesizes_from_evidence():
    class Web:
        async def search_async(self,*a,**k):
            class R: pass
            r=R(); r.title="Authoritative note"; r.url="https://example.com/a"; r.snippet="Fact A"; r.source="test"; r.score=1.0
            return [r]
        async def fetch_async(self,*a,**k):
            class P: text="Fact A full text"
            return P()
    class Resp:
        ok=True
        text='''{"summary":"Fact A","angles":["Angle A"],"claims":["Fact A"],"risks":[],"recommendations":["Use evidence"],"confidence":0.9}'''
        mode=type("M",(),{"value":"full"})()
    class LLM:
        def __init__(self): self.kwargs = None
        def complete(self, *a, **k):
            raise AssertionError("Content Intelligence must use the async gateway entrypoint")
        async def complete_async(self, *a, **kwargs):
            self.kwargs = kwargs
            return Resp()
    async def run():
        llm = LLM()
        r=await ContentIntelligenceEngine(web_gateway=Web(),llm_gateway=llm).analyze("topic", workspace_id="workspace-a")
        assert r.mode=="full" and r.confidence==0.9 and r.claims==["Fact A"]
        assert r.evidence[0]["snippet"]=="Fact A"
        assert llm.kwargs["workspace_id"] == "workspace-a"
        assert llm.kwargs["caller"] == "content_intelligence"
        assert llm.kwargs["capability"] == "chat"
    asyncio.run(run())

def test_business_automation_condition_decision_delegates_to_condition_engine():
    class FakePlan:
        id = "plan_test"
    class FakeEngine:
        def observe(self, observation):
            self.observation = observation
            return {"decision": {"id": "decision_test"}}
        def get_decision(self, decision_id):
            return {"id": decision_id}
        def create_action_plan(self, decision):
            self.decision = decision
            return FakePlan()
    async def run():
        import services.condition_engine as ce
        original = ce.autonomous_engine
        fake = FakeEngine()
        ce.autonomous_engine = fake
        try:
            engine = BusinessAutomationEngine()
            result = await engine._action_condition_decision(
                {"workspace_id": "ws1", "brand_id": "brand1", "post_id": "post1", "likes": 10, "impressions": 100},
                {},
            )
            assert result["ok"] is True
            assert result["plan_id"] == "plan_test"
            assert fake.observation.metadata["workspace_id"] == "ws1"
        finally:
            ce.autonomous_engine = original
    asyncio.run(run())


def test_business_automation_registers_governed_internal_adapters():
    e = BusinessAutomationEngine()
    expected = {
        "crm_add_contact", "crm_add_deal", "crm_schedule_followup",
        "crm_add_meeting", "generate_workspace_report", "notify_operator",
    }
    assert expected.issubset(set(e._actions))
    assert "shell" not in e._actions and "http_request" not in e._actions


def test_crm_repository_fails_closed_on_durable_write_error():
    class FailingDB:
        def table(self, name):
            return self
        def insert(self, payload):
            return self
        def execute(self):
            raise RuntimeError("database down")

    from plugins.industries.crm.repository import CRMRepository
    repo = CRMRepository(FailingDB())
    try:
        repo.add_contact("ws1", {"contact_name": "Jane"})
        assert False, "CRM write must fail when authoritative persistence fails"
    except RuntimeError as exc:
        assert "persistence failed" in str(exc)


def test_business_automation_does_not_mark_failed_crm_result_completed(monkeypatch):
    import services.business_automation as ba

    class FakePlugin:
        def execute(self, *args, **kwargs):
            return {"ok": False, "error": "authoritative CRM failure"}

    monkeypatch.setattr(ba.BusinessAutomationEngine, "_crm_plugin", staticmethod(lambda ws: (FakePlugin(), ws)))
    async def run():
        e = ba.BusinessAutomationEngine()
        r = await e._action_crm_add_contact({"name": "Jane"}, {}, workspace_id="ws1")
        return r
    try:
        asyncio.run(run())
        assert False, "failed domain result must propagate as an exception"
    except RuntimeError as exc:
        assert "authoritative CRM failure" in str(exc)



def test_research_query_derivation_extracts_candidate_areas_from_task_objective():
    objective = (
        "Select a concrete topic from the brand's coverage areas "
        "(e.g., debugging distributed systems, reliability trade-offs, developer experience) "
        "that resonates with engineers."
    )
    assert _derive_research_query(objective) == (
        "debugging distributed systems, reliability trade-offs, developer experience"
    )


def test_research_query_derivation_uses_selected_topic_from_dependency_context():
    objective = (
        "Collect at least three credible, citable evidence items that illustrate "
        "real trade-offs and practical lessons for the chosen topic."
    )
    context = "Previous specialist result: Selected topic: distributed systems reliability trade-offs."
    assert _derive_research_query(objective, context) == (
        "distributed systems reliability trade-offs"
    )


def test_content_intelligence_searches_derived_query_and_requests_explicit_topic_selection():
    objective = (
        "Select a concrete topic from coverage areas "
        "(e.g., debugging distributed systems, reliability trade-offs, developer experience)."
    )

    class Result:
        title = "Distributed systems incident report"
        url = "https://example.com/incident"
        snippet = "A sourced reliability trade-off."
        source = "hackernews"
        score = 42.0

    class Web:
        def __init__(self):
            self.query = None

        async def search_async(self, query, **kwargs):
            self.query = query
            return [Result()]

        async def fetch_async(self, url):
            return SimpleNamespace(text="A full incident report with measured reliability trade-offs.")

    class Response:
        ok = True
        text = '{"summary":"Selected topic: distributed systems reliability trade-offs. Evidence supports the angle.","angles":["Reliability trade-offs"],"claims":["A sourced claim"],"risks":[],"recommendations":["Cite the report"],"confidence":0.8}'
        mode = SimpleNamespace(value="full")

    class LLM:
        def __init__(self):
            self.prompt = ""

        async def complete_async(self, prompt, **kwargs):
            self.prompt = prompt
            return Response()

    async def run():
        web = Web()
        llm = LLM()
        result = await ContentIntelligenceEngine(web_gateway=web, llm_gateway=llm).analyze(
            objective,
            context="Engineering audience",
            workspace_id="workspace-research",
        )
        assert web.query == (
            "debugging distributed systems, reliability trade-offs, developer experience"
        )
        assert "Search query used:" in llm.prompt
        assert "choose one concrete topic" in llm.prompt
        assert result.mode == "full"
        assert result.summary.startswith("Selected topic:")

    asyncio.run(run())


def test_hacker_news_provider_returns_citable_story_results(monkeypatch):
    import requests

    class Response:
        status_code = 200

        def json(self):
            return {
                "hits": [{
                    "objectID": "12345",
                    "title": "A distributed systems reliability lesson",
                    "url": "https://example.com/reliability",
                    "story_text": "A detailed public post-mortem.",
                    "points": 87,
                    "num_comments": 31,
                    "created_at": "2026-12-12T10:00:00Z",
                }]
            }

    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        return Response()

    monkeypatch.setattr(requests, "get", fake_get)
    results = HackerNewsProvider().search("distributed systems reliability", max_results=3)

    assert captured["url"] == "https://hn.algolia.com/api/v1/search"
    assert captured["params"]["tags"] == "story"
    assert len(results) == 1
    assert results[0].source == "hackernews"
    assert results[0].url == "https://example.com/reliability"
    assert results[0].snippet == "A detailed public post-mortem."
    assert results[0].score == 87.0


def test_hacker_news_is_enabled_as_a_free_default_provider(monkeypatch):
    for key in ("TAVILY_API_KEY", "BRAVE_API_KEY", "NEWSAPI_KEY"):
        monkeypatch.delenv(key, raising=False)
    names = [provider.name for provider in build_default_providers()]
    assert names == ["duckduckgo", "hackernews", "reddit"]



def test_hacker_news_search_splits_candidate_areas_into_bounded_queries(monkeypatch):
    import requests

    seen = []

    class Response:
        status_code = 200

        def __init__(self, query):
            self.query = query

        def json(self):
            return {"hits": [{
                "objectID": self.query,
                "title": f"Story about {self.query}",
                "url": f"https://example.com/{self.query.replace(' ', '-')}",
                "points": 10,
                "num_comments": 2,
            }]}

    def fake_get(url, **kwargs):
        seen.append(kwargs["params"]["query"])
        return Response(kwargs["params"]["query"])

    monkeypatch.setattr(requests, "get", fake_get)
    results = HackerNewsProvider().search(
        "debugging distributed systems, reliability trade-offs, developer experience",
        max_results=6,
    )

    assert seen == [
        "debugging distributed systems",
        "reliability trade-offs",
        "developer experience",
    ]
    assert len(results) == 3
