from __future__ import annotations

from difflib import SequenceMatcher
import re
from typing import Any
from urllib.parse import urlparse

# High-intent buying phrases with additive weights (+3 to +4)
HIGH_INTENT_TRIGGERS: list[tuple[str, re.Pattern[str], int]] = [
    ("switching from", re.compile(r"\bswitch(?:ing|ed)?\s+(?:from|off|away\s+from)\b", re.I), 4),
    ("migrating from", re.compile(r"\bmigrat(?:ing|e|ed)?\s+(?:from|off|away\s+from)\b", re.I), 4),
    ("moving away from", re.compile(r"\bmoving\s+away\s+from\b", re.I), 4),
    ("alternative to", re.compile(r"\balternatives?\s+to\b", re.I), 4),
    ("replacement for", re.compile(r"\breplacement\s+for\b", re.I), 3),
    ("replacing", re.compile(r"\breplacing\s+[a-z0-9._-]+\b", re.I), 3),
    ("recommend a tool", re.compile(r"\brecommend\s+(?:a|an)\s+(?:tool|platform|solution|service|library|app|provider)\b", re.I), 4),
    ("any recommendations", re.compile(r"\bany\s+recommendations\b", re.I), 4),
    ("what do you use for", re.compile(r"\bwhat\s+(?:do|are)\s+you\s+us(?:e|ing)\s+for\b", re.I), 4),
    ("cancel my subscription", re.compile(r"\bcancel(?:ling|ed)?\s+(?:my|our)\s+(?:subscription|account|plan)\b", re.I), 4),
    ("pricing is crazy", re.compile(r"\bpricing\s+is\s+(?:crazy|insane|ridiculous|absurd|outrageous)\b", re.I), 4),
    ("too expensive", re.compile(r"\btoo\s+expensive\b", re.I), 3),
    ("fed up with", re.compile(r"\bfed\s+up\s+with\b", re.I), 3),
    ("looking for", re.compile(r"\blooking\s+for\b", re.I), 3),
    ("best alternative", re.compile(r"\bbest\s+[a-z0-9._-]+\s+alternative\b", re.I), 3),
]

# Explicit buying, switching, pricing, and operational pain terms (safe for all sources including GitHub)
EXPLICIT_PAIN_TERMS: list[str] = [
    "too expensive",
    "switching from",
    "migrating off",
    "better than",
    "rate limit",
    "rate limits",
    "alternative",
    "alternatives",
    "expensive",
    "pricing",
    "replacing",
    "replace",
    "replacement",
    "switch",
    "switching",
    "migrate",
    "migrating",
    "broken",
    "unreliable",
    "deliverability",
    "cancel",
    "slow",
    "buggy",
    "sucks",
    "hate",
    "limit",
    "limits",
    "recommend",
    "recommendations",
]

# Generic terms allowed on discussion forums (HN/Reddit/Bluesky), excluded on GitHub Issues
GENERIC_DISCUSSION_PAIN_TERMS: list[str] = [
    "issue",
    "issues",
    "problem",
    "problems",
]

# B2B buyer context phrases (awarded +1 when paired with a question mark)
BUYER_CONTEXT_TERMS: list[tuple[str, re.Pattern[str]]] = [
    ("our team", re.compile(r"\bour\s+team\b", re.I)),
    ("we use", re.compile(r"\bwe\s+(?:use|re\s+using|are\s+using)\b", re.I)),
    ("our startup", re.compile(r"\bour\s+startup\b", re.I)),
    ("our company", re.compile(r"\bour\s+company\b", re.I)),
    ("evaluating", re.compile(r"\bevaluating\b", re.I)),
    ("budget", re.compile(r"\bbudget\b", re.I)),
    ("production", re.compile(r"\bproduction\b", re.I)),
    ("clients", re.compile(r"\bclients\b", re.I)),
]

# GitHub Issue markdown template boilerplate stripped BEFORE trigger/proximity scoring
GITHUB_TEMPLATE_BOILERPLATE: list[re.Pattern[str]] = [
    re.compile(r"#+\s*problem\s+statement\s*:?", re.I),
    re.compile(r"\bproblem\s+statement\s*:?", re.I),
    re.compile(r"\bis\s+your\s+feature\s+request\s+related\s+to\s+a\s+problem\s*\??(?:\s*please\s+describe\.?)?", re.I),
    re.compile(r"\bdescribe\s+the\s+solution\s+you(?:'|’)d\s+like\s*:?", re.I),
    re.compile(r"\bdescribe\s+alternatives\s+you(?:'|’)ve\s+considered\s*:?", re.I),
    re.compile(r"#+\s*preliminary\s+checks\s*:?", re.I),
    re.compile(r"\bpreliminary\s+checks\s*:?", re.I),
    re.compile(r"#+\s*additional\s+context\s*:?", re.I),
    re.compile(r"\badditional\s+context\s*:?", re.I),
    re.compile(r"#+\s*acceptance\s+criteria\s*:?", re.I),
    re.compile(r"\bacceptance\s+criteria\s*:?", re.I),
    re.compile(r"\[[ xX]\]\s*i\s+have\s+searched\s+(?:the\s+)?existing\s+issues[^.\n]*\.?", re.I),
]

# Non-buyer, disguised self-promo, PR-pitch, roadmap, and job penalties (-5 to -7)
NOISE_PENALTIES: list[tuple[str, re.Pattern[str], int]] = [
    ("feat:", re.compile(r"(?:^|\s)feat(?:\([^)]*\))?\s*:", re.I), 7),
    ("willing to create a PR", re.compile(r"\bwilling\s+to\s+(?:create|open|submit|make)\s+a\s+pr\b", re.I), 7),
    ("Parent Spec", re.compile(r"\bparent\s+spec\b", re.I), 7),
    ("Add provider pitch", re.compile(r"\badd\s+.{1,40}\s+as\s+an?\s+(?:[\w-]+\s+){0,2}(?:provider|driver|integration|backend|adapter)\b", re.I), 7),
    ("Preliminary Checks", re.compile(r"\bpreliminary\s+checks\b", re.I), 6),
    ("Proposed Solution", re.compile(r"\bproposed\s+solution\b", re.I), 6),
    ("phase epic", re.compile(r"\bphase\s+epic\b|\bphase\s+\d+\s*:\s*(?:foundation|setup|core|mvp|architecture|inventory|integration)\b", re.I), 6),
    ("sub-issues", re.compile(r"\bsub[- ]?issues\b", re.I), 6),
    # Disguised competitor self-promotion
    ("(mine)", re.compile(r"[\(\[]\s*mine\s*[\)\]]", re.I), 6),
    ("(my tool)", re.compile(r"[\(\[]\s*my\s+(?:tool|app|product|startup|service)\s*[\)\]]", re.I), 6),
    ("I made", re.compile(r"\bi\s+made\b", re.I), 6),
    ("I created", re.compile(r"\bi\s+created\b", re.I), 6),
    ("ended up building", re.compile(r"\bended\s+up\s+building\b", re.I), 6),
    ("my startup", re.compile(r"\bmy\s+startup\b", re.I), 6),
    ("our product", re.compile(r"\bour\s+product\b", re.I), 6),
    ("/compare/", re.compile(r"/compare/", re.I), 6),
    ("vs-", re.compile(r"\bvs-[a-z0-9-]+\b", re.I), 6),
    ("promo pitch", re.compile(r"\b(?:deal\s+link|stop\s+wasting\s+budget)\b", re.I), 6),
    ("Show HN", re.compile(r"\bshow\s+hn\b", re.I), 6),
    ("Launch HN", re.compile(r"\blaunch\s+hn\b", re.I), 6),
    ("who is hiring", re.compile(r"\bwho\s+is\s+hiring\b", re.I), 6),
    ("who wants to be hired", re.compile(r"\bwho\s+wants\s+to\s+be\s+hired\b", re.I), 6),
    ("willing to relocate", re.compile(r"\bwilling\s+to\s+relocate\b", re.I), 6),
    ("looking for work", re.compile(r"\blooking\s+for\s+(?:a\s+|new\s+)?(?:job|role|position|work|employment|internship|full[- ]time|part[- ]time)\b", re.I), 6),
    ("open to work", re.compile(r"\b(?:open\s+to\s+work|seeking\s+(?:a\s+)?(?:role|employment|job))\b", re.I), 6),
    ("we're hiring", re.compile(r"\bwe(?:'re|\s+are)\s+hiring\b", re.I), 6),
    ("job opening", re.compile(r"\bjob\s+opening\b", re.I), 6),
    ("apply now", re.compile(r"\bapply\s+now\b", re.I), 6),
    ("check out my", re.compile(r"\bcheck\s+out\s+(?:my|our)\b", re.I), 5),
    ("I built", re.compile(r"\bi\s+built\b", re.I), 5),
    ("we built", re.compile(r"\bwe\s+built\b", re.I), 5),
    ("we launched", re.compile(r"\bwe\s+launched\b", re.I), 5),
    ("hiring", re.compile(r"\bhiring\b", re.I), 5),
    ("newsletter", re.compile(r"\bnewsletter\b", re.I), 5),
    ("webinar", re.compile(r"\bwebinar\b", re.I), 5),
    ("promo code", re.compile(r"\bpromo\s+code\b", re.I), 5),
    ("affiliate", re.compile(r"\baffiliate\b", re.I), 5),
]

GENERIC_HOST_ALLOWLIST = {
    "github.com",
    "gitlab.com",
    "news.ycombinator.com",
    "bsky.app",
    "reddit.com",
    "old.reddit.com",
    "www.reddit.com",
    "x.com",
    "twitter.com",
    "youtube.com",
    "youtu.be",
    "medium.com",
    "dev.to",
    "quora.com",
    "qr.ae",
    "linkedin.com",
    "stackoverflow.com",
}

INTEGRATION_INVENTORY_WORDS = {
    "driver", "drivers", "provider", "providers", "built-in", "builtin",
    "supported", "adapter", "adapters", "integration", "integrations",
    "existing", "inventory", "mailer", "mailers", "transport", "transports",
    "backends", "backend",
}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "built", "by", "for", "from",
    "help", "helps", "in", "into", "is", "it", "of", "on", "or", "our",
    "platform", "service", "software", "solution", "startup",
    "teams", "that", "the", "their", "this", "to", "tool", "tools", "using",
    "we", "with", "you", "your", "modern", "fast", "simple", "easy", "best",
    "developer", "developers", "company", "companies", "business", "b2b",
    "open", "source", "open-source", "all-in-one", "all", "one",
}

PROXIMITY_WINDOW = 15


def display_startup_name(name: str) -> str:
    """Preserve mixed capitalization (e.g. PostHog) or title-case all-lowercase input (resend -> Resend)."""
    cleaned = name.strip()
    if not cleaned:
        return "Startup"
    if cleaned.islower():
        if " " in cleaned:
            return " ".join(part.capitalize() for part in cleaned.split())
        return cleaned[0].upper() + cleaned[1:]
    return cleaned


def _tokenize(text: str) -> list[str]:
    """Tokenize text into lowercase alphanumeric words, normalizing possessives."""
    normalized = re.sub(r"['’]s\b", "", text.lower())
    return re.findall(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", normalized)


def _find_phrase_spans(tokens: list[str], phrase: str) -> list[tuple[int, int]]:
    """Return (start_idx, end_idx) inclusive token positions matching a phrase."""
    phrase_tokens = _tokenize(phrase)
    if not phrase_tokens:
        return []
    n = len(phrase_tokens)
    spans: list[tuple[int, int]] = []
    for i in range(len(tokens) - n + 1):
        if tokens[i : i + n] == phrase_tokens:
            spans.append((i, i + n - 1))
    return spans


def _min_span_distance(span_a: tuple[int, int], span_b: tuple[int, int]) -> int:
    """Word distance between two token spans (0 if adjacent/overlapping)."""
    if span_a[1] < span_b[0]:
        return span_b[0] - span_a[1]
    if span_b[1] < span_a[0]:
        return span_a[0] - span_b[1]
    return 0


def _strip_issue_template_boilerplate(text: str) -> str:
    """Strip standard GitHub issue template headers and checkbox prompts before scoring."""
    cleaned = text
    for pattern in GITHUB_TEMPLATE_BOILERPLATE:
        cleaned = pattern.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _detect_self_promo_domain_match(
    signal: dict[str, Any],
    raw_combined: str,
) -> bool:
    """Detect when a post links to a domain matching the author handle or domain-based handle."""
    author = str(signal.get("author") or "").strip().lstrip("@").lower()
    if not author or author in {"unknown", "reddit_user"}:
        return False

    author_roots: set[str] = set()
    author_domains: set[str] = set()

    if "." in author:
        clean_author = author.removesuffix(".bsky.social")
        if "." in clean_author:
            author_domains.add(clean_author)
        root = clean_author.split(".")[0]
        if len(root) >= 4:
            author_roots.add(root)
    elif len(author) >= 4:
        author_roots.add(author)

    urls = re.findall(r"https?://[^\s<>\"'\)\]]+", raw_combined)
    ext_url = str(signal.get("external_url") or "").strip()
    if ext_url:
        urls.append(ext_url)

    for raw_url in urls:
        host = urlparse(raw_url).netloc.lower().removeprefix("www.")
        if not host or host in GENERIC_HOST_ALLOWLIST:
            continue
        if host in author_domains:
            return True
        host_root = host.split(".")[0]
        if any(root in host or (len(host_root) >= 4 and host_root in author) for root in author_roots):
            return True
        # Domain-handle author linking any non-platform external product/comparison link
        if author_domains and any(k in raw_url.lower() for k in ("compare", "pricing", "alternative", "vs")):
            return True

    return False


def _detect_existing_driver_listing(
    raw_combined: str,
    startup_name: str,
    competitors: list[str],
    source: str,
) -> bool:
    """Detect GitHub/roadmap inventory posts listing startup_name as an already built-in provider."""
    clean_startup = startup_name.strip()
    if not clean_startup:
        return False

    tokens = _tokenize(raw_combined)
    startup_spans = _find_phrase_spans(tokens, clean_startup)
    if not startup_spans:
        return False

    for s_span in startup_spans:
        for inv_word in INTEGRATION_INVENTORY_WORDS:
            for i_span in _find_phrase_spans(tokens, inv_word):
                if _min_span_distance(s_span, i_span) <= 12:
                    return True

    if source == "github":
        matched_comps = 0
        for comp in competitors:
            c = comp.strip()
            if c and _find_phrase_spans(tokens, c):
                matched_comps += 1
        if matched_comps >= 2 and not re.search(
            r"\b(?:switch(?:ing|ed)?|migrat(?:ing|e|ed)|moving\s+away|too\s+expensive|cancel)\b",
            raw_combined,
            re.I,
        ):
            return True

    return False


def _extract_domain_phrases(
    product_summary: str,
    competitors: list[str],
    startup_name: str = "",
) -> list[str]:
    """Extract crisp 2-word and 1-word domain key phrases from product_summary."""
    comp_lower = {c.strip().lower() for c in competitors if c.strip()}
    startup_lower = startup_name.strip().lower()
    pain_words_set = {
        t.lower() for t in (EXPLICIT_PAIN_TERMS + GENERIC_DISCUSSION_PAIN_TERMS)
    }

    raw_chunks = re.split(r"[,.;:/()|\n]+|\band\b|\bwith\b|\bfor\b", product_summary)
    phrases: list[str] = []
    seen: set[str] = set()

    for chunk in raw_chunks:
        words = [
            w for w in _tokenize(chunk)
            if w not in STOPWORDS
            and w not in comp_lower
            and w != startup_lower
            and w not in pain_words_set
            and len(w) >= 3
        ]
        if not words:
            continue
        if len(words) >= 2:
            for idx in range(len(words) - 1):
                bigram = f"{words[idx]} {words[idx + 1]}"
                if bigram not in seen:
                    seen.add(bigram)
                    phrases.append(bigram)
        if len(words) == 1:
            single = words[0]
            if single not in seen:
                seen.add(single)
                phrases.append(single)

    if not phrases:
        for word in _tokenize(product_summary):
            if (
                word not in STOPWORDS
                and word not in comp_lower
                and word != startup_lower
                and word not in pain_words_set
                and len(word) >= 4
                and word not in seen
            ):
                seen.add(word)
                phrases.append(word)

    return phrases[:6]


def _classify_intent_category(pain_word: str, trigger: str) -> str:
    combined = f"{pain_word} {trigger}".lower()
    if any(k in combined for k in ("expensive", "pricing", "budget", "cancel")):
        return "pricing"
    if any(k in combined for k in ("switch", "migrat", "moving away", "replac")):
        return "switching"
    if any(k in combined for k in ("slow", "broken", "buggy", "unreliable", "rate limit", "deliverability", "limit", "sucks", "hate", "issue", "problem")):
        return "friction"
    return "alternative"


def _short_product_phrase(startup_name: str, product_summary: str) -> str:
    """Distill product_summary into one whole, natural descriptive clause without mid-phrase cutoffs."""
    raw = re.sub(r"\s+", " ", product_summary or "").strip().rstrip(".")
    if not raw:
        return ""
    if startup_name.strip():
        esc = re.escape(startup_name.strip())
        raw = re.sub(rf"^{esc}\s+is\s+(?:an?|the)\s+", "", raw, flags=re.I)

    # Split cleanly at major punctuation / relative clause markers
    clause = re.split(r"[,;.\u2014]|\s+-\s+|\bthat\b|\bwhich\b|\bwithout\b", raw, maxsplit=1)[0].strip()

    # If still long, split cleanly before an infinitive ("to send...") or trailing clause ("with ...")
    if len(clause) > 52:
        for marker in (r"\s+to\s+", r"\s+with\s+", r"\s+and\s+"):
            parts = re.split(marker, clause, maxsplit=1, flags=re.I)
            if len(parts) > 1 and 14 <= len(parts[0].strip()) <= 56:
                clause = parts[0].strip()
                break

    if len(clause) > 64:
        # Try clean boundary before "for ..." only if prefix stays meaningful
        for_parts = re.split(r"\s+for\s+", clause, maxsplit=1, flags=re.I)
        if len(for_parts) > 1 and 16 <= len(for_parts[0].strip()) <= 56:
            clause = for_parts[0].strip()
        else:
            clause = clause[:61].rsplit(" ", 1)[0].rstrip(",;:-")

    clause = re.sub(r"\s+(?:to|for|with|and|or|of|in|on|a|an|the)$", "", clause, flags=re.I).strip()
    if not clause:
        return ""
    if clause[0].isupper() and not clause[:2].isupper():
        clause = clause[0].lower() + clause[1:]
    return clause


def _build_dynamic_why(
    competitor_match: tuple[str, str] | None,
    domain_match: tuple[str, str] | None,
    triggers: list[str],
    context_hits: list[str],
) -> str:
    """Build 1 crisp sentence explaining buying intent without repeating the platform name."""
    ctx_suffix = f" ({context_hits[0]})" if context_hits else ""
    if competitor_match:
        comp, pain = competitor_match
        category = _classify_intent_category(pain, " ".join(triggers))
        if category == "pricing":
            return (
                f"Poster flags pricing frustration with {comp} "
                f"('{pain}'){ctx_suffix} and is open to alternatives."
            )
        if category == "friction":
            return (
                f"Poster reports active {comp} reliability/workflow friction "
                f"('{pain}'){ctx_suffix} creating a replacement window."
            )
        if category == "switching":
            return (
                f"Poster is planning a migration away from {comp} "
                f"('{pain}'){ctx_suffix}."
            )
        article = "an" if comp[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
        return (
            f"Poster is actively looking for {article} {comp} "
            f"alternative{ctx_suffix}."
        )

    if domain_match:
        phrase, pain = domain_match
        if triggers:
            return (
                f"Poster is evaluating {phrase} options "
                f"('{triggers[0]}'){ctx_suffix}."
            )
        return (
            f"Poster highlights an active {phrase} bottleneck "
            f"('{pain}'){ctx_suffix}."
        )

    if triggers:
        return (
            f"Poster used explicit buying-intent phrasing "
            f"('{triggers[0]}'){ctx_suffix}."
        )
    return f"Thread matches target buying signals{ctx_suffix}."


def _build_dynamic_reply(
    startup_name: str,
    product_summary: str,
    competitor_match: tuple[str, str] | None,
    domain_match: tuple[str, str] | None,
    triggers: list[str],
) -> str:
    """Build 2 helpful, grammatically natural, domain-neutral sentences tailored to intent."""
    pretty_name = display_startup_name(startup_name)
    short_phrase = _short_product_phrase(pretty_name, product_summary)
    phrase_clause = f" ({short_phrase})" if short_phrase else ""
    comp = competitor_match[0] if competitor_match else ""
    pain = competitor_match[1] if competitor_match else (domain_match[1] if domain_match else "")
    category = _classify_intent_category(pain, " ".join(triggers))

    if category == "pricing":
        first = (
            f"Teams hitting {comp} pricing cliffs usually save the most by auditing usage spikes "
            f"and comparing predictable tier-free providers before the next billing cycle."
            if comp
            else "When tool costs scale faster than real usage, comparing transparent usage-based options early usually avoids painful contract lock-in."
        )
        second = (
            f"If you're exploring alternatives, {pretty_name}{phrase_clause} offers a cleaner cost structure—"
            f"happy to share how other teams benchmark it."
        )
        return f"{first} {second}"

    if category == "switching":
        first = (
            f"When moving off {comp}, running both setups in parallel on a small slice of non-critical traffic "
            f"makes it easy to catch edge cases before full cutover."
            if comp
            else "Running a side-by-side shadow rollout on a small slice of traffic before cutting over usually surfaces integration quirks early."
        )
        second = (
            f"If you're shortlisting replacements, {pretty_name}{phrase_clause} is built for low-friction migrations."
        )
        return f"{first} {second}"

    if category == "friction":
        first = (
            f"Reliability or throughput bottlenecks with {comp} often come down to retry handling, rate limits, "
            f"or limited visibility when upstream calls degrade."
            if comp
            else "When core tooling creates bottlenecks in production, isolating failure modes and testing error visibility side by side quickly clarifies the best fix."
        )
        second = (
            f"If you want a more dependable setup, {pretty_name}{phrase_clause} focuses heavily on reliability and clean developer ergonomics."
        )
        return f"{first} {second}"

    first = (
        f"When evaluating alternatives to {comp}, benchmarking SDK ergonomics, reliability under load, "
        f"and predictable pricing side by side usually makes the trade-offs clear."
        if comp
        else "Testing two or three shortlisted options on a small real-world workflow usually reveals DX and reliability differences faster than feature checklists."
    )
    second = (
        f"If you're still comparing options, {pretty_name}{phrase_clause} is worth checking out."
    )
    return f"{first} {second}"


def deduplicate_cross_platform_leads(
    leads: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate cross-posted signals across platforms using first 100 alphanum chars, keeping highest score."""
    if len(leads) <= 1:
        return leads, 0

    ranked = sorted(
        leads,
        key=lambda item: (
            int(item.get("score") or 0),
            len(item.get("matched_signals") or []),
            str(item.get("created_at") or ""),
        ),
        reverse=True,
    )

    kept: list[dict[str, Any]] = []
    kept_fps: list[str] = []
    removed = 0

    for lead in ranked:
        raw_text = str(lead.get("body") or lead.get("title") or "").strip()
        fp = re.sub(r"[^a-z0-9]", "", raw_text.lower())[:100]
        is_dup = False
        if len(fp) >= 25:
            for existing_fp in kept_fps:
                if fp == existing_fp:
                    is_dup = True
                    break
                if (
                    len(fp) >= 40
                    and len(existing_fp) >= 40
                    and SequenceMatcher(None, fp, existing_fp).ratio() >= 0.80
                ):
                    is_dup = True
                    break
        if is_dup:
            removed += 1
            continue
        kept.append(lead)
        if fp:
            kept_fps.append(fp)

    return kept, removed


def score_single_signal(
    signal: dict[str, Any],
    startup_name: str,
    product_summary: str,
    competitors: list[str],
    domain_phrases: list[str] | None = None,
) -> dict[str, Any]:
    """Score one signal 1-10 with self-promo detection, boilerplate stripping, and source-aware proximity."""
    source = str(signal.get("source") or "").strip().lower()
    title = str(signal.get("title") or "").strip()
    raw_body = str(signal.get("body") or "").strip()
    raw_combined = f"{title} {raw_body}".strip()

    # Check Rule 4 penalties against raw unstripped text first
    max_penalty = 0
    matched_noise: list[str] = []
    for noise_label, noise_pattern, penalty in NOISE_PENALTIES:
        if noise_pattern.search(raw_combined):
            matched_noise.append(noise_label)
            if penalty > max_penalty:
                max_penalty = penalty

    if source == "github" and re.search(r"\binventory\b", raw_combined, re.I):
        matched_noise.append("Inventory")
        max_penalty = max(max_penalty, 6)

    if _detect_self_promo_domain_match(signal, raw_combined):
        matched_noise.append("author domain promo")
        max_penalty = max(max_penalty, 6)

    clean_competitors = [c.strip() for c in competitors if c.strip()]
    if _detect_existing_driver_listing(raw_combined, startup_name, clean_competitors, source):
        matched_noise.append("existing built-in driver/integration")
        max_penalty = max(max_penalty, 7)

    # Strip GitHub Issue template headers/prompts before trigger & proximity matching
    clean_body = _strip_issue_template_boilerplate(raw_body) if source == "github" else raw_body
    scoring_text = f"{title} {clean_body}".strip()
    tokens = _tokenize(scoring_text)

    score = 3  # Base score
    matched_signals: list[str] = []
    seen_labels: set[str] = set()

    def _add_signal_label(label: str) -> None:
        if label and label not in seen_labels:
            seen_labels.add(label)
            matched_signals.append(label)

    # 1. High-Intent Buying Triggers (+3 to +4)
    matched_triggers: list[str] = []
    best_trigger_bonus = 0
    for label, pattern, points in HIGH_INTENT_TRIGGERS:
        if pattern.search(scoring_text):
            matched_triggers.append(label)
            if points > best_trigger_bonus:
                best_trigger_bonus = points
            if len(matched_triggers) <= 2:
                _add_signal_label(label)
    score += best_trigger_bonus

    # 2. Source-Aware Keyword-Proximity Bonus (+2 to +3 within 15 words)
    active_pain_terms = (
        EXPLICIT_PAIN_TERMS
        if source == "github"
        else EXPLICIT_PAIN_TERMS + GENERIC_DISCUSSION_PAIN_TERMS
    )
    pain_spans: list[tuple[str, tuple[int, int]]] = []
    for pain_term in active_pain_terms:
        for span in _find_phrase_spans(tokens, pain_term):
            pain_spans.append((pain_term, span))

    competitor_match: tuple[str, str] | None = None
    for comp in clean_competitors:
        comp_spans = _find_phrase_spans(tokens, comp)
        if not comp_spans:
            continue
        for c_span in comp_spans:
            for pain_term, p_span in pain_spans:
                if _min_span_distance(c_span, p_span) <= PROXIMITY_WINDOW:
                    competitor_match = (comp, pain_term)
                    _add_signal_label(f"{comp} + {pain_term}")
                    break
            if competitor_match:
                break
        if competitor_match:
            break

    domain_match: tuple[str, str] | None = None
    phrases = domain_phrases if domain_phrases is not None else _extract_domain_phrases(
        product_summary, clean_competitors, startup_name
    )
    for phrase in phrases:
        d_spans = _find_phrase_spans(tokens, phrase)
        if not d_spans:
            continue
        for d_span in d_spans:
            for pain_term, p_span in pain_spans:
                if _min_span_distance(d_span, p_span) <= PROXIMITY_WINDOW:
                    domain_match = (phrase, pain_term)
                    if not competitor_match:
                        _add_signal_label(f"{phrase} + {pain_term}")
                    break
            if domain_match:
                break
        if domain_match:
            break

    if competitor_match:
        score += 3
    elif domain_match:
        score += 2

    # 3. B2B Buyer Context Bonus (+1 when ? combined with buyer context words)
    context_hits: list[str] = []
    if "?" in scoring_text:
        for ctx_label, ctx_pattern in BUYER_CONTEXT_TERMS:
            if ctx_pattern.search(scoring_text):
                context_hits.append(ctx_label)
                _add_signal_label(ctx_label)
                break
        if context_hits:
            score += 1

    # Apply Rule 4 non-buyer / self-promo penalties
    score -= max_penalty

    clamped_score = max(1, min(10, score))

    why = _build_dynamic_why(
        competitor_match=competitor_match,
        domain_match=domain_match,
        triggers=matched_triggers,
        context_hits=context_hits,
    )
    suggested_reply = _build_dynamic_reply(
        startup_name=startup_name,
        product_summary=product_summary,
        competitor_match=competitor_match,
        domain_match=domain_match,
        triggers=matched_triggers,
    )

    return {
        "score": clamped_score,
        "matched_signals": matched_signals,
        "why": why,
        "suggested_reply": suggested_reply,
        "penalized_noise": matched_noise,
    }


def score_signals_local(
    startup_name: str,
    product_summary: str,
    competitors: list[str],
    signals: list[dict[str, Any]],
    min_score: int = 7,
) -> dict[str, Any]:
    """Score candidate signals locally and deduplicate cross-platform identical posts."""
    if not signals:
        return {
            "qualified_leads": [],
            "total_evaluated": 0,
            "noise_filtered_count": 0,
            "filtered_out": 0,
            "cross_post_dedup_count": 0,
            "batches_run": 0,
            "batch_errors": [],
            "engine_used": "Zero-API Local Engine",
            "model_used": "Zero-API Local Engine",
        }

    clean_competitors = [c.strip() for c in competitors if c.strip()]
    domain_phrases = _extract_domain_phrases(
        product_summary, clean_competitors, startup_name
    )

    qualified_candidates: list[dict[str, Any]] = []
    noise_filtered_count = 0

    for sig in signals:
        result = score_single_signal(
            signal=sig,
            startup_name=startup_name,
            product_summary=product_summary,
            competitors=clean_competitors,
            domain_phrases=domain_phrases,
        )
        if result["score"] < min_score:
            noise_filtered_count += 1
            continue

        enriched = dict(sig)
        enriched["score"] = result["score"]
        enriched["matched_signals"] = result["matched_signals"]
        enriched["why"] = result["why"]
        enriched["suggested_reply"] = result["suggested_reply"]
        qualified_candidates.append(enriched)

    qualified_leads, dedup_removed = deduplicate_cross_platform_leads(qualified_candidates)
    total_filtered = noise_filtered_count + dedup_removed

    return {
        "qualified_leads": qualified_leads,
        "total_evaluated": len(signals),
        "noise_filtered_count": total_filtered,
        "filtered_out": total_filtered,
        "cross_post_dedup_count": dedup_removed,
        "batches_run": 0,
        "batch_errors": [],
        "engine_used": "Zero-API Local Engine",
        "model_used": "Zero-API Local Engine",
    }


def generate_strategy_local(
    startup_name: str,
    product_summary: str = "",
    competitors: list[str] | None = None,
    website_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate competitors & 6-8 high-intent search queries locally with 0 API calls."""
    summary = product_summary.strip()
    if not summary and website_context and website_context.get("ok"):
        summary = (
            str(website_context.get("description") or "").strip()
            or str(website_context.get("title") or "").strip()
            or str(website_context.get("text") or "")[:240].strip()
        )

    clean_competitors = [c.strip() for c in (competitors or []) if c.strip()][:5]
    key_phrases = _extract_domain_phrases(summary, clean_competitors, startup_name)

    queries: list[str] = []
    seen_q: set[str] = set()

    def _add_query(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", q).strip()
        key = cleaned.lower()
        if cleaned and key not in seen_q and len(queries) < 8:
            seen_q.add(key)
            queries.append(cleaned)

    for comp in clean_competitors[:3]:
        _add_query(f"{comp} alternative")
    for comp in clean_competitors[:2]:
        _add_query(f"{comp} too expensive")
    for comp in clean_competitors[:1]:
        _add_query(f"{comp} pricing")

    for phrase in key_phrases[:2]:
        _add_query(f"{phrase} tool recommendation")
        _add_query(f"looking for {phrase}")

    for comp in clean_competitors[3:]:
        _add_query(f"{comp} alternative")
    for comp in clean_competitors:
        _add_query(f"{comp} migration")
    for phrase in key_phrases:
        _add_query(f"{phrase} alternative")

    if len(queries) < 6 and startup_name.strip():
        _add_query(f"{startup_name.strip()} alternative")
        _add_query(f"switching to {startup_name.strip()}")

    return {
        "product_summary": summary,
        "competitors": clean_competitors,
        "queries": queries[:8],
        "engine_used": "Zero-API Local Engine",
        "model_used": "Zero-API Local Engine",
    }


def _strip_leading_platform(summary: str, platform: str) -> str:
    """Avoid duplicated platform prefixes like '[Hacker News] Hacker News poster...'."""
    cleaned = summary.strip().rstrip(".")
    if platform:
        cleaned = re.sub(rf"^{re.escape(platform)}\s+", "", cleaned, flags=re.I).strip()
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned or "Active buying intent detected"


def generate_founder_dm_local(
    startup_name: str,
    leads: list[dict[str, Any]],
) -> str:
    """Generate a crisp Founder Cold DM with one lead per line and preserved/title-cased startup name."""
    pretty_name = display_startup_name(startup_name)
    selected = leads[:3]
    if not selected:
        return (
            f"Hey {pretty_name} team — ran a live buying-signal scan across HN, Bluesky, Reddit, and GitHub for your space.\n"
            "No threads are selected yet (or none met the high-intent score threshold), so check any qualified leads below or widen queries.\n"
            "Happy to wire up a free 7-day automated Slack feed delivering fresh buyer signals every morning if helpful?"
        )

    lines: list[str] = [
        f"Hey {pretty_name} team — ran a live buying-signal scan across HN, Bluesky, Reddit, and GitHub and spotted {len(selected)} high-intent thread{'s' if len(selected) != 1 else ''}:"
    ]
    for idx, lead in enumerate(selected, start=1):
        platform = str(lead.get("source_label") or lead.get("source") or "Web").strip()
        raw_summary = str(lead.get("why") or lead.get("title") or "Active buying intent")
        summary = _strip_leading_platform(raw_summary, platform)
        lines.append(f"{idx}. [{platform}] {summary} — {lead['url']}")

    lines.append(
        "Want me to pipe a free 7-day automated Slack feed so your team gets these high-intent buyer leads every morning?"
    )
    return "\n".join(lines)
