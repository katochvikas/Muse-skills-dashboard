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
:root{color-scheme:light dark;--bg:#f4f6f8;--card:#fff;--text:#17202a;--muted:#52606d;--line:#ccd4dc;--accent:#075985;--warn:#92400e}
@media(prefers-color-scheme:dark){:root{--bg:#111827;--card:#1f2937;--text:#f3f4f6;--muted:#c3ccd6;--line:#4b5563;--accent:#7dd3fc;--warn:#fbbf24}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--text)}
main{max-width:1180px;margin:auto;padding:28px 18px 48px}h1{font-size:2rem;margin:0 0 6px}h2{margin-top:30px}
.skip-link{position:absolute;left:12px;top:-60px;background:var(--card);color:var(--accent);padding:12px;z-index:2}.skip-link:focus{top:12px}
.muted{color:var(--muted)}.snapshot{border:2px solid var(--accent);border-radius:14px;padding:14px 16px;background:var(--card);margin:16px 0}.snapshot strong{font-size:1.05rem}.warning-link{color:var(--warn);font-weight:750}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat,.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px}.stat{width:100%;min-height:96px;border-width:2px;color:var(--text);font:inherit;text-align:left;cursor:pointer}.stat strong{display:block;font-size:1.8rem}.stat:hover{border-color:var(--accent)}.stat[aria-pressed="true"]{border-color:var(--accent);box-shadow:inset 0 0 0 2px var(--accent)}.stat[aria-pressed="true"]::after{content:"\2713 Selected";display:block;margin-top:6px;font-weight:700;color:var(--accent)}
button,input,select{min-height:44px}.clear-tile,.chip,.view-button,.breakdown-button,.details-button,.amendment-jump,.dialog-close,.preset-button,.copy-name{padding:9px 16px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.presets{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}.preset-button{text-align:left}.preset-button strong{display:block;font-size:1.25rem}.preset-button[aria-pressed="true"]{border:2px solid var(--accent);box-shadow:inset 0 0 0 1px var(--accent);font-weight:700}.preset-button[aria-pressed="true"] .preset-name::after{content:" \2713 Selected";color:var(--accent)}
.breakdowns{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}.breakdown{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px}.breakdown h3{margin-top:0}.breakdown-button{display:grid;grid-template-columns:1fr auto;gap:4px 10px;width:100%;text-align:left;margin:8px 0}.breakdown-button meter{grid-column:1/-1;width:100%;height:12px}.breakdown-button[aria-pressed="true"]{border:2px solid var(--accent);box-shadow:inset 0 0 0 1px var(--accent);font-weight:700}.breakdown-button[aria-pressed="true"] .breakdown-name::after{content:" \2713 Selected";color:var(--accent)}
.controls{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:20px 0}.controls label:first-child{grid-column:span 2}label{font-weight:650}
input,select{width:100%;padding:10px;margin-top:4px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text)}
.chips{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:12px 0}.chip{border-radius:999px}.chip.clear-all{font-weight:750;border-color:var(--accent)}
.view-toggle{display:flex;gap:8px;align-items:center;margin:12px 0}.view-button[aria-pressed="true"]{border:2px solid var(--accent);font-weight:750}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px}.grid.list-view{grid-template-columns:1fr}.grid.list-view .card{padding:10px 14px}.grid.list-view .card p{margin:4px 0}.grid.list-view .tags{margin:6px 0}
.card h3{margin:0 0 4px}.card.is-highlight{outline:4px solid var(--accent);outline-offset:2px}.card-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}dialog{width:min(640px,calc(100vw - 24px));max-height:calc(100vh - 24px);overflow:auto;border:2px solid var(--accent);border-radius:16px;background:var(--card);color:var(--text);padding:20px}dialog::backdrop{background:rgba(0,0,0,.55)}dialog dl{display:grid;grid-template-columns:minmax(130px,1fr) 2fr;gap:8px 14px}dialog dt{font-weight:750}dialog dd{margin:0;overflow-wrap:anywhere}@media(max-width:460px){dialog dl{grid-template-columns:1fr}dialog{padding:14px}}.card-head{display:flex;justify-content:space-between;gap:10px;align-items:start}.status-badge{border:2px solid var(--line);border-radius:999px;padding:2px 9px;font-weight:750;white-space:nowrap}.status-retired{border-color:var(--warn);color:var(--warn)}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0}.tag{border:1px solid var(--line);border-radius:999px;padding:2px 9px;font-size:.85rem}
code{overflow-wrap:anywhere}.pagination{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:16px 0}
.pagination button{padding:9px 16px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.pagination button:disabled{opacity:.45;cursor:not-allowed}.empty-state{border:2px dashed var(--line);border-radius:14px;padding:20px;background:var(--card)}
[hidden]{display:none!important}@media(max-width:900px){.controls{grid-template-columns:1fr 1fr}.grid{grid-template-columns:1fr}h1{font-size:1.6rem}}
@media(max-width:460px){.controls{grid-template-columns:1fr}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important;animation:none!important}}
@media print{body{background:#fff;color:#000}main{max-width:none;padding:0}.skip-link,.controls,.chips,.view-toggle,.pagination,.clear-tile,.stats,.breakdowns,.presets,.no-print,.card-actions,dialog{display:none!important}.card.is-matching{display:block!important;break-inside:avoid;border-color:#555;margin:0 0 10px}.card:not(.is-matching){display:none!important}.grid{display:block}.snapshot{border-color:#555}}
"""

JS = r"""
const q=document.getElementById('q');
const filters=['source','status','evidence','category','flag','recency'].map(id=>document.getElementById(id));
const cards=[...document.querySelectorAll('.card')],count=document.getElementById('shown');
const pageSize=document.getElementById('page-size'),sortSelect=document.getElementById('sort');
const grid=document.getElementById('skill-list'),chips=document.getElementById('active-chips');
const emptyState=document.getElementById('empty-state'),emptyClear=document.getElementById('empty-clear');
const pageLabels=[...document.querySelectorAll('.page-label')];
const pageButtons=[...document.querySelectorAll('[data-page-action]')];
const tiles=[...document.querySelectorAll('[data-tile-filter]')];
const breakdowns=[...document.querySelectorAll('[data-breakdown-field]')];
const presets=[...document.querySelectorAll('[data-preset]')];
const viewButtons=[...document.querySelectorAll('[data-view]')];
const detailButtons=[...document.querySelectorAll('.details-button')];
const amendmentButtons=[...document.querySelectorAll('.card .amendment-jump')];
const clearTile=document.getElementById('clear-tile');
const dialog=document.getElementById('detail-dialog');
const detailClose=document.getElementById('detail-close');
const detailAmendmentJump=document.getElementById('detail-amendment-jump');
const detailCopyName=document.getElementById('detail-copy-name');
const detailCopyStatus=document.getElementById('detail-copy-status');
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
const evidenceOrder={proven_last_used:0,configured_in_prompt:1,unknown:2};
let currentPage=1,activeTile='total',activeView='cards',lastDetailOpener=null,highlightTimer=null,currentDetailName='';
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
 sortCards();
 const matching=cards.filter(card=>matches(card,''));
 matching.sort(compareCards);
 const size=pageSize.value==='all'?Math.max(1,matching.length):Number(pageSize.value);
 const state=pageState(matching.length,currentPage,size);currentPage=state.page;
 const visible=new Set(matching.slice(state.start,state.end));
 const matchingSet=new Set(matching);
 cards.forEach(card=>{
  card.hidden=!visible.has(card);
  card.classList.toggle('is-matching',matchingSet.has(card));
  card.classList.toggle('is-page-hidden',matchingSet.has(card)&&!visible.has(card));});
 const tile=activeTileButton();
 const sortLabel=sortSelect.options[sortSelect.selectedIndex].textContent;
 const activePreset=presets.find(button=>presetIsActive(button.dataset.preset));
 const presetPrefix=activePreset?'Preset: '+activePreset.dataset.presetLabel+' ('+activePreset.dataset.presetCount+'). ':'';
 const prefix=presetPrefix+tile.dataset.tileLabel+' ('+tile.dataset.tileCount+'). Sorted by '+sortLabel+'. ';
 count.textContent=prefix+(matching.length?
  'Showing '+(state.start+1)+' to '+state.end+' of '+matching.length+' matching skills ('+cards.length+' total)':
  'No skills match the current search and filters ('+cards.length+' total)');
 emptyState.hidden=matching.length!==0;
 clearTile.hidden=activeTile==='total';
 clearTile.textContent='Clear '+tile.dataset.tileLabel+' filter';
 breakdowns.forEach(button=>{
  const filter=filters.find(item=>item.id===button.dataset.breakdownField);
  button.setAttribute('aria-pressed',String(Boolean(filter)&&filter.value===button.dataset.breakdownValue));});
 presets.forEach(button=>button.setAttribute('aria-pressed',String(presetIsActive(button.dataset.preset))));
 updateFacetCounts();
 renderChips();
 pageLabels.forEach(label=>{label.textContent='Page '+state.page+' of '+state.pages;});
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
 const ordered=[...cards].sort(compareCards);
 const size=pageSize.value==='all'?Math.max(1,ordered.length):Number(pageSize.value);
 currentPage=Math.floor(ordered.indexOf(target)/size)+1;
 apply();
 cards.forEach(card=>card.classList.toggle('is-highlight',card===target));
 if(highlightTimer)clearTimeout(highlightTimer);
 highlightTimer=setTimeout(()=>target.classList.toggle('is-highlight',false),2000);
 target.focus();}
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
presets.forEach(button=>button.addEventListener('click',()=>{
 const preset=presetStates[button.dataset.preset];if(!preset)return;
 q.value='';filters.forEach(f=>{f.value=preset.filters[f.id]||'';});
 activeTile=preset.tile;
 tiles.forEach(tile=>tile.setAttribute('aria-pressed',String(tile.dataset.tileFilter===activeTile)));
 reset();}));
viewButtons.forEach(button=>button.addEventListener('click',()=>{
 activeView=button.dataset.view;
 grid.classList.toggle('list-view',activeView==='list');
 viewButtons.forEach(item=>item.setAttribute('aria-pressed',String(item.dataset.view===activeView)));}));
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
pageButtons.forEach(button=>button.addEventListener('click',()=>{
 const action=button.dataset.pageAction;
 if(action==='first')currentPage=1;
 else if(action==='last')currentPage=Number.MAX_SAFE_INTEGER;
 else currentPage+=action==='previous'?-1:1;
 apply();}));
document.addEventListener('keydown',event=>{
 if(event.key==='Escape'&&dialogIsOpen()){
  event.preventDefault();closeDetails(true);return;}
 if(event.ctrlKey||event.metaKey||event.altKey)return;
 const target=event.target||document.activeElement;
 const tag=target&&target.tagName?target.tagName.toLowerCase():'';
 const typing=tag==='input'||tag==='select'||tag==='textarea'||Boolean(target&&target.isContentEditable);
 if(event.key==='/'&&!typing){event.preventDefault();q.focus();}
 else if((event.key==='n'||event.key==='N')&&!typing){currentPage+=1;apply();}
 else if((event.key==='p'||event.key==='P')&&!typing){currentPage-=1;apply();}
 else if(event.key==='Escape'){
  if(q.value){q.value='';reset();}
  else if(activeTile!=='total'||filters.some(f=>f.value))clearAll(false);}});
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
    breakdown_html = "".join(
        f'<section class="breakdown"><h3>{e(title)}</h3>' + "".join(
            f'<button type="button" class="breakdown-button" '
            f'data-breakdown-field="{e(field)}" data-breakdown-value="{e(value)}" '
            f'data-breakdown-count="{e(n)}" aria-pressed="false" '
            f'aria-label="Filter by {e(title)} {e(EVIDENCE_LABELS.get(value, value))}, {e(n)} skills">'
            f'<span class="breakdown-name">{e(EVIDENCE_LABELS.get(value, value))}</span>'
            f'<span>{e(n)} skills</span>'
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
    cards = []
    for s in skills:
        tags = [s["source"], s["status"], s["category"], EVIDENCE_LABELS[s["use_evidence"]]]
        if s["learned"]:
            tags.append("learned")
        if s["preferred"] is True:
            tags.append("preferred")
        details = []
        age = _relative_age(data["generated_utc"], s["last_used_utc"])
        if s["last_used_utc"]:
            details.append(f"Last used (UTC): {s['last_used_utc']} ({age})")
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
            f'<div class="card-head"><h3>{e(s["title"])}</h3>'
            f'<span class="status-badge status-{e(s["status"])}">{e(status_text)}</span></div>'
            f'<code>{e(s["name"])}</code><p>{e(s["description"])}</p>'
            f'<div class="tags">{"".join(f"<span class=tag>{e(t)}</span>" for t in tags)}</div>'
            f'<p class="muted">{e(" · ".join(details))}</p>'
            f'<div class="card-actions"><button type="button" class="details-button" '
            f'data-name="{e(s["name"])}" aria-label="Details for {e(s["title"])}">Details</button>'
            f'{amendment_action}</div></article>'
        )
    def pagination(position: str) -> str:
        return (
            f'<nav class="pagination" aria-label="Skill list pages, {position}">'
            f'<button type="button" data-page-action="first" '
            f'aria-label="First page of skills, {position}">First</button>'
            f'<button type="button" data-page-action="previous" '
            f'aria-label="Previous page of skills, {position}">Previous</button>'
            '<span class="page-label"></span>'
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
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>Muse Skills Dashboard</title><style>{CSS}</style></head><body>
<a class="skip-link" href="#skills">Skip to skills</a><main>
<h1>Muse Skills Dashboard</h1>
<section class="snapshot" aria-label="Snapshot freshness">
<strong>Snapshot generated {e(data['generated_utc'])}</strong>
<p class="muted">Built from local skill metadata. This page makes no network calls. Relative last used ages use this snapshot time.</p>
{warning_html}</section>
<p class="muted">Select a total to list only those skills. Select it again, select Total skills, or use Clear to show all skills. Press slash to focus search. Press N or P for next or previous page. Press Escape to clear search or refinements.</p>
<section class="stats" aria-label="Totals">{stat_html}</section>
<h2>Breakdowns</h2><p class="muted">Breakdown counts are global snapshot counts. Select a breakdown count to list exactly those skills.</p>
<div class="breakdowns">{breakdown_html}</div>
<h2>Insight presets</h2><p class="muted">Each preset lists exactly the skills matching its label.</p><div class="presets">{preset_html}</div>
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
<div class="view-toggle" role="group" aria-label="Skill list view"><span>View:</span>
<button type="button" class="view-button" data-view="cards" aria-pressed="true">Cards</button>
<button type="button" class="view-button" data-view="list" aria-pressed="false">Compact list</button></div>
<p id="shown" role="status" aria-live="polite"></p><button id="clear-tile" class="clear-tile" type="button" hidden>Clear tile filter</button>{pagination('top')}
<section id="skill-list" class="grid" aria-label="Skill list">{''.join(cards)}</section>
<div id="empty-state" class="empty-state" hidden><p>No skills match.</p><button id="empty-clear" type="button">Clear all filters</button></div>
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
<p><button type="button" class="copy-name" id="detail-copy-name">Copy skill name</button> <button type="button" class="amendment-jump" id="detail-amendment-jump" hidden></button> <button type="button" class="dialog-close" id="detail-close">Close</button></p><p id="detail-copy-status" role="status" aria-live="polite"></p></dialog>
{pagination('bottom')}{errors}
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
