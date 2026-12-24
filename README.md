# Muse Skills Dashboard

A small, offline dashboard that lists installed Muse skills and separates
proven use from configuration and unknowns. It uses only the Python standard
library, makes no network calls, and never reads or executes skill bodies.

![Muse Skills Dashboard sample](docs/social-preview.svg)

Sample data only in the image above.

## Install with Muse

Copy this prompt and send it to your Muse:

```text
Install the Muse Skills Dashboard from https://github.com/katochvikas/Muse-skills-dashboard
First inspect and vet the repository code and documentation before running
anything, then run its tests. If it is safe, use it read only with my own
canonical skill metadata and proven use evidence. Invent no usage counts or
dates, and label configuration and unknowns plainly. Create a dedicated
dashboard space with search, filters, pagination, clickable total tiles, sorting,
breakdowns, active filter chips, sticky results toolbar, Cards Compact Minimal Table density, System Light Dark theme in page memory, section jump links, search help dialog,
flag and timestamp age filters, dynamic facet counts,
detail dialog with same category list, amendment target jump, insight presets, data quality panel, overlap matrix, compare two skills, Group by None Category Source Evidence Status, structured search qualifiers, copy skill name, command menu, Fields disclosure, keyboard shortcuts and print support. Run CodeQL on every code change. Keep my personal
inventory private and unpublished. The dashboard must use no credentials and
make no network calls. Ask me before any external write or publication.
```

## What it shows

- Totals by source, status, category and evidence of use
- System and custom skills, learned skills, retired skills and amendments
- Clickable total tiles for total skills, proven last used, configured
  with use unproven, use unknown, custom, learned, retired and amendments.
  Tile counts overlap and must not be added together.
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
- A data quality panel with exact counts from supplied data only:
  collection warnings, missing amendment targets, preferred recorded or not
  recorded, timestamps after the snapshot, use unknown, and retired skills
  configured in prompt. Filterable counts list exactly those skills. Plain
  counts say no skill filter.
- An overlap matrix with exact intersections for evidence by source,
  evidence by status, Custom and Learned, Retired and Learned, and Custom
  and Retired. Selecting a count lists exactly that intersection. Overlaps
  are not additive and must not be added together.
- Compare two skills from card Compare buttons. Selection holds at most two
  skills in page memory only, survives pagination and filters, and stays
  named in a sticky tray even when a selected card is hidden. The compare
  dialog shows fields side by side with no score, duplicate claim or
  recommendation. Clear compare is in the tray and command menu.
- Structured search qualifiers can be combined with plain words:
  `category:travel`, `source:custom`, `status:retired`,
  `evidence:proven`, `evidence:configured`, `evidence:unknown`,
  `name:notes`, `amends:base`, `is:learned`, `is:custom`, `is:retired`,
  `is:amendment`, `is:configured` and `is:preferred`. Category values can
  match part of a multiword category. Unknown fields fall back to literal
  text search. Preferred matches only when supplied data marks it true.
- Sort by title, skill name, category, source, evidence, or last used newest
  or oldest. Skills without a proven date stay last in both date orders.
- Group by None, Category, Source, Evidence or Status from the segmented
  toolbar control or command menu. The choice stays only in page memory.
  Grouping applies to every matching skill before pagination. Groups use
  matching count descending, then label, except Evidence always uses Proven
  last used, Configured in prompt, then Use unknown. The current sort applies
  inside each group. Headings show the group name and total matching count.
  A group split by a page repeats its heading with continued wording on the
  next page. Print shows each group heading once with every matching skill.
  Empty results show no group headings. Grouping preserves tiles, presets,
  filters, chips, facet counts, compare selection, density and Fields, and
  exact skill jump calculates its page from grouped order.
- Clickable category, source, status and evidence breakdowns with exact
  global snapshot counts first, one decimal percents of total skills, and
  meters. Selecting one lists exactly that count.
- A Details dialog for every skill, using only already collected metadata.
  It shows evidence, prompt configuration, learned and custom flags,
  preferred state, amendment target, exact last used time and age at
  snapshot. It also lists every other skill in the same category with an
  exact count in a scrollable button list. Category match only, with no
  similarity claim. Selecting one jumps to that exact skill and preserves
  group, density, theme, sort and page size. Preferred unknown stays plain
  when no list was supplied.
  Copy skill name copies only the skill name through the clipboard.
  Copied names can reveal personal inventory, so share them with care.
- Amendment target jump when the target is in the inventory. It clears
  refinements, preserves sort, view and page size, opens the target page,
  focuses the target card and highlights it briefly. Missing targets are
  labelled and have no dead button.
- Removable active filter chips and Clear all. Clear all preserves page
  size, sort and view.
- A sticky compact results toolbar above the skills mirrors the matching
  status and holds section jump links for Overview, Breakdowns, Presets and
  Skills, a Command menu button, a Fields disclosure, segmented Cards,
  Compact, Minimal and Table density, segmented Group by, segmented System, Light and Dark theme, and
  Search help. The command menu opens with Control K or Command K, including
  from search, filters actions by text, shows the exact matching action count,
  caps the visible list at 12 with a more count, and runs the first visible
  action on Enter. Actions jump to an exact skill, apply tile and insight
  presets, clear filters, open or clear compare, set density, group or theme, open shortcuts, or go to a
  section. It keeps no recent actions and uses no storage or URL state.
  Fields checkboxes show or hide Description, Tags and Last used. Details
  always stays visible. Density, group, theme and field choices stay only in page
  memory. Minimal keeps title, skill name, evidence, status and Details while
  hiding description and most tags. Table aligns the same skills under Skill,
  Category, Source, Evidence, Last used and Actions headers. On narrow screens
  each row stacks with those labels and no sideways overflow. Table keeps the
  exact matching set, sort, grouping, pagination, filters, compare selection,
  Details, theme, Fields choices and command actions. Fields can hide the
  description in the Skill cell, tags in the Category, Source and Evidence
  cells, or the Last used cell content. Print restores every matching skill
  with full fields. Changing density, theme or Fields keeps the same set,
  page, sort and filters. Changing group keeps the same set, sort and filters
  and returns to page one.
- Empty results name the active tile, preset, search or filters causing the
  empty set. Clear search appears when search is active, beside Clear all.
- Warning count near the top and a compact evidence explanation. No
  snapshot panel sits at the top. Relative last used age is measured
  against the snapshot generation time in the data.
- Keyboard support: press Control K or Command K to open the command menu,
  slash outside a form field to focus search, question mark to open search
  help, N or P for next or previous page, and Escape to close an open dialog
  first or clear search or refinements. Dialogs return focus to their opener.
  Other modifier shortcuts are ignored.
- Print output includes every matching skill, not only the current page,
  hides the toolbar, controls, data quality panel, overlap matrix, compare
  tray and dialogs, restores full card fields even in Minimal or Table
  density or with Fields choices hidden, shows each active group heading
  once, and keeps evidence labels.
- Accessible pagination with first, previous, numbered, next and last controls, page and result
  counts, and 12, 24, 48 or all skills per page. Search, filter and page
  size changes return to the first page, and page numbers are clamped to
  the matching results.
- A responsive, keyboard accessible page that works on desktop and mobile.
  Professional UI rules apply: one base 4 spacing scale, layout gaps in
  multiples of 8, wide content maximum 1296 pixels, breakpoint ranges at
  600, 840, 1200 and 1600 pixels, six type roles, weights 400 and 600
  only, 44 pixel targets, 2 pixel focus ring, and contrast floors in light
  and dark themes. Compare dialog may reach 860 pixels for wide data
  comparison. Theme choice stays in page memory only because the dashboard
  uses no storage.
  Long unbroken titles, descriptions and categories wrap in cards, table
  cells, group headings, breakdowns, filter chips and related skill lists.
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

Tests cover a Storybook style state matrix with 500 synthetic skills, exact
totals, tiles, breakdowns, presets, data quality, overlap intersections,
dynamic facets, grouping, Table density, pagination and search, plus long
unbroken title, description and category text, warning and zero states, dark
theme tokens, forced colors, reduced motion and mobile layout hooks. They
also cover same category related count, jump and long category scroll list, no top snapshot panel, breakdown percent rounding, grouping with split page and print headings, sorting, token and accent tolerant search, structured search qualifiers, insight presets, data quality counts, overlap intersections, compare two skills, copy skill name success and failure, breakdown counts,
flag and timestamp age intersections, dynamic facet counts, detail dialog,
amendment target jump, active filter chips, view toggle, keyboard shortcuts,
print matching markers,
evidence labels, private field exclusion, retired skills,
cross-site scripting escaping, content security policy, symlink escape,
oversized metadata, unsafe names and YAML, duplicates, JSON validation,
preferred skills, amendments, clickable tile counts and exact sets,
pressed state, refinement, clear behavior, zero count tiles, pagination
controls, logic and page reset,
required configurable roots, responsive accessibility markers, and
professional UI token, breakpoint, target, focus, radius, weight and
contrast checks.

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
