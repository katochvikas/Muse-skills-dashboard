#!/usr/bin/env python3
"""Build a private, offline dashboard from Muse skill metadata.

The collector reads only ``skill.yaml`` metadata and an optional
recent-skills JSON file.  It never reads or executes skill bodies, makes no
network calls, and writes only the output files named on the command line.
Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import base64
import collections
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1
MAX_SKILLS_PER_ROOT = 1000
MAX_METADATA_BYTES = 64 * 1024
MAX_JSON_BYTES = 1024 * 1024
MAX_ERRORS = 100
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
TOP_SCALARS = {"name", "title", "description", "category", "include_in_prompt"}
NESTED_SCALARS = {
    "amends": {"skill"},
    "skill_improvement": {"managed", "status"},
}
EVIDENCE_LABELS = {
    "proven_last_used": "Proven last used",
    "configured_in_prompt": "Configured in prompt (not proof of use)",
    "unknown": "Use unknown",
}


class DashboardError(ValueError):
    """A safe, user-facing validation error."""


def _scalar(raw: str) -> str:
    """Parse the small YAML scalar subset used by skill metadata.

    Anchors, tags, block scalars and flow collections are rejected rather
    than interpreted.  Double-quoted values must be valid JSON strings.
    """
    raw = raw.strip()
    if not raw or raw[0] in "&*!|>{}[]":
        raise DashboardError("unsupported YAML value")
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DashboardError("invalid quoted YAML value") from exc
        if not isinstance(value, str):
            raise DashboardError("YAML value is not text")
        return value
    if raw.startswith("'"):
        if len(raw) < 2 or not raw.endswith("'"):
            raise DashboardError("invalid quoted YAML value")
        return raw[1:-1].replace("''", "'")
    if " #" in raw:  # A plain-scalar comment in this restricted subset.
        raw = raw.split(" #", 1)[0].rstrip()
    return raw


def parse_skill_yaml(text: str) -> dict[str, Any]:
    """Extract an allowlist of metadata fields from ``skill.yaml`` text."""
    if len(text.encode("utf-8")) > MAX_METADATA_BYTES:
        raise DashboardError("metadata file is too large")
    result: dict[str, Any] = {}
    section: str | None = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "\t" in line:
            raise DashboardError("tabs are not supported in metadata")
        top = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):(?:[ ](.*))?$", line)
        if top:
            key, raw = top.group(1), top.group(2)
            section = key if key in NESTED_SCALARS and raw is None else None
            if key in TOP_SCALARS:
                if raw is None:
                    raise DashboardError(f"{key} must be a scalar")
                if key in result:
                    raise DashboardError(f"duplicate {key}")
                result[key] = _scalar(raw)
            continue
        nested = re.match(r"^  ([A-Za-z_][A-Za-z0-9_]*):(?:[ ](.*))?$", line)
        if nested and section and nested.group(1) in NESTED_SCALARS[section]:
            if nested.group(2) is None:
                raise DashboardError("nested metadata must be a scalar")
            bucket = result.setdefault(section, {})
            if nested.group(1) in bucket:
                raise DashboardError("duplicate nested metadata")
            bucket[nested.group(1)] = _scalar(nested.group(2))
        # Other lines are deliberately ignored: rationale, evidence handles
        # and any private or future fields never enter the dashboard.
    return _validate_metadata(result)


def _bounded_text(value: Any, field: str, limit: int, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise DashboardError(f"{field} is required text")
    value = " ".join(value.split())
    if len(value) > limit:
        raise DashboardError(f"{field} is too long")
    if any(ord(ch) < 32 for ch in value):
        raise DashboardError(f"{field} contains control characters")
    return value


def _boolean(value: Any, field: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise DashboardError(f"{field} must be true or false")


def _validate_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    name = _bounded_text(raw.get("name"), "name", 128)
    if not NAME_RE.fullmatch(name):
        raise DashboardError("name has unsupported characters")
    improvement = raw.get("skill_improvement") or {}
    status = improvement.get("status", "")
    if status not in {"", "active", "retired"}:
        status = "unknown"
    amends = (raw.get("amends") or {}).get("skill", "")
    if amends and not NAME_RE.fullmatch(amends):
        raise DashboardError("amends.skill has unsupported characters")
    return {
        "name": name,
        "title": _bounded_text(raw.get("title"), "title", 200),
        "description": _bounded_text(raw.get("description"), "description", 2000),
        "category": _bounded_text(raw.get("category"), "category", 100, False)
        or "Uncategorized",
        "include_in_prompt": _boolean(raw.get("include_in_prompt"), "include_in_prompt"),
        "learned": _boolean(improvement.get("managed"), "skill_improvement.managed"),
        "managed_status": status,
        "amends": amends or None,
    }


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root)
    except (OSError, ValueError):
        return False
    return True


TRUNCATION_WARNING = (
    "Collection warnings truncated: additional warnings were omitted."
)


def _cap_errors(errors: list[str]) -> list[str]:
    """Cap stored warnings, reserving the last slot for a truncation note."""
    if len(errors) <= MAX_ERRORS:
        return errors
    return errors[: MAX_ERRORS - 1] + [TRUNCATION_WARNING]


def collect_root(label: str, root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect one root without following symlinks out of that root."""
    if not LABEL_RE.fullmatch(label):
        raise DashboardError(f"invalid root label: {label!r}")
    try:
        root = root.expanduser().resolve(strict=True)
    except OSError as exc:
        raise DashboardError(f"skill root does not exist: {label}") from exc
    if not root.is_dir():
        raise DashboardError(f"skill root is not a directory: {label}")
    children = sorted(root.iterdir(), key=lambda p: p.name.lower())
    if len(children) > MAX_SKILLS_PER_ROOT:
        raise DashboardError(f"too many entries in skill root: {label}")
    skills: list[dict[str, Any]] = []
    errors: list[str] = []
    overflow_error: str | None = None
    error_count = 0

    def add_error(message: str) -> None:
        nonlocal overflow_error, error_count
        error_count += 1
        if len(errors) < MAX_ERRORS - 1:
            errors.append(message)
        elif overflow_error is None:
            overflow_error = message
        # Scanning continues even after stored warnings reach the cap.

    for child in children:
        if child.is_symlink() or not child.is_dir():
            if child.is_symlink():
                add_error(f"{label}/{child.name}: symlinked skill skipped")
            continue
        metadata = child / "skill.yaml"
        if not metadata.is_file() or not (child / "SKILL.md").is_file():
            add_error(f"{label}/{child.name}: skill.yaml or SKILL.md missing")
            continue
        if metadata.is_symlink() or not _inside(metadata, root):
            add_error(f"{label}/{child.name}: metadata escapes its root")
            continue
        try:
            if metadata.stat().st_size > MAX_METADATA_BYTES:
                raise DashboardError("metadata file is too large")
            item = parse_skill_yaml(metadata.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, DashboardError) as exc:
            add_error(f"{label}/{child.name}: {exc}")
            continue
        item["source"] = label
        skills.append(item)
    if error_count == MAX_ERRORS and overflow_error is not None:
        errors.append(overflow_error)
    elif error_count > MAX_ERRORS:
        errors.append(TRUNCATION_WARNING)
    return skills, errors


def _read_json(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        raise DashboardError("JSON input must be a regular file")
    if path.stat().st_size > MAX_JSON_BYTES:
        raise DashboardError("JSON input is too large")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise DashboardError("JSON input could not be parsed") from exc


def load_recent(path: Path | None) -> dict[str, int]:
    """Load canonical ``{"last_used_ms": {name: milliseconds}}`` data."""
    if path is None:
        return {}
    data = _read_json(path)
    if not isinstance(data, dict) or set(data) != {"last_used_ms"}:
        raise DashboardError("recent-skills JSON must contain only last_used_ms")
    values = data["last_used_ms"]
    if not isinstance(values, dict) or len(values) > 5000:
        raise DashboardError("last_used_ms must be a bounded object")
    result: dict[str, int] = {}
    for name, value in values.items():
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            continue
        # bool is an int subclass.  Bounds cover 2000 through 2100.
        if type(value) is int and 946684800000 <= value <= 4102444800000:
            result[name] = value
    return result


def load_preferred(path: Path | None) -> set[str] | None:
    """Load an explicit ``{"preferred": ["skill_name"]}`` allowlist."""
    if path is None:
        return None
    data = _read_json(path)
    if not isinstance(data, dict) or set(data) != {"preferred"}:
        raise DashboardError("preferred JSON must contain only preferred")
    values = data["preferred"]
    if not isinstance(values, list) or len(values) > 5000:
        raise DashboardError("preferred must be a bounded list")
    if any(not isinstance(v, str) or not NAME_RE.fullmatch(v) for v in values):
        raise DashboardError("preferred contains an invalid skill name")
    return set(values)


def build_inventory(
    roots: Iterable[tuple[str, Path]],
    recent: dict[str, int] | None = None,
    preferred: set[str] | None = None,
) -> dict[str, Any]:
    recent = recent or {}
    skills: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for label, root in roots:
        found, found_errors = collect_root(label, root)
        errors.extend(found_errors)
        for item in found:
            if item["name"] in seen:
                errors.append(f"duplicate skill name skipped: {item['name']}")
                continue
            seen.add(item["name"])
            skills.append(item)
    for item in skills:
        used_ms = recent.get(item["name"])
        item["status"] = "retired" if item.pop("managed_status") == "retired" else "installed"
        item["custom"] = item["source"] == "custom"
        item["preferred"] = None if preferred is None else item["name"] in preferred
        item["last_used_utc"] = (
            dt.datetime.fromtimestamp(used_ms / 1000, dt.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
            if used_ms
            else None
        )
        item["use_evidence"] = (
            "proven_last_used"
            if used_ms
            else "configured_in_prompt"
            if item["include_in_prompt"]
            else "unknown"
        )
    skills.sort(key=lambda s: (s["source"], s["category"].lower(), s["title"].lower()))
    def counts(field: str) -> dict[str, int]:
        return dict(sorted(collections.Counter(str(s[field]) for s in skills).items()))
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        .isoformat().replace("+00:00", "Z"),
        "totals": {
            "skills": len(skills),
            "by_source": counts("source"),
            "by_status": counts("status"),
            "by_use_evidence": counts("use_evidence"),
            "by_category": counts("category"),
            "learned": sum(s["learned"] for s in skills),
            "custom": sum(s["custom"] for s in skills),
            "amendments": sum(bool(s["amends"]) for s in skills),
            "preferred_known": preferred is not None,
        },
        "evidence_notes": [
            "Proven last used means a timestamp existed in recent-skills data.",
            "Configured in prompt is configuration, not proof that a skill ran.",
            "Use unknown means no canonical timestamp was supplied.",
            "No usage counts are inferred.",
        ],
        "skills": skills,
        "errors": _cap_errors(errors),
    }


CSS = r"""
:root{color-scheme:light;--bg:#f4f6f8;--card:#fff;--text:#17202a;--muted:#52606d;--line:#ccd4dc;--accent:#075985;--warn:#92400e;--focus:var(--accent);--selected:var(--accent);--selected-bg:#e0f2fe;--toolbar-bg:var(--card);--line-strong:#64748b;--space-1:4px;--space-2:8px;--space-3:12px;--space-4:16px;--space-6:24px;--space-8:32px;--space-12:48px;--radius-1:4px;--radius-2:8px;--radius-3:12px;--radius-4:16px;--radius-pill:999px;--shadow-raised:0 4px 16px rgba(0,0,0,.08);--shadow-overlay:0 8px 24px rgba(0,0,0,.16);--backdrop:rgba(0,0,0,.55);--print-bg:#fff;--print-text:#000;--print-muted:#555;--type-display:2rem;--type-headline:1.5rem;--type-title:1.25rem;--type-body:1rem;--type-small:.875rem;--leading-display:2.5rem;--leading-headline:2rem;--leading-title:1.75rem;--leading-body:1.5rem;--leading-small:1.25rem;--space-5:20px;--space-10:40px;--space-16:64px;--scroll-offset:112px}
:root[data-theme="dark"]{color-scheme:dark;--bg:#111827;--card:#1f2937;--text:#f3f4f6;--muted:#c3ccd6;--line:#4b5563;--accent:#7dd3fc;--warn:#fbbf24;--selected-bg:#164e63;--line-strong:#94a3b8}
@media(prefers-color-scheme:dark){:root[data-theme="system"]{color-scheme:dark;--bg:#111827;--card:#1f2937;--text:#f3f4f6;--muted:#c3ccd6;--line:#4b5563;--accent:#7dd3fc;--warn:#fbbf24;--selected-bg:#164e63;--line-strong:#94a3b8}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--text)}
main{max-width:1296px;margin:auto;padding:var(--space-8) var(--space-6) var(--space-12)}h1{font-size:var(--type-display);line-height:var(--leading-display);margin:0 0 var(--space-2)}h2{font-size:var(--type-headline);line-height:var(--leading-headline);margin:var(--space-8) 0 var(--space-4)}h3{font-size:var(--type-title);line-height:var(--leading-title);line-height:var(--leading-title)}
.skip-link{position:absolute;left:var(--space-3);top:-60px;background:var(--card);color:var(--accent);padding:var(--space-3);z-index:2}.skip-link:focus{top:var(--space-3)}
.muted{color:var(--muted)}.warning-link{color:var(--warn);font-weight:600}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:var(--space-4)}
.stat,.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-3);padding:var(--space-4)}.stat{width:100%;min-height:96px;border-width:2px;color:var(--text);font:inherit;text-align:left;cursor:pointer}.stat strong{display:block;font-size:var(--type-headline);line-height:var(--leading-headline)}.stat:hover{border-color:var(--accent)}.stat[aria-pressed="true"]{border-color:var(--selected);box-shadow:inset 0 0 0 2px var(--selected);background:var(--selected-bg)}.stat[aria-pressed="true"]::after{content:"\2713 Selected";display:block;margin-top:var(--space-2);font-weight:600;color:var(--accent)}
button,input,select{min-height:44px}.clear-tile,.chip,.view-button,.theme-button,.group-button,.toolbar-button,.command-action,.breakdown-button,.details-button,.amendment-jump,.dialog-close,.preset-button,.copy-name,.quality-button,.overlap-button,.compare-button,.compare-tray button,.related-button{padding:var(--space-2) var(--space-4);border:1px solid var(--line-strong);border-radius:var(--radius-2);background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.quality-panel{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:var(--space-4)}.quality-item,.quality-button{text-align:left;background:var(--card);border:1px solid var(--line);border-radius:var(--radius-3);padding:var(--space-3)}.quality-item strong,.quality-button strong{display:block;font-size:var(--type-title);line-height:var(--leading-title);line-height:var(--leading-title)}.quality-button[aria-pressed="true"],.overlap-button[aria-pressed="true"],.compare-button[aria-pressed="true"]{border:2px solid var(--selected);box-shadow:inset 0 0 0 1px var(--selected);background:var(--selected-bg);font-weight:600}.quality-button[aria-pressed="true"] .quality-name::after,.compare-button[aria-pressed="true"]::after{content:" \2713 Selected";color:var(--accent)}
.overlap-wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:var(--radius-3);padding:var(--space-4);margin:var(--space-4) 0}.overlap-wrap h3{margin-top:0}.overlap-table{border-collapse:collapse;min-width:520px;width:100%}.overlap-table th,.overlap-table td{border:1px solid var(--line-strong);padding:var(--space-3) var(--space-4);font-size:var(--type-small);line-height:var(--leading-small);text-align:left}.overlap-button{min-width:64px;text-align:center}
.compare-tray{position:sticky;bottom:var(--space-4);z-index:4;display:flex;flex-wrap:wrap;gap:var(--space-2) var(--space-4);align-items:center;margin:var(--space-4) 0;padding:var(--space-4);border:2px solid var(--accent);border-radius:var(--radius-3);background:var(--card);box-shadow:var(--shadow-overlay)}.compare-tray p{margin:0;flex:1 1 260px}.compare-tray button:disabled{color:var(--muted);background:var(--bg);cursor:not-allowed}.compare-dialog{width:min(860px,calc(100vw - 32px))}.compare-table{border-collapse:collapse;width:100%}.compare-table th,.compare-table td{border:1px solid var(--line-strong);padding:var(--space-3) var(--space-4);font-size:var(--type-small);line-height:var(--leading-small);text-align:left;vertical-align:top;overflow-wrap:anywhere}@media(max-width:599px){.compare-table,.compare-table thead,.compare-table tbody,.compare-table tr,.compare-table th,.compare-table td{display:block}.compare-table tr{display:grid;grid-template-columns:1fr 1fr}.compare-table tr th:first-child{grid-column:1/-1;background:var(--selected-bg)}}
.presets{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:var(--space-4)}.preset-button{text-align:left}.preset-button strong{display:block;font-size:var(--type-title);line-height:var(--leading-title)}.preset-button[aria-pressed="true"]{border:2px solid var(--selected);box-shadow:inset 0 0 0 1px var(--selected);background:var(--selected-bg);font-weight:600}.preset-button[aria-pressed="true"] .preset-name::after{content:" \2713 Selected";color:var(--accent)}
.breakdowns{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:var(--space-4)}.breakdown{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-3);padding:var(--space-4)}.breakdown h3{margin-top:0}.breakdown-button{display:grid;grid-template-columns:1fr auto;gap:var(--space-1) var(--space-3);width:100%;text-align:left;margin:var(--space-2) 0}.breakdown-button meter{grid-column:1/-1;width:100%;height:12px}.breakdown-button[aria-pressed="true"]{border:2px solid var(--selected);box-shadow:inset 0 0 0 1px var(--selected);background:var(--selected-bg);font-weight:600}.breakdown-button[aria-pressed="true"] .breakdown-name::after{content:" \2713 Selected";color:var(--accent)}
.controls{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:var(--space-4);margin:var(--space-6) 0}.controls label:first-child{grid-column:span 2}label{font-weight:600}
input,select{width:100%;padding:var(--space-2) var(--space-3);margin-top:var(--space-2);border:1px solid var(--line-strong);font-size:var(--type-small);line-height:var(--leading-small);border-radius:var(--radius-2);background:var(--card);color:var(--text)}
.chips{display:flex;flex-wrap:wrap;gap:var(--space-2);align-items:center;margin:var(--space-4) 0}.chip{border-radius:var(--radius-pill)}.chip.clear-all{font-weight:600;border-color:var(--accent)}
.results-toolbar{position:sticky;top:0;z-index:3;display:flex;flex-wrap:wrap;gap:var(--space-2) var(--space-4);align-items:center;margin:var(--space-4) 0;padding:var(--space-3) var(--space-4);border:1px solid var(--line);border-radius:var(--radius-3);background:var(--toolbar-bg);box-shadow:var(--shadow-raised)}
.section-links,.segmented{display:flex;flex-wrap:wrap;gap:var(--space-2);align-items:center}.section-links a{display:inline-flex;align-items:center;min-height:44px;color:var(--accent);font-weight:600;padding:var(--space-2) var(--space-3);text-decoration:underline}.toolbar-status{flex:1 1 260px;margin:0;font-variant-numeric:tabular-nums}
.segmented{border:1px solid var(--line-strong);border-radius:var(--radius-3);padding:var(--space-1)}.fields{position:relative}.fields summary{min-height:44px;padding:var(--space-2) var(--space-4);border:1px solid var(--line-strong);border-radius:var(--radius-2);background:var(--card);cursor:pointer;font-weight:600}.fields-panel{display:grid;gap:var(--space-2);padding:var(--space-3) var(--space-2)}.fields label{display:flex;gap:var(--space-2);align-items:center;min-height:44px;font-weight:600}.fields input{width:auto;margin:0}.command-list{display:grid;gap:var(--space-2);margin:var(--space-3) 0}.command-action{width:100%;text-align:left}.command-more{font-weight:600}.segmented .view-button,.segmented .theme-button,.segmented .group-button{border-color:transparent;border-radius:var(--radius-2);padding:var(--space-2) var(--space-3)}.view-button[aria-pressed="true"],.theme-button[aria-pressed="true"],.group-button[aria-pressed="true"]{border:2px solid var(--selected);background:var(--selected-bg);font-weight:600}
.related-list{display:grid;gap:var(--space-2);max-height:264px;overflow:auto;padding:var(--space-1)}.related-button{width:100%;text-align:left}.stat strong,.preset-button strong,.breakdown-button,.pagination,.page-label,#shown,.toolbar-status,.quality-item strong,.quality-button strong,.overlap-button{font-variant-numeric:tabular-nums}
section[id],h2[id],.card{scroll-margin-top:var(--scroll-offset)}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(288px,1fr));gap:var(--space-4)}.grid.list-view,.grid.minimal-view{grid-template-columns:1fr}.grid.list-view .card{padding:var(--space-3) var(--space-4)}.grid.list-view .card p{margin:var(--space-1) 0}.grid.list-view .tags{margin:var(--space-2) 0}
.grid.hide-description .card-description,.grid.hide-tags .tags,.grid.hide-tags .tag,.grid.hide-last-used .card-last-used,.grid.hide-last-used .table-last-empty{display:none}.table-head{display:none}.table-last-empty{display:none}.table-cell{min-width:0;overflow-wrap:anywhere}.category-cell,.source-cell,.evidence-cell{display:inline-block;margin:0 var(--space-2) var(--space-2) 0}.last-used-cell{display:block}.actions-cell{display:block}.grid.minimal-view{gap:var(--space-2)}.grid.minimal-view .card{padding:var(--space-3) var(--space-4)}.grid.minimal-view .card-description,.grid.minimal-view .card-details,.grid.minimal-view .tag:not(.tag-evidence),.grid.minimal-view .card .amendment-jump{display:none}.grid.minimal-view .tags{margin:var(--space-2) 0}.grid.minimal-view .card-actions{margin-top:var(--space-2)}
.grid.table-view{grid-template-columns:1fr;gap:0}.grid.table-view>.table-head{display:grid;grid-template-columns:minmax(220px,2fr) minmax(110px,1fr) minmax(90px,.7fr) minmax(150px,1.1fr) minmax(160px,1.1fr) minmax(190px,1.2fr);gap:var(--space-4);padding:var(--space-3) var(--space-4);border:1px solid var(--line);border-radius:var(--radius-3) var(--radius-3) 0 0;background:var(--selected-bg);font-weight:600}.grid.table-view .card{display:grid;grid-template-columns:minmax(220px,2fr) minmax(110px,1fr) minmax(90px,.7fr) minmax(150px,1.1fr) minmax(160px,1.1fr) minmax(190px,1.2fr);gap:var(--space-4);align-items:start;border-radius:0;padding:var(--space-3) var(--space-4);min-height:48px;font-size:var(--type-small);line-height:var(--leading-small)}.grid.table-view .category-cell,.grid.table-view .source-cell,.grid.table-view .evidence-cell{display:block;margin:0}.grid.table-view .table-last-empty{display:block}.grid.table-view.hide-last-used .table-last-empty{display:none}.grid.table-view .card-actions{margin-top:0}.grid.table-view .tags{margin:var(--space-2) 0 0}.grid.table-view .group-heading{border-radius:0;margin-top:var(--space-4)}@media(max-width:839px){.grid.table-view>.table-head{display:none}.grid.table-view .card{grid-template-columns:1fr;gap:var(--space-2)}.grid.table-view .table-cell{display:grid;grid-template-columns:minmax(96px,32%) minmax(0,1fr);gap:var(--space-4)}.grid.table-view .table-cell::before{content:attr(data-label);font-weight:600;color:var(--muted)}}.group-heading{grid-column:1/-1;margin:var(--space-6) 0 0;padding:var(--space-3) var(--space-4);border:2px solid var(--accent);border-radius:var(--radius-3);background:var(--selected-bg);font-size:var(--type-title);line-height:var(--leading-title)}.group-heading:first-child{margin-top:0}.group-print-heading{display:none}.card h3{margin:0 0 var(--space-1);font-size:var(--type-body);line-height:var(--leading-body)}.card.is-highlight{outline:2px solid var(--accent);outline-offset:2px}.card-actions{display:flex;flex-wrap:wrap;gap:var(--space-2);margin-top:var(--space-3)}dialog{width:min(560px,calc(100vw - 32px));max-height:calc(100vh - 32px);overflow:auto;border:2px solid var(--accent);border-radius:var(--radius-4);background:var(--card);color:var(--text);padding:var(--space-6)}dialog::backdrop{background:var(--backdrop)}dialog dl{display:grid;grid-template-columns:minmax(130px,1fr) 2fr;gap:var(--space-2) var(--space-4)}dialog dt{font-weight:600}dialog dd{margin:0;overflow-wrap:anywhere}@media(max-width:599px){dialog dl{grid-template-columns:1fr}dialog{padding:var(--space-4)}}.card-head{display:flex;justify-content:space-between;gap:var(--space-4);align-items:start}.status-badge{border:2px solid var(--line);border-radius:var(--radius-pill);padding:var(--space-1) var(--space-3);font-weight:600;white-space:nowrap}.status-retired{border-color:var(--warn);color:var(--warn)}
.tags{display:flex;flex-wrap:wrap;gap:var(--space-2);margin:var(--space-4) 0}.tag{border:1px solid var(--line);border-radius:var(--radius-pill);padding:var(--space-1) var(--space-3);font-size:var(--type-small);line-height:var(--leading-small)}
code{overflow-wrap:anywhere}.breakdown-name,.group-heading,.group-print-heading,.chip,.related-button,#detail-related-summary{overflow-wrap:anywhere}.breakdown-button>*{min-width:0}.pagination{display:flex;flex-wrap:wrap;align-items:center;gap:var(--space-2);margin:var(--space-4) 0}
.pagination button{padding:var(--space-2) var(--space-4);border:1px solid var(--line-strong);border-radius:var(--radius-2);background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.pagination button:disabled{color:var(--muted);background:var(--bg);cursor:not-allowed}.page-numbers{display:flex;flex-wrap:wrap;gap:var(--space-2)}.page-numbers button{min-width:44px}.page-numbers button[aria-current="page"]{border:2px solid var(--accent);background:var(--selected-bg);font-weight:600}.empty-state{border:2px dashed var(--line-strong);border-radius:var(--radius-3);padding:var(--space-8);background:var(--card)}.empty-actions{display:flex;flex-wrap:wrap;gap:var(--space-2)}.help-dialog ul{padding-left:var(--space-6)}kbd{border:1px solid var(--line);border-bottom-width:2px;border-radius:var(--radius-1);padding:var(--space-1) var(--space-2);background:var(--bg);font:inherit;font-weight:600}
@media(forced-colors:active){:root{--focus:Highlight;--selected:Highlight;--selected-bg:Canvas}.stat[aria-pressed="true"],.preset-button[aria-pressed="true"],.breakdown-button[aria-pressed="true"],.view-button[aria-pressed="true"],.theme-button[aria-pressed="true"],.group-button[aria-pressed="true"],.quality-button[aria-pressed="true"],.overlap-button[aria-pressed="true"],.compare-button[aria-pressed="true"]{border-color:Highlight;outline:2px solid Highlight}:focus-visible{outline-color:Highlight}.results-toolbar,.card,.stat,.breakdown,.empty-state,.quality-item,.overlap-wrap,.compare-tray,dialog{border-color:ButtonText}}
[hidden]{display:none!important}@media(max-width:839px){.controls{grid-template-columns:1fr 1fr}.grid{grid-template-columns:1fr}}
@media(max-width:599px){main{padding:var(--space-6) var(--space-4) var(--space-12)}.controls{grid-template-columns:1fr}.controls label:first-child{grid-column:auto}}
@media(min-width:1200px){main{padding-left:var(--space-8);padding-right:var(--space-8)}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important;animation:none!important}}
@media print{body{background:var(--print-bg);color:var(--print-text)}main{max-width:none;padding:0}.skip-link,.controls,.chips,.results-toolbar,.pagination,.clear-tile,.stats,.breakdowns,.presets,.quality-panel,.overlap-wrap,.compare-tray,.no-print,.card-actions,dialog{display:none!important}.card.is-matching{display:block!important;break-inside:avoid;border-color:var(--print-muted);margin:0 0 var(--space-2)}.card:not(.is-matching){display:none!important}.grid{display:block}.grid.minimal-view .card-description,.grid.minimal-view .card-details,.grid.hide-description .card-description,.grid.hide-last-used .card-last-used{display:block!important}.group-heading{display:none!important}.group-print-heading{display:block!important;break-after:avoid;border-bottom:2px solid var(--print-text);margin:var(--space-6) 0 var(--space-2);padding-bottom:var(--space-1);font-size:var(--type-title);line-height:var(--leading-title)}.grid.hide-tags .tags{display:flex!important}.grid.hide-tags .tag,.grid.minimal-view .tag{display:inline-block!important}.table-head{display:none!important}.grid.table-view .card{display:block!important}.grid.table-view .table-cell{display:block!important}.grid.table-view .table-cell::before{content:none!important}.grid.table-view .category-cell,.grid.table-view .source-cell,.grid.table-view .evidence-cell{display:inline-block!important;margin:0 var(--space-2) var(--space-2) 0!important}.grid.hide-last-used .table-last-empty{display:block!important}}
"""

JS = r"""
const q=document.getElementById('q');
const filters=['source','status','evidence','category','flag','recency'].map(id=>document.getElementById(id));
const cards=[...document.querySelectorAll('.card')],count=document.getElementById('shown');
const pageSize=document.getElementById('page-size'),sortSelect=document.getElementById('sort');
const grid=document.getElementById('skill-list'),chips=document.getElementById('active-chips');
const emptyState=document.getElementById('empty-state'),emptyClear=document.getElementById('empty-clear');
const emptyMessage=document.getElementById('empty-message'),emptyClearSearch=document.getElementById('empty-clear-search');
const toolbarStatus=document.getElementById('toolbar-status'),commandOpen=document.getElementById('command-open');
const commandDialog=document.getElementById('command-dialog'),commandInput=document.getElementById('command-input');
const commandList=document.getElementById('command-list'),commandCount=document.getElementById('command-count');
const commandMore=document.getElementById('command-more'),commandClose=document.getElementById('command-close');
const fieldToggles=[...document.querySelectorAll('[data-field-toggle]')];
const themeButtons=[...document.querySelectorAll('[data-theme-choice]')];
const helpButton=document.getElementById('search-help'),helpDialog=document.getElementById('help-dialog');
const helpClose=document.getElementById('help-close');
const pageLabels=[...document.querySelectorAll('.page-label')];
const pageButtons=[...document.querySelectorAll('[data-page-action]')];
const pageNumberGroups=[...document.querySelectorAll('.page-numbers')];
const tiles=[...document.querySelectorAll('[data-tile-filter]')];
const breakdowns=[...document.querySelectorAll('[data-breakdown-field]')];
const presets=[...document.querySelectorAll('[data-preset]')];
const viewButtons=[...document.querySelectorAll('[data-view]')];
const tableHead=document.getElementById('table-head');
const tableCells=[...document.querySelectorAll('.table-cell')];
const groupButtons=[...document.querySelectorAll('[data-group]')];
const detailButtons=[...document.querySelectorAll('.details-button')];
const compareButtons=[...document.querySelectorAll('.compare-button')];
const qualityButtons=[...document.querySelectorAll('[data-quality]')];
const overlapButtons=[...document.querySelectorAll('[data-overlap]')];
const compareTray=document.getElementById('compare-tray');
const compareStatus=document.getElementById('compare-status');
const compareSelected=document.getElementById('compare-selected');
const compareOpen=document.getElementById('compare-open');
const compareClear=document.getElementById('compare-clear');
const compareDialog=document.getElementById('compare-dialog');
const compareClose=document.getElementById('compare-close');
const compareTableBody=document.getElementById('compare-table-body');
const compareHeadA=document.getElementById('compare-head-a');
const compareHeadB=document.getElementById('compare-head-b');
const amendmentButtons=[...document.querySelectorAll('.card .amendment-jump')];
const clearTile=document.getElementById('clear-tile');
const dialog=document.getElementById('detail-dialog');
const detailClose=document.getElementById('detail-close');
const detailAmendmentJump=document.getElementById('detail-amendment-jump');
const detailCopyName=document.getElementById('detail-copy-name');
const detailCopyStatus=document.getElementById('detail-copy-status');
const detailRelatedSummary=document.getElementById('detail-related-summary');
const detailRelatedList=document.getElementById('detail-related-list');
const detailFields={};
['title','name','description','source','status','category','evidence','prompt','learned','custom','preferred','amends','last-used','relative-age']
 .forEach(key=>{detailFields[key]=document.getElementById('detail-'+key);});
const tilePredicates={
 total:()=>true,
 proven_last_used:card=>card.dataset.evidence==='proven_last_used',
 configured_in_prompt:card=>card.dataset.evidence==='configured_in_prompt',
 unknown:card=>card.dataset.evidence==='unknown',
 custom:card=>card.dataset.custom==='true',
 learned:card=>card.dataset.learned==='true',
 retired:card=>card.dataset.status==='retired',
 amendments:card=>card.dataset.amendment==='true'};
const flagPredicates={
 '':()=>true,
 learned:card=>card.dataset.learned==='true',
 custom:card=>card.dataset.custom==='true',
 retired:card=>card.dataset.status==='retired',
 amendments:card=>card.dataset.amendment==='true',
 amendment_target_missing:card=>card.dataset.amendment==='true'&&card.dataset.amendsTargetExists!=='true',
 configured_in_prompt:card=>card.dataset.prompt==='true',
 preferred:card=>card.dataset.preferred==='true'};
const presetStates={
 custom_learned:{tile:'custom',filters:{flag:'learned'}},
 retired_configured:{tile:'retired',filters:{flag:'configured_in_prompt'}},
 installed_unknown:{tile:'total',filters:{status:'installed',evidence:'unknown'}},
 learned_unknown:{tile:'learned',filters:{evidence:'unknown'}},
 amendment_target_missing:{tile:'total',filters:{flag:'amendment_target_missing'}}};
function presetIsActive(key){
 const preset=presetStates[key];
 return Boolean(preset)&&activeTile===preset.tile&&!q.value.trim()&&
  filters.every(filter=>filter.value===(preset.filters[filter.id]||''));}
function stateFromButton(button){
 const state={tile:button.dataset.stateTile||'total',filters:{}};
 ['source','status','evidence','category','flag','recency'].forEach(id=>{
  const value=button.dataset['state'+id[0].toUpperCase()+id.slice(1)];
  if(value)state.filters[id]=value;});
 return state;}
function stateIsActive(button){
 const state=stateFromButton(button);
 return activeTile===state.tile&&!q.value.trim()&&
  filters.every(filter=>filter.value===(state.filters[filter.id]||''));}
function applyButtonState(button){
 const state=stateFromButton(button);
 q.value='';filters.forEach(f=>{f.value=state.filters[f.id]||'';});
 activeTile=state.tile;
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter===activeTile)));
 reset();}
const evidenceOrder={proven_last_used:0,configured_in_prompt:1,unknown:2};
let currentPage=1,activeTile='total',activeView='cards',activeGroup='none',activeTheme='system',lastDetailOpener=null,lastHelpOpener=null,lastCommandOpener=null,lastCompareOpener=null,highlightTimer=null,currentDetailName='',visibleCommandActions=[];
let selectedCompare=[];
function pageState(total,requested,size){
 const pages=Math.max(1,Math.ceil(total/size));
 const page=Math.min(Math.max(1,requested),pages);
 const start=total?(page-1)*size:0,end=Math.min(start+size,total);
 return {pages:pages,page:page,start:start,end:end};}
function fold(value){return value.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'');}
function compareText(a,b){return fold(a).localeCompare(fold(b));}
function compareCards(a,b){
 const byName=compareText(a.dataset.name,b.dataset.name);
 const mode=sortSelect.value;
 if(mode==='last_newest'||mode==='last_oldest'){
  const av=a.dataset.lastUsed,bv=b.dataset.lastUsed;
  if(!av&&!bv)return byName;
  if(!av)return 1;
  if(!bv)return -1;
  const order=mode==='last_newest'?bv.localeCompare(av):av.localeCompare(bv);
  return order||byName;}
 if(mode==='evidence'){
  const order=(evidenceOrder[a.dataset.evidence]??9)-(evidenceOrder[b.dataset.evidence]??9);
  return order||byName;}
 const field={title:'title',name:'name',category:'category',source:'source'}[mode]||'title';
 return compareText(a.dataset[field],b.dataset[field])||byName;}
function sortCards(){[...cards].sort(compareCards).forEach(card=>grid.appendChild(card));}
const groupFieldLabels={category:'Category',source:'Source',evidence:'Evidence',status:'Status'};
function groupValue(card){return activeGroup==='none'?'':card.dataset[activeGroup];}
function groupLabel(value){
 if(activeGroup==='evidence')return {proven_last_used:'Proven last used',
  configured_in_prompt:'Configured in prompt',unknown:'Use unknown'}[value]||value;
 if(activeGroup==='status')return value==='retired'?'Retired':'Installed';
 if(activeGroup==='source')return value?value[0].toUpperCase()+value.slice(1):value;
 return value;}
function groupedOrder(sortedMatching){
 if(activeGroup==='none')return {ordered:sortedMatching,groups:[]};
 const byValue=new Map();
 sortedMatching.forEach(card=>{
  const value=groupValue(card);
  if(!byValue.has(value))byValue.set(value,[]);
  byValue.get(value).push(card);});
 const groups=[...byValue.entries()].map(([value,items])=>({
  value:value,label:groupLabel(value),cards:items,start:0}));
 groups.sort((a,b)=>{
  if(activeGroup==='evidence'){
   const order=(evidenceOrder[a.value]??9)-(evidenceOrder[b.value]??9);
   if(order)return order;}
  else if(a.cards.length!==b.cards.length)return b.cards.length-a.cards.length;
  return compareText(a.label,b.label)||compareText(a.value,b.value);});
 const ordered=[];
 groups.forEach(group=>{group.start=ordered.length;ordered.push(...group.cards);});
 return {ordered:ordered,groups:groups};}
function makeGroupHeading(group,continued,printOnly){
 const heading=document.createElement('h3');
 heading.className=printOnly?'group-print-heading':'group-heading';
 heading.dataset.groupValue=group.value;
 if(activeView==='table')heading.setAttribute('role','row');
 heading.textContent=groupFieldLabels[activeGroup]+': '+group.label+' ('+
  group.cards.length+' matching'+(continued?', continued':'')+')';
 return heading;}
function renderGroupedOrder(matching,groups,visible,state){
 if(activeGroup==='none'||!matching.length){
  const matchingSet=new Set(matching);
  grid.replaceChildren(tableHead,...matching,...cards.filter(card=>!matchingSet.has(card)).sort(compareCards));
  return;}
 const groupByCard=new Map();
 groups.forEach(group=>group.cards.forEach(card=>groupByCard.set(card,group)));
 const seenVisible=new Set();const nodes=[tableHead];
 matching.forEach((card,index)=>{
  const group=groupByCard.get(card);
  if(index===group.start)nodes.push(makeGroupHeading(group,false,true));
  if(visible.has(card)&&!seenVisible.has(group)){
   seenVisible.add(group);
   nodes.push(makeGroupHeading(group,group.start<state.start,false));}
  nodes.push(card);});
 const matchingSet=new Set(matching);
 nodes.push(...cards.filter(card=>!matchingSet.has(card)).sort(compareCards));
 grid.replaceChildren(...nodes);}
function setGroup(key){activeGroup=key;
 groupButtons.forEach(item=>item.setAttribute('aria-pressed',String(item.dataset.group===activeGroup)));
 reset();}
function activeTileButton(){return tiles.find(tile=>tile.dataset.tileFilter===activeTile);}
function optionLabel(option){
 return option.dataset&&option.dataset.label?option.dataset.label:option.textContent.replace(/\s+\(\d+\)$/,'');}
function filterLabel(filter){
 const option=[...filter.options].find(item=>item.value===filter.value);
 return option?optionLabel(option):filter.value;}
function filterMatches(card,filter,value){
 const chosen=value===undefined?filter.value:value;
 if(!chosen)return true;
 if(filter.id==='flag')return Boolean(flagPredicates[chosen]&&flagPredicates[chosen](card));
 if(filter.id==='recency')return card.dataset.recency===chosen;
 return card.dataset[filter.id]===chosen;}
function searchTokenMatches(card,token){
 const split=token.indexOf(':');
 const field=split>0?token.slice(0,split):'';
 const value=split>0?token.slice(split+1):'';
 const plain=()=>fold(card.dataset.search||card.textContent).includes(token);
 if(!value)return plain();
 if(field==='category'){
  const category=fold(card.dataset.category);
  return category.split(/[^a-z0-9]+/).some(part=>part.includes(value))||
   category.replace(/[^a-z0-9]/g,'').includes(value.replace(/[^a-z0-9]/g,''));}
 if(field==='source')return fold(card.dataset.source)===value;
 if(field==='status')return fold(card.dataset.status)===value;
 if(field==='evidence'){
  const aliases={proven:'proven_last_used',configured:'configured_in_prompt',unknown:'unknown'};
  return card.dataset.evidence===(aliases[value]||value);}
 if(field==='name')return fold(card.dataset.name).includes(value);
 if(field==='amends')return fold(card.dataset.amends||'').includes(value);
 if(field==='is'){
  const flags={learned:card.dataset.learned==='true',custom:card.dataset.custom==='true',
   retired:card.dataset.status==='retired',amendment:card.dataset.amendment==='true',
   configured:card.dataset.prompt==='true',preferred:card.dataset.preferred==='true'};
  return value in flags?flags[value]:plain();}
 return plain();}
function matches(card,excludeId){
 const tokens=fold(q.value.trim()).split(/\s+/).filter(Boolean);
 return tilePredicates[activeTile](card)&&
  tokens.every(token=>searchTokenMatches(card,token))&&
  filters.every(filter=>filter.id===excludeId||filterMatches(card,filter));}
function updateFacetCounts(){
 filters.forEach(filter=>{
  [...filter.options].forEach(option=>{
   const n=cards.filter(card=>matches(card,filter.id)&&filterMatches(card,filter,option.value)).length;
   option.textContent=optionLabel(option)+' ('+n+')';});});}
function makeChip(label,action,focusTarget){
 const chip=document.createElement('button');
 chip.type='button';chip.className='chip';chip.textContent=label+' \u00d7';
 chip.setAttribute('aria-label','Remove '+label+' filter');
 chip.addEventListener('click',()=>{action();if(focusTarget)focusTarget.focus();});
 return chip;}
function renderChips(){
 const items=[];
 if(activeTile!=='total'){
  const tile=activeTileButton();
  items.push(makeChip('Tile: '+tile.dataset.tileLabel,
   ()=>setTileOnly('total'),tiles.find(item=>item.dataset.tileFilter==='total')));}
 if(q.value.trim())items.push(makeChip('Search: '+q.value.trim(),
  ()=>{q.value='';reset();},q));
 filters.forEach(filter=>{
  if(filter.value)items.push(makeChip(filter.dataset.label+': '+filterLabel(filter),
   ()=>{filter.value='';reset();},filter));});
 if(items.length){
  const clear=document.createElement('button');
  clear.type='button';clear.className='chip clear-all';clear.textContent='Clear all filters';
  clear.setAttribute('aria-label','Clear all filters');
  clear.addEventListener('click',()=>clearAll(true));items.push(clear);}
 chips.replaceChildren(...items);}
function clearAll(focusSearch){
 activeTile='total';q.value='';filters.forEach(f=>{f.value='';});
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter==='total')));
 reset();
 if(focusSearch)q.focus();}
function apply(){
 const sortedMatching=cards.filter(card=>matches(card,''));
 sortedMatching.sort(compareCards);
 const grouped=groupedOrder(sortedMatching);
 const matching=grouped.ordered;
 const size=pageSize.value==='all'?Math.max(1,matching.length):Number(pageSize.value);
 const state=pageState(matching.length,currentPage,size);currentPage=state.page;
 const visible=new Set(matching.slice(state.start,state.end));
 const matchingSet=new Set(matching);
 tableHead.hidden=matching.length===0;
 renderGroupedOrder(matching,grouped.groups,visible,state);
 cards.forEach(card=>{
  card.hidden=!visible.has(card);
  card.classList.toggle('is-matching',matchingSet.has(card));
  card.classList.toggle('is-page-hidden',matchingSet.has(card)&&!visible.has(card));});
 const tile=activeTileButton();
 const sortLabel=sortSelect.options[sortSelect.selectedIndex].textContent;
 const activePreset=presets.find(button=>presetIsActive(button.dataset.preset));
 const presetPrefix=activePreset?'Preset: '+activePreset.dataset.presetLabel+' ('+activePreset.dataset.presetCount+'). ':'';
 const groupPrefix=activeGroup==='none'?'':'Grouped by '+groupFieldLabels[activeGroup]+'. ';
 const prefix=presetPrefix+tile.dataset.tileLabel+' ('+tile.dataset.tileCount+'). Sorted by '+sortLabel+'. '+groupPrefix;
 count.textContent=prefix+(matching.length?
  'Showing '+(state.start+1)+' to '+state.end+' of '+matching.length+' matching skills ('+cards.length+' total)':
  'No skills match the current search and filters ('+cards.length+' total)');
 toolbarStatus.textContent=count.textContent;
 emptyState.hidden=matching.length!==0;
 if(matching.length===0){
  const causes=[];
  const activePresetForEmpty=presets.find(button=>presetIsActive(button.dataset.preset));
  if(activePresetForEmpty)causes.push('Preset: '+activePresetForEmpty.dataset.presetLabel);
  else if(activeTile!=='total')causes.push('Tile: '+tile.dataset.tileLabel);
  if(q.value.trim())causes.push('Search: '+q.value.trim());
  filters.forEach(filter=>{if(filter.value)causes.push(filter.dataset.label+': '+filterLabel(filter));});
  emptyMessage.textContent=causes.length?
   'No skills match. Active cause: '+causes.join('; ')+'.':
   'No skills are in this snapshot.';
  emptyClearSearch.hidden=!q.value.trim();}
 clearTile.hidden=activeTile==='total';
 clearTile.textContent='Clear '+tile.dataset.tileLabel+' filter';
 breakdowns.forEach(button=>{
  const filter=filters.find(item=>item.id===button.dataset.breakdownField);
  button.setAttribute('aria-pressed',String(Boolean(filter)&&filter.value===button.dataset.breakdownValue));});
 presets.forEach(button=>button.setAttribute('aria-pressed',String(presetIsActive(button.dataset.preset))));
 qualityButtons.forEach(button=>button.setAttribute('aria-pressed',String(stateIsActive(button))));
 overlapButtons.forEach(button=>button.setAttribute('aria-pressed',String(stateIsActive(button))));
 updateFacetCounts();
 renderChips();
 pageLabels.forEach(label=>{label.textContent='Page '+state.page+' of '+state.pages;});
 pageNumberGroups.forEach(group=>{
  const start=Math.max(1,Math.min(state.page-3,state.pages-6));
  const end=Math.min(state.pages,start+6);const buttons=[];
  for(let page=start;page<=end;page++){
   const button=document.createElement('button');button.type='button';
   button.textContent=String(page);button.dataset.pageNumber=String(page);
   button.setAttribute('aria-label','Page '+page+' of skills');
   if(page===state.page)button.setAttribute('aria-current','page');
   button.addEventListener('click',()=>{currentPage=page;apply();});
   buttons.push(button);}
  group.replaceChildren(...buttons);});
 pageButtons.forEach(button=>{
  const action=button.dataset.pageAction;
  button.disabled=(action==='first'||action==='previous')?state.page<=1:state.page>=state.pages;});}
function reset(){currentPage=1;apply();}
function setTileOnly(key){
 activeTile=key;
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter===key)));
 reset();}
function setTile(key){q.value='';filters.forEach(f=>{f.value='';});setTileOnly(key);}
function dialogIsOpen(){return Boolean(dialog&&(dialog.open||dialog.hasAttribute&&dialog.hasAttribute('open')));}
function closeDetails(returnFocus){
 if(!dialogIsOpen())return;
 if(typeof dialog.close==='function'&&dialog.open)dialog.close();
 else{dialog.removeAttribute('open');dialog.open=false;dialog.hidden=true;}
 if(returnFocus!==false&&lastDetailOpener)lastDetailOpener.focus();}
function helpIsOpen(){return Boolean(helpDialog&&(helpDialog.open||helpDialog.hasAttribute&&helpDialog.hasAttribute('open')));}
function closeHelp(returnFocus){
 if(!helpIsOpen())return;
 if(typeof helpDialog.close==='function'&&helpDialog.open)helpDialog.close();
 else{helpDialog.removeAttribute('open');helpDialog.open=false;helpDialog.hidden=true;}
 if(returnFocus!==false&&lastHelpOpener)lastHelpOpener.focus();}
function openHelp(opener){
 lastHelpOpener=opener||helpButton;helpDialog.hidden=false;
 if(typeof helpDialog.showModal==='function'&&!helpDialog.open)helpDialog.showModal();
 else{helpDialog.setAttribute('open','');helpDialog.open=true;}
 helpClose.focus();}
function openDetails(card,opener){
 lastDetailOpener=opener;currentDetailName=card.dataset.name;detailCopyStatus.textContent='';
 const evidenceLabels={proven_last_used:'Proven last used',
  configured_in_prompt:'Configured in prompt (not proof of use)',unknown:'Use unknown'};
 detailFields.title.textContent=card.dataset.title;
 detailFields.name.textContent=card.dataset.name;
 detailFields.description.textContent=card.dataset.description;
 detailFields.source.textContent=card.dataset.source;
 detailFields.status.textContent=card.dataset.status==='retired'?'Retired':'Installed';
 detailFields.category.textContent=card.dataset.category;
 detailFields.evidence.textContent=evidenceLabels[card.dataset.evidence]||card.dataset.evidence;
 detailFields.prompt.textContent=card.dataset.prompt==='true'?'Yes':'No';
 detailFields.learned.textContent=card.dataset.learned==='true'?'Yes':'No';
 detailFields.custom.textContent=card.dataset.custom==='true'?'Yes':'No';
 detailFields.preferred.textContent=card.dataset.preferred==='unknown'?
  'Not recorded in supplied data':(card.dataset.preferred==='true'?'Yes':'No');
 detailFields['last-used'].textContent=card.dataset.lastUsed||'No proven timestamp';
 detailFields['relative-age'].textContent=card.dataset.relativeAge||'No proven timestamp';
 if(card.dataset.amends&&card.dataset.amendsTargetExists==='true'){
  detailFields.amends.textContent=card.dataset.amends;
  detailAmendmentJump.hidden=false;
  detailAmendmentJump.dataset.target=card.dataset.amends;
  detailAmendmentJump.textContent='Jump to '+card.dataset.amends;}
 else{
  detailFields.amends.textContent=card.dataset.amends?
   card.dataset.amends+' (target not in inventory)':'None';
  detailAmendmentJump.hidden=true;
  detailAmendmentJump.dataset.target='';}
 const related=cards.filter(other=>other!==card&&
  other.dataset.category===card.dataset.category).sort(compareCards);
 detailRelatedSummary.textContent=related.length+' other skill'+
  (related.length===1?'':'s')+' in category '+card.dataset.category+
  '. Category match only.';
 const relatedButtons=related.map(other=>{
  const button=document.createElement('button');
  button.type='button';button.className='related-button';
  button.dataset.name=other.dataset.name;
  button.textContent=other.dataset.title+' ('+other.dataset.name+')';
  button.setAttribute('aria-label','Jump to same category skill '+
   other.dataset.title+' ('+other.dataset.name+')');
  button.addEventListener('click',()=>jumpToSkill(other.dataset.name));
  return button;});
 if(relatedButtons.length)detailRelatedList.replaceChildren(...relatedButtons);
 else{
  const empty=document.createElement('p');
  empty.className='muted';empty.textContent='No other skills in this category.';
  detailRelatedList.replaceChildren(empty);}
 dialog.hidden=false;
 if(typeof dialog.showModal==='function'&&!dialog.open)dialog.showModal();
 else{dialog.setAttribute('open','');dialog.open=true;}
 detailClose.focus();}
function jumpToSkill(name){
 const target=cards.find(card=>card.dataset.name===name);
 if(!target)return;
 closeDetails(false);
 activeTile='total';q.value='';filters.forEach(f=>{f.value='';});
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter==='total')));
 const ordered=groupedOrder([...cards].sort(compareCards)).ordered;
 const size=pageSize.value==='all'?Math.max(1,ordered.length):Number(pageSize.value);
 currentPage=Math.floor(ordered.indexOf(target)/size)+1;
 apply();
 cards.forEach(card=>card.classList.toggle('is-highlight',card===target));
 if(highlightTimer)clearTimeout(highlightTimer);
 highlightTimer=setTimeout(()=>target.classList.toggle('is-highlight',false),2000);
 target.focus();}

function compareCard(name){return cards.find(card=>card.dataset.name===name);}
function renderCompare(message){
 compareButtons.forEach(button=>{
  const selected=selectedCompare.includes(button.dataset.name);
  button.setAttribute('aria-pressed',String(selected));
  button.textContent=selected?'Selected for compare':'Compare';
  const card=compareCard(button.dataset.name);
  button.setAttribute('aria-label',(selected?'Remove from compare: ':'Add to compare: ')+
   (card?card.dataset.title:button.dataset.name));});
 compareTray.hidden=selectedCompare.length===0;
 const names=selectedCompare.map(name=>{
  const card=compareCard(name);return card?card.dataset.title+' ('+name+')':name;});
 compareStatus.textContent=message||(selectedCompare.length===2?
  'Two skills selected for compare.':selectedCompare.length===1?
  'One skill selected. Select one more to compare.':'No skills selected for compare.');
 const items=[];
 selectedCompare.forEach((name,index)=>{
  const item=document.createElement('span');item.textContent=names[index]+' ';
  const remove=document.createElement('button');remove.type='button';
  remove.className='compare-remove';remove.textContent='Remove';
  remove.dataset.name=name;
  remove.setAttribute('aria-label','Remove '+names[index]+' from compare');
  remove.addEventListener('click',()=>toggleCompare(name,remove));
  item.appendChild(remove);items.push(item);});
 compareSelected.replaceChildren(...items);
 compareOpen.disabled=selectedCompare.length!==2;}
function toggleCompare(name,opener){
 const index=selectedCompare.indexOf(name);
 if(index>=0){
  selectedCompare.splice(index,1);renderCompare();
  if(opener&&opener.className==='compare-remove'){
   if(selectedCompare.length)compareClear.focus();
   else{const button=compareButtons.find(item=>item.dataset.name===name);
    if(button)button.focus();}}
  return;}
 if(selectedCompare.length>=2){
  renderCompare('Compare holds two skills. Remove one before adding another.');
  return;}
 selectedCompare.push(name);renderCompare();}
function clearCompare(focusTarget){
 selectedCompare=[];renderCompare();
 if(focusTarget&&focusTarget.focus)focusTarget.focus();}
function compareValue(card,field){
 const evidenceLabels={proven_last_used:'Proven last used',
  configured_in_prompt:'Configured in prompt (not proof of use)',unknown:'Use unknown'};
 if(field==='title')return card.dataset.title;
 if(field==='name')return card.dataset.name;
 if(field==='category')return card.dataset.category;
 if(field==='source')return card.dataset.source;
 if(field==='status')return card.dataset.status==='retired'?'Retired':'Installed';
 if(field==='evidence')return evidenceLabels[card.dataset.evidence]||card.dataset.evidence;
 if(field==='prompt')return card.dataset.prompt==='true'?'Yes':'No';
 if(field==='learned')return card.dataset.learned==='true'?'Yes':'No';
 if(field==='custom')return card.dataset.custom==='true'?'Yes':'No';
 if(field==='preferred')return card.dataset.preferred==='unknown'?
  'Not recorded in supplied data':(card.dataset.preferred==='true'?'Yes':'No');
 if(field==='amends')return card.dataset.amends?
  card.dataset.amends+(card.dataset.amendsTargetExists==='true'?'':' (target not in inventory)'):'None';
 if(field==='lastUsed')return card.dataset.lastUsed||'No proven timestamp';
 return '';}
function compareIsOpen(){return Boolean(compareDialog&&(compareDialog.open||compareDialog.hasAttribute&&compareDialog.hasAttribute('open')));}
function closeCompare(returnFocus){
 if(!compareIsOpen())return;
 if(typeof compareDialog.close==='function'&&compareDialog.open)compareDialog.close();
 else{compareDialog.removeAttribute('open');compareDialog.open=false;compareDialog.hidden=true;}
 if(returnFocus!==false&&lastCompareOpener)lastCompareOpener.focus();}
function openCompare(opener){
 if(selectedCompare.length!==2)return;
 const pair=selectedCompare.map(compareCard);
 if(pair.some(card=>!card))return;
 lastCompareOpener=opener&&opener.focus?opener:compareOpen;
 compareHeadA.textContent=pair[0].dataset.title;
 compareHeadB.textContent=pair[1].dataset.title;
 const fields=[['Title','title'],['Skill name','name'],['Category','category'],
  ['Source','source'],['Status','status'],['Evidence','evidence'],
  ['Configured in prompt','prompt'],['Learned','learned'],['Custom','custom'],
  ['Preferred','preferred'],['Amends','amends'],['Last used (UTC)','lastUsed']];
 const rows=fields.map(([label,field])=>{
  const row=document.createElement('tr');
  const head=document.createElement('th');head.textContent=label;
  head.setAttribute('scope','row');
  const first=document.createElement('td');first.textContent=compareValue(pair[0],field);
  const second=document.createElement('td');second.textContent=compareValue(pair[1],field);
  row.replaceChildren(head,first,second);return row;});
 compareTableBody.replaceChildren(...rows);
 compareDialog.hidden=false;
 if(typeof compareDialog.showModal==='function'&&!compareDialog.open)compareDialog.showModal();
 else{compareDialog.setAttribute('open','');compareDialog.open=true;}
 compareClose.focus();}
function setView(key){activeView=key;
 grid.classList.toggle('list-view',activeView==='list');
 grid.classList.toggle('minimal-view',activeView==='minimal');
 grid.classList.toggle('table-view',activeView==='table');
 grid.setAttribute('role',activeView==='table'?'table':'list');
 cards.forEach(card=>card.setAttribute('role',activeView==='table'?'row':'listitem'));
 tableCells.forEach(cell=>cell.setAttribute('role',activeView==='table'?'cell':'presentation'));
 viewButtons.forEach(item=>item.setAttribute('aria-pressed',String(item.dataset.view===activeView)));
 apply();}
function setTheme(key){activeTheme=key;
 document.documentElement.dataset.theme=activeTheme;
 document.documentElement.setAttribute('data-theme',activeTheme);
 themeButtons.forEach(item=>item.setAttribute('aria-pressed',String(item.dataset.themeChoice===activeTheme)));}
function applyPreset(key){const preset=presetStates[key];if(!preset)return;
 q.value='';filters.forEach(f=>{f.value=preset.filters[f.id]||'';});
 activeTile=preset.tile;
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter===activeTile)));
 reset();}
function commandIsOpen(){return Boolean(commandDialog&&(commandDialog.open||commandDialog.hasAttribute&&commandDialog.hasAttribute('open')));}
function closeCommand(returnFocus){
 if(!commandIsOpen())return;
 if(typeof commandDialog.close==='function'&&commandDialog.open)commandDialog.close();
 else{commandDialog.removeAttribute('open');commandDialog.open=false;commandDialog.hidden=true;}
 if(returnFocus!==false&&lastCommandOpener)lastCommandOpener.focus();}
function commandActions(){
 const actions=[];
 tiles.forEach(tile=>actions.push({label:'Show tile: '+tile.dataset.tileLabel+' ('+tile.dataset.tileCount+')',
  keywords:'tile preset filter '+tile.dataset.tileLabel,
  run:()=>{setTile(tile.dataset.tileFilter);tile.focus();}}));
 presets.forEach(button=>actions.push({label:'Show preset: '+button.dataset.presetLabel+' ('+button.dataset.presetCount+')',
  keywords:'insight preset filter '+button.dataset.presetLabel,
  run:()=>{applyPreset(button.dataset.preset);button.focus();}}));
 actions.push({label:'Clear all filters',keywords:'clear reset filters search',
  run:()=>clearAll(true)});
 if(selectedCompare.length===2)actions.push({label:'Open compare',keywords:'compare two skills',
  run:()=>openCompare(commandOpen)});
 if(selectedCompare.length)actions.push({label:'Clear compare',keywords:'clear compare selection',
  run:()=>clearCompare(commandOpen)});
 [['cards','Cards'],['list','Compact'],['minimal','Minimal'],['table','Table']].forEach(([key,label])=>
  actions.push({label:'Set density: '+label,keywords:'density view '+label,
   run:()=>{setView(key);viewButtons.find(item=>item.dataset.view===key).focus();}}));
 [['system','System'],['light','Light'],['dark','Dark']].forEach(([key,label])=>
  actions.push({label:'Set theme: '+label,keywords:'theme appearance '+label,
   run:()=>{setTheme(key);themeButtons.find(item=>item.dataset.themeChoice===key).focus();}}));
 [['none','None'],['category','Category'],['source','Source'],['evidence','Evidence'],['status','Status']]
  .forEach(([key,label])=>actions.push({label:'Group by: '+label,
   keywords:'group grouping '+label,
   run:()=>{setGroup(key);groupButtons.find(item=>item.dataset.group===key).focus();}}));
 actions.push({label:'Open search help and shortcuts',keywords:'help shortcuts keyboard search',
  run:()=>openHelp(commandOpen)});
 [['overview','Overview'],['breakdowns','Breakdowns'],['presets','Presets'],['data-quality','Data quality'],['overlap','Overlap matrix'],['skills','Skills']]
  .forEach(([id,label])=>actions.push({label:'Go to section: '+label,
   keywords:'section jump '+label,
   run:()=>{const section=document.getElementById(id);
    if(section){if(section.scrollIntoView)section.scrollIntoView();section.focus();}}}));
 cards.forEach(card=>actions.push({
  label:'Jump to skill: '+card.dataset.title+' ('+card.dataset.name+')',
  keywords:'skill jump '+card.dataset.title+' '+card.dataset.name,
  run:()=>jumpToSkill(card.dataset.name)}));
 return actions;}
function renderCommandActions(){
 const tokens=fold(commandInput.value.trim()).split(/\s+/).filter(Boolean);
 const matching=commandActions().filter(action=>{
  const text=fold(action.label+' '+action.keywords);
  return tokens.every(token=>text.includes(token));});
 visibleCommandActions=matching.slice(0,12);
 const buttons=visibleCommandActions.map(action=>{
  const button=document.createElement('button');
  button.type='button';button.className='command-action';button.textContent=action.label;
  button.dataset.actionLabel=action.label;
  button.addEventListener('click',()=>runCommandAction(action));
  return button;});
 commandList.replaceChildren(...buttons);
 commandCount.textContent=matching.length+' matching actions. Showing '+visibleCommandActions.length+'.';
 const more=matching.length-visibleCommandActions.length;
 commandMore.hidden=more===0;
 commandMore.textContent=more?more+' more actions. Keep typing to narrow.':'';}
function runCommandAction(action){closeCommand(false);action.run();}
function openCommand(opener){
 lastCommandOpener=opener&&opener.focus?opener:commandOpen;
 commandInput.value='';renderCommandActions();commandDialog.hidden=false;
 if(typeof commandDialog.showModal==='function'&&!commandDialog.open)commandDialog.showModal();
 else{commandDialog.setAttribute('open','');commandDialog.open=true;}
 commandInput.focus();}
q.addEventListener('input',reset);filters.forEach(f=>f.addEventListener('change',reset));
pageSize.addEventListener('change',reset);sortSelect.addEventListener('change',reset);
tiles.forEach(tile=>tile.addEventListener('click',()=>{
 const key=tile.dataset.tileFilter;
 setTile(key===activeTile&&key!=='total'?'total':key);}));
breakdowns.forEach(button=>button.addEventListener('click',()=>{
 q.value='';filters.forEach(f=>{f.value=f.id===button.dataset.breakdownField?button.dataset.breakdownValue:'';});
 activeTile='total';
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter==='total')));
 reset();}));
presets.forEach(button=>button.addEventListener('click',()=>applyPreset(button.dataset.preset)));
qualityButtons.forEach(button=>button.addEventListener('click',()=>applyButtonState(button)));
overlapButtons.forEach(button=>button.addEventListener('click',()=>applyButtonState(button)));
compareButtons.forEach(button=>button.addEventListener('click',()=>toggleCompare(button.dataset.name,button)));
compareOpen.addEventListener('click',()=>openCompare(compareOpen));
compareClear.addEventListener('click',()=>clearCompare(compareOpen));
compareClose.addEventListener('click',()=>closeCompare(true));
if(compareDialog.addEventListener)compareDialog.addEventListener('close',()=>{
 if(lastCompareOpener&&document.activeElement!==lastCompareOpener)lastCompareOpener.focus();});
viewButtons.forEach(button=>button.addEventListener('click',()=>setView(button.dataset.view)));
groupButtons.forEach(button=>button.addEventListener('click',()=>setGroup(button.dataset.group)));
themeButtons.forEach(button=>button.addEventListener('click',()=>setTheme(button.dataset.themeChoice)));
commandOpen.addEventListener('click',()=>openCommand(commandOpen));
commandClose.addEventListener('click',()=>closeCommand(true));
commandInput.addEventListener('input',renderCommandActions);
commandInput.addEventListener('keydown',event=>{
 if(event.key==='Enter'&&visibleCommandActions.length){
  event.preventDefault();runCommandAction(visibleCommandActions[0]);}});
if(commandDialog.addEventListener)commandDialog.addEventListener('close',()=>{
 if(lastCommandOpener&&document.activeElement!==lastCommandOpener)lastCommandOpener.focus();});
fieldToggles.forEach(toggle=>toggle.addEventListener('change',()=>{
 grid.classList.toggle('hide-'+toggle.dataset.fieldToggle,!toggle.checked);}));
helpButton.addEventListener('click',()=>openHelp(helpButton));
helpClose.addEventListener('click',()=>closeHelp(true));
if(helpDialog.addEventListener)helpDialog.addEventListener('close',()=>{
 if(lastHelpOpener&&document.activeElement!==lastHelpOpener)lastHelpOpener.focus();});
detailButtons.forEach(button=>button.addEventListener('click',()=>{
 const card=cards.find(item=>item.dataset.name===button.dataset.name);
 if(card)openDetails(card,button);}));
amendmentButtons.forEach(button=>button.addEventListener('click',()=>{
 if(button.dataset.target)jumpToSkill(button.dataset.target);}));
detailCopyName.addEventListener('click',async()=>{
 try{
  if(!navigator.clipboard||typeof navigator.clipboard.writeText!=='function')throw new Error('unavailable');
  await navigator.clipboard.writeText(currentDetailName);
  detailCopyStatus.textContent='Copied skill name: '+currentDetailName;}
 catch(error){detailCopyStatus.textContent='Copy failed. Skill name: '+currentDetailName;}});
detailClose.addEventListener('click',()=>closeDetails(true));
detailAmendmentJump.addEventListener('click',()=>{
 if(detailAmendmentJump.dataset.target)jumpToSkill(detailAmendmentJump.dataset.target);});
if(dialog.addEventListener)dialog.addEventListener('close',()=>{
 if(lastDetailOpener&&document.activeElement!==lastDetailOpener)lastDetailOpener.focus();});
clearTile.addEventListener('click',()=>{setTile('total');
 tiles.find(tile=>tile.dataset.tileFilter==='total').focus();});
emptyClear.addEventListener('click',()=>clearAll(true));
emptyClearSearch.addEventListener('click',()=>{q.value='';reset();q.focus();});
pageButtons.forEach(button=>button.addEventListener('click',()=>{
 const action=button.dataset.pageAction;
 if(action==='first')currentPage=1;
 else if(action==='last')currentPage=Number.MAX_SAFE_INTEGER;
 else currentPage+=action==='previous'?-1:1;
 apply();}));
document.addEventListener('keydown',event=>{
 if((event.ctrlKey!==event.metaKey)&&!event.altKey&&
    event.key&&event.key.toLowerCase()==='k'){
  event.preventDefault();
  if(commandIsOpen())closeCommand(true);
  else if(!helpIsOpen()&&!dialogIsOpen()&&!compareIsOpen())
   openCommand(document.activeElement&&document.activeElement.focus?document.activeElement:commandOpen);
  return;}
 if(event.key==='Escape'&&commandIsOpen()){
  event.preventDefault();closeCommand(true);return;}
 if(event.key==='Escape'&&helpIsOpen()){
  event.preventDefault();closeHelp(true);return;}
 if(event.key==='Escape'&&dialogIsOpen()){
  event.preventDefault();closeDetails(true);return;}
 if(event.key==='Escape'&&compareIsOpen()){
  event.preventDefault();closeCompare(true);return;}
 if(event.ctrlKey||event.metaKey||event.altKey)return;
 const target=event.target||document.activeElement;
 const tag=target&&target.tagName?target.tagName.toLowerCase():'';
 const typing=tag==='input'||tag==='select'||tag==='textarea'||Boolean(target&&target.isContentEditable);
 if(event.key==='?'&&!typing){event.preventDefault();openHelp(document.activeElement&&document.activeElement.focus?document.activeElement:helpButton);}
 else if(event.key==='/'&&!typing){event.preventDefault();q.focus();}
 else if((event.key==='n'||event.key==='N')&&!typing){currentPage+=1;apply();}
 else if((event.key==='p'||event.key==='P')&&!typing){currentPage-=1;apply();}
 else if(event.key==='Escape'){
  if(q.value){q.value='';reset();}
  else if(activeTile!=='total'||filters.some(f=>f.value))clearAll(false);}});
renderCompare();
apply();


"""


def _csp_hash(text: str) -> str:
    digest = hashlib.sha256(text.encode()).digest()
    return "'sha256-" + base64.b64encode(digest).decode() + "'"


def _options(values: Iterable[str], labels: dict[str, str] | None = None,
             all_label: str = "All") -> str:
    labels = labels or {}
    def option(value: str, label: str) -> str:
        return (f'<option value="{html.escape(value, quote=True)}" '
                f'data-label="{html.escape(label, quote=True)}">'
                f'{html.escape(label)}</option>')
    return option("", all_label) + "".join(
        option(v, labels.get(v, v))
        for v in sorted(set(values), key=str.lower)
    )


def _fixed_options(options: list[tuple[str, str]]) -> str:
    return "".join(
        f'<option value="{html.escape(value, quote=True)}" '
        f'data-label="{html.escape(label, quote=True)}">{html.escape(label)}</option>'
        for value, label in options
    )


def _recency_bucket(generated_utc: str, last_used_utc: str | None) -> str:
    """Bucket timestamp age at snapshot time. This is not activity data."""
    if not last_used_utc:
        return "none"
    try:
        generated = dt.datetime.fromisoformat(generated_utc.replace("Z", "+00:00"))
        used = dt.datetime.fromisoformat(last_used_utc.replace("Z", "+00:00"))
    except ValueError:
        return "none"
    seconds = (generated - used).total_seconds()
    if seconds < 0:
        return "future"
    if seconds <= 30 * 86400:
        return "within_30"
    if seconds <= 90 * 86400:
        return "days_31_90"
    if seconds <= 180 * 86400:
        return "days_91_180"
    return "over_180"


def _relative_age(generated_utc: str, last_used_utc: str | None) -> str:
    """Describe age at snapshot time, never at the reader's current time."""
    if not last_used_utc:
        return ""
    try:
        generated = dt.datetime.fromisoformat(generated_utc.replace("Z", "+00:00"))
        used = dt.datetime.fromisoformat(last_used_utc.replace("Z", "+00:00"))
    except ValueError:
        return ""
    seconds = int((generated - used).total_seconds())
    if seconds < 0:
        return "after snapshot generation"
    if seconds < 3600:
        amount, unit = max(1, seconds // 60), "minute"
    elif seconds < 86400:
        amount, unit = seconds // 3600, "hour"
    elif seconds < 86400 * 30:
        amount, unit = seconds // 86400, "day"
    elif seconds < 86400 * 365:
        amount, unit = seconds // (86400 * 30), "month"
    else:
        amount, unit = seconds // (86400 * 365), "year"
    return f"{amount} {unit}{'s' if amount != 1 else ''} before snapshot"


def render_html(data: dict[str, Any]) -> str:
    skills, totals = data["skills"], data["totals"]
    skill_names = {s["name"] for s in skills}
    preferred_known = bool(totals.get("preferred_known")) or any(
        s["preferred"] is not None for s in skills)
    e = lambda v: html.escape(str(v), quote=True)  # noqa: E731 - local escaper
    stats = [
        ("total", "Total skills", totals["skills"]),
        ("proven_last_used", "Proven last used",
         totals["by_use_evidence"].get("proven_last_used", 0)),
        ("configured_in_prompt", "Configured, use unproven",
         totals["by_use_evidence"].get("configured_in_prompt", 0)),
        ("unknown", "Use unknown", totals["by_use_evidence"].get("unknown", 0)),
        ("custom", "Custom", totals["custom"]),
        ("learned", "Learned", totals["learned"]),
        ("retired", "Retired", totals["by_status"].get("retired", 0)),
        ("amendments", "Amendments", totals["amendments"]),
    ]
    stat_html = "".join(
        f'<button type="button" class="stat" data-tile-filter="{e(key)}" '
        f'data-tile-label="{e(label)}" data-tile-count="{e(n)}" '
        f'aria-pressed="{"true" if key == "total" else "false"}" '
        f'aria-label="{"Show all skills" if key == "total" else f"Filter by {label}"}, {e(n)} skills">'
        f'<strong>{e(n)}</strong><span>{e(label)}</span></button>'
        for key, label, n in stats
    )
    breakdown_groups = [
        ("category", "Category", totals["by_category"]),
        ("source", "Source", totals["by_source"]),
        ("status", "Status", totals["by_status"]),
        ("evidence", "Evidence", totals["by_use_evidence"]),
    ]
    def breakdown_percent(n: int) -> str:
        total = totals["skills"]
        return f"{(100 * n / total if total else 0):.1f}"

    breakdown_html = "".join(
        f'<section class="breakdown"><h3>{e(title)}</h3>' + "".join(
            f'<button type="button" class="breakdown-button" '
            f'data-breakdown-field="{e(field)}" data-breakdown-value="{e(value)}" '
            f'data-breakdown-count="{e(n)}" '
            f'data-breakdown-percent="{e(breakdown_percent(n))}" aria-pressed="false" '
            f'aria-label="Filter by {e(title)} {e(EVIDENCE_LABELS.get(value, value))}, '
            f'{e(n)} skills, {e(breakdown_percent(n))} percent of {e(totals["skills"])} total skills">'
            f'<span class="breakdown-name">{e(EVIDENCE_LABELS.get(value, value))}</span>'
            f'<span>{e(n)} skills ({e(breakdown_percent(n))}%)</span>'
            f'<meter min="0" max="{e(max(1, totals["skills"]))}" value="{e(n)}" '
            f'aria-label="{e(n)} of {e(totals["skills"])} skills"></meter></button>'
            for value, n in values.items()
        ) + "</section>"
        for field, title, values in breakdown_groups
    )
    preset_specs = [
        ("custom_learned", "Custom and Learned",
         lambda s: s["custom"] and s["learned"]),
        ("retired_configured", "Retired and Configured in prompt",
         lambda s: s["status"] == "retired" and s["include_in_prompt"]),
        ("installed_unknown", "Installed and Use unknown",
         lambda s: s["status"] == "installed" and s["use_evidence"] == "unknown"),
        ("learned_unknown", "Learned and Use unknown",
         lambda s: s["learned"] and s["use_evidence"] == "unknown"),
        ("amendment_target_missing", "Amendment target missing",
         lambda s: bool(s["amends"]) and s["amends"] not in skill_names),
    ]
    preset_html = "".join(
        f'<button type="button" class="preset-button" data-preset="{e(key)}" '
        f'data-preset-label="{e(label)}" data-preset-count="{e(n)}" '
        f'aria-pressed="false" aria-label="Show preset {e(label)}, {e(n)} skills">'
        f'<strong>{e(n)}</strong><span class="preset-name">{e(label)}</span></button>'
        for key, label, predicate in preset_specs
        for n in [sum(1 for s in skills if predicate(s))]
    )
    def state_attrs(tile: str = "total", **filters: str) -> str:
        attrs = [f'data-state-tile="{e(tile)}"']
        attrs.extend(
            f'data-state-{field}="{e(value)}"'
            for field, value in filters.items() if value
        )
        return " ".join(attrs)

    preferred_recorded = sum(1 for s in skills if s["preferred"] is not None)
    quality_specs = [
        ("warnings", "Collection warnings", len(data["errors"]), None,
         "Warnings are listed below. No skill filter."),
        ("amendment_target_missing", "Amendment target missing",
         sum(1 for s in skills if s["amends"] and s["amends"] not in skill_names),
         state_attrs(flag="amendment_target_missing"), "Select to list exactly these skills."),
        ("preferred_recorded" if preferred_known else "preferred_not_recorded",
         "Preferred recorded" if preferred_known else "Preferred not recorded",
         preferred_recorded if preferred_known else len(skills), None,
         "Preferred state comes only from supplied data. No skill filter."),
        ("timestamp_after_snapshot", "Timestamp after snapshot",
         sum(1 for s in skills
             if _recency_bucket(data["generated_utc"], s["last_used_utc"]) == "future"),
         state_attrs(recency="future"), "Select to list exactly these skills."),
        ("use_unknown", "Use unknown",
         sum(1 for s in skills if s["use_evidence"] == "unknown"),
         state_attrs(evidence="unknown"), "Select to list exactly these skills."),
        ("retired_configured", "Retired and Configured in prompt",
         sum(1 for s in skills
             if s["status"] == "retired" and s["include_in_prompt"]),
         state_attrs(tile="retired", flag="configured_in_prompt"),
         "Select to list exactly these skills."),
    ]
    quality_html = "".join(
        (
            f'<button type="button" class="quality-button" data-quality="{e(key)}" '
            f'data-quality-label="{e(label)}" data-quality-count="{e(n)}" {attrs} '
            f'aria-pressed="false" aria-label="Filter by {e(label)}, {e(n)} skills">'
            f'<strong>{e(n)}</strong><span class="quality-name">{e(label)}</span>'
            f'<span class="muted"> {e(note)}</span></button>'
            if attrs else
            f'<div class="quality-item" data-quality-item="{e(key)}" '
            f'data-quality-label="{e(label)}" data-quality-count="{e(n)}">'
            f'<strong>{e(n)}</strong><span>{e(label)}</span>'
            f'<span class="muted"> {e(note)}</span></div>'
        )
        for key, label, n, attrs, note in quality_specs
    )

    evidence_values = ["proven_last_used", "configured_in_prompt", "unknown"]
    source_values = sorted({s["source"] for s in skills}, key=str.lower)
    status_values = [v for v in ("installed", "retired")
                     if any(s["status"] == v for s in skills)]

    def overlap_button(key: str, label: str, n: int, attrs: str) -> str:
        return (
            f'<button type="button" class="overlap-button" data-overlap="{e(key)}" '
            f'data-overlap-label="{e(label)}" data-overlap-count="{e(n)}" {attrs} '
            f'aria-pressed="false" aria-label="Filter by {e(label)}, {e(n)} skills">{e(n)}</button>'
        )

    def matrix(title: str, columns: list[str], column_labels: dict[str, str],
               row_field: str, column_field: str) -> str:
        head = "".join(f'<th scope="col">{e(column_labels.get(v, v))}</th>'
                       for v in columns)
        rows = []
        for evidence in evidence_values:
            cells = []
            for value in columns:
                n = sum(1 for s in skills
                        if s["use_evidence"] == evidence
                        and s[column_field] == value)
                label = f"{EVIDENCE_LABELS[evidence]} and {column_labels.get(value, value)}"
                cells.append("<td>" + overlap_button(
                    f"evidence_{column_field}_{evidence}_{value}", label, n,
                    state_attrs(**{"evidence": evidence, column_field: value}),
                ) + "</td>")
            rows.append(
                f'<tr><th scope="row">{e(EVIDENCE_LABELS[evidence])}</th>'
                + "".join(cells) + "</tr>"
            )
        return (
            f'<section class="overlap-wrap" tabindex="0" aria-label="{e(title)} scroll region"><h3>{e(title)}</h3>'
            f'<table class="overlap-table"><thead><tr><th scope="col">Evidence</th>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></section>'
        )

    pair_specs = [
        ("custom_learned", "Custom and Learned",
         lambda s: s["custom"] and s["learned"],
         state_attrs(tile="custom", flag="learned")),
        ("retired_learned", "Retired and Learned",
         lambda s: s["status"] == "retired" and s["learned"],
         state_attrs(tile="retired", flag="learned")),
        ("custom_retired", "Custom and Retired",
         lambda s: s["custom"] and s["status"] == "retired",
         state_attrs(tile="custom", status="retired")),
    ]
    pair_rows = "".join(
        f'<tr><th scope="row">{e(label)}</th><td>'
        + overlap_button(key, label, sum(1 for s in skills if predicate(s)), attrs)
        + "</td></tr>"
        for key, label, predicate, attrs in pair_specs
    )
    overlap_html = (
        matrix("Evidence by source", source_values,
               {v: v[:1].upper() + v[1:] for v in source_values},
               "use_evidence", "source")
        + matrix("Evidence by status", status_values,
                 {"installed": "Installed", "retired": "Retired"},
                 "use_evidence", "status")
        + '<section class="overlap-wrap" tabindex="0" aria-label="Flag pairs scroll region"><h3>Flag pairs</h3>'
        + '<table class="overlap-table"><thead><tr><th scope="col">Intersection</th>'
        + '<th scope="col">Skills</th></tr></thead><tbody>'
        + pair_rows + "</tbody></table></section>"
    )
    cards = []
    for s in skills:
        tags = [(s["status"], "status")]
        if s["learned"]:
            tags.append(("learned", "learned"))
        if s["preferred"] is True:
            tags.append(("preferred", "preferred"))
        details = []
        age = _relative_age(data["generated_utc"], s["last_used_utc"])
        last_used_html = ""
        if s["last_used_utc"]:
            last_used_html = (
                f'<p class="muted card-last-used">Last used (UTC): '
                f'{e(s["last_used_utc"])} ({e(age)})</p>')
        else:
            last_used_html = '<p class="muted table-last-empty">No proven timestamp</p>'
        if s["amends"] and s["amends"] not in skill_names:
            details.append(f"Amends: {s['amends']} (target not in inventory)")
        elif s["amends"]:
            details.append(f"Amends: {s['amends']}")
        if s["preferred"] is None:
            details.append("Preferred: not recorded in supplied data")
        preferred_state = "unknown" if s["preferred"] is None else str(s["preferred"]).lower()
        amendment_action = ""
        if s["amends"] and s["amends"] in skill_names:
            amendment_action = (
                f'<button type="button" class="amendment-jump" '
                f'data-target="{e(s["amends"])}" '
                f'aria-label="Jump to amendment target {e(s["amends"])}">'
                f'Jump to {e(s["amends"])}</button>')
        search_text = " ".join([
            s["title"], s["name"], s["description"], s["category"], s["source"],
            s["status"], EVIDENCE_LABELS[s["use_evidence"]],
            "learned" if s["learned"] else "", "preferred" if s["preferred"] else "",
            s["amends"] or "",
        ])
        status_text = "Retired" if s["status"] == "retired" else "Installed"
        tag_html = "".join(
            f'<span class="tag tag-{e(kind)}">{e(text)}</span>'
            for text, kind in tags)
        cards.append(
            f'<article class="card" tabindex="-1" data-name="{e(s["name"])}" data-title="{e(s["title"])}" '
            f'data-description="{e(s["description"])}" '
            f'data-source="{e(s["source"])}" data-status="{e(s["status"])}" '
            f'data-evidence="{e(s["use_evidence"])}" data-category="{e(s["category"])}" '
            f'data-last-used="{e(s["last_used_utc"] or "")}" data-relative-age="{e(age)}" '
            f'data-recency="{e(_recency_bucket(data["generated_utc"], s["last_used_utc"]))}" '
            f'data-search="{e(search_text)}" data-prompt="{str(s["include_in_prompt"]).lower()}" '
            f'data-preferred="{e(preferred_state)}" data-amends="{e(s["amends"] or "")}" '
            f'data-amends-target-exists="{str(bool(s["amends"] and s["amends"] in skill_names)).lower()}" '
            f'data-custom="{str(s["custom"]).lower()}" data-learned="{str(s["learned"]).lower()}" '
            f'data-amendment="{str(bool(s["amends"])).lower()}">'
            f'<div class="table-cell skill-cell" data-label="Skill">'
            f'<div class="card-head"><h3>{e(s["title"])}</h3>'
            f'<span class="status-badge status-{e(s["status"])}">{e(status_text)}</span></div>'
            f'<code>{e(s["name"])}</code><p class="card-description">{e(s["description"])}</p>'
            f'<div class="tags">{tag_html}</div>'
            f'<p class="muted card-details">{e(" · ".join(details))}</p></div>'
            f'<div class="table-cell category-cell" data-label="Category">'
            f'<span class="tag tag-category">{e(s["category"])}</span></div>'
            f'<div class="table-cell source-cell" data-label="Source">'
            f'<span class="tag tag-source">{e(s["source"])}</span></div>'
            f'<div class="table-cell evidence-cell" data-label="Evidence">'
            f'<span class="tag tag-evidence">{e(EVIDENCE_LABELS[s["use_evidence"]])}</span></div>'
            f'<div class="table-cell last-used-cell" data-label="Last used">{last_used_html}</div>'
            f'<div class="table-cell actions-cell" data-label="Actions">'
            f'<div class="card-actions"><button type="button" class="details-button" '
            f'data-name="{e(s["name"])}" aria-label="Details for {e(s["title"])}">Details</button>'
            f'<button type="button" class="compare-button" data-name="{e(s["name"])}" '
            f'aria-pressed="false" aria-label="Add to compare: {e(s["title"])}">Compare</button>'
            f'{amendment_action}</div></div></article>'
        )
    def pagination(position: str) -> str:
        return (
            f'<nav class="pagination" aria-label="Skill list pages, {position}">'
            f'<button type="button" data-page-action="first" '
            f'aria-label="First page of skills, {position}">First</button>'
            f'<button type="button" data-page-action="previous" '
            f'aria-label="Previous page of skills, {position}">Previous</button>'
            '<span class="page-label"></span><span class="page-numbers"></span>'
            f'<button type="button" data-page-action="next" '
            f'aria-label="Next page of skills, {position}">Next</button>'
            f'<button type="button" data-page-action="last" '
            f'aria-label="Last page of skills, {position}">Last</button></nav>'
        )
    errors = ""
    if data["errors"]:
        errors = '<h2 id="warnings">Collection warnings</h2><ul>' + "".join(
            f"<li>{e(x)}</li>" for x in data["errors"]
        ) + "</ul>"
    csp = (
        f"default-src 'none'; style-src {_csp_hash(CSS)}; script-src {_csp_hash(JS)}; "
        "base-uri 'none'; form-action 'none'"
    )
    warning_html = ""
    if data["errors"]:
        warning_html = (
            f'<p><a class="warning-link" href="#warnings">'
            f'{e(len(data["errors"]))} collection warning'
            f'{"s" if len(data["errors"]) != 1 else ""}</a></p>'
        )
    flag_options = [
        ("", "All flags"), ("learned", "Learned"), ("custom", "Custom"),
        ("retired", "Retired"), ("amendments", "Amendments"),
        ("amendment_target_missing", "Amendment target missing"),
        ("configured_in_prompt", "Configured in prompt"),
    ]
    if preferred_known:
        flag_options.append(("preferred", "Preferred"))
    recency_options = [
        ("", "All timestamp ages"),
        ("within_30", "Within 30 days of snapshot"),
        ("days_31_90", "31 to 90 days before snapshot"),
        ("days_91_180", "91 to 180 days before snapshot"),
        ("over_180", "More than 180 days before snapshot"),
        ("none", "No proven timestamp"),
        ("future", "Timestamp after snapshot"),
    ]
    return f"""<!doctype html>
<html lang="en" data-theme="system"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>Muse Skills Dashboard</title><style>{CSS}</style></head><body>
<a class="skip-link" href="#skills">Skip to skills</a><main><header>
<h1>Muse Skills Dashboard</h1></header>
{warning_html}
<p class="muted">Tile counts overlap. Do not add tile counts together. Select a total to list only those skills. Select it again, select Total skills, or use Clear to show all skills. Press Control K or Command K for the command menu. Press slash to focus search. Press N or P for next or previous page. Press Escape to clear search or refinements.</p>
<section id="overview" tabindex="-1" class="stats" aria-label="Totals">{stat_html}</section>
<h2 id="breakdowns" tabindex="-1">Breakdowns</h2><p class="muted">Breakdown counts are global snapshot counts. Exact count comes first. Percent uses total skills and rounds to one decimal. Select a breakdown count to list exactly those skills.</p>
<div class="breakdowns">{breakdown_html}</div>
<h2 id="presets" tabindex="-1">Insight presets</h2><p class="muted">Each preset lists exactly the skills matching its label.</p><div class="presets">{preset_html}</div>
<h2 id="data-quality" tabindex="-1">Data quality</h2><p class="muted">Exact counts from supplied data only. Filterable counts list exactly those skills. Plain counts have no skill filter.</p><div class="quality-panel">{quality_html}</div>
<h2 id="overlap" tabindex="-1">Overlap matrix</h2><p class="muted">Each cell is an exact intersection. Select a count to list exactly those skills. Overlaps are not additive. Do not add these counts together.</p>{overlap_html}
<details><summary>How use is labelled</summary><ul>{''.join(f'<li>{e(x)}</li>' for x in data['evidence_notes'])}</ul></details>
<h2 id="skills" tabindex="-1">Skills</h2><div class="controls">
<label>Search<input id="q" type="search" autocomplete="off" aria-describedby="search-hint"></label>
<label>Source<select id="source" data-label="Source">{_options((s['source'] for s in skills), {v: v[:1].upper() + v[1:] for v in {s['source'] for s in skills}})}</select></label>
<label>Status<select id="status" data-label="Status">{_options((s['status'] for s in skills), {'installed': 'Installed', 'retired': 'Retired'})}</select></label>
<label>Evidence<select id="evidence" data-label="Evidence">{_options((s['use_evidence'] for s in skills), EVIDENCE_LABELS)}</select></label>
<label>Category<select id="category" data-label="Category">{_options(s['category'] for s in skills)}</select></label>
<label>Flag<select id="flag" data-label="Flag">{_fixed_options(flag_options)}</select></label>
<label>Timestamp age<select id="recency" data-label="Timestamp age">{_fixed_options(recency_options)}</select></label>
<label>Sort by<select id="sort"><option value="title" selected>Title</option><option value="name">Skill name</option><option value="category">Category</option><option value="source">Source</option><option value="evidence">Evidence</option><option value="last_newest">Last used, newest first</option><option value="last_oldest">Last used, oldest first</option></select></label>
<label>Skills per page<select id="page-size"><option value="12" selected>12</option><option value="24">24</option><option value="48">48</option><option value="all">All</option></select></label></div>
<p id="search-hint" class="muted">Search matches every word. Accents are optional. Qualifiers include category:travel, source:custom, status:retired, evidence:proven, evidence:configured, evidence:unknown, name:notes, amends:base, is:learned, is:custom, is:retired, is:amendment, is:configured, and is:preferred. Press slash to focus search. Timestamp age uses the snapshot time and is not activity or frequency.</p>
<div id="active-chips" class="chips" aria-label="Active filters"></div>
<div class="results-toolbar" aria-label="Results toolbar">
<nav class="section-links" aria-label="Dashboard sections"><a href="#overview">Overview</a><a href="#breakdowns">Breakdowns</a><a href="#presets">Presets</a><a href="#data-quality">Data quality</a><a href="#overlap">Overlap matrix</a><a href="#skills">Skills</a></nav>
<p id="toolbar-status" class="toolbar-status" aria-hidden="true"></p>
<button type="button" class="toolbar-button" id="command-open" aria-haspopup="dialog" aria-keyshortcuts="Control+K Meta+K">Command menu</button>
<details class="fields"><summary>Fields</summary><div class="fields-panel">
<label><input type="checkbox" data-field-toggle="description" checked> Description</label>
<label><input type="checkbox" data-field-toggle="tags" checked> Tags</label>
<label><input type="checkbox" data-field-toggle="last-used" checked> Last used</label>
<p class="muted">Details always stays visible. Field choices stay only in page memory. Print restores full fields.</p>
</div></details>
<div class="segmented" role="group" aria-label="Skill density"><span>Density:</span>
<button type="button" class="view-button" data-view="cards" aria-pressed="true">Cards</button>
<button type="button" class="view-button" data-view="list" aria-pressed="false">Compact</button>
<button type="button" class="view-button" data-view="minimal" aria-pressed="false">Minimal</button>
<button type="button" class="view-button" data-view="table" aria-pressed="false">Table</button></div>
<div class="segmented" role="group" aria-label="Group skills"><span>Group by:</span>
<button type="button" class="group-button" data-group="none" aria-pressed="true">None</button>
<button type="button" class="group-button" data-group="category" aria-pressed="false">Category</button>
<button type="button" class="group-button" data-group="source" aria-pressed="false">Source</button>
<button type="button" class="group-button" data-group="evidence" aria-pressed="false">Evidence</button>
<button type="button" class="group-button" data-group="status" aria-pressed="false">Status</button></div>
<div class="segmented" role="group" aria-label="Theme"><span>Theme:</span>
<button type="button" class="theme-button" data-theme-choice="system" aria-pressed="true">System</button>
<button type="button" class="theme-button" data-theme-choice="light" aria-pressed="false">Light</button>
<button type="button" class="theme-button" data-theme-choice="dark" aria-pressed="false">Dark</button></div>
<button type="button" class="toolbar-button" id="search-help" aria-haspopup="dialog">Search help</button></div>
<p id="shown" role="status" aria-live="polite"></p><button id="clear-tile" class="clear-tile" type="button" hidden>Clear tile filter</button>{pagination('top')}
<section id="skill-list" class="grid" role="list" aria-label="Skill list"><div id="table-head" class="table-head" role="row"><span role="columnheader">Skill</span><span role="columnheader">Category</span><span role="columnheader">Source</span><span role="columnheader">Evidence</span><span role="columnheader">Last used</span><span role="columnheader">Actions</span></div>{''.join(cards)}</section>
<div id="compare-tray" class="compare-tray" aria-label="Compare selection" hidden>
<p><strong>Compare selection.</strong> <span id="compare-status" role="status" aria-live="polite"></span> <span id="compare-selected"></span></p>
<button type="button" id="compare-open" disabled>Compare selected skills</button>
<button type="button" id="compare-clear">Clear compare</button></div>
<div id="empty-state" class="empty-state" hidden><p id="empty-message">No skills match.</p><div class="empty-actions"><button id="empty-clear-search" class="toolbar-button" type="button" hidden>Clear search</button><button id="empty-clear" class="toolbar-button" type="button">Clear all filters</button></div></div>
<dialog id="help-dialog" class="help-dialog" aria-labelledby="help-title" hidden>
<h2 id="help-title">Search help and keyboard shortcuts</h2>
<p>Search matches every word. Accents are optional. Combine plain words with qualifiers such as category:travel, source:custom, status:retired, evidence:proven, evidence:configured, evidence:unknown, name:notes, amends:base, is:learned, is:custom, is:retired, is:amendment, is:configured, and is:preferred. Unknown fields fall back to literal text.</p>
<ul><li><kbd>Control K</kbd> or <kbd>Command K</kbd> opens the command menu.</li><li><kbd>/</kbd> focuses search.</li><li><kbd>?</kbd> opens this help.</li><li><kbd>N</kbd> and <kbd>P</kbd> move to the next or previous page.</li><li><kbd>Escape</kbd> closes an open dialog first, then clears search or refinements.</li></ul>
<p><button type="button" class="dialog-close" id="help-close">Close</button></p></dialog>
<dialog id="command-dialog" aria-labelledby="command-title" hidden>
<h2 id="command-title">Command menu</h2>
<label>Find an action or skill<input id="command-input" type="search" autocomplete="off" aria-describedby="command-count"></label>
<p id="command-count" role="status" aria-live="polite"></p>
<div id="command-list" class="command-list"></div>
<p id="command-more" class="command-more" hidden></p>
<p><button type="button" class="dialog-close" id="command-close">Close</button></p></dialog>
<dialog id="detail-dialog" aria-labelledby="detail-title" hidden>
<h2 id="detail-title"></h2><dl>
<dt>Skill name</dt><dd id="detail-name"></dd>
<dt>Description</dt><dd id="detail-description"></dd>
<dt>Source</dt><dd id="detail-source"></dd>
<dt>Status</dt><dd id="detail-status"></dd>
<dt>Category</dt><dd id="detail-category"></dd>
<dt>Evidence</dt><dd id="detail-evidence"></dd>
<dt>Configured in prompt</dt><dd id="detail-prompt"></dd>
<dt>Learned</dt><dd id="detail-learned"></dd>
<dt>Custom</dt><dd id="detail-custom"></dd>
<dt>Preferred</dt><dd id="detail-preferred"></dd>
<dt>Amends</dt><dd id="detail-amends"></dd>
<dt>Last used (UTC)</dt><dd id="detail-last-used"></dd>
<dt>Age at snapshot</dt><dd id="detail-relative-age"></dd></dl>
<section aria-labelledby="detail-related-title"><h3 id="detail-related-title">Other skills in same category</h3>
<p id="detail-related-summary" class="muted"></p><div id="detail-related-list" class="related-list"></div></section>
<p><button type="button" class="copy-name" id="detail-copy-name">Copy skill name</button> <button type="button" class="amendment-jump" id="detail-amendment-jump" hidden></button> <button type="button" class="dialog-close" id="detail-close">Close</button></p><p id="detail-copy-status" role="status" aria-live="polite"></p></dialog>
<dialog id="compare-dialog" class="compare-dialog" aria-labelledby="compare-title" hidden>
<h2 id="compare-title">Compare skills</h2>
<p class="muted">Fields only. No score or recommendation.</p>
<table class="compare-table"><thead><tr><th scope="col">Field</th><th scope="col" id="compare-head-a"></th><th scope="col" id="compare-head-b"></th></tr></thead>
<tbody id="compare-table-body"></tbody></table>
<p><button type="button" class="dialog-close" id="compare-close">Close</button></p></dialog>
{pagination('bottom')}{errors}<footer><p class="muted">Static snapshot. No network calls. No storage.</p></footer>
</main><script>{JS}</script></body></html>
"""

def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def validate_outputs(
    json_output: Path,
    html_output: Path,
    roots: Iterable[tuple[str, Path]],
    recent_path: Path | None = None,
    preferred_path: Path | None = None,
) -> None:
    """Refuse outputs that would overwrite inputs or pollute a skill root."""
    outputs = {
        "JSON output": _resolved(json_output),
        "HTML output": _resolved(html_output),
    }
    if outputs["JSON output"] == outputs["HTML output"]:
        raise DashboardError("JSON and HTML outputs must be different files")
    inputs = {}
    if recent_path is not None:
        inputs["recent-skills input"] = _resolved(recent_path)
    if preferred_path is not None:
        inputs["preferred input"] = _resolved(preferred_path)
    for output_name, output in outputs.items():
        for input_name, input_path in inputs.items():
            if output == input_path:
                raise DashboardError(f"{output_name} must not overwrite the {input_name}")
    resolved_roots = [_resolved(root) for _label, root in roots]
    for output_name, output in outputs.items():
        for root in resolved_roots:
            if output == root or output.is_relative_to(root):
                raise DashboardError(f"{output_name} must not be inside a skill root")


def write_atomic(path: Path, text: str) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise DashboardError("refusing to write through a symlink")
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _root_arg(value: str) -> tuple[str, Path]:
    label, sep, path = value.partition("=")
    if not sep or not path:
        raise argparse.ArgumentTypeError("roots use LABEL=PATH")
    return label, Path(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", required=True, type=_root_arg,
                        metavar="LABEL=PATH",
                        help="skill root you choose; repeat as needed")
    parser.add_argument("--recent-skills", type=Path)
    parser.add_argument("--preferred", type=Path)
    parser.add_argument("--json-output", type=Path, default=Path("skills.json"))
    parser.add_argument("--html-output", type=Path, default=Path("skills-dashboard.html"))
    args = parser.parse_args(argv)
    roots = args.root
    recent_path = args.recent_skills
    try:
        validate_outputs(
            args.json_output, args.html_output, roots, recent_path, args.preferred
        )
        data = build_inventory(roots, load_recent(recent_path), load_preferred(args.preferred))
        json_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        html_text = render_html(data)
        write_atomic(args.json_output, json_text)
        write_atomic(args.html_output, html_text)
    except (DashboardError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {data['totals']['skills']} skills to {args.html_output} and {args.json_output}")
    if data["errors"]:
        print(f"Warnings: {len(data['errors'])} (see JSON output)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
