from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx


def build_markdown_brief(
    startup_name: str,
    website_url: str,
    product_summary: str,
    founder_dm: str,
    qualified_leads: list[dict[str, Any]],
    source_statuses: list[dict[str, Any]],
    min_score: int = 7,
    days_back: int = 7,
    engine_used: str = "Zero-API Local Engine",
) -> str:
    """Build a downloadable outreach_brief.md report for the YC target startup."""
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [
        f"# Buying-Signal Outreach Brief: {startup_name}",
        "",
        f"- **Generated:** {generated_at}",
        f"- **Scoring Engine:** {engine_used}",
        f"- **Window:** Last {days_back} days (min intent score: {min_score}/10)",
    ]
    if website_url:
        lines.append(f"- **Website:** {website_url}")
    if product_summary:
        lines.append(f"- **Product Summary:** {product_summary}")

    lines.extend(
        [
            "",
            "## Ready-to-Send YC Founder Cold DM",
            "",
            "```text",
            founder_dm.strip(),
            "```",
            "",
            f"## Qualified Buying Signals ({len(qualified_leads)})",
            "",
        ]
    )

    if not qualified_leads:
        lines.append(
            "_No signals met the minimum score threshold on this scan. Try widening queries or lowering `min_score`._"
        )
    else:
        for idx, lead in enumerate(qualified_leads, start=1):
            matched = ", ".join(lead.get("matched_signals") or [])
            lines.extend(
                [
                    f"### {idx}. [{lead['score']}/10] {lead['title']}",
                    f"- **Source:** {lead['source_label']} | **Author:** `{lead.get('author', 'unknown')}` | **Query:** `{lead.get('matched_query', '')}`",
                    f"- **Link:** {lead['url']}",
                    *(
                        [f"- **Matched Signals:** `{matched}`"]
                        if matched
                        else []
                    ),
                    f"- **Why High-Intent:** {lead['why']}",
                    f"- **Suggested Reply:** {lead['suggested_reply']}",
                    "",
                ]
            )

    if source_statuses:
        lines.extend(["## Source Health", ""])
        for st in source_statuses:
            lines.append(
                f"- **{st.get('label', st.get('source'))}** (`{st.get('status')}`): "
                f"{st.get('message', '')}"
            )
        lines.append("")

    return "\n".join(lines)


def format_slack_payload(
    startup_name: str,
    qualified_leads: list[dict[str, Any]],
    founder_dm: str = "",
    is_test: bool = False,
) -> dict[str, Any]:
    """Format qualified leads into a Slack Incoming Webhook Block Kit payload."""
    prefix = "[TEST ALERT] " if is_test else ""
    header_text = f"{prefix}YC Buying-Signal Radar: {startup_name}"
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": header_text[:150], "emoji": True},
        }
    ]

    if not qualified_leads:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Webhook connected for *{startup_name}*. "
                        "No qualified leads in this payload yet — once a scan surfaces "
                        "high-intent threads (>= min_score), they will appear right here."
                    ),
                },
            }
        )
        return {
            "text": f"{header_text} - Webhook check successful.",
            "blocks": blocks,
        }

    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"Found *{len(qualified_leads)}* high-intent buying signals ready for outreach:",
            },
        }
    )
    blocks.append({"type": "divider"})

    for lead in qualified_leads[:8]:
        title = str(lead.get("title") or "Thread").replace("<", "&lt;").replace(">", "&gt;")
        why = str(lead.get("why") or "").strip()
        reply = str(lead.get("suggested_reply") or "").strip()
        source_label = lead.get("source_label", lead.get("source", ""))
        score = lead.get("score", "")
        url = lead.get("url", "")

        text_block = (
            f"*[{score}/10] <{url}|{title}>*\n"
            f"_Source:_ {source_label} | _Query:_ `{lead.get('matched_query', '')}`\n"
            f"*Intent:* {why}\n"
            f"*Suggested Reply:* {reply}"
        )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": text_block[:2950]},
            }
        )

    if founder_dm.strip():
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Founder DM Draft:*\n```{founder_dm.strip()[:2500]}```",
                },
            }
        )

    return {
        "text": f"{header_text}: {len(qualified_leads)} qualified buying signals found.",
        "blocks": blocks,
    }


def send_slack_alert(
    webhook_url: str,
    startup_name: str,
    qualified_leads: list[dict[str, Any]],
    founder_dm: str = "",
    is_test: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send qualified signals (or a test ping) to a Slack Incoming Webhook URL."""
    clean_url = str(webhook_url or "").strip()
    if not clean_url:
        return {"ok": False, "error": "Slack Webhook URL is empty."}

    parsed = urlparse(clean_url)
    if parsed.scheme != "https" or not parsed.netloc:
        return {
            "ok": False,
            "error": "Slack Webhook URL must be a valid https:// URL.",
        }

    payload = format_slack_payload(
        startup_name=startup_name,
        qualified_leads=qualified_leads,
        founder_dm=founder_dm,
        is_test=is_test,
    )

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(clean_url, json=payload)
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": f"Slack returned HTTP {resp.status_code}: {resp.text[:300]}",
                }
        return {"ok": True, "status_code": resp.status_code, "message": "Slack alert delivered."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to reach Slack webhook: {exc}"}
