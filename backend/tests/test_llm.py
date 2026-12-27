"""Provider layer: selection, Gemini request format, and the agent loop on Gemini (no network)."""
import json
import os

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

import httpx  # noqa: E402
import pytest  # noqa: E402

import llm  # noqa: E402


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for v in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GEMINI_MODEL",
              "GEMINI_FALLBACK_MODEL"):
        monkeypatch.delenv(v, raising=False)
    llm._cooldown_until.clear()


def test_provider_selection(monkeypatch):
    assert llm.provider_name() is None
    with pytest.raises(llm.LLMError, match="aistudio.google.com"):
        llm.get_provider()

    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert llm.provider_name() == "gemini"
    p = llm.get_provider()
    assert p.model == "gemini-flash-lite-latest" and p.fallback_model == "gemini-flash-latest"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert llm.provider_name() == "anthropic"          # Anthropic wins when both are set
    monkeypatch.setenv("LLM_PROVIDER", "gemini")        # ...unless chosen explicitly
    assert isinstance(llm.get_provider(), llm.GeminiProvider)

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(llm.LLMError, match="GEMINI_API_KEY"):
        llm.get_provider()
    assert llm.describe() == {"provider": "gemini", "model": None, "configured": False}


def test_gemini_schema_conversion():
    out = llm.gemini_schema({
        "type": "object",
        "properties": {"bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4,
                                "description": "w,s,e,n"}},
        "required": ["bbox"],
    })
    assert out["type"] == "OBJECT"
    assert out["properties"]["bbox"]["type"] == "ARRAY"
    assert out["properties"]["bbox"]["items"]["type"] == "NUMBER"
    assert out["properties"]["bbox"]["minItems"] == "4"
    assert out["required"] == ["bbox"]


def fake_gemini(responses):
    """MockTransport that returns canned Gemini responses in order and records requests."""
    sent = []

    def handler(request: httpx.Request):
        sent.append(json.loads(request.content))
        assert request.headers["x-goog-api-key"] == "test-key"
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler), sent


def test_agent_tool_loop_on_gemini(monkeypatch):
    import agent.agent as agent

    transport, sent = fake_gemini([
        (200, {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "geocode", "args": {"place": "Kamloops"}},
             "thoughtSignature": "SIG-123"},
        ]}}]}),
        (200, {"candidates": [{"content": {"role": "model", "parts": [
            {"text": "thinking...", "thought": True},
            {"text": "Two fires are burning near Kamloops."},
        ]}}]}),
    ])
    monkeypatch.setattr(llm, "get_provider",
                        lambda: llm.GeminiProvider("test-key", "gemini-test", transport=transport))
    monkeypatch.setattr(agent, "geocode",
                        lambda place: {"name": place, "bbox": [-121, 50, -120, 51], "center": [-120.3, 50.7]})

    out = agent.run_agent("Fires near Kamloops?", [{"role": "user", "content": "hi"},
                                                   {"role": "assistant", "content": "Hello"}])
    assert out["answer"] == "Two fires are burning near Kamloops."   # thought text excluded

    first, second = sent
    assert first["systemInstruction"]["parts"][0]["text"].startswith("You are situAID")
    names = [f["name"] for f in first["tools"][0]["functionDeclarations"]]
    assert "geocode" in names and "detect_flood" in names
    assert [c["role"] for c in first["contents"]] == ["user", "model", "user"]

    # The model's function-call turn is replayed unchanged, thought signature included
    assert second["contents"][3]["parts"][0]["thoughtSignature"] == "SIG-123"
    fr = second["contents"][4]["parts"][0]["functionResponse"]
    assert fr["name"] == "geocode" and fr["response"]["center"] == [-120.3, 50.7]


def test_gemini_tool_error_is_reported_to_model(monkeypatch):
    import agent.agent as agent

    transport, sent = fake_gemini([
        (200, {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "geocode", "args": {"place": "Nowhere"}, "id": "fc-1"}}]}}]}),
        (200, {"candidates": [{"content": {"role": "model", "parts": [{"text": "Not found."}]}}]}),
    ])
    monkeypatch.setattr(llm, "get_provider",
                        lambda: llm.GeminiProvider("test-key", "m", transport=transport))

    def boom(place):
        raise ValueError("No geocoding result")
    monkeypatch.setattr(agent, "geocode", boom)

    assert agent.run_agent("x")["answer"] == "Not found."
    fr = sent[1]["contents"][-1]["parts"][0]["functionResponse"]
    assert fr["id"] == "fc-1" and "No geocoding result" in fr["response"]["error"]


@pytest.mark.parametrize("status,needle", [
    (429, "free-tier limit"), (403, "GEMINI_API_KEY"), (404, "GEMINI_MODEL"),
    (400, "server logs"), (503, "overloaded"),
])
def test_gemini_errors_are_friendly(monkeypatch, status, needle):
    import agent.agent as agent
    err = (status, {"error": {"message": "secret internal detail"}})
    transport, _ = fake_gemini([err, err, err])   # enough for the retries on 503
    monkeypatch.setattr(llm, "get_provider",
                        lambda: llm.GeminiProvider("test-key", "m", transport=transport,
                                                   retry_delays=(0, 0)))
    answer = agent.run_agent("x")["answer"]
    assert needle in answer and "secret internal detail" not in answer


def test_gemini_complete_for_briefings():
    transport, sent = fake_gemini([
        (200, {"candidates": [{"content": {"parts": [{"text": " Fire near X. Evacuate. "}]}}]}),
    ])
    p = llm.GeminiProvider("test-key", "m", transport=transport)
    assert p.complete("write") == "Fire near X. Evacuate."
    assert sent[0]["generationConfig"]["maxOutputTokens"] >= 1024


def test_no_provider_message():
    import agent.agent as agent
    assert "GEMINI_API_KEY" in agent.run_agent("x")["answer"]


def test_overloaded_model_is_retried_then_falls_back():
    calls = []

    def handler(request):
        model = request.url.path.split("/models/")[1].split(":")[0]
        calls.append(model)
        if model == "main":
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    p = llm.GeminiProvider("test-key", "main", transport=httpx.MockTransport(handler),
                           fallback_model="lite", retry_delays=(0, 0))
    assert p.complete("hi") == "ok"
    assert calls == ["main", "main", "main", "lite"]


def test_retry_recovers_without_fallback():
    responses = [(503, {}), (200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})]
    transport, sent = fake_gemini(responses)
    p = llm.GeminiProvider("test-key", "main", transport=transport, fallback_model="lite",
                           retry_delays=(0, 0))
    assert p.complete("hi") == "ok" and len(sent) == 2


def test_session_sticks_to_the_model_that_answered_first(monkeypatch):
    # Main model is overloaded, so step 1 falls back to "lite". Step 2 must also go to
    # "lite": its thought signature is only valid for the model that produced it.
    import agent.agent as agent
    calls = []

    def handler(request):
        model = request.url.path.split("/models/")[1].split(":")[0]
        calls.append(model)
        if model == "main":
            return httpx.Response(503, json={})
        if calls.count("lite") == 1:
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [
                {"functionCall": {"name": "geocode", "args": {"place": "X"}}, "thoughtSignature": "S"}]}}]})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "done"}]}}]})

    p = llm.GeminiProvider("test-key", "main", transport=httpx.MockTransport(handler),
                           fallback_model="lite", retry_delays=(0, 0))
    monkeypatch.setattr(llm, "get_provider", lambda: p)
    monkeypatch.setattr(agent, "geocode", lambda place: {"center": [0, 0]})
    assert agent.run_agent("q")["answer"] == "done"
    assert calls == ["main", "main", "main", "lite", "lite"]


def test_timeout_goes_straight_to_fallback():
    attempts = []

    def handler(request):
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    p = llm.GeminiProvider("test-key", "m", transport=httpx.MockTransport(handler),
                           fallback_model="lite", retry_delays=(0, 0))
    assert p.complete("hi") == "ok" and len(attempts) == 2   # no retry on main: straight to lite


def test_overloaded_model_is_skipped_for_a_while():
    calls = []

    def handler(request):
        model = request.url.path.split("/models/")[1].split(":")[0]
        calls.append(model)
        if model == "main":
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    p = llm.GeminiProvider("test-key", "main", transport=httpx.MockTransport(handler),
                           fallback_model="backup", retry_delays=(0, 0))
    assert p.complete("first") == "ok"
    assert calls == ["main", "main", "main", "backup"]
    calls.clear()
    assert p.complete("second") == "ok"
    assert calls == ["backup"], "main is cooling down: don't wait on it again"
