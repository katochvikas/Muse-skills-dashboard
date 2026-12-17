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


CSS = """
:root{color-scheme:light dark;--bg:#f4f6f8;--card:#fff;--text:#17202a;--muted:#52606d;--line:#ccd4dc;--accent:#075985}
@media(prefers-color-scheme:dark){:root{--bg:#111827;--card:#1f2937;--text:#f3f4f6;--muted:#c3ccd6;--line:#4b5563;--accent:#7dd3fc}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--text)}
main{max-width:1180px;margin:auto;padding:28px 18px 48px}h1{font-size:2rem;margin:0 0 6px}h2{margin-top:30px}
.muted{color:var(--muted)}.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat,.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px}.stat{width:100%;min-height:96px;border-width:2px;color:var(--text);font:inherit;text-align:left;cursor:pointer}.stat strong{display:block;font-size:1.8rem}.stat:hover{border-color:var(--accent)}.stat[aria-pressed="true"]{border-color:var(--accent);box-shadow:inset 0 0 0 2px var(--accent)}.stat[aria-pressed="true"]::after{content:"\2713 Selected";display:block;margin-top:6px;font-weight:700;color:var(--accent)}.clear-tile{padding:9px 16px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.controls{display:grid;grid-template-columns:2fr repeat(5,1fr);gap:10px;margin:20px 0}label{font-weight:650}
input,select{width:100%;padding:10px;margin-top:4px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text)}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px}
.card h3{margin:0 0 4px}.tags{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0}.tag{border:1px solid var(--line);border-radius:999px;padding:2px 9px;font-size:.85rem}
code{overflow-wrap:anywhere}table{border-collapse:collapse;width:100%;background:var(--card)}th,td{border:1px solid var(--line);padding:8px;text-align:left}
.pagination{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:16px 0}
.pagination button{padding:9px 16px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.pagination button:disabled{opacity:.45;cursor:not-allowed}
[hidden]{display:none!important}@media(max-width:760px){.controls{grid-template-columns:1fr 1fr}.grid{grid-template-columns:1fr}h1{font-size:1.6rem}}
@media(max-width:460px){.controls{grid-template-columns:1fr}}
"""

JS = """
const q=document.getElementById('q'),filters=['source','status','evidence','category'].map(id=>document.getElementById(id));
const cards=[...document.querySelectorAll('.card')],count=document.getElementById('shown');
const pageSize=document.getElementById('page-size');
const pageLabels=[...document.querySelectorAll('.page-label')];
const pageButtons=[...document.querySelectorAll('[data-page-action]')];
const tiles=[...document.querySelectorAll('[data-tile-filter]')];
const clearTile=document.getElementById('clear-tile');
const tilePredicates={
 total:()=>true,
 proven_last_used:card=>card.dataset.evidence==='proven_last_used',
 configured_in_prompt:card=>card.dataset.evidence==='configured_in_prompt',
 unknown:card=>card.dataset.evidence==='unknown',
 custom:card=>card.dataset.custom==='true',
 learned:card=>card.dataset.learned==='true',
 retired:card=>card.dataset.status==='retired',
 amendments:card=>card.dataset.amendment==='true'};
let currentPage=1,activeTile='total';
function pageState(total,requested,size){
 const pages=Math.max(1,Math.ceil(total/size));
 const page=Math.min(Math.max(1,requested),pages);
 const start=total?(page-1)*size:0,end=Math.min(start+size,total);
 return {pages:pages,page:page,start:start,end:end};}
function activeTileButton(){return tiles.find(tile=>tile.dataset.tileFilter===activeTile);}
function apply(){const needle=q.value.trim().toLowerCase();
 const matching=cards.filter(card=>tilePredicates[activeTile](card)&&
  (!needle||card.textContent.toLowerCase().includes(needle))&&
  filters.every(f=>!f.value||card.dataset[f.id]===f.value));
 const size=pageSize.value==='all'?Math.max(1,matching.length):Number(pageSize.value);
 const state=pageState(matching.length,currentPage,size);currentPage=state.page;
 const visible=new Set(matching.slice(state.start,state.end));
 cards.forEach(card=>{card.hidden=!visible.has(card);});
 const tile=activeTileButton();
 const prefix=tile.dataset.tileLabel+' ('+tile.dataset.tileCount+'). ';
 count.textContent=prefix+(matching.length?
  'Showing '+(state.start+1)+' to '+state.end+' of '+matching.length+' matching skills ('+cards.length+' total)':
  'No skills match the current search and filters ('+cards.length+' total)');
 clearTile.hidden=activeTile==='total';
 clearTile.textContent='Clear '+tile.dataset.tileLabel+' filter';
 pageLabels.forEach(label=>{label.textContent='Page '+state.page+' of '+state.pages;});
 pageButtons.forEach(button=>{button.disabled=button.dataset.pageAction==='previous'?state.page<=1:state.page>=state.pages;});}
function reset(){currentPage=1;apply();}
function setTile(key){activeTile=key;q.value='';filters.forEach(f=>{f.value='';});
 tiles.forEach(tile=>{tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter===key));});
 reset();}
q.addEventListener('input',reset);filters.forEach(f=>f.addEventListener('change',reset));
pageSize.addEventListener('change',reset);
tiles.forEach(tile=>tile.addEventListener('click',()=>{
 const key=tile.dataset.tileFilter;
 setTile(key===activeTile&&key!=='total'?'total':key);}));
clearTile.addEventListener('click',()=>{setTile('total');
 tiles.find(tile=>tile.dataset.tileFilter==='total').focus();});
pageButtons.forEach(button=>button.addEventListener('click',()=>{
 currentPage+=button.dataset.pageAction==='previous'?-1:1;apply();}));
apply();

"""


def _csp_hash(text: str) -> str:
    digest = hashlib.sha256(text.encode()).digest()
    return "'sha256-" + base64.b64encode(digest).decode() + "'"


def _options(values: Iterable[str]) -> str:
    return '<option value="">All</option>' + "".join(
        f'<option value="{html.escape(v, quote=True)}">{html.escape(v)}</option>'
        for v in sorted(set(values), key=str.lower)
    )


def render_html(data: dict[str, Any]) -> str:
    skills, totals = data["skills"], data["totals"]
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
    rows = "".join(
        f"<tr><td>{e(group)}</td><td>{e(', '.join(f'{k}: {v}' for k, v in values.items()))}</td></tr>"
        for group, values in [
            ("Source", totals["by_source"]), ("Status", totals["by_status"]),
            ("Evidence", totals["by_use_evidence"]), ("Category", totals["by_category"]),
        ]
    )
    cards = []
    for s in skills:
        tags = [s["source"], s["status"], s["category"], EVIDENCE_LABELS[s["use_evidence"]]]
        if s["learned"]:
            tags.append("learned")
        if s["preferred"] is True:
            tags.append("preferred")
        details = []
        if s["last_used_utc"]:
            details.append(f"Last used (UTC): {s['last_used_utc']}")
        if s["amends"]:
            details.append(f"Amends: {s['amends']}")
        if s["preferred"] is None:
            details.append("Preferred: not recorded in supplied data")
        cards.append(
            f'<article class="card" data-source="{e(s["source"])}" data-status="{e(s["status"])}" '
            f'data-evidence="{e(s["use_evidence"])}" data-category="{e(s["category"])}" '
            f'data-custom="{str(s["custom"]).lower()}" data-learned="{str(s["learned"]).lower()}" '
            f'data-amendment="{str(bool(s["amends"])).lower()}">'
            f'<h3>{e(s["title"])}</h3><code>{e(s["name"])}</code><p>{e(s["description"])}</p>'
            f'<div class="tags">{"".join(f"<span class=tag>{e(t)}</span>" for t in tags)}</div>'
            f'<p class="muted">{e(" · ".join(details))}</p></article>'
        )
    def pagination(position: str) -> str:
        return (
            f'<nav class="pagination" aria-label="Skill list pages, {position}">'
            f'<button type="button" data-page-action="previous" '
            f'aria-label="Previous page of skills, {position}">Previous</button>'
            '<span class="page-label"></span>'
            f'<button type="button" data-page-action="next" '
            f'aria-label="Next page of skills, {position}">Next</button></nav>'
        )
    errors = ""
    if data["errors"]:
        errors = "<h2>Collection warnings</h2><ul>" + "".join(
            f"<li>{e(x)}</li>" for x in data["errors"]
        ) + "</ul>"
    csp = (
        f"default-src 'none'; style-src {_csp_hash(CSS)}; script-src {_csp_hash(JS)}; "
        "base-uri 'none'; form-action 'none'"
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>Muse Skills Dashboard</title><style>{CSS}</style></head><body><main>
<h1>Muse Skills Dashboard</h1>
<p class="muted">Generated {e(data['generated_utc'])} from local skill metadata. This page makes no network calls.</p>
<p class="muted">Select a total to list only those skills. Select it again, select Total skills, or use Clear to show all skills.</p>
<section class="stats" aria-label="Totals">{stat_html}</section>
<h2>Holistic view</h2><table><thead><tr><th scope="col">Breakdown</th><th scope="col">Counts</th></tr></thead><tbody>{rows}</tbody></table>
<h2>How use is labelled</h2><ul>{''.join(f'<li>{e(x)}</li>' for x in data['evidence_notes'])}</ul>
<h2>Skills</h2><div class="controls">
<label>Search<input id="q" type="search" autocomplete="off"></label>
<label>Source<select id="source">{_options(s['source'] for s in skills)}</select></label>
<label>Status<select id="status">{_options(s['status'] for s in skills)}</select></label>
<label>Evidence<select id="evidence">{_options(s['use_evidence'] for s in skills)}</select></label>
<label>Category<select id="category">{_options(s['category'] for s in skills)}</select></label>
<label>Skills per page<select id="page-size"><option value="12" selected>12</option><option value="24">24</option><option value="48">48</option><option value="all">All</option></select></label></div>
<p id="shown" role="status" aria-live="polite"></p><button id="clear-tile" class="clear-tile" type="button" hidden>Clear tile filter</button>{pagination('top')}
<section class="grid" aria-label="Skill list">{''.join(cards)}</section>{pagination('bottom')}{errors}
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
