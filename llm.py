"""Provider-agnostic, free-tier-first LLM client for Sol.

Every provider here speaks the OpenAI chat-completions protocol, so one
streaming + tool-calling implementation covers all of them. Providers are
tried in order; a provider that fails before sending any text (rate limit,
outage, unsupported model, timeout) is skipped and the next one answers, so
visitors never see a free tier running out.

Configure with environment variables. Any provider whose key is set is used:

  GEMINI_API_KEY      Google AI Studio (free, no card)   SOL_GEMINI_MODELS
                      (free use is "Unpaid Services": Google may use prompts to improve its products, so keep it
                      out of LLM_PII_PROVIDERS unless the key's Cloud project has billing enabled)
  GROQ_API_KEY        Groq (free, very fast)              SOL_GROQ_MODELS
  MISTRAL_API_KEY     Mistral "Experiment" plan (free)    SOL_MISTRAL_MODELS
  OPENROUTER_API_KEY  OpenRouter ":free" models           SOL_OPENROUTER_MODELS (falls back to CHAT_MODELS)
  OPENAI_API_KEY      OpenAI (paid)                       OPENAI_MODEL
  CEREBRAS_API_KEY    Cerebras (free tier)                SOL_CEREBRAS_MODELS
  SAMBANOVA_API_KEY   SambaNova Cloud (free tier)         SOL_SAMBANOVA_MODELS
  GITHUB_MODELS_TOKEN GitHub Models (free, rate limited)  SOL_GITHUB_MODELS
  NVIDIA_API_KEY      NVIDIA NIM (free developer access)  SOL_NVIDIA_MODELS
  CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN
                      Workers AI (daily free allowance)   SOL_CLOUDFLARE_MODELS
  HF_TOKEN            Hugging Face inference router       SOL_HF_MODELS
  SOL_LOCAL_BASE_URL  a model you run yourself with Ollama, llama.cpp or vLLM  SOL_LOCAL_MODELS
                      (e.g. http://my-box:11434/v1; prompts never leave your machine, no per-token cost)
  SOL_CUSTOM_BASE_URL + SOL_CUSTOM_API_KEY + SOL_CUSTOM_MODELS
                      any other OpenAI-compatible endpoint (vLLM, Ollama,
                      Together, Cerebras, a model you host on Render, ...)
  SOL_PROVIDER_ORDER  comma-separated order, default gemini,groq,mistral,openrouter,openai,custom,local
                      (Admin > Conversations > Control overrides this order, the models and
                      which providers may answer, without a redeploy; see sol_config.py)
                      (providers set up but not named are tried after these, in the order above)
  LLM_PII_PROVIDERS   providers allowed to see prospect personal data (Radar
                      deep dives, outbound openers, reply classification),
                      default openai; "none" keeps those paths on rules only
"""
import os
import json
import re
import time
import asyncio
import logging
from dataclasses import dataclass, field
from typing import AsyncIterator, Dict, List, Optional

import httpx

logger = logging.getLogger("solix.llm")


@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str
    models: List[str]
    extra: Dict = field(default_factory=dict)
    headers: Dict = field(default_factory=dict)


# OpenRouter's free models; CHAT_MODELS on the Render service overrides this.
# openrouter/free routes to whichever free model is up right now; named :free models come and go.
DEFAULT_OPENROUTER_MODELS = "openrouter/free,google/gemma-4-31b-it:free,nvidia/nemotron-3.5-lightning:free"


def _models(var: str, default: str, fallback_var: Optional[str] = None) -> List[str]:
    raw = os.environ.get(var) or (os.environ.get(fallback_var) if fallback_var else None) or default
    return [m.strip() for m in raw.split(",") if m.strip()]


def configured_providers() -> List[Provider]:
    site = os.environ.get("SITE_URL", "https://www.solix.com")
    known = {}
    if os.environ.get("GEMINI_API_KEY"):
        known["gemini"] = Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", os.environ["GEMINI_API_KEY"],
                                   _models("SOL_GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite"))
    if os.environ.get("GROQ_API_KEY"):
        known["groq"] = Provider("groq", "https://api.groq.com/openai/v1", os.environ["GROQ_API_KEY"],
                                 _models("SOL_GROQ_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b"), {"reasoning_effort": "low"})
    if os.environ.get("MISTRAL_API_KEY"):
        known["mistral"] = Provider("mistral", "https://api.mistral.ai/v1", os.environ["MISTRAL_API_KEY"], _models("SOL_MISTRAL_MODELS", "mistral-small-latest"))
    if os.environ.get("OPENROUTER_API_KEY"):
        known["openrouter"] = Provider("openrouter", "https://openrouter.ai/api/v1", os.environ["OPENROUTER_API_KEY"],
                                       _models("SOL_OPENROUTER_MODELS", DEFAULT_OPENROUTER_MODELS, "CHAT_MODELS"),
                                       headers={"HTTP-Referer": site, "X-Title": "Solix Sol concierge"})
    if os.environ.get("OPENAI_API_KEY"):
        known["openai"] = Provider("openai", "https://api.openai.com/v1", os.environ["OPENAI_API_KEY"], _models("OPENAI_MODEL", "gpt-4o-mini"))
    # More free tiers, so a busy one never leaves the Radar and Sol on rules. Model names change; override with the SOL_*_MODELS variables.
    if os.environ.get("CEREBRAS_API_KEY"):
        known["cerebras"] = Provider("cerebras", "https://api.cerebras.ai/v1", os.environ["CEREBRAS_API_KEY"], _models("SOL_CEREBRAS_MODELS", "gpt-oss-120b,llama-3.3-70b"))
    if os.environ.get("SAMBANOVA_API_KEY"):
        known["sambanova"] = Provider("sambanova", "https://api.sambanova.ai/v1", os.environ["SAMBANOVA_API_KEY"],
                                      _models("SOL_SAMBANOVA_MODELS", "Meta-Llama-3.3-70B-Instruct,DeepSeek-V3-0324"))
    if os.environ.get("GITHUB_MODELS_TOKEN"):
        known["github"] = Provider("github", "https://models.github.ai/inference", os.environ["GITHUB_MODELS_TOKEN"],
                                   _models("SOL_GITHUB_MODELS", "openai/gpt-4.1-mini,openai/gpt-4o-mini"))
    if os.environ.get("NVIDIA_API_KEY"):
        known["nvidia"] = Provider("nvidia", "https://integrate.api.nvidia.com/v1", os.environ["NVIDIA_API_KEY"],
                                   _models("SOL_NVIDIA_MODELS", "meta/llama-3.3-70b-instruct,openai/gpt-oss-120b"))
    if os.environ.get("CLOUDFLARE_ACCOUNT_ID") and os.environ.get("CLOUDFLARE_API_TOKEN"):
        known["cloudflare"] = Provider("cloudflare", f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CLOUDFLARE_ACCOUNT_ID']}/ai/v1",
                                       os.environ["CLOUDFLARE_API_TOKEN"], _models("SOL_CLOUDFLARE_MODELS", "@cf/meta/llama-3.3-70b-instruct-fp8-fast,@cf/openai/gpt-oss-120b"))
    if os.environ.get("HF_TOKEN"):
        known["huggingface"] = Provider("huggingface", "https://router.huggingface.co/v1", os.environ["HF_TOKEN"],
                                        _models("SOL_HF_MODELS", "openai/gpt-oss-120b,meta-llama/Llama-3.3-70B-Instruct"))
    if os.environ.get("SOL_LOCAL_BASE_URL"):
        known["local"] = Provider("local", os.environ["SOL_LOCAL_BASE_URL"].rstrip("/"), os.environ.get("SOL_LOCAL_API_KEY", ""),
                                  _models("SOL_LOCAL_MODELS", "qwen2.5:7b-instruct"))
    if os.environ.get("SOL_CUSTOM_BASE_URL") and os.environ.get("SOL_CUSTOM_MODELS"):
        known["custom"] = Provider("custom", os.environ["SOL_CUSTOM_BASE_URL"].rstrip("/"), os.environ.get("SOL_CUSTOM_API_KEY", ""), _models("SOL_CUSTOM_MODELS", ""))
    order = [p.strip() for p in os.environ.get("SOL_PROVIDER_ORDER", "gemini,groq,mistral,openrouter,openai,custom,local").split(",")]
    ordered = [known[p] for p in order if p in known]
    return ordered + [p for n, p in known.items() if n not in order]


# Free tiers have no data processing agreement and may train on prompts, so prospect
# personal data goes only to providers named here (Sol's public chat answers are unaffected).
DEFAULT_PII_PROVIDERS = "openai"


def pii_providers() -> List[Provider]:
    """The configured providers allowed to process prospect personal data, in failover order."""
    allowed = {p.strip().lower() for p in (os.environ.get("LLM_PII_PROVIDERS", "").strip() or DEFAULT_PII_PROVIDERS).split(",") if p.strip()}
    return [p for p in configured_providers() if p.name in allowed]


# Providers whose terms keep prompts out of model training by default: your own machine,
# your own endpoint, and OpenAI's API. Free tiers (Gemini free, OpenRouter ":free" models and
# others) may log or train on prompts. Admin > Sol control can mark any provider either way.
PRIVATE_BY_DEFAULT = {"local", "custom", "openai"}


class ProviderError(Exception):
    pass


# --- health and rest, per lane and (provider, model) ---
# Lanes keep Sol's visitor chat apart from the staff Copilot and the background agents (deep dives, openers,
# reply labels): a long agent prompt that times out or hits a per-minute limit must not rest a model Sol needs, and
# the control screen shows Sol's own health. A model that is gone or out of its daily allowance rests in every lane.
LANES = ("sol", "copilot", "agents")
_stats_by_lane: Dict[str, Dict[tuple, dict]] = {lane: {} for lane in LANES}
_stats: Dict[tuple, dict] = _stats_by_lane["sol"]


def _record(key: tuple, ok: bool, ttft_ms: Optional[float] = None, error: str = "", lane: str = "sol") -> None:
    s = _stats_by_lane.get(lane, _stats).setdefault(key, {"ok": 0, "failed": 0, "ttft_ms": None, "last_ok": None, "last_error": None, "last_error_at": None})
    if ok:
        s["ok"] += 1
        s["last_ok"] = time.time()
        if ttft_ms is not None:
            # Moving average of time to first token, so one slow answer doesn't dominate.
            s["ttft_ms"] = round(ttft_ms if s["ttft_ms"] is None else s["ttft_ms"] * 0.8 + ttft_ms * 0.2)
    else:
        s["failed"] += 1
        s["last_error"], s["last_error_at"] = error[:200], time.time()


def health() -> List[dict]:
    now = time.monotonic()
    return [{"provider": p, "model": m, **s, "resting_seconds": max(0, round(_cooldown.get((p, m), 0) - now))} for (p, m), s in sorted(_stats.items())]


# --- concurrency: a provider (a local model above all) serves only so many answers at once ---
_slots: Dict[str, asyncio.Semaphore] = {}
_slot_sizes: Dict[str, int] = {}


def _slot(name: str, size: Optional[int]) -> Optional[asyncio.Semaphore]:
    if not size:
        return None
    if _slot_sizes.get(name) != size:
        _slots[name], _slot_sizes[name] = asyncio.Semaphore(size), size
    return _slots[name]


# One pooled client for every answer: no TLS handshake per message, which is most of the
# latency on a short reply, and a bounded number of sockets under a burst of visitors.
_shared: Optional[httpx.AsyncClient] = None
_shared_loop = None


def shared_client() -> httpx.AsyncClient:
    global _shared, _shared_loop
    loop = asyncio.get_running_loop()
    if _shared is None or _shared.is_closed or _shared_loop is not loop:
        _shared_loop = loop
        _shared = httpx.AsyncClient(timeout=httpx.Timeout(45, connect=8), limits=httpx.Limits(max_connections=200, max_keepalive_connections=40))
    return _shared


# lane -> (provider, model) -> monotonic time until which it is skipped after a rate limit or outage.
_cooldown_by_lane: Dict[str, Dict[tuple, float]] = {lane: {} for lane in LANES}
_cooldown: Dict[tuple, float] = _cooldown_by_lane["sol"]
COOLDOWN_RATE_LIMIT = 300
COOLDOWN_ERROR = 20
COOLDOWN_SLOW = 180        # no first token in time, or an empty reply
COOLDOWN_GONE = 6 * 3600   # retired, unknown or "not available for free": it won't come back in minutes
COOLDOWN_DAILY_CAP = 3600  # a free tier's daily allowance is spent

GONE = re.compile(r"HTTP 404|model_not_found|not_found_error|does not exist|decommissioned|deprecated|no longer (supported|available)|"
                  r"unavailable for free|not a valid model|invalid model|unknown model|no endpoints found", re.I)
DAILY_CAP = re.compile(r"per[- ]day|daily|free-models-per-day|quota exceeded for .*day", re.I)


def cooldown_for(msg: str) -> float:
    """How long a model rests after this failure. Retrying a dead model every 20s cost every visitor seconds."""
    if GONE.search(msg):
        return COOLDOWN_GONE
    if "429" in msg or "quota" in msg.lower() or "rate limit" in msg.lower():
        return COOLDOWN_DAILY_CAP if DAILY_CAP.search(msg) else COOLDOWN_RATE_LIMIT
    if "no answer within" in msg or "empty reply" in msg:
        return COOLDOWN_SLOW
    return COOLDOWN_ERROR


def _cool(key: tuple, seconds: float, lane: str = "sol") -> None:
    until = time.monotonic() + seconds
    shared = seconds >= COOLDOWN_DAILY_CAP  # gone, or the day's allowance spent: no lane can use it either
    for name, table in _cooldown_by_lane.items():
        if name == lane or shared:
            table[key] = max(table.get(key, 0), until)


def _available(key: tuple, lane: str = "sol") -> bool:
    return _cooldown_by_lane.get(lane, _cooldown).get(key, 0) <= time.monotonic()


def reset_rest() -> None:
    """Forget every lane's rest and health (tests)."""
    for table in (*_cooldown_by_lane.values(), *_stats_by_lane.values()):
        table.clear()


async def _stream_one(client: httpx.AsyncClient, p: Provider, model: str, messages: list, tools: Optional[list], max_tokens: int, temperature: float) -> AsyncIterator[dict]:
    body = {"model": model, "messages": messages, "stream": True, "max_tokens": max_tokens, "temperature": temperature, **p.extra}
    if p.name == "gemini":
        # 2.5 models can skip thinking (faster first token); 3.x models can't, so keep it low.
        body["reasoning_effort"] = "none" if model.startswith("gemini-2.5") else "low"
    elif p.name == "groq":
        # Groq rejects a reasoning_effort a model doesn't take: gpt-oss wants low/medium/high, Qwen none/default,
        # and the rest take none at all. One provider-wide "low" made every non-gpt-oss model fail.
        body.pop("reasoning_effort", None)
        if "gpt-oss" in model:
            body["reasoning_effort"] = "low"
        elif "qwen" in model.lower():
            body["reasoning_effort"] = "none"
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    headers = {"Content-Type": "application/json", **p.headers}
    if p.api_key:
        headers["Authorization"] = f"Bearer {p.api_key}"
    async with client.stream("POST", f"{p.base_url}/chat/completions", json=body, headers=headers) as r:
        if r.status_code != 200:
            detail = (await r.aread())[:300].decode("utf-8", "replace")
            raise ProviderError(f"HTTP {r.status_code}: {detail}")
        calls: Dict[int, dict] = {}
        async for line in r.aiter_lines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                data = json.loads(payload)
            except ValueError:
                continue
            if data.get("error"):
                raise ProviderError(str(data["error"])[:300])
            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    yield {"type": "text", "text": delta["content"]}
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index")
                    if idx is None:
                        # Some providers omit `index`: a new id starts a call, anything else continues the last one.
                        idx = len(calls) if (tc.get("id") or not calls) else max(calls)
                    slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["name"] = fn.get("name") or slot["name"]
                    slot["arguments"] += fn.get("arguments") or ""
        if calls:
            out = []
            for i, c in sorted(calls.items()):
                try:
                    args = json.loads(c["arguments"] or "{}")
                except ValueError:
                    args = {}
                out.append({"id": c["id"] or f"call_{i}", "name": c["name"], "arguments": args if isinstance(args, dict) else {}})
            yield {"type": "tool_calls", "calls": out}


async def stream_completion(messages: list, tools: Optional[list] = None, max_tokens: int = 900, temperature: float = 0.6, providers: Optional[List[Provider]] = None,
                            client: Optional[httpx.AsyncClient] = None, first_token_timeout: Optional[float] = None,
                            concurrency: Optional[Dict[str, int]] = None, lane: str = "sol") -> AsyncIterator[dict]:
    """Streams one assistant turn, failing over across providers and models.

    Yields {"type": "text", "text"}, {"type": "tool_calls", "calls"} and
    finally {"type": "meta", "provider", "model"}. Raises ProviderError when
    every provider fails before producing output.

    first_token_timeout: a model that hasn't started answering within this many
    seconds is abandoned for the next one, so a slow free tier never holds a visitor.
    concurrency: {provider: max answers at once}; a provider that is full is passed
    over for the next one (or waited for, when it is the last choice).
    lane: "sol" (the visitor chat and Sol's admin tests, the default), "copilot" (Sol for CRM) or "agents"
    (background work): which
    rest and health table this call reads and writes.
    """
    lane = lane if lane in _cooldown_by_lane else "sol"
    providers = configured_providers() if providers is None else providers
    if not providers:
        raise ProviderError("No AI provider is configured")
    client = client or shared_client()
    errors = []
    candidates = [(p, m) for p in providers for m in p.models]
    # If everything is cooling down, try anyway rather than refuse.
    ready = [c for c in candidates if _available((c[0].name, c[1]), lane)] or candidates
    for n, (p, model) in enumerate(ready):
        last = n == len(ready) - 1
        slot = _slot(p.name, (concurrency or {}).get(p.name))
        if slot is not None and slot.locked() and not last:
            errors.append(f"{p.name}/{model}: busy")
            continue
        started, t0 = False, time.monotonic()
        try:
            if slot is not None:
                await slot.acquire()
            try:
                gen = _stream_one(client, p, model, messages, tools, max_tokens, temperature).__aiter__()
                while True:
                    try:
                        if not started and first_token_timeout:
                            event = await asyncio.wait_for(gen.__anext__(), first_token_timeout)
                        else:
                            event = await gen.__anext__()
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        await gen.aclose()
                        raise ProviderError(f"no answer within {first_token_timeout:g}s")
                    if not started:
                        started = True
                        _record((p.name, model), True, (time.monotonic() - t0) * 1000, lane=lane)
                    yield event
            finally:
                if slot is not None:
                    slot.release()
            if not started:
                # Free models sometimes spend the whole budget thinking and say nothing.
                raise ProviderError("empty reply")
            yield {"type": "meta", "provider": p.name, "model": model}
            return
        except (ProviderError, httpx.HTTPError) as e:
            msg = str(e) or e.__class__.__name__
            if started:
                # Text already reached the visitor; switching models mid-answer would garble it.
                _record((p.name, model), False, error=f"mid-stream: {msg}", lane=lane)
                raise ProviderError(f"{p.name}/{model} failed mid-stream: {msg}")
            _record((p.name, model), False, error=msg, lane=lane)
            _cool((p.name, model), cooldown_for(msg), lane)
            errors.append(f"{p.name}/{model}: {msg}")
            logger.warning("Sol provider %s/%s unavailable, trying next: %s", p.name, model, msg[:200])
    raise ProviderError("; ".join(errors) or "No provider answered")
