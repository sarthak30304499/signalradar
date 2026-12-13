from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
BUNDLED_TARGETS_DIR = BASE_DIR / "targets"
BUNDLED_DATA_DIR = BASE_DIR / "data"

if os.getenv("VERCEL"):
    _WRITABLE_ROOT = Path(tempfile.gettempdir()) / "signalradar"
    TARGETS_DIR = _WRITABLE_ROOT / "targets"
    DATA_DIR = _WRITABLE_ROOT / "data"
else:
    TARGETS_DIR = BUNDLED_TARGETS_DIR
    DATA_DIR = BUNDLED_DATA_DIR


def ensure_dirs() -> None:
    """Ensure persistent storage directories exist."""
    TARGETS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def slugify(name: str) -> str:
    """Convert a startup name into a filesystem-safe lowercase slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return cleaned or "startup"


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO 8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_target_path(slug: str) -> Path:
    """Return the target configuration file path for a startup slug."""
    ensure_dirs()
    return TARGETS_DIR / f"{slugify(slug)}.json"


def get_seen_path(slug: str) -> Path:
    """Return the deduplication seen-URLs JSON file path for a startup slug."""
    ensure_dirs()
    return DATA_DIR / f"seen_{slugify(slug)}.json"


def save_target_config(config: dict[str, Any]) -> tuple[str, Path]:
    """Save a startup target config to targets/<slug>.json and return (slug, path)."""
    ensure_dirs()
    startup_name = str(config.get("startup_name") or "").strip()
    raw_slug = str(config.get("slug") or "").strip()
    slug = slugify(raw_slug or startup_name)

    payload: dict[str, Any] = {
        "slug": slug,
        "startup_name": startup_name or slug,
        "website_url": str(config.get("website_url") or "").strip(),
        "product_summary": str(config.get("product_summary") or "").strip(),
        "competitors": [
            str(item).strip()
            for item in (config.get("competitors") or [])
            if str(item).strip()
        ],
        "queries": [
            str(item).strip()
            for item in (config.get("queries") or [])
            if str(item).strip()
        ],
        "days_back": int(config.get("days_back") or 7),
        "min_score": int(config.get("min_score") or 7),
        "slack_webhook_url": str(config.get("slack_webhook_url") or "").strip(),
        "updated_at": utc_now_iso(),
    }

    target_path = get_target_path(slug)
    target_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return slug, target_path


def load_target_config(slug_or_path: str | Path) -> dict[str, Any]:
    """Load a target config from a path or a startup slug."""
    ensure_dirs()
    candidate = Path(slug_or_path)
    if candidate.exists() and candidate.is_file():
        path = candidate
    else:
        rel_candidate = BASE_DIR / str(slug_or_path)
        if rel_candidate.exists() and rel_candidate.is_file():
            path = rel_candidate
        else:
            path = get_target_path(str(slug_or_path))
            if not path.exists() and TARGETS_DIR != BUNDLED_TARGETS_DIR:
                bundled_path = BUNDLED_TARGETS_DIR / f"{slugify(str(slug_or_path))}.json"
                if bundled_path.exists():
                    path = bundled_path

    if not path.exists():
        raise FileNotFoundError(f"Target config not found: {path}")

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid target config format in {path}")
    data.setdefault("slug", slugify(path.stem))
    return data


def list_target_configs() -> list[dict[str, Any]]:
    """List all saved startup configs sorted by most recently updated."""
    ensure_dirs()
    configs: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    search_dirs = [TARGETS_DIR]
    if TARGETS_DIR != BUNDLED_TARGETS_DIR and BUNDLED_TARGETS_DIR.exists():
        search_dirs.append(BUNDLED_TARGETS_DIR)

    for directory in search_dirs:
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                slug = slugify(str(data.get("slug") or path.stem))
                if slug in seen_slugs:
                    continue
                seen_slugs.add(slug)
                data["slug"] = slug
                data["config_path"] = f"targets/{path.name}"
                data["seen_count"] = len(load_seen_urls(slug))
                configs.append(data)
            except (OSError, json.JSONDecodeError):
                continue

    configs.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return configs


def delete_target_config(slug: str) -> bool:
    """Delete a saved target config by slug."""
    path = get_target_path(slug)
    if path.exists():
        path.unlink()
        return True
    return False


def _read_seen_mapping(slug: str) -> dict[str, str]:
    """Read seen URL -> ISO timestamp mapping from data/seen_<slug>.json."""
    path = get_seen_path(slug)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    if isinstance(raw, list):
        return {str(u).strip(): "" for u in raw if str(u).strip()}
    if isinstance(raw, dict):
        seen_field = raw.get("seen")
        if isinstance(seen_field, dict):
            return {
                str(k).strip(): str(v)
                for k, v in seen_field.items()
                if str(k).strip()
            }
        urls_field = raw.get("urls")
        if isinstance(urls_field, list):
            return {str(u).strip(): "" for u in urls_field if str(u).strip()}
    return {}


def load_seen_urls(slug: str) -> set[str]:
    """Return the set of previously seen canonical URLs for a startup slug."""
    return set(_read_seen_mapping(slug).keys())


def save_seen_urls(slug: str, urls: list[str] | set[str]) -> int:
    """Merge newly processed URLs into data/seen_<slug>.json and return total count."""
    ensure_dirs()
    clean_slug = slugify(slug)
    existing = _read_seen_mapping(clean_slug)
    now = utc_now_iso()

    added = 0
    for url in urls:
        clean_url = str(url).strip()
        if clean_url and clean_url not in existing:
            existing[clean_url] = now
            added += 1

    path = get_seen_path(clean_slug)
    if added == 0 and path.exists():
        return len(existing)

    ordered_seen = dict(sorted(existing.items(), key=lambda kv: kv[0]))
    payload = {
        "slug": clean_slug,
        "updated_at": now,
        "count": len(ordered_seen),
        "seen": ordered_seen,
    }
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return len(ordered_seen)


def clear_seen_urls(slug: str) -> bool:
    """Clear the seen URL history file for a startup slug."""
    path = get_seen_path(slug)
    if path.exists():
        path.unlink()
        return True
    return False
