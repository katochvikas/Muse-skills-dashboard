# Muse Skills Dashboard

A small, offline dashboard that lists installed Muse skills and separates
proven use from configuration and unknowns. It uses only the Python standard
library, makes no network calls, and never reads or executes skill bodies.

## Install with Muse

Copy this prompt and send it to your Muse:

```text
Install the Muse Skills Dashboard from https://github.com/katochvikas/Muse-skills-dashboard
First inspect and vet the repository code and documentation before running
anything, then run its tests. If it is safe, use it read only with my own
canonical skill metadata and proven use evidence. Invent no usage counts or
dates, and label configuration and unknowns plainly. Create a dedicated
dashboard space with search, filters, pagination, clickable total tiles, sorting,
breakdowns, active filter chips, cards or compact list view,
flag and timestamp age filters, dynamic facet counts,
detail dialog, amendment target jump, insight presets, structured search qualifiers, copy skill name, keyboard shortcuts and print support. Run CodeQL on every code change. Keep my personal
inventory private and unpublished. The dashboard must use no credentials and
make no network calls. Ask me before any external write or publication.
```

## What it shows

- Totals by source, status, category and evidence of use
- System and custom skills, learned skills, retired skills and amendments
- Clickable total tiles for total skills, proven last used, configured
  with use unproven, use unknown, custom, learned, retired and amendments.
  Selecting a tile clears search and dropdown filters, preserves page size,
  returns to page one and lists exactly that tile count. Selecting the same
  tile again, selecting Total skills or using Clear shows all skills. Search
  and dropdown filters can then narrow within the selected tile set.
- Search plus source, status, evidence, category, flag and timestamp age
  filters. Search matches every word and treats accents as optional, so
  `cafe route` can match `Café route`. Flag choices cover learned, custom,
  retired, amendments, missing amendment targets and prompt configuration.
  Preferred appears only when a preferred list was supplied. Timestamp age
  buckets use the snapshot generation time and describe timestamp age only,
  never activity or frequency. Dropdown option counts update dynamically
  against the tile, search and other active filters.
- Insight presets with exact counts for Custom and Learned, Retired and
  Configured in prompt, Installed and Use unknown, Learned and Use unknown,
  and Amendment target missing. Selecting one lists exactly that set.
  Pressed state follows the current tile, search and dropdown state.
- Structured search qualifiers can be combined with plain words:
  `category:travel`, `source:custom`, `status:retired`,
  `evidence:proven`, `evidence:configured`, `evidence:unknown`,
  `name:notes`, `amends:base`, `is:learned`, `is:custom`, `is:retired`,
  `is:amendment`, `is:configured` and `is:preferred`. Category values can
  match part of a multiword category. Unknown fields fall back to literal
  text search. Preferred matches only when supplied data marks it true.
- Sort by title, skill name, category, source, evidence, or last used newest
  or oldest. Skills without a proven date stay last in both date orders.
- Clickable category, source, status and evidence breakdowns with exact
  global snapshot counts and meters. Selecting one lists exactly that count.
- A Details dialog for every skill, using only already collected metadata.
  It shows evidence, prompt configuration, learned and custom flags,
  preferred state, amendment target, exact last used time and age at
  snapshot. Preferred unknown stays plain when no list was supplied.
  Copy skill name copies only the skill name through the clipboard.
  Copied names can reveal personal inventory, so share them with care.
- Amendment target jump when the target is in the inventory. It clears
  refinements, preserves sort, view and page size, opens the target page,
  focuses the target card and highlights it briefly. Missing targets are
  labelled and have no dead button.
- Removable active filter chips and Clear all. Clear all preserves page
  size, sort and view.
- Cards or Compact list view for the current page, kept only in page memory.
- Prominent snapshot generation time, warning count near the top, and a
  compact evidence explanation. Relative last used age is measured against
  the snapshot generation time, beside the exact UTC timestamp.
- Keyboard support: press slash outside a form field to focus search, N or
  P for next or previous page, and Escape to close the detail dialog first
  or clear search or refinements. Modifier shortcuts are ignored.
- Print output includes every matching skill, not only the current page,
  while hiding controls and keeping evidence and snapshot date.
- Accessible pagination with first, previous, next and last controls, page and result
  counts, and 12, 24, 48 or all skills per page. Search, filter and page
  size changes return to the first page, and page numbers are clamped to
  the matching results.
- A responsive, keyboard accessible page that works on desktop and mobile
- Machine readable JSON beside the HTML page

Use labels are deliberately narrow:

- **Proven last used**: a timestamp exists in recent-skills data.
- **Configured in prompt**: `include_in_prompt` is true. This is not proof
  that the skill ran.
- **Use unknown**: no canonical timestamp was supplied.

Usage counts are never inferred. Preferred skills are shown only when you
supply an explicit preferred list, because the metadata this project reads
has no universal preferred flag.

## Requirements and install

Python 3.10 or newer. There are no runtime dependencies.

Clone the repository, then either run the script directly or install it:

```bash
git clone <repository-url>
cd muse-skills-dashboard
python3 muse_skills_dashboard.py --help

# Optional editable install
python3 -m pip install -e .
muse-skills-dashboard --help
```

## Run it in Muse

No skill directory is built into the code. You choose every input. Set the
placeholders below to the skill directories your Muse environment provides,
and set the recent-skills placeholder only if you have that file.

```bash
python3 muse_skills_dashboard.py \
  --root "system=$SYSTEM_SKILLS_DIR" \
  --root "custom=$CUSTOM_SKILLS_DIR" \
  --recent-skills "$RECENT_SKILLS_JSON" \
  --json-output skills.json \
  --html-output skills-dashboard.html
```

Omit `--recent-skills` when you do not have canonical last-used data. Open
`skills-dashboard.html` locally. Treat both outputs as personal data: skill
names, descriptions and last-used timestamps can reveal how you work. They
are listed in `.gitignore`; do not commit or publish them without review.

## Configurable roots and inputs

Repeat `--root LABEL=PATH` for more roots. Labels are lowercase letters,
digits, underscores or hyphens. A skill directory must contain `SKILL.md`
and `skill.yaml`; only an allowlist of `skill.yaml` fields is collected.
An optional `--preferred "$PREFERRED_JSON"` supplies an explicit preferred
list.

Recent-skills JSON:

```json
{"last_used_ms": {"demo_notes": 1767225600000}}
```

Optional preferred JSON:

```json
{"preferred": ["demo_notes"]}
```

Try the synthetic example:

```bash
python3 muse_skills_dashboard.py \
  --root custom=examples/sample-skills \
  --recent-skills examples/recent-skills.json \
  --json-output skills.json \
  --html-output skills-dashboard.html
```

## Architecture

One standard-library module has four layers:

1. A restricted metadata parser. It accepts a small YAML scalar subset and an
   explicit field allowlist. Anchors, tags, block scalars, flow collections,
   rationale, evidence handles and future private fields are not collected.
2. A bounded collector. Roots are resolved, symlinked skills and metadata
   escaping a root are skipped, file sizes and counts are capped, duplicate
   names are reported, and one bad skill does not stop the rest. Scanning
   continues after the stored warning cap is reached. At most 100 warnings
   are stored, including one clear truncation warning when more occurred.
3. A validated inventory model with evidence labels and aggregate counts.
4. An escaped HTML renderer. The single file has hashed style and script
   content security policy entries, no external assets, no inline event
   handlers, no `eval`, and no unsafe HTML injection. Filtering reads text
   and data attributes only.

The collector is read only apart from the two named outputs. Outputs are
written atomically, and writing through a symlink is refused. The JSON and
HTML outputs must resolve to different files. Neither output may overwrite
the recent-skills or preferred input, and neither may sit inside a supplied
skill root. Both outputs are rendered before either file is written.

## Data schema

Top level JSON fields are `schema_version`, `generated_utc`, `totals`,
`evidence_notes`, `skills` and `errors`. Each skill has:

| Field | Meaning |
|---|---|
| `name`, `title`, `description`, `category` | Bounded metadata text |
| `source` | Root label such as `system` or `custom` |
| `status` | `installed` or `retired` |
| `include_in_prompt` | Prompt configuration flag |
| `learned`, `custom` | Managed learned skill and custom source flags |
| `preferred` | Boolean, or `null` when no preferred list was supplied |
| `amends` | Amended skill name or `null` |
| `last_used_utc` | Proven timestamp or `null` |
| `use_evidence` | `proven_last_used`, `configured_in_prompt` or `unknown` |

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q muse_skills_dashboard.py tests
```

Tests cover sorting, token and accent tolerant search, structured search qualifiers, insight presets, copy skill name success and failure, breakdown counts,
flag and timestamp age intersections, dynamic facet counts, detail dialog,
amendment target jump, active filter chips, view toggle, keyboard shortcuts,
print matching markers,
evidence labels, private field exclusion, retired skills,
cross-site scripting escaping, content security policy, symlink escape,
oversized metadata, unsafe names and YAML, duplicates, JSON validation,
preferred skills, amendments, clickable tile counts and exact sets,
pressed state, refinement, clear behavior, zero count tiles, pagination
controls, logic and page reset,
required configurable roots, and responsive accessibility markers.

## Privacy and security

- No telemetry, trackers, external scripts, fonts or network calls
- No skill body text, rationale, evidence handles, chats or memory
- No credentials are needed or read
- No local directory defaults or personal path references in the code
- Synthetic example data only
- Generated personal outputs stay local unless you choose otherwise

See `SECURITY.md` for the threat model and reporting notes.

## Maintenance

Keep the metadata allowlist small. When Muse adds a field, decide whether it
is safe and useful before collecting it, add bounds and tests, and bump
`schema_version` for incompatible JSON changes. Preserve the distinction
between proven use, configuration and unknown.

For every code change, run the full test suite, generate the synthetic
example, run a privacy and secret scan over the generic files and generated
synthetic outputs, and run CodeQL for Python and GitHub Actions before any
push. Audit each CodeQL alert in context. Fix real issues in code rather
than dismissing them, add a regression test, and rerun CodeQL until the
changed code is clean or a documented false positive remains. Push only
after exact approval, then verify the read back, release and fresh GitHub
CodeQL scan.

## Releases

Every push to `main` runs the full test suite. When the tests pass, GitHub
Actions creates a new release for that exact commit with generated notes.
The release tag uses the project major and minor version plus the workflow
run number, such as `v0.1.1`. A rerun does not replace an existing release.

## License

MIT. See `LICENSE`.
