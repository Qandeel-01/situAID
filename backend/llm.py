"""
LLM provider layer: lets the agent and alert briefings run on Anthropic Claude
or Google Gemini (which has a free tier).

Choose with LLM_PROVIDER=anthropic|gemini. If unset, the first provider with a
key wins: ANTHROPIC_API_KEY, then GEMINI_API_KEY.

Both providers expose the same two things:

    provider.session(system, tools, history) → Session
        session.add_user(text)
        session.step() → Turn(text, tool_calls)       # one model call
        session.add_tool_results([(call, result_dict, is_error), ...])

    provider.complete(prompt, max_tokens) → str        # single-shot text

Each Session keeps its conversation in the provider's own message format and
replays the model's turns exactly as received. That matters for Gemini 3 models:
their function-call parts carry a "thought signature" that must be sent back
unchanged, or the next request fails with 400 INVALID_ARGUMENT.

Gemini is called over its REST API with httpx (already a dependency) rather
than through Google's SDK.
"""
import json
import logging
import os
import time
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

ANTHROPIC_MODEL = "claude-sonnet-4-6"
ANTHROPIC_BRIEFING_MODEL = "claude-haiku-4-5-20251001"
# Flash-Lite answers a tool-calling turn in ~2-3 s and has handled the agent's
# questions well; on the free tier the bigger Flash model is often overloaded
# (503 or a hang), which made questions take 45 s+. Flash is the fallback.
GEMINI_DEFAULT_MODEL = "gemini-flash-lite-latest"
# Used when the main model stays overloaded after retries; "" disables it
GEMINI_DEFAULT_FALLBACK = "gemini-flash-latest"
_RETRY_STATUSES = {500, 502, 503}            # quick "busy" answers: worth retrying
_FALLBACK_STATUSES = _RETRY_STATUSES | {504}  # 504 also marks our own timeout: don't wait again
_RETRY_DELAYS_S = (1.5, 4.0)   # waits before the 2nd and 3rd attempt
_REQUEST_TIMEOUT_S = 20
# After a model fails with overload, skip it for this long and go straight to the
# fallback, so later questions don't each pay the wait again.
_COOLDOWN_S = 600
_cooldown_until: dict[str, float] = {}   # model → monotonic time it may be tried again
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class LLMError(RuntimeError):
    """A provider failure, with a message that is safe to show to end users."""


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class Turn:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


# ── Provider selection ────────────────────────────────────────────────────────

def provider_name() -> str | None:
    """The configured provider name, or None when no key is set."""
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if explicit:
        return explicit
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    return None


def get_provider():
    name = provider_name()
    if name == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise LLMError("LLM_PROVIDER is 'anthropic' but ANTHROPIC_API_KEY is not set in .env.")
        return AnthropicProvider(key)
    if name == "gemini":
        key = os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise LLMError(
                "LLM_PROVIDER is 'gemini' but GEMINI_API_KEY is not set in .env. "
                "Get a free key at https://aistudio.google.com/apikey"
            )
        fallback = os.environ.get("GEMINI_FALLBACK_MODEL", GEMINI_DEFAULT_FALLBACK)
        return GeminiProvider(key, os.environ.get("GEMINI_MODEL") or GEMINI_DEFAULT_MODEL,
                              fallback_model=fallback or None)
    if name is None:
        raise LLMError(
            "No AI provider is configured. Set ANTHROPIC_API_KEY, or GEMINI_API_KEY for the "
            "free Gemini tier (https://aistudio.google.com/apikey), in .env."
        )
    raise LLMError(f"Unknown LLM_PROVIDER '{name}'. Use 'anthropic' or 'gemini'.")


def describe() -> dict:
    """Provider info for GET /health (never includes keys)."""
    name = provider_name()
    try:
        p = get_provider()
        return {"provider": name, "model": p.model, "configured": True}
    except LLMError:
        return {"provider": name, "model": None, "configured": False}


# ── Anthropic ─────────────────────────────────────────────────────────────────

class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str):
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key)
        self.model = ANTHROPIC_MODEL

    def _friendly(self, exc) -> LLMError:
        msg = str(exc)
        log.error("Anthropic API error: %s", msg)
        if "credit balance is too low" in msg:
            return LLMError(
                "The Anthropic account has no API credit left. Add credit at "
                "console.anthropic.com → Plans & Billing, or switch to the free Gemini tier "
                "(LLM_PROVIDER=gemini)."
            )
        status = getattr(exc, "status_code", None)
        if status == 401:
            return LLMError("The Anthropic API key was rejected. Check ANTHROPIC_API_KEY in .env.")
        if status == 429:
            return LLMError("Anthropic rate limit reached. Wait a minute and try again.")
        return LLMError("The AI provider (Anthropic) returned an error. See the server logs.")

    def session(self, system: str, tools: list[dict], history: list[dict]):
        return _AnthropicSession(self, system, tools, history)

    def complete(self, prompt: str, max_tokens: int = 150) -> str:
        try:
            r = self.client.messages.create(
                model=ANTHROPIC_BRIEFING_MODEL,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
        except self._anthropic.APIError as exc:
            raise self._friendly(exc) from exc
        return next((b.text for b in r.content if b.type == "text"), "").strip()


class _AnthropicSession:
    def __init__(self, provider: AnthropicProvider, system, tools, history):
        self.p = provider
        self.system = system
        self.tools = tools
        self.messages = [
            {"role": h["role"], "content": str(h.get("content", ""))}
            for h in history if h.get("role") in ("user", "assistant")
        ]

    def add_user(self, text: str):
        self.messages.append({"role": "user", "content": text})

    def step(self) -> Turn:
        try:
            r = self.p.client.messages.create(
                model=self.p.model,
                max_tokens=1024,
                system=self.system,
                tools=self.tools,
                messages=self.messages,
            )
        except self.p._anthropic.APIError as exc:
            raise self.p._friendly(exc) from exc

        blocks = []
        turn = Turn()
        for b in r.content:
            if b.type == "text":
                blocks.append({"type": "text", "text": b.text})
                turn.text += b.text
            elif b.type == "tool_use":
                blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
                turn.tool_calls.append(ToolCall(b.id, b.name, b.input))
        self.messages.append({"role": "assistant", "content": blocks})
        return turn

    def add_tool_results(self, results):
        self.messages.append({
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(result, default=str),
                    **({"is_error": True} if is_error else {}),
                }
                for call, result, is_error in results
            ],
        })


# ── Gemini ────────────────────────────────────────────────────────────────────

_GEMINI_TYPES = {"object", "array", "string", "number", "integer", "boolean"}


def gemini_schema(schema: dict) -> dict:
    """Convert a JSON Schema tool definition to Gemini's Schema (uppercase type names)."""
    out = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str) and v in _GEMINI_TYPES:
            out[k] = v.upper()
        elif k == "properties" and isinstance(v, dict):
            out[k] = {name: gemini_schema(s) for name, s in v.items()}
        elif k == "items" and isinstance(v, dict):
            out[k] = gemini_schema(v)
        elif k in ("minItems", "maxItems"):
            out[k] = str(v)   # int64 fields are strings in Gemini's JSON API
        else:
            out[k] = v
    return out


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str, transport: httpx.BaseTransport | None = None,
                 fallback_model: str | None = None, retry_delays=_RETRY_DELAYS_S):
        self.api_key = api_key
        self.model = model
        self.fallback_model = fallback_model if fallback_model != model else None
        self._transport = transport   # tests inject httpx.MockTransport
        self._retry_delays = retry_delays

    def _send(self, model: str, body: dict) -> httpx.Response:
        try:
            with httpx.Client(timeout=_REQUEST_TIMEOUT_S, transport=self._transport) as client:
                return client.post(
                    GEMINI_URL.format(model=model),
                    headers={"x-goog-api-key": self.api_key},
                    json=body,
                )
        except httpx.TimeoutException:
            # An overloaded model often hangs instead of answering 503. Another 40 s wait
            # rarely helps, so a timeout skips the retries and goes to the fallback model.
            log.warning("Gemini %s timed out after %ss", model, _REQUEST_TIMEOUT_S)
            return httpx.Response(504, text="timeout")
        except httpx.HTTPError as exc:
            log.error("Gemini request failed: %s", exc)
            raise LLMError("Couldn't reach the Gemini API. Check the internet connection.") from exc

    def _post(self, body: dict, model: str | None = None,
              allow_fallback: bool = True) -> tuple[dict, str]:
        """
        POST with retries; returns (response_json, model_that_answered).

        An overloaded model (5xx or timeout) is retried after short waits, then the
        fallback model is tried once if allow_fallback. Overload spikes on the free
        tier are common and usually pass within seconds.

        A chat session must stay on one model: a thought signature from one model
        isn't valid for another. Sessions therefore pass the model that answered
        their first step, with allow_fallback=False, for every later step.
        """
        if model is None:
            model = self.model
            if (allow_fallback and self.fallback_model
                    and _cooldown_until.get(model, 0) > time.monotonic()):
                log.info("Gemini %s is cooling down after an overload; using %s",
                         model, self.fallback_model)
                model = self.fallback_model
                allow_fallback = False
        r = self._send(model, body)
        for delay in self._retry_delays:
            if r.status_code not in _RETRY_STATUSES:
                break
            log.warning("Gemini %s returned %s; retrying in %.1fs", model, r.status_code, delay)
            time.sleep(delay)
            r = self._send(model, body)

        if (r.status_code in _FALLBACK_STATUSES and allow_fallback
                and self.fallback_model and self.fallback_model != model):
            log.warning("Gemini %s still unavailable; falling back to %s for %d min",
                        model, self.fallback_model, _COOLDOWN_S // 60)
            _cooldown_until[model] = time.monotonic() + _COOLDOWN_S
            model = self.fallback_model
            r = self._send(model, body)

        if r.status_code != 200:
            log.error("Gemini API error %s: %s", r.status_code, r.text[:500])
            if r.status_code == 429:
                raise LLMError(
                    "Gemini free-tier limit reached (requests per minute or per day). "
                    "Wait a minute, or try again tomorrow if the daily quota is used up."
                )
            if r.status_code in (401, 403):
                raise LLMError("The Gemini API key was rejected. Check GEMINI_API_KEY in .env.")
            if r.status_code in _FALLBACK_STATUSES:
                raise LLMError(
                    "Gemini is overloaded right now (high demand on Google's side). "
                    "Try again in a minute."
                )
            if r.status_code == 404:
                raise LLMError(f"Gemini model '{model}' was not found. Check GEMINI_MODEL in .env.")
            raise LLMError("The AI provider (Gemini) returned an error. See the server logs.")
        return r.json(), model

    def _candidate(self, data: dict) -> dict:
        cands = data.get("candidates") or []
        if not cands or not cands[0].get("content"):
            reason = (data.get("promptFeedback") or {}).get("blockReason") \
                or (cands[0].get("finishReason") if cands else "no candidates")
            log.warning("Gemini returned no content: %s", reason)
            raise LLMError(f"Gemini returned no answer ({reason}). Try rephrasing the question.")
        return cands[0]["content"]

    def session(self, system: str, tools: list[dict], history: list[dict]):
        return _GeminiSession(self, system, tools, history)

    def complete(self, prompt: str, max_tokens: int = 150) -> str:
        # Gemini 3 models think before answering; leave room for that in the budget
        data, _ = self._post({
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max(max_tokens, 1024)},
        })
        parts = self._candidate(data).get("parts", [])
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


class _GeminiSession:
    def __init__(self, provider: GeminiProvider, system, tools, history):
        self.p = provider
        self.system = system
        self.tools = [{
            "functionDeclarations": [
                {"name": t["name"], "description": t["description"],
                 "parameters": gemini_schema(t["input_schema"])}
                for t in tools
            ]
        }]
        self.model = None   # set by the first step; every later step must use the same model
        self.contents = [
            {"role": "model" if h["role"] == "assistant" else "user",
             "parts": [{"text": str(h.get("content", ""))}]}
            for h in history if h.get("role") in ("user", "assistant")
        ]

    def add_user(self, text: str):
        self.contents.append({"role": "user", "parts": [{"text": text}]})

    def step(self) -> Turn:
        data, self.model = self.p._post({
            "systemInstruction": {"parts": [{"text": self.system}]},
            "contents": self.contents,
            "tools": self.tools,
            "generationConfig": {"maxOutputTokens": 2048},
        }, model=self.model, allow_fallback=self.model is None)
        content = self.p._candidate(data)
        # Replay the model's turn exactly as received (keeps thought signatures)
        self.contents.append({"role": "model", "parts": content.get("parts", [])})

        turn = Turn()
        for i, part in enumerate(content.get("parts", [])):
            if "functionCall" in part:
                fc = part["functionCall"]
                turn.tool_calls.append(
                    ToolCall(fc.get("id") or f"call_{len(self.contents)}_{i}",
                             fc["name"], fc.get("args") or {})
                )
            elif "text" in part and not part.get("thought"):
                turn.text += part["text"]
        return turn

    def add_tool_results(self, results):
        parts = []
        for call, result, is_error in results:
            payload = json.loads(json.dumps(result, default=str))   # make it JSON-safe
            if is_error:
                payload = {"error": payload}
            elif not isinstance(payload, dict):
                payload = {"result": payload}
            fr = {"name": call.name, "response": payload}
            if not call.id.startswith("call_"):
                fr["id"] = call.id   # echo Gemini's own call id when it sent one
            parts.append({"functionResponse": fr})
        self.contents.append({"role": "user", "parts": parts})
