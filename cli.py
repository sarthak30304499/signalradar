from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from app.analyzer import (
    GeminiConfigError,
    generate_founder_dm,
    score_signals_batch,
)
from app.fetchers import fetch_all_signals
from app.notifier import send_slack_alert
from app.storage import load_seen_urls, load_target_config, save_seen_urls, slugify

BASE_DIR = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Headless runner for YC Live Buying-Signal Radar."
    )
    parser.add_argument(
        "--config",
        required=True,
        help="Path to target startup JSON config (e.g. targets/acme.json).",
    )
    parser.add_argument(
        "--days-back",
        type=int,
        default=None,
        help="Override days_back from config.",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=None,
        help="Override min_score from config.",
    )
    parser.add_argument(
        "--include-seen",
        action="store_true",
        help="Include previously seen URLs (useful for testing).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not send Slack alerts or update data/seen_<slug>.json.",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv(BASE_DIR / ".env", override=False)
    args = parse_args()

    try:
        config = load_target_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    startup_name = str(config.get("startup_name") or "").strip()
    slug = slugify(str(config.get("slug") or startup_name))
    product_summary = str(config.get("product_summary") or startup_name).strip()
    competitors = [str(c).strip() for c in (config.get("competitors") or []) if str(c).strip()]
    queries = [str(q).strip() for q in (config.get("queries") or []) if str(q).strip()]
    days_back = int(args.days_back or config.get("days_back") or 7)
    min_score = int(args.min_score or config.get("min_score") or 7)
    webhook_url = (
        str(config.get("slack_webhook_url") or "").strip()
        or os.getenv("SLACK_WEBHOOK_URL", "").strip()
    )

    if not queries:
        print(f"[WARN] No search queries configured in {args.config}. Skipping.")
        return 0

    print(f"=== YC Buying-Signal Radar: {startup_name} ({slug}) ===")
    print(f"Queries ({len(queries)}): {queries}")
    print(f"Window: last {days_back} days | Min score: {min_score}")

    seen_urls = load_seen_urls(slug)
    fetch_res = fetch_all_signals(
        queries=queries,
        days_back=days_back,
        seen_urls=seen_urls,
        include_seen=args.include_seen,
        competitors=competitors,
    )

    for st in fetch_res["source_statuses"]:
        print(f"[{st['label']}] {st['status'].upper()} - {st['message']}")

    stats = fetch_res["stats"]
    print(
        f"[Fetch Summary] unique={stats['total_unique_fetched']}, "
        f"already_seen_skipped={stats['already_seen_skipped']}, "
        f"fresh_candidates={stats['candidates_for_scoring']}"
    )

    candidates = fetch_res["signals"]
    if not candidates:
        print("[INFO] No fresh signal candidates to score.")
        return 0

    try:
        scoring = score_signals_batch(
            startup_name=startup_name,
            product_summary=product_summary,
            competitors=competitors,
            signals=candidates,
            min_score=min_score,
            batch_size=15,
        )
    except GeminiConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[ERROR] Signal scoring failed: {exc}", file=sys.stderr)
        return 1

    if scoring["batch_errors"]:
        for err in scoring["batch_errors"]:
            print(f"[WARN] {err}", file=sys.stderr)

    qualified = scoring["qualified_leads"]
    engine_used = scoring.get("engine_used", "Zero-API Local Engine")
    noise_filtered = scoring.get("noise_filtered_count", scoring["filtered_out"])
    print(
        f"[Scoring Summary] engine={engine_used}, evaluated={scoring['total_evaluated']}, "
        f"noise_filtered={noise_filtered}, qualified={len(qualified)}"
    )

    batch_errors = scoring.get("batch_errors") or []
    batches_run = int(scoring.get("batches_run") or 0)
    if not args.dry_run and (not batch_errors or batches_run > len(batch_errors)):
        total_seen = save_seen_urls(slug, [c["url"] for c in candidates])
        print(f"[Dedup] Saved seen URLs to data/seen_{slug}.json (total={total_seen}).")

    if not qualified:
        print("[INFO] No new leads reached the minimum intent score.")
        return 0

    founder_dm = generate_founder_dm(
        startup_name=startup_name,
        product_summary=product_summary,
        qualified_leads=qualified,
    )

    print("\n--- Qualified Leads ---")
    for idx, lead in enumerate(qualified, start=1):
        print(f"{idx}. [{lead['score']}/10] ({lead['source_label']}) {lead['title']}")
        print(f"   URL: {lead['url']}")
        print(f"   Why: {lead['why']}")
        print(f"   Reply: {lead['suggested_reply']}")

    print("\n--- Founder Cold DM ---")
    print(founder_dm)

    if args.dry_run:
        print("\n[DRY RUN] Skipping Slack webhook delivery.")
        return 0

    if webhook_url:
        slack_res = send_slack_alert(
            webhook_url=webhook_url,
            startup_name=startup_name,
            qualified_leads=qualified,
            founder_dm=founder_dm,
            is_test=False,
        )
        if slack_res.get("ok"):
            print(f"\n[Slack] Delivered {len(qualified)} qualified leads to webhook.")
        else:
            print(f"\n[ERROR] Slack delivery failed: {slack_res.get('error')}", file=sys.stderr)
            return 1
    else:
        print("\n[INFO] No Slack webhook URL configured; printed results to stdout only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
