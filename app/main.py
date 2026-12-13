from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.analyzer import (
    GeminiConfigError,
    generate_founder_dm,
    generate_strategy,
    get_gemini_settings,
    score_signals_batch,
)
from app.fetchers import fetch_all_signals, fetch_website_context
from app.notifier import build_markdown_brief, send_slack_alert
from app.storage import (
    clear_seen_urls,
    delete_target_config,
    ensure_dirs,
    list_target_configs,
    load_seen_urls,
    load_target_config,
    save_seen_urls,
    save_target_config,
    slugify,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
LANDING_DIR = BASE_DIR / "landing"

UNLOCK_COOKIE_NAME = "sr_dashboard_token"
UNLOCK_TTL_SECONDS = 7 * 24 * 60 * 60

load_dotenv(BASE_DIR / ".env", override=False)
ensure_dirs()

app = FastAPI(
    title="SignalRadar — Live Buying-Signal Radar",
    description="Zero-cost B2B buying-signal radar for Y Combinator startups.",
    version="1.0.0",
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class FetchUrlRequest(BaseModel):
    url: str


class StrategyRequest(BaseModel):
    startup_name: str = Field(min_length=1)
    product_summary: str = ""
    website_url: str = ""
    competitors: list[str] = Field(default_factory=list)


class ScanRequest(BaseModel):
    startup_name: str = Field(min_length=1)
    website_url: str = ""
    product_summary: str = ""
    competitors: list[str] = Field(default_factory=list)
    queries: list[str] = Field(min_length=1)
    days_back: int = Field(default=7, ge=1, le=90)
    min_score: int = Field(default=7, ge=1, le=10)
    include_seen: bool = False
    enabled_sources: list[str] | None = None


class TargetConfigRequest(BaseModel):
    slug: str = ""
    startup_name: str = Field(min_length=1)
    website_url: str = ""
    product_summary: str = ""
    competitors: list[str] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    days_back: int = Field(default=7, ge=1, le=90)
    min_score: int = Field(default=7, ge=1, le=10)
    slack_webhook_url: str = ""


class BriefRequest(BaseModel):
    startup_name: str
    website_url: str = ""
    product_summary: str = ""
    founder_dm: str = ""
    qualified_leads: list[dict[str, Any]] = Field(default_factory=list)
    source_statuses: list[dict[str, Any]] = Field(default_factory=list)
    min_score: int = 7
    days_back: int = 7
    engine_used: str = "Zero-API Local Engine"


class UnlockRequest(BaseModel):
    code: str = Field(min_length=1)


class SlackAlertRequest(BaseModel):
    webhook_url: str = ""
    startup_name: str = Field(min_length=1)
    qualified_leads: list[dict[str, Any]] = Field(default_factory=list)
    founder_dm: str = ""
    is_test: bool = True


@app.get("/", include_in_schema=False)
def serve_landing() -> FileResponse:
    landing_index = LANDING_DIR / "index.html"
    if landing_index.exists():
        return FileResponse(landing_index, headers={"Cache-Control": "no-store"})
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/dashboard", include_in_schema=False)
@app.get("/dashboard/", include_in_schema=False)
def serve_dashboard() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store"},
    )


def _refresh_empty_env_from_dotenv() -> None:
    """Populate blank process env keys from .env without overriding non-empty CI vars."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for key, val in dotenv_values(env_path).items():
        if val is not None and not os.getenv(key, "").strip():
            os.environ[key] = str(val).strip()


def _get_access_code() -> str:
    """Return the configured dashboard unlock code from env or .env."""
    _refresh_empty_env_from_dotenv()
    return os.getenv("DASHBOARD_ACCESS_CODE", "").strip()


def _sign_unlock_token(access_code: str, expires_at: int) -> str:
    """Create a stateless HMAC-SHA256 unlock token valid until expires_at."""
    payload = f"sr-unlocked:{expires_at}".encode("utf-8")
    digest = hmac.new(access_code.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{expires_at}.{digest}"


def _verify_unlock_token(token: str, access_code: str) -> bool:
    """Verify a stateless HMAC-SHA256 unlock token and check expiry."""
    if not token or not access_code or "." not in token:
        return False
    exp_str, _, sig = token.partition(".")
    try:
        expires_at = int(exp_str)
    except ValueError:
        return False
    if expires_at < int(time.time()):
        return False
    expected = _sign_unlock_token(access_code, expires_at)
    return hmac.compare_digest(token, expected)


def _is_request_unlocked(request: Request) -> bool:
    """Return True if the request carries a valid dashboard unlock cookie/header."""
    access_code = _get_access_code()
    if not access_code:
        return False
    token = (
        request.cookies.get(UNLOCK_COOKIE_NAME)
        or request.headers.get("X-Dashboard-Token")
        or ""
    ).strip()
    return _verify_unlock_token(token, access_code)


def require_dashboard_unlock(request: Request) -> None:
    """FastAPI dependency enforcing dashboard unlock before accessing API routes."""
    if not _is_request_unlocked(request):
        raise HTTPException(
            status_code=401,
            detail="Dashboard is locked. Enter your unique access code.",
        )


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict[str, Any]:
    access_code = _get_access_code()
    return {
        "unlocked": _is_request_unlocked(request),
        "lock_configured": bool(access_code),
    }


@app.post("/api/unlock")
def unlock_dashboard(
    req: UnlockRequest, request: Request, response: Response
) -> dict[str, Any]:
    access_code = _get_access_code()
    if not access_code:
        raise HTTPException(
            status_code=503,
            detail="DASHBOARD_ACCESS_CODE is not configured on the server.",
        )
    if not hmac.compare_digest(req.code.strip(), access_code):
        raise HTTPException(status_code=401, detail="Invalid access code.")

    expires_at = int(time.time()) + UNLOCK_TTL_SECONDS
    token = _sign_unlock_token(access_code, expires_at)
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
    )
    response.set_cookie(
        key=UNLOCK_COOKIE_NAME,
        value=token,
        max_age=UNLOCK_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )
    return {"ok": True, "unlocked": True}


@app.post("/api/lock")
def lock_dashboard(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=UNLOCK_COOKIE_NAME, path="/")
    return {"ok": True, "unlocked": False}


@app.get("/api/health")
def health_check(_: None = Depends(require_dashboard_unlock)) -> dict[str, Any]:
    _refresh_empty_env_from_dotenv()
    gemini = get_gemini_settings()
    targets = list_target_configs()
    engine_used = (
        f"Local Pre-Filter + Gemini ({gemini['model']})"
        if gemini["configured"]
        else "Zero-API Local Engine"
    )
    return {
        "status": "ok",
        "local_engine_active": True,
        "engine_used": engine_used,
        "gemini_configured": gemini["configured"],
        "gemini_model": gemini["model"],
        "github_token_configured": bool(os.getenv("GITHUB_TOKEN", "").strip()),
        "default_slack_configured": bool(os.getenv("SLACK_WEBHOOK_URL", "").strip()),
        "env_path": str(BASE_DIR / ".env"),
        "saved_targets_count": len(targets),
    }


@app.get("/api/targets")
def get_targets(_: None = Depends(require_dashboard_unlock)) -> dict[str, Any]:
    return {"targets": list_target_configs()}


@app.get("/api/targets/{slug}")
def get_target(
    slug: str, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    try:
        config = load_target_config(slug)
        clean_slug = config["slug"]
        config["seen_count"] = len(load_seen_urls(clean_slug))
        return config
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/targets")
def upsert_target(
    req: TargetConfigRequest, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    slug, path = save_target_config(req.model_dump())
    return {
        "ok": True,
        "slug": slug,
        "path": f"targets/{path.name}",
        "seen_count": len(load_seen_urls(slug)),
    }


@app.delete("/api/targets/{slug}")
def remove_target(
    slug: str, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    deleted = delete_target_config(slug)
    if not deleted:
        raise HTTPException(status_code=404, detail="Target config not found.")
    return {"ok": True, "slug": slug}


@app.post("/api/targets/{slug}/clear-seen")
def reset_seen(
    slug: str, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    cleared = clear_seen_urls(slug)
    return {"ok": True, "slug": slugify(slug), "cleared": cleared}


@app.post("/api/fetch-url")
async def fetch_url_preview(
    req: FetchUrlRequest, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    result = await asyncio.to_thread(fetch_website_context, req.url)
    if not result.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=result.get("error") or "Unable to fetch website text.",
        )
    return result


@app.post("/api/strategy")
async def auto_generate_strategy(
    req: StrategyRequest, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    _refresh_empty_env_from_dotenv()
    website_context: dict[str, Any] | None = None
    if req.website_url.strip():
        website_context = await asyncio.to_thread(
            fetch_website_context, req.website_url.strip()
        )

    has_competitors = any(c.strip() for c in req.competitors)
    if (
        not req.product_summary.strip()
        and not has_competitors
        and not (website_context and website_context.get("ok"))
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Please enter a 1-2 sentence product summary, competitors, or a reachable website URL."
            ),
        )

    try:
        strategy = await asyncio.to_thread(
            generate_strategy,
            req.startup_name.strip(),
            req.product_summary.strip(),
            website_context,
            req.competitors,
        )
        return {
            "ok": True,
            "website_fetched": bool(website_context and website_context.get("ok")),
            "website_error": (
                website_context.get("error", "")
                if website_context and not website_context.get("ok")
                else ""
            ),
            **strategy,
        }
    except GeminiConfigError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "MISSING_GEMINI_API_KEY", "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={"code": "STRATEGY_ERROR", "message": f"Strategy generation error: {exc}"},
        ) from exc


@app.post("/api/scan")
async def run_signal_scan(
    req: ScanRequest, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    _refresh_empty_env_from_dotenv()
    clean_queries = [q.strip() for q in req.queries if q.strip()]
    if not clean_queries:
        raise HTTPException(
            status_code=400, detail="Provide at least one search query before scanning."
        )

    slug = slugify(req.startup_name)
    seen_urls = load_seen_urls(slug)

    fetch_result = await asyncio.to_thread(
        fetch_all_signals,
        clean_queries,
        req.days_back,
        seen_urls,
        req.include_seen,
        req.enabled_sources,
        req.competitors,
    )

    candidates: list[dict[str, Any]] = fetch_result["signals"]
    source_statuses: list[dict[str, Any]] = fetch_result["source_statuses"]
    fetch_stats: dict[str, Any] = fetch_result["stats"]

    summary = req.product_summary.strip()
    if not summary and req.website_url.strip():
        ctx = await asyncio.to_thread(fetch_website_context, req.website_url.strip())
        if ctx.get("ok"):
            summary = ctx.get("description") or ctx.get("title") or req.startup_name

    gemini_error = ""
    qualified_leads: list[dict[str, Any]] = []
    engine_used = "Zero-API Local Engine"
    noise_filtered_count = 0
    scoring_stats: dict[str, Any] = {
        "total_evaluated": len(candidates),
        "noise_filtered_count": 0,
        "batches_run": 0,
        "filtered_out": 0,
        "batch_errors": [],
        "engine_used": engine_used,
        "model_used": engine_used,
    }
    founder_dm = ""

    try:
        scoring_result = await asyncio.to_thread(
            score_signals_batch,
            req.startup_name.strip(),
            summary or req.startup_name.strip(),
            req.competitors,
            candidates,
            req.min_score,
            15,
        )
        qualified_leads = scoring_result["qualified_leads"]
        engine_used = str(scoring_result.get("engine_used") or "Zero-API Local Engine")
        noise_filtered_count = int(scoring_result.get("noise_filtered_count") or 0)
        scoring_stats = {
            "total_evaluated": scoring_result["total_evaluated"],
            "noise_filtered_count": noise_filtered_count,
            "batches_run": scoring_result["batches_run"],
            "filtered_out": scoring_result["filtered_out"],
            "batch_errors": scoring_result["batch_errors"],
            "engine_used": engine_used,
            "model_used": scoring_result["model_used"],
        }

        batch_errors = scoring_result.get("batch_errors") or []
        batches_run = int(scoring_result.get("batches_run") or 0)
        if candidates and (not batch_errors or batches_run > len(batch_errors)):
            save_seen_urls(slug, [c["url"] for c in candidates])

        founder_dm = await asyncio.to_thread(
            generate_founder_dm,
            req.startup_name.strip(),
            summary or req.startup_name.strip(),
            qualified_leads,
        )
    except Exception as exc:
        gemini_error = f"Scoring error: {exc}"

    markdown_brief = build_markdown_brief(
        startup_name=req.startup_name.strip(),
        website_url=req.website_url.strip(),
        product_summary=summary,
        founder_dm=founder_dm,
        qualified_leads=qualified_leads,
        source_statuses=source_statuses,
        min_score=req.min_score,
        days_back=req.days_back,
        engine_used=engine_used,
    )

    return {
        "ok": True,
        "slug": slug,
        "engine_used": engine_used,
        "noise_filtered_count": noise_filtered_count,
        "source_statuses": source_statuses,
        "fetch_stats": fetch_stats,
        "scoring_stats": scoring_stats,
        "qualified_leads": qualified_leads,
        "founder_dm": founder_dm,
        "markdown_brief": markdown_brief,
        "seen_total_count": len(load_seen_urls(slug)),
        "gemini_error": gemini_error,
    }


@app.post("/api/brief")
def download_markdown_brief(
    req: BriefRequest, _: None = Depends(require_dashboard_unlock)
) -> Response:
    markdown = build_markdown_brief(
        startup_name=req.startup_name,
        website_url=req.website_url,
        product_summary=req.product_summary,
        founder_dm=req.founder_dm,
        qualified_leads=req.qualified_leads,
        source_statuses=req.source_statuses,
        min_score=req.min_score,
        days_back=req.days_back,
        engine_used=req.engine_used,
    )
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="outreach_brief.md"'
        },
    )


@app.post("/api/slack/test")
async def test_slack_webhook(
    req: SlackAlertRequest, _: None = Depends(require_dashboard_unlock)
) -> dict[str, Any]:
    _refresh_empty_env_from_dotenv()
    webhook_url = req.webhook_url.strip() or os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise HTTPException(
            status_code=400,
            detail="Enter a Slack Webhook URL or set SLACK_WEBHOOK_URL in .env.",
        )

    result = await asyncio.to_thread(
        send_slack_alert,
        webhook_url,
        req.startup_name.strip(),
        req.qualified_leads,
        req.founder_dm,
        req.is_test,
    )
    if not result.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=result.get("error") or "Failed to send Slack alert.",
        )
    return result
