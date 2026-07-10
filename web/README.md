# The Council Green — live web UI

A pixel-village front-end for `ai-decision-council`. Five Kenney characters
gather in the square and each **speaks its model's real Groq answer** as the
council deliberates (answer → peer-rank → chairman verdict), streamed live.

## Run it

```bash
cd ai-decision-council
.venv/bin/python web/server.py
# open http://localhost:8000
```

Port 8000 busy? Pick another:

```bash
PORT=8011 .venv/bin/python web/server.py   # open http://localhost:8011
```

The server reads your `.env` (currently Groq). The header badge shows
**● live** when connected; if the backend isn't running, the page still loads
and plays a scripted **demo** so the visuals work offline.

## How it's wired

```
 browser (index.html)                 web/server.py (FastAPI)
 ─────────────────────                ────────────────────────
 GET /                        ──────▶ serves index.html
 GET /api/health              ──────▶ {provider, models, chairman}
 GET /api/council/stream?q=…  ──────▶ SSE: one event per stage / model
        │                                    │
        │  EventSource                       │  runs the real 3-stage council
        ▼                                    ▼  (Groq, via a tuned adapter)
 paced sprite animation  ◀── data: {type:"answer"|"ranking"|"verdict"|…}
```

### SSE event types
| type | payload | UI effect |
|------|---------|-----------|
| `meta`    | `{models, chairman}` | — |
| `stage`   | `{n, label, desc}` | status bar + clears bubbles |
| `answer`  | `{model, text}` | that villager speaks (Round 1) |
| `ranking` | `{model, text}` | that villager speaks (Round 2) |
| `scores`  | `{ranking:[…]}` | 🥇🥈🥉 medals on nameplates |
| `verdict` | `{model, text}` | chairman's final speech (Round 3) |
| `done` / `error` | — | adjourn / surface failure |

## Groq free-tier tuning (in `server.py`)

`GroqTunedAdapter` wraps the stock OpenAI-compatible adapter to survive the
free tier when a model is hit three times in ~10s:

- **`max_tokens` cap** (700) so no call blows the per-minute token budget
- **`Retry-After`-aware retries** (4×) so a brief 429 waits out its window
- **`reasoning_effort: "none"` for qwen** + `<think>` stripping, so reasoning
  models return a real answer instead of spending the budget thinking

Model → character mapping lives in `index.html` (`MODEL2SPRITE`); update it if
you change `LLM_COUNCIL_MODELS` in `.env`.

## Assets
Kenney *Mini Characters* (sprites) and *Tiny Town* (backdrop tiles), CC0,
embedded as base64 so the page is fully self-contained (no external requests).
Source packs live in `../../assets/`.
