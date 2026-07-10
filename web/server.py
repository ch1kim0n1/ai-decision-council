"""Live Council web server.

Serves the pixel-village UI and streams a real council deliberation over
Server-Sent Events (SSE). Each stage of the pipeline emits events as it
completes, so the frontend can animate each model "speaking" with its actual
Groq response.

Run:
    cd ai-decision-council
    .venv/bin/python web/server.py
    # then open http://localhost:8000
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, List

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse

from ai_decision_council.client import Council
from ai_decision_council.council import (
    CHAIRMAN_MODEL,
    _stage1_collect_responses_internal,
    _stage2_collect_rankings_internal,
    _stage3_synthesize_final_internal,
    calculate_aggregate_rankings,
)
from ai_decision_council.providers.base import (
    ProviderAuthError,
    ProviderConfigError,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderResponseError,
)
from ai_decision_council.providers.openai import OpenAIAdapter

HERE = Path(__file__).resolve().parent
INDEX = HERE / "index.html"

# Cap generation so no single model blows Groq's per-minute token budget when
# it's hit three times in quick succession (answer → rank → chairman). Keeping
# outputs tight also keeps the council fast and the speech bubbles readable.
MAX_TOKENS = 700

_THINK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_THINK_OPEN_RE = re.compile(r"<think>.*", re.IGNORECASE | re.DOTALL)


def _strip_think(text: str) -> str:
    """Remove reasoning-model <think> blocks that bloat downstream prompts."""
    cleaned = _THINK_RE.sub("", text or "")
    cleaned = _THINK_OPEN_RE.sub("", cleaned)  # drop any unclosed trailing block
    return cleaned.strip()


class GroqTunedAdapter(OpenAIAdapter):
    """OpenAI-compatible adapter tuned for Groq's free tier.

    Adds a ``max_tokens`` cap and honors the ``Retry-After`` header so a brief
    tokens-per-minute 429 waits out its window instead of failing the model.
    """

    async def chat(self, model: str, messages: List[Dict[str, str]], timeout: float) -> ProviderResponse:
        if not self.api_key:
            raise ProviderConfigError("Missing provider API key")
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        payload: Dict[str, Any] = {"model": model, "messages": messages, "max_tokens": MAX_TOKENS}
        if "qwen" in model.lower():  # keep reasoning models from spending the whole budget "thinking"
            payload["reasoning_effort"] = "none"

        attempts = self.max_retries + 1
        for attempt in range(attempts):
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(self.api_url, headers=headers, json=payload)
            if resp.status_code in (401, 403):
                raise ProviderAuthError(f"Authentication failed for model {model}")
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < self.max_retries:
                    try:
                        delay = float(resp.headers.get("retry-after", "")) + 0.3
                    except ValueError:
                        delay = self.retry_backoff_seconds * (2 ** attempt)
                    await asyncio.sleep(min(delay, 12.0))
                    continue
                raise ProviderRateLimitError(f"Rate limited for model {model}")
            resp.raise_for_status()
            data = resp.json()
            if not data.get("choices"):
                raise ProviderResponseError(f"Invalid response for model {model}: missing choices")
            content = data["choices"][0].get("message", {}).get("content", "") or ""
            if isinstance(content, list):
                content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
            return ProviderResponse(content=str(content), raw=data)
        raise ProviderRateLimitError(f"Rate limited for model {model}")


app = FastAPI(title="AI Council — Live Village")

# Build the Groq-configured council once at startup (config reused across
# requests; the low-level stage fns are stateless given an adapter).
_council = Council.from_env()
_CFG = _council.config
_ADAPTER = GroqTunedAdapter(
    api_key=_CFG.api_key,
    api_url=_CFG.api_url,
    max_retries=4,
    retry_backoff_seconds=1.5,
)


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


def _clip_ranking(text: str) -> str:
    """Turn a long stage-2 evaluation into a short, bubble-friendly line."""
    # Drop the machine-readable "FINAL RANKING:" block, keep the prose.
    prose = re.split(r"FINAL RANKING:", _strip_think(text), flags=re.IGNORECASE)[0].strip()
    first = re.split(r"(?<=[.!?])\s", prose)[0] if prose else "Cast my vote."
    return first[:150].strip()


async def _deliberate(prompt: str):
    """Async generator yielding SSE strings for one full council run."""
    cfg, adapter = _CFG, _ADAPTER
    models = list(cfg.models or [])
    timeout = cfg.stage_timeout_seconds

    try:
        yield _sse({"type": "meta", "models": models, "chairman": cfg.chairman_model})

        # ---- Round 1: independent answers ----
        yield _sse({"type": "stage", "n": 1, "label": "Round 1 · Opinions",
                    "desc": "Each model answers independently"})
        s1, e1 = await _stage1_collect_responses_internal(
            user_query=prompt, models=models, adapter=adapter, timeout=timeout,
        )
        if not s1:
            yield _sse({"type": "error", "message": "All models failed to respond. Check the server logs / Groq key."})
            return
        for r in s1:  # strip reasoning noise so it doesn't bloat later rounds
            r["response"] = _strip_think(r["response"])
            yield _sse({"type": "answer", "model": r["model"], "text": r["response"]})

        # ---- Round 2: peer ranking ----
        yield _sse({"type": "stage", "n": 2, "label": "Round 2 · Peer ranking",
                    "desc": "Models score each other’s answers"})
        s2, label_to_model, e2 = await _stage2_collect_rankings_internal(
            user_query=prompt, stage1_results=s1, models=models, adapter=adapter, timeout=timeout,
        )
        for r in s2:
            yield _sse({"type": "ranking", "model": r["model"], "text": _clip_ranking(r["ranking"])})
        agg = calculate_aggregate_rankings(s2, label_to_model)
        yield _sse({"type": "scores", "ranking": agg})

        # ---- Round 3: chairman verdict ----
        yield _sse({"type": "stage", "n": 3, "label": "Round 3 · Verdict",
                    "desc": "The chairman synthesizes"})
        s3, e3 = await _stage3_synthesize_final_internal(
            user_query=prompt, stage1_results=s1, stage2_results=s2,
            chairman_model=cfg.chairman_model or CHAIRMAN_MODEL,
            adapter=adapter, timeout=timeout,
        )
        yield _sse({"type": "verdict", "model": s3.get("model", cfg.chairman_model), "text": _strip_think(s3.get("response", ""))})

        errors = [*(e1 or []), *(e2 or []), *(e3 or [])]
        yield _sse({"type": "done", "errors": [getattr(e, "model", "?") for e in errors]})
    except Exception as ex:  # noqa: BLE001 - surface any failure to the UI
        yield _sse({"type": "error", "message": f"{type(ex).__name__}: {ex}"})


# Short council names, shared with the UI's sprite nameplates, so members can
# address each other by name in the debate ("I disagree with Scout…").
SHORT = {
    "openai/gpt-oss-120b": "GPT-OSS",
    "llama-3.3-70b-versatile": "Llama 3.3",
    "qwen/qwen3-32b": "Qwen 3",
    "meta-llama/llama-4-scout-17b-16e-instruct": "Scout",
    "llama-3.1-8b-instant": "Instant",
}
_REVISED_HINTS = (
    "changed my mind", "change my mind", "i revise", "revising my", "you're right",
    "you are right", "i now think", "i concede", "fair point", "i'll switch",
    "i now agree", "persuaded me", "convinced me", "on reflection", "i was wrong",
)


def _short(model: str) -> str:
    return SHORT.get(model, model.split("/")[-1])


async def _one(model: str, prompt: str, timeout: float) -> str | None:
    """Single chat turn; returns clean text or None on failure."""
    try:
        resp = await _ADAPTER.chat(model, [{"role": "user", "content": prompt}], timeout)
        return _strip_think(resp.content)
    except Exception:  # noqa: BLE001 - a dropped member shouldn't kill the debate
        return None


async def _debate(user_query: str, rounds: int):
    """Multi-turn debate: openings → members rebut each other → chairman verdict."""
    cfg = _CFG
    models = list(cfg.models or [])
    timeout = cfg.stage_timeout_seconds
    try:
        yield _sse({"type": "meta", "models": models, "chairman": cfg.chairman_model, "mode": "debate"})

        # ---- Opening statements (parallel) ----
        yield _sse({"type": "stage", "n": 0, "label": "Opening statements",
                    "desc": "Each member states their position"})
        open_prompts = [
            f"You are {_short(m)}, one of five members of an AI council debating this question:\n\n"
            f"{user_query}\n\nGive your opening position in 2–4 sentences. Take a clear, specific stance."
            for m in models
        ]
        openings = await asyncio.gather(*[_one(m, p, timeout) for m, p in zip(models, open_prompts)])
        positions: Dict[str, str] = {}
        for m, text in zip(models, openings):
            if text:
                positions[m] = text
                yield _sse({"type": "answer", "model": m, "text": text})
        if not positions:
            yield _sse({"type": "error", "message": "No members responded. Check the server logs / Groq key."})
            return

        # ---- Debate rounds ----
        for rnd in range(1, rounds + 1):
            yield _sse({"type": "stage", "n": rnd, "label": f"Debate · Round {rnd}",
                        "desc": "Members respond to each other"})
            members = list(positions.keys())

            def _debate_prompt(me: str) -> str:
                others = "\n\n".join(
                    f"{_short(o)}: {positions[o]}" for o in members if o != me
                )
                return (
                    f"You are {_short(me)} in a live AI council debate about:\n\n{user_query}\n\n"
                    f"Your current position:\n{positions[me]}\n\n"
                    f"Other members' current positions:\n{others}\n\n"
                    "Respond in 2–4 sentences. Address other members BY NAME — challenge the "
                    "weakest argument, defend your view, or revise it if someone changed your "
                    "mind (say so explicitly). Be concise and direct."
                )

            replies = await asyncio.gather(*[_one(m, _debate_prompt(m), timeout) for m in members])
            for m, text in zip(members, replies):
                if text:
                    positions[m] = text
                    revised = any(h in text.lower() for h in _REVISED_HINTS)
                    yield _sse({"type": "rebuttal", "model": m, "text": text, "round": rnd, "revised": revised})

        # ---- Chairman verdict over the whole debate ----
        yield _sse({"type": "stage", "n": rounds + 1, "label": "Verdict",
                    "desc": "The chairman weighs the debate"})
        final_positions = "\n\n".join(f"{_short(m)}: {p}" for m, p in positions.items())
        verdict_prompt = (
            "You are the Chairman of an AI council. The members debated this question:\n\n"
            f"{user_query}\n\nFinal positions after the debate:\n\n{final_positions}\n\n"
            "Synthesize one decisive verdict in 4–6 sentences: weigh the strongest arguments, "
            "note where the council converged or split, and give a clear recommendation."
        )
        chairman = cfg.chairman_model or CHAIRMAN_MODEL
        verdict = await _one(chairman, verdict_prompt, timeout)
        yield _sse({"type": "verdict", "model": chairman,
                    "text": verdict or "The chairman was unable to reach a verdict."})
        yield _sse({"type": "done", "errors": []})
    except Exception as ex:  # noqa: BLE001
        yield _sse({"type": "error", "message": f"{type(ex).__name__}: {ex}"})


@app.get("/")
def index() -> FileResponse:
    return FileResponse(INDEX)


@app.get("/api/council/stream")
def stream(q: str, mode: str = "council", rounds: int = 2):
    prompt = (q or "").strip() or "Should our startup use microservices or a monolith at launch?"
    if mode == "debate":
        rounds = max(1, min(int(rounds), 3))  # keep free-tier token budget sane
        gen = _debate(prompt, rounds)
    else:
        gen = _deliberate(prompt)
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "provider": _CFG.provider, "models": _CFG.models, "chairman": _CFG.chairman_model}


if __name__ == "__main__":
    import os

    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    print(f"\n  \U0001f3d8️  Council village running → http://localhost:{port}\n")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
