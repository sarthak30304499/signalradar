from __future__ import annotations

import hashlib
import html
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx
from bs4 import BeautifulSoup

HN_ALGOLIA_URL = "https://hn.algolia.com/api/v1/search_by_date"
BLUESKY_PUBLIC_SEARCH_URL = "https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts"
BLUESKY_APPVIEW_SEARCH_URL = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"
SUBREDDIT_RSS_FEEDS = ["SaaS", "startups", "webdev", "devops", "Entrepreneur"]
GITHUB_ISSUES_URL = "https://api.github.com/search/issues"

DEFAULT_USER_AGENT = "YC-Buying-Signal-Radar/1.0"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(slots=True)
class RawSignal:
    id: str
    source: str
    source_label: str
    title: str
    body: str
    url: str
    author: str
    created_at: str
    matched_query: str
    external_url: str | None = None
    previously_seen: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SourceStatus:
    source: str
    label: str
    status: str  # ok | partial | rate_limited | blocked | error | skipped
    fetched_count: int = 0
    queries_run: int = 0
    queries_failed: int = 0
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def clean_html(raw: str | None, max_len: int = 1200) -> str:
    """Strip HTML tags, unescape entities, and normalize whitespace safely."""
    if not raw:
        return ""
    text = html.unescape(str(raw))
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    plain = soup.get_text(separator=" ")
    normalized = re.sub(r"\s+", " ", plain).strip()
    if max_len > 0 and len(normalized) > max_len:
        return normalized[: max_len - 3].rstrip() + "..."
    return normalized


def _make_signal_id(source: str, canonical_url: str) -> str:
    digest = hashlib.sha256(f"{source}:{canonical_url}".encode("utf-8")).hexdigest()
    return f"{source[:2]}_{digest[:12]}"


def _normalize_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.netloc and parsed.path.endswith("/") and parsed.path != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def fetch_website_context(url: str, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch basic page title, meta description, and body text from a startup URL."""
    raw_url = str(url or "").strip()
    if not raw_url:
        return {"ok": False, "url": "", "error": "Website URL is empty."}

    if not raw_url.startswith(("http://", "https://")):
        raw_url = f"https://{raw_url}"

    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {"ok": False, "url": raw_url, "error": "Invalid HTTP/HTTPS URL."}

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (compatible; YC-Buying-Signal-Radar/1.0; +https://github.com)"
        ),
        "Accept": "text/html,application/xhtml+xml",
    }

    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(raw_url, headers=headers)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            for tag in soup(["script", "style", "noscript", "svg"]):
                tag.decompose()

            title = clean_html(soup.title.string if soup.title else "", max_len=200)
            meta_desc = ""
            for attrs in (
                {"name": "description"},
                {"property": "og:description"},
                {"name": "twitter:description"},
            ):
                meta_tag = soup.find("meta", attrs=attrs)
                if meta_tag and meta_tag.get("content"):
                    meta_desc = clean_html(str(meta_tag["content"]), max_len=400)
                    if meta_desc:
                        break

            snippets: list[str] = []
            for el in soup.find_all(["h1", "h2", "p"], limit=35):
                txt = clean_html(el.get_text(" "), max_len=400)
                if len(txt) >= 20 and txt not in snippets:
                    snippets.append(txt)

            combined_text = " ".join(snippets)[:2200]
            return {
                "ok": True,
                "url": str(resp.url),
                "title": title,
                "description": meta_desc,
                "text": combined_text,
                "error": "",
            }
    except Exception as exc:
        return {
            "ok": False,
            "url": raw_url,
            "title": "",
            "description": "",
            "text": "",
            "error": str(exc),
        }


def fetch_hacker_news(
    queries: list[str],
    days_back: int = 7,
    hits_per_query: int = 15,
    timeout: float = 12.0,
) -> tuple[list[RawSignal], SourceStatus]:
    """Query HN Algolia search_by_date for recent stories and comments."""
    clean_queries = [q.strip() for q in queries if q.strip()]
    if not clean_queries:
        return [], SourceStatus(
            source="hacker_news",
            label="Hacker News",
            status="skipped",
            message="No search queries provided.",
        )

    cutoff_ts = int(time.time()) - max(1, days_back) * 86400
    signals: list[RawSignal] = []
    seen_urls: set[str] = set()
    queries_run = 0
    queries_failed = 0
    last_error = ""
    rate_limited = False

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for idx, query in enumerate(clean_queries):
            if idx > 0:
                time.sleep(0.25)
            queries_run += 1
            params = {
                "query": query,
                "tags": "(story,comment)",
                "numericFilters": f"created_at_i>{cutoff_ts}",
                "hitsPerPage": hits_per_query,
            }
            try:
                resp = client.get(
                    HN_ALGOLIA_URL,
                    params=params,
                    headers={"User-Agent": DEFAULT_USER_AGENT},
                )
                if resp.status_code == 429:
                    rate_limited = True
                    queries_failed += 1
                    last_error = "HTTP 429 from HN Algolia API."
                    break
                resp.raise_for_status()
                payload = resp.json()
                hits = payload.get("hits") or []
                for hit in hits:
                    object_id = str(hit.get("objectID") or "").strip()
                    if not object_id:
                        continue
                    canonical_url = f"https://news.ycombinator.com/item?id={object_id}"
                    if canonical_url in seen_urls:
                        continue

                    tags = hit.get("_tags") or []
                    is_comment = "comment" in tags
                    if is_comment:
                        story_title = clean_html(hit.get("story_title"), max_len=180)
                        title = (
                            f"Comment on: {story_title}"
                            if story_title
                            else "HN Comment"
                        )
                        body = clean_html(hit.get("comment_text"), max_len=1200)
                        external_url = None
                        item_type = "comment"
                    else:
                        title = clean_html(hit.get("title"), max_len=220) or "HN Story"
                        body = clean_html(hit.get("story_text"), max_len=1200)
                        ext = str(hit.get("url") or "").strip()
                        external_url = ext if ext else None
                        item_type = "story"

                    if not body and not title:
                        continue

                    created_at = str(hit.get("created_at") or "").strip()
                    if not created_at and hit.get("created_at_i"):
                        created_at = datetime.fromtimestamp(
                            int(hit["created_at_i"]), tz=timezone.utc
                        ).isoformat()

                    seen_urls.add(canonical_url)
                    signals.append(
                        RawSignal(
                            id=_make_signal_id("hacker_news", canonical_url),
                            source="hacker_news",
                            source_label="Hacker News",
                            title=title,
                            body=body,
                            url=canonical_url,
                            external_url=external_url,
                            author=str(hit.get("author") or "unknown"),
                            created_at=created_at,
                            matched_query=query,
                            metadata={
                                "item_type": item_type,
                                "points": hit.get("points") or 0,
                                "num_comments": hit.get("num_comments") or 0,
                            },
                        )
                    )
            except Exception as exc:
                queries_failed += 1
                last_error = str(exc)

    if rate_limited and not signals:
        status = "rate_limited"
        msg = last_error or "Rate limited by HN Algolia API."
    elif queries_failed == queries_run and queries_run > 0:
        status = "error"
        msg = f"All {queries_run} HN queries failed: {last_error}"
    elif queries_failed > 0:
        status = "partial"
        msg = (
            f"Fetched {len(signals)} items ({queries_run - queries_failed}/{queries_run} "
            f"queries succeeded; last error: {last_error})."
        )
    else:
        status = "ok"
        msg = f"Fetched {len(signals)} unique HN stories/comments across {queries_run} queries."

    return signals, SourceStatus(
        source="hacker_news",
        label="Hacker News",
        status=status,
        fetched_count=len(signals),
        queries_run=queries_run,
        queries_failed=queries_failed,
        message=msg,
    )


def _extract_subreddit(url: str, category_term: str = "") -> str:
    if category_term:
        return category_term.strip()
    match = re.search(r"/r/([^/]+)/", url)
    return match.group(1) if match else ""


def _parse_reddit_feed(
    xml_text: str,
    query: str,
    cutoff_dt: datetime,
) -> list[RawSignal]:
    """Parse Reddit Atom or RSS XML safely into RawSignal entries."""
    root = ET.fromstring(xml_text)
    atom_ns = "{http://www.w3.org/2005/Atom}"

    entries = root.findall(f"{atom_ns}entry")
    parsed_signals: list[RawSignal] = []

    if entries:
        for entry in entries:
            title_el = entry.find(f"{atom_ns}title")
            link_el = entry.find(f"{atom_ns}link")
            content_el = entry.find(f"{atom_ns}content")
            if content_el is None:
                content_el = entry.find(f"{atom_ns}summary")
            updated_el = entry.find(f"{atom_ns}updated")
            if updated_el is None:
                updated_el = entry.find(f"{atom_ns}published")
            author_el = entry.find(f"{atom_ns}author/{atom_ns}name")
            category_el = entry.find(f"{atom_ns}category")

            raw_link = link_el.attrib.get("href", "") if link_el is not None else ""
            canonical_url = _normalize_url(raw_link)
            if not canonical_url:
                continue

            created_str = updated_el.text.strip() if (updated_el is not None and updated_el.text) else ""
            dt = _parse_iso_datetime(created_str)
            if dt and dt < cutoff_dt:
                continue

            title = clean_html(title_el.text if title_el is not None else "", max_len=220)
            body = clean_html(content_el.text if content_el is not None else "", max_len=1200)
            if not title and not body:
                continue

            author = (
                author_el.text.strip()
                if (author_el is not None and author_el.text)
                else "unknown"
            )
            cat_term = category_el.attrib.get("term", "") if category_el is not None else ""
            subreddit = _extract_subreddit(canonical_url, cat_term)

            parsed_signals.append(
                RawSignal(
                    id=_make_signal_id("reddit", canonical_url),
                    source="reddit",
                    source_label="Reddit",
                    title=title or "Reddit Discussion",
                    body=body,
                    url=canonical_url,
                    author=author,
                    created_at=dt.isoformat() if dt else created_str,
                    matched_query=query,
                    metadata={"subreddit": subreddit},
                )
            )
        return parsed_signals

    # RSS <item> fallback
    for item in root.findall(".//item"):
        title_el = item.find("title")
        link_el = item.find("link")
        desc_el = item.find("description")
        pub_el = item.find("pubDate")
        canonical_url = _normalize_url(link_el.text if (link_el is not None and link_el.text) else "")
        if not canonical_url:
            continue

        created_str = pub_el.text.strip() if (pub_el is not None and pub_el.text) else ""
        dt = _parse_iso_datetime(created_str)
        if dt and dt < cutoff_dt:
            continue

        title = clean_html(title_el.text if title_el is not None else "", max_len=220)
        body = clean_html(desc_el.text if desc_el is not None else "", max_len=1200)
        if not title and not body:
            continue

        parsed_signals.append(
            RawSignal(
                id=_make_signal_id("reddit", canonical_url),
                source="reddit",
                source_label="Reddit",
                title=title or "Reddit Discussion",
                body=body,
                url=canonical_url,
                author="reddit_user",
                created_at=dt.isoformat() if dt else created_str,
                matched_query=query,
                metadata={"subreddit": _extract_subreddit(canonical_url)},
            )
        )
    return parsed_signals


def _condense_bluesky_queries(
    queries: list[str],
    competitors: list[str] | None = None,
) -> list[str]:
    """Keep Bluesky search queries concise (2-3 words max) for broader live recall."""
    filler = {
        "too", "for", "a", "an", "the", "of", "to", "in", "on", "with",
        "looking", "tool", "tools", "recommendation", "recommendations", "any",
    }
    condensed: list[str] = []
    seen: set[str] = set()

    def _add(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", q).strip()
        key = cleaned.lower()
        if cleaned and key not in seen and len(condensed) < 8:
            seen.add(key)
            condensed.append(cleaned)

    for raw_q in queries:
        words = [
            w for w in re.findall(r"[a-zA-Z0-9._-]+", raw_q)
            if w.lower() not in filler
        ]
        if not words:
            words = re.findall(r"[a-zA-Z0-9._-]+", raw_q)
        short = " ".join(words[:3])
        if short:
            _add(short)

    for comp in (competitors or [])[:3]:
        c = comp.strip()
        if c:
            _add(f"{c} expensive")
            _add(f"{c} alternative")

    return condensed[:8]


def fetch_bluesky(
    queries: list[str],
    days_back: int = 7,
    competitors: list[str] | None = None,
    limit_per_query: int = 15,
    timeout: float = 12.0,
) -> tuple[list[RawSignal], SourceStatus]:
    """Query Bluesky public searchPosts API with concise 2-3 word queries."""
    clean_queries = _condense_bluesky_queries(
        [q.strip() for q in queries if q.strip()],
        competitors=competitors,
    )
    if not clean_queries:
        return [], SourceStatus(
            source="bluesky",
            label="Bluesky",
            status="skipped",
            message="No search queries provided.",
        )

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, days_back))
    signals: list[RawSignal] = []
    seen_urls: set[str] = set()
    queries_run = 0
    queries_failed = 0
    rate_limited = False
    last_error = ""
    active_endpoint = BLUESKY_PUBLIC_SEARCH_URL

    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "application/json",
    }

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for idx, query in enumerate(clean_queries):
            if idx > 0:
                time.sleep(0.25)
            queries_run += 1
            params = {
                "q": query,
                "limit": limit_per_query,
                "sort": "latest",
            }
            try:
                resp = client.get(active_endpoint, params=params, headers=headers)
                if resp.status_code == 403 and active_endpoint == BLUESKY_PUBLIC_SEARCH_URL:
                    active_endpoint = BLUESKY_APPVIEW_SEARCH_URL
                    resp = client.get(active_endpoint, params=params, headers=headers)

                if resp.status_code == 429:
                    rate_limited = True
                    queries_failed += 1
                    last_error = "HTTP 429 rate limit from Bluesky API."
                    break
                if resp.status_code == 403:
                    queries_failed += 1
                    last_error = "HTTP 403 Forbidden from Bluesky searchPosts endpoint."
                    break

                resp.raise_for_status()
                payload = resp.json()
                for post in payload.get("posts") or []:
                    uri = str(post.get("uri") or "").strip()
                    rkey = uri.rstrip("/").split("/")[-1] if "/" in uri else ""
                    author_obj = post.get("author") or {}
                    handle = str(
                        author_obj.get("handle") or author_obj.get("did") or ""
                    ).strip()
                    if not handle or not rkey:
                        continue

                    canonical_url = f"https://bsky.app/profile/{handle}/post/{rkey}"
                    if canonical_url in seen_urls:
                        continue

                    record = post.get("record") or {}
                    created_at = str(
                        record.get("createdAt") or post.get("indexedAt") or ""
                    ).strip()
                    dt = _parse_iso_datetime(created_at)
                    if dt and dt < cutoff_dt:
                        continue

                    full_text = clean_html(record.get("text"), max_len=1200)
                    if not full_text:
                        continue

                    if len(full_text) <= 115:
                        title = full_text
                        body = ""
                    else:
                        title = full_text[:112].rsplit(" ", 1)[0].rstrip(",;:") + "..."
                        body = full_text

                    seen_urls.add(canonical_url)
                    signals.append(
                        RawSignal(
                            id=_make_signal_id("bluesky", canonical_url),
                            source="bluesky",
                            source_label="Bluesky",
                            title=title,
                            body=body,
                            url=canonical_url,
                            author=f"@{handle}",
                            created_at=dt.isoformat() if dt else created_at,
                            matched_query=query,
                            metadata={
                                "handle": handle,
                                "display_name": author_obj.get("displayName") or "",
                                "likes": post.get("likeCount") or 0,
                                "replies": post.get("replyCount") or 0,
                            },
                        )
                    )
            except Exception as exc:
                queries_failed += 1
                last_error = str(exc)

    if rate_limited and not signals:
        status = "rate_limited"
        msg = last_error or "Rate limited by Bluesky API."
    elif queries_failed == queries_run and queries_run > 0:
        status = "error"
        msg = f"All {queries_run} Bluesky queries failed: {last_error}"
    elif queries_failed > 0:
        status = "partial"
        msg = (
            f"Fetched {len(signals)} Bluesky posts ({queries_run - queries_failed}/{queries_run} "
            f"queries succeeded; {last_error})."
        )
    else:
        status = "ok"
        msg = f"Fetched {len(signals)} unique Bluesky posts across {queries_run} queries."

    return signals, SourceStatus(
        source="bluesky",
        label="Bluesky",
        status=status,
        fetched_count=len(signals),
        queries_run=queries_run,
        queries_failed=queries_failed,
        message=msg,
    )


def _match_subreddit_post(
    signal: RawSignal,
    queries: list[str],
    competitors: list[str] | None = None,
) -> str | None:
    """Return matching competitor/query string if a subreddit post matches target criteria."""
    text_lower = f"{signal.title} {signal.body}".lower()

    for comp in (competitors or []):
        c = comp.strip()
        if c and re.search(rf"\b{re.escape(c.lower())}\b", text_lower):
            return c

    buying_keywords = (
        "alternative",
        "too expensive",
        "pricing",
        "switching from",
        "migrating from",
        "moving away from",
        "recommend",
        "looking for",
    )
    query_stopwords = {
        "the", "and", "for", "with", "tool", "tools", "recommendation",
        "looking", "too", "alternative", "issues", "pricing", "expensive",
    }

    domain_terms: list[str] = []
    for q in queries:
        q_clean = q.strip().lower()
        if q_clean and q_clean in text_lower:
            return q.strip()
        for word in re.findall(r"[a-z0-9._-]{3,}", q_clean):
            if word not in query_stopwords and word not in domain_terms:
                domain_terms.append(word)

    has_domain_hit = any(
        re.search(rf"\b{re.escape(term)}\b", text_lower) for term in domain_terms
    )
    has_buying_hit = any(kw in text_lower for kw in buying_keywords)
    if has_domain_hit and has_buying_hit:
        for term in domain_terms:
            if re.search(rf"\b{re.escape(term)}\b", text_lower):
                return f"{term} buying signal"

    return None


def fetch_reddit(
    queries: list[str],
    days_back: int = 7,
    competitors: list[str] | None = None,
    delay_seconds: float = 1.5,
    timeout: float = 12.0,
) -> tuple[list[RawSignal], SourceStatus]:
    """Fetch recent posts from high-signal B2B/tech subreddit RSS feeds and filter locally."""
    clean_queries = [q.strip() for q in queries if q.strip()]
    if not clean_queries and not (competitors or []):
        return [], SourceStatus(
            source="reddit",
            label="Reddit",
            status="skipped",
            message="No search queries or competitors provided.",
        )

    user_agent = os.getenv("REDDIT_USER_AGENT", "").strip() or BROWSER_USER_AGENT
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, days_back))

    signals: list[RawSignal] = []
    seen_urls: set[str] = set()
    feeds_run = 0
    feeds_failed = 0
    feeds_404 = 0
    total_scanned = 0
    blocked_status = ""
    last_error = ""

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for idx, sub in enumerate(SUBREDDIT_RSS_FEEDS):
            if idx > 0:
                time.sleep(max(1.5, delay_seconds))
            feeds_run += 1
            rss_url = f"https://www.reddit.com/r/{sub}/new.rss?limit=25"
            try:
                resp = client.get(rss_url, headers=headers)
                if resp.status_code in (403, 429):
                    feeds_failed += 1
                    blocked_status = (
                        "rate_limited" if resp.status_code == 429 else "blocked"
                    )
                    last_error = (
                        f"Reddit returned HTTP {resp.status_code} on r/{sub}/new.rss; "
                        f"paused remaining subreddit feeds gracefully."
                    )
                    break
                if resp.status_code == 404:
                    feeds_failed += 1
                    feeds_404 += 1
                    last_error = f"r/{sub}/new.rss returned HTTP 404."
                    continue
                resp.raise_for_status()
                items = _parse_reddit_feed(
                    resp.text,
                    query=f"r/{sub}",
                    cutoff_dt=cutoff_dt,
                )
                total_scanned += len(items)
                for item in items:
                    if item.url in seen_urls:
                        continue
                    matched = _match_subreddit_post(item, clean_queries, competitors)
                    if not matched:
                        continue
                    item.matched_query = matched
                    seen_urls.add(item.url)
                    signals.append(item)
            except ET.ParseError as exc:
                feeds_failed += 1
                last_error = f"XML parse error on r/{sub}: {exc}"
            except Exception as exc:
                feeds_failed += 1
                last_error = str(exc)

    if blocked_status:
        status = blocked_status
        msg = (
            f"{last_error} Matched {len(signals)} posts across {total_scanned} scanned before limit."
            if (signals or total_scanned)
            else last_error
        )
    elif feeds_failed == feeds_run and feeds_run > 0:
        status = "error"
        msg = f"All {feeds_run} subreddit RSS feeds failed ({last_error})."
    elif feeds_failed > 0:
        status = "partial"
        msg = (
            f"Scanned {total_scanned} posts across {feeds_run - feeds_failed}/{feeds_run} "
            f"subreddit feeds; matched {len(signals)} signals ({feeds_404} returned 404)."
        )
    else:
        status = "ok"
        msg = (
            f"Scanned {total_scanned} recent posts across {feeds_run} B2B subreddits; "
            f"matched {len(signals)} relevant signals."
        )

    return signals, SourceStatus(
        source="reddit",
        label="Reddit",
        status=status,
        fetched_count=len(signals),
        queries_run=feeds_run,
        queries_failed=feeds_failed,
        message=msg,
    )


def fetch_github_issues(
    queries: list[str],
    days_back: int = 7,
    per_page: int = 15,
    timeout: float = 12.0,
) -> tuple[list[RawSignal], SourceStatus]:
    """Query GitHub Search Issues API for recent open issues matching pain/competitor keywords."""
    clean_queries = [q.strip() for q in queries if q.strip()]
    if not clean_queries:
        return [], SourceStatus(
            source="github",
            label="GitHub Issues",
            status="skipped",
            message="No search queries provided.",
        )

    github_token = os.getenv("GITHUB_TOKEN", "").strip()
    delay_seconds = 0.5 if github_token else 2.0
    max_queries = 12 if github_token else 8
    active_queries = clean_queries[:max_queries]

    since_date = (
        datetime.now(timezone.utc) - timedelta(days=max(1, days_back))
    ).strftime("%Y-%m-%d")

    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    signals: list[RawSignal] = []
    seen_urls: set[str] = set()
    queries_run = 0
    queries_failed = 0
    rate_limited = False
    last_error = ""

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for idx, query in enumerate(active_queries):
            if idx > 0:
                time.sleep(delay_seconds)
            queries_run += 1
            gh_query = f"{query} is:issue is:open created:>={since_date}"
            params = {
                "q": gh_query,
                "sort": "created",
                "order": "desc",
                "per_page": per_page,
            }
            try:
                resp = client.get(GITHUB_ISSUES_URL, params=params, headers=headers)
                remaining = resp.headers.get("X-RateLimit-Remaining")
                if resp.status_code in (403, 429):
                    queries_failed += 1
                    rate_limited = True
                    hint = (
                        " Add GITHUB_TOKEN in .env for higher limits."
                        if not github_token
                        else ""
                    )
                    last_error = (
                        f"GitHub Issues API returned HTTP {resp.status_code} rate limit."
                        f"{hint}"
                    )
                    break

                resp.raise_for_status()
                payload = resp.json()
                for item in payload.get("items") or []:
                    if "pull_request" in item:
                        continue
                    canonical_url = _normalize_url(str(item.get("html_url") or ""))
                    if not canonical_url or canonical_url in seen_urls:
                        continue

                    title = clean_html(item.get("title"), max_len=220)
                    body = clean_html(item.get("body"), max_len=1200)
                    if not title and not body:
                        continue

                    repo_url = str(item.get("repository_url") or "")
                    repo_name = (
                        "/".join(repo_url.rstrip("/").split("/")[-2:])
                        if "/" in repo_url
                        else ""
                    )
                    user_obj = item.get("user") or {}

                    seen_urls.add(canonical_url)
                    signals.append(
                        RawSignal(
                            id=_make_signal_id("github", canonical_url),
                            source="github",
                            source_label="GitHub Issues",
                            title=title or "GitHub Issue",
                            body=body,
                            url=canonical_url,
                            author=str(user_obj.get("login") or "unknown"),
                            created_at=str(item.get("created_at") or ""),
                            matched_query=query,
                            metadata={
                                "repo": repo_name,
                                "comments": item.get("comments") or 0,
                                "state": item.get("state") or "open",
                            },
                        )
                    )

                if remaining == "0":
                    rate_limited = True
                    last_error = "GitHub search rate limit reached after remaining=0."
                    break
            except Exception as exc:
                queries_failed += 1
                last_error = str(exc)

    if rate_limited:
        status = "rate_limited"
        msg = (
            f"{last_error} Collected {len(signals)} open issues before limit."
            if signals
            else last_error
        )
    elif queries_failed == queries_run and queries_run > 0:
        status = "error"
        msg = f"All {queries_run} GitHub queries failed: {last_error}"
    elif queries_failed > 0:
        status = "partial"
        msg = (
            f"Fetched {len(signals)} open issues ({queries_run - queries_failed}/{queries_run} "
            f"queries succeeded; {last_error})."
        )
    else:
        status = "ok"
        auth_note = "authenticated" if github_token else "unauthenticated"
        msg = (
            f"Fetched {len(signals)} unique open GitHub issues across "
            f"{queries_run} queries ({auth_note})."
        )

    return signals, SourceStatus(
        source="github",
        label="GitHub Issues",
        status=status,
        fetched_count=len(signals),
        queries_run=queries_run,
        queries_failed=queries_failed,
        message=msg,
    )


def fetch_all_signals(
    queries: list[str],
    days_back: int = 7,
    seen_urls: set[str] | None = None,
    include_seen: bool = False,
    enabled_sources: list[str] | None = None,
    competitors: list[str] | None = None,
) -> dict[str, Any]:
    """Run enabled fetchers concurrently, deduplicate URLs, and return signals + health."""
    seen_set = {_normalize_url(u) for u in (seen_urls or set()) if u}
    active_sources = set(
        enabled_sources or ["hacker_news", "bluesky", "reddit", "github"]
    )

    all_raw: list[RawSignal] = []
    source_statuses: list[SourceStatus] = []

    tasks: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        if "hacker_news" in active_sources:
            tasks["hacker_news"] = pool.submit(
                fetch_hacker_news, queries, days_back
            )
        if "bluesky" in active_sources:
            tasks["bluesky"] = pool.submit(
                fetch_bluesky, queries, days_back, competitors
            )
        if "reddit" in active_sources:
            tasks["reddit"] = pool.submit(
                fetch_reddit, queries, days_back, competitors
            )
        if "github" in active_sources:
            tasks["github"] = pool.submit(
                fetch_github_issues, queries, days_back
            )

        for key in ("hacker_news", "bluesky", "reddit", "github"):
            if key not in tasks:
                label_map = {
                    "hacker_news": "Hacker News",
                    "bluesky": "Bluesky",
                    "reddit": "Reddit",
                    "github": "GitHub Issues",
                }
                source_statuses.append(
                    SourceStatus(
                        source=key,
                        label=label_map[key],
                        status="skipped",
                        message="Disabled for this scan.",
                    )
                )
                continue
            try:
                src_signals, src_status = tasks[key].result()
                all_raw.extend(src_signals)
                source_statuses.append(src_status)
            except Exception as exc:
                source_statuses.append(
                    SourceStatus(
                        source=key,
                        label=key.replace("_", " ").title(),
                        status="error",
                        message=f"Unexpected fetcher error: {exc}",
                    )
                )

    unique_signals: list[RawSignal] = []
    run_seen_urls: set[str] = set()
    already_seen_skipped = 0

    for sig in all_raw:
        norm = _normalize_url(sig.url)
        if not norm or norm in run_seen_urls:
            continue
        run_seen_urls.add(norm)
        is_prev_seen = norm in seen_set
        sig.previously_seen = is_prev_seen
        if is_prev_seen and not include_seen:
            already_seen_skipped += 1
            continue
        unique_signals.append(sig)

    def _sort_key(sig: RawSignal) -> float:
        dt = _parse_iso_datetime(sig.created_at)
        return dt.timestamp() if dt else 0.0

    unique_signals.sort(key=_sort_key, reverse=True)

    return {
        "signals": [s.to_dict() for s in unique_signals],
        "source_statuses": [st.to_dict() for st in source_statuses],
        "stats": {
            "total_unique_fetched": len(run_seen_urls),
            "already_seen_skipped": already_seen_skipped,
            "candidates_for_scoring": len(unique_signals),
        },
    }
