from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.local_scorer import (
    deduplicate_cross_platform_leads,
    display_startup_name,
    generate_founder_dm_local,
    generate_strategy_local,
    score_signals_local,
)

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

PLACEHOLDER_KEYS = {"", "your_gemini_api_key_here", "REPLACE_ME"}


class GeminiConfigError(RuntimeError):
    """Raised when GEMINI_API_KEY is missing or still set to a placeholder."""


class StrategySchema(BaseModel):
    product_summary: str = Field(
        description="Crisp 1-2 sentence B2B product summary for the target startup."
    )
    competitors: list[str] = Field(
        description="Exactly 5 direct or adjacent competitor names."
    )
    queries: list[str] = Field(
        description=(
            "6 to 8 high-intent B2B buying-signal search queries (2 to 5 words each) "
            "suitable for Hacker News, Reddit, and GitHub Issues."
        )
    )


class ScoredSignalItem(BaseModel):
    id: str = Field(description="The exact candidate id from the input list.")
    score: int = Field(ge=1, le=10, description="Buying-intent score from 1 to 10.")
    why: str = Field(
        description="One crisp sentence explaining the specific buying intent or pain."
    )
    suggested_reply: str = Field(
        description="Two helpful, non-spammy sentences offering genuine technical advice."
    )


class ScoredBatchSchema(BaseModel):
    items: list[ScoredSignalItem]


class FounderDMSchema(BaseModel):
    dm_text: str = Field(
        description=(
            "A crisp 4-line copy-pasteable cold DM/email to the YC startup founder "
            "embedding top 3 real lead links with 1-line summaries and offering a "
            "free 7-day automated Slack feed."
        )
    )


def get_gemini_settings() -> dict[str, Any]:
    """Read GEMINI_API_KEY and GEMINI_MODEL from environment and .env safely."""
    load_dotenv(ENV_FILE, override=False)
    file_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key in PLACEHOLDER_KEYS:
        candidate = str(file_vals.get("GEMINI_API_KEY") or "").strip()
        if candidate not in PLACEHOLDER_KEYS:
            api_key = candidate

    model = os.getenv("GEMINI_MODEL", "").strip()
    if not model:
        model = str(file_vals.get("GEMINI_MODEL") or "").strip() or "gemini-2.5-flash"

    configured = api_key not in PLACEHOLDER_KEYS
    return {
        "configured": configured,
        "api_key": api_key if configured else "",
        "model": model,
    }


def _create_client() -> tuple[genai.Client, str]:
    settings = get_gemini_settings()
    if not settings["configured"]:
        raise GeminiConfigError(
            "GEMINI_API_KEY is missing or still a placeholder."
        )
    client = genai.Client(api_key=settings["api_key"])
    return client, str(settings["model"])


def _extract_json_fallback(text: str) -> Any:
    """Extract JSON object/array from raw model text if response_parsed is empty."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def generate_strategy(
    startup_name: str,
    product_summary: str = "",
    website_context: dict[str, Any] | None = None,
    existing_competitors: list[str] | None = None,
) -> dict[str, Any]:
    """Generate competitors & queries via Gemini when configured, or Zero-API Local Engine otherwise."""
    settings = get_gemini_settings()
    if not settings["configured"]:
        return generate_strategy_local(
            startup_name=startup_name,
            product_summary=product_summary,
            competitors=existing_competitors,
            website_context=website_context,
        )

    client, model = _create_client()
    comp_hint = ", ".join(c for c in (existing_competitors or []) if c.strip())
    site_block = ""
    if website_context and website_context.get("ok"):
        site_block = (
            f"\nFetched Website Info ({website_context.get('url', '')}):\n"
            f"- Title: {website_context.get('title', '')}\n"
            f"- Meta Description: {website_context.get('description', '')}\n"
            f"- Page Excerpt: {website_context.get('text', '')[:1400]}\n"
        )

    prompt = f"""You are a B2B go-to-market researcher helping find high-intent buyers on Hacker News, Reddit, and GitHub Issues for a Y Combinator startup.

Target Startup: {startup_name}
User-Provided Summary: {product_summary or "(none provided; infer from website info below)"}
Optional Known Competitors: {comp_hint or "(none provided)"}
{site_block}

Return strict JSON matching the schema:
1. `product_summary`: If the user provided a summary, refine or keep it as 1-2 crisp sentences. If none was provided, write 1-2 crisp sentences from the website context.
2. `competitors`: Exactly 5 real, well-known competitors or legacy alternatives that buyers might complain about or switch away from (incorporate any valid user-provided competitors first).
3. `queries`: 6 to 8 concise search queries (2 to 5 words each, plain keywords without boolean OR/AND/quotes) that uncover active buyers on Hacker News, Reddit, and GitHub Issues. Include patterns like:
   - "<Competitor> alternative"
   - "<Competitor> too expensive"
   - "<Competitor> slow" or "<Competitor> migration"
   - "<core pain point> tool recommendation"
   - "<workflow bottleneck> open source"
"""

    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.3,
            response_mime_type="application/json",
            response_schema=StrategySchema,
        ),
    )

    parsed = response.parsed
    if parsed is None:
        raw = _extract_json_fallback(response.text or "{}")
        parsed = StrategySchema.model_validate(raw)

    competitors = [c.strip() for c in parsed.competitors if c.strip()][:5]
    queries = [q.strip() for q in parsed.queries if q.strip()][:8]
    return {
        "product_summary": parsed.product_summary.strip(),
        "competitors": competitors,
        "queries": queries,
        "engine_used": f"Gemini ({model})",
        "model_used": model,
    }


def score_signals_batch(
    startup_name: str,
    product_summary: str,
    competitors: list[str],
    signals: list[dict[str, Any]],
    min_score: int = 7,
    batch_size: int = 15,
) -> dict[str, Any]:
    """Score candidate signals via Zero-API Local Engine, or pre-filter locally + refine with Gemini."""
    settings = get_gemini_settings()

    if not settings["configured"]:
        return score_signals_local(
            startup_name=startup_name,
            product_summary=product_summary,
            competitors=competitors,
            signals=signals,
            min_score=min_score,
        )

    if not signals:
        return {
            "qualified_leads": [],
            "total_evaluated": 0,
            "noise_filtered_count": 0,
            "filtered_out": 0,
            "batches_run": 0,
            "batch_errors": [],
            "engine_used": f"Local Pre-Filter + Gemini ({settings['model']})",
            "model_used": settings["model"],
        }

    # Step 1: Run Zero-API Local Engine first to strip noise and keep score >= 5 candidates
    prefilter = score_signals_local(
        startup_name=startup_name,
        product_summary=product_summary,
        competitors=competitors,
        signals=signals,
        min_score=5,
    )
    pre_candidates = prefilter["qualified_leads"]
    local_noise_dropped = prefilter["noise_filtered_count"]
    matched_signals_by_id = {
        item["id"]: item.get("matched_signals", []) for item in pre_candidates
    }

    client, model = _create_client()
    if not pre_candidates:
        return {
            "qualified_leads": [],
            "total_evaluated": len(signals),
            "noise_filtered_count": local_noise_dropped,
            "filtered_out": local_noise_dropped,
            "batches_run": 0,
            "batch_errors": [],
            "engine_used": f"Local Pre-Filter + Gemini ({model})",
            "model_used": model,
        }

    comp_text = ", ".join(c for c in competitors if c.strip()) or "None specified"
    scored_by_id: dict[str, ScoredSignalItem] = {}
    batch_errors: list[str] = []
    batches_run = 0

    for start in range(0, len(pre_candidates), batch_size):
        batch = pre_candidates[start : start + batch_size]
        batches_run += 1

        compact_candidates = [
            {
                "id": item["id"],
                "source": item["source_label"],
                "title": item["title"][:200],
                "body": (item.get("body") or "")[:750],
                "matched_query": item.get("matched_query", ""),
                "local_signals": item.get("matched_signals", []),
            }
            for item in batch
        ]

        prompt = f"""You are a B2B buying-intent analyst evaluating public developer and founder posts for a YC startup.

Target Startup: {startup_name}
Product Summary: {product_summary}
Competitors: {comp_text}

Score EVERY candidate post below from 1 to 10 using this strict rubric:
- 9-10: Actively seeking a tool, switching off a competitor, asking for recommendations, or expressing urgent team/budget pain solved by {startup_name}.
- 7-8: Complaining about a specific competitor flaw or workflow bottleneck directly solved by {startup_name}.
- 1-6: Noise, self-promotion, Show HN/launch announcements, generic news links, job posts, or irrelevant mentions.

For EVERY candidate ID, return:
- `id`: exact candidate id
- `score`: integer 1-10
- `why`: 1 crisp sentence explaining the specific buying intent (or why it is noise if <=6)
- `suggested_reply`: 2 helpful, non-spammy sentences offering genuine value to the poster (never sound like an ad bot; only mention {startup_name} gently if relevant)

Candidates JSON:
{json.dumps(compact_candidates, ensure_ascii=False)}
"""
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.15,
                    response_mime_type="application/json",
                    response_schema=ScoredBatchSchema,
                ),
            )
            parsed = response.parsed
            if parsed is None:
                raw = _extract_json_fallback(response.text or '{"items": []}')
                parsed = ScoredBatchSchema.model_validate(raw)

            for scored in parsed.items:
                scored_by_id[scored.id] = scored
        except Exception as exc:
            batch_errors.append(f"Batch {batches_run}: {exc}")

    qualified_leads: list[dict[str, Any]] = []
    gemini_filtered_out = 0

    for sig in pre_candidates:
        scored = scored_by_id.get(sig["id"])
        if not scored:
            gemini_filtered_out += 1
            continue
        if scored.score < min_score:
            gemini_filtered_out += 1
            continue
        enriched = dict(sig)
        enriched["score"] = int(scored.score)
        enriched["matched_signals"] = matched_signals_by_id.get(sig["id"], [])
        enriched["why"] = scored.why.strip()
        enriched["suggested_reply"] = scored.suggested_reply.strip()
        qualified_leads.append(enriched)

    qualified_leads, dedup_removed = deduplicate_cross_platform_leads(qualified_leads)
    total_noise_filtered = local_noise_dropped + gemini_filtered_out + dedup_removed
    return {
        "qualified_leads": qualified_leads,
        "total_evaluated": len(signals),
        "noise_filtered_count": total_noise_filtered,
        "filtered_out": total_noise_filtered,
        "cross_post_dedup_count": dedup_removed,
        "batches_run": batches_run,
        "batch_errors": batch_errors,
        "engine_used": f"Local Pre-Filter + Gemini ({model})",
        "model_used": model,
    }


def generate_founder_dm(
    startup_name: str,
    product_summary: str,
    qualified_leads: list[dict[str, Any]],
) -> str:
    """Generate a crisp cold DM/email embedding top 3 real lead links."""
    pretty_name = display_startup_name(startup_name)
    top_leads = qualified_leads[:3]
    if not top_leads:
        return generate_founder_dm_local(pretty_name, [])

    settings = get_gemini_settings()
    if not settings["configured"]:
        return generate_founder_dm_local(pretty_name, qualified_leads)

    try:
        client, model = _create_client()
    except GeminiConfigError:
        return generate_founder_dm_local(pretty_name, qualified_leads)

    lead_payload = [
        {
            "score": lead["score"],
            "source": lead["source_label"],
            "url": lead["url"],
            "why": lead["why"],
        }
        for lead in top_leads
    ]

    prompt = f"""Write a crisp, high-converting cold DM/email to the founder of {startup_name} (a YC startup).

Product Summary: {product_summary}
Top Qualified Real Leads (MUST embed ALL exact URLs verbatim, do NOT invent or alter any URL):
{json.dumps(lead_payload, ensure_ascii=False)}

Requirements:
- Line 1: Direct, founder-to-founder opener referencing the live buying-intent signals spotted across HN, Bluesky, Reddit, and GitHub for {startup_name}.
- One lead per line for each lead above (do NOT combine multiple leads onto one line with | pipes):
  `1. [<source>] <1 crisp sentence summarizing intent> — <exact url>`
- Final line: Offer a free 7-day automated Slack feed delivering fresh high-intent leads every morning.
- Tone: Direct, zero hype, no placeholders like [Your Name].
"""
    try:
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.35,
                response_mime_type="application/json",
                response_schema=FounderDMSchema,
            ),
        )
        parsed = response.parsed
        if parsed is None:
            raw = _extract_json_fallback(response.text or "{}")
            parsed = FounderDMSchema.model_validate(raw)

        dm_text = parsed.dm_text.strip()
        if all(lead["url"] in dm_text for lead in top_leads):
            return dm_text
    except Exception:
        pass

    return generate_founder_dm_local(startup_name, qualified_leads)
