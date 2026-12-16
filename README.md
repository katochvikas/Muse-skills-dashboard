# Muse Skills Dashboard

A small, offline dashboard that lists installed Muse skills and separates
proven use from configuration and unknowns. It uses only the Python standard
library, makes no network calls, and never reads or executes skill bodies.

## What it shows

- Totals by source, status, category and evidence of use
- System and custom skills, learned skills, retired skills and amendments
- Search plus source, status, evidence and category filters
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

With no root arguments, the defaults are the standard system root
`/opt/muse/skills`, the custom root `~/workspace/custom-skills`, and
`~/config/recent-skills.json` when that file exists.

```bash
python3 muse_skills_dashboard.py \
  --json-output skills.json \
  --html-output skills-dashboard.html
```

Open `skills-dashboard.html` locally. Treat both outputs as personal data:
skill names, descriptions and last-used timestamps can reveal how you work.
They are listed in `.gitignore`; do not commit or publish them without review.

## Configurable roots and inputs

```bash
python3 muse_skills_dashboard.py \
  --root system=/path/to/system-skills \
  --root custom=/path/to/custom-skills \
  --recent-skills /path/to/recent-skills.json \
  --preferred preferred.json \
  --json-output skills.json \
  --html-output skills-dashboard.html
```

Repeat `--root LABEL=PATH` for more roots. Labels are lowercase letters,
digits, underscores or hyphens. A skill directory must contain `SKILL.md`
and `skill.yaml`; only an allowlist of `skill.yaml` fields is collected.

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
  --json-output /tmp/skills.json \
  --html-output /tmp/skills-dashboard.html
```

## Architecture

One standard-library module has four layers:

1. A restricted metadata parser. It accepts a small YAML scalar subset and an
   explicit field allowlist. Anchors, tags, block scalars, flow collections,
   rationale, evidence handles and future private fields are not collected.
2. A bounded collector. Roots are resolved, symlinked skills and metadata
   escaping a root are skipped, file sizes and counts are capped, duplicate
   names are reported, and one bad skill does not stop the rest.
3. A validated inventory model with evidence labels and aggregate counts.
4. An escaped HTML renderer. The single file has hashed style and script
   content security policy entries, no external assets, no inline event
   handlers, no `eval`, and no unsafe HTML injection. Filtering reads text
   and data attributes only.

The collector is read only apart from the two named outputs. Outputs are
written atomically, and writing through a symlink is refused.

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

Tests cover evidence labels, private field exclusion, retired skills,
cross-site scripting escaping, content security policy, symlink escape,
oversized metadata, unsafe names and YAML, duplicates, JSON validation,
preferred skills, amendments and responsive accessibility markers.

## Privacy and security

- No telemetry, trackers, external scripts, fonts or network calls
- No skill body text, rationale, evidence handles, chats or memory
- No credentials are needed or read
- Synthetic example data only
- Generated personal outputs stay local unless you choose otherwise

See `SECURITY.md` for the threat model and reporting notes.

## Maintenance

Keep the metadata allowlist small. When Muse adds a field, decide whether it
is safe and useful before collecting it, add bounds and tests, and bump
`schema_version` for incompatible JSON changes. Preserve the distinction
between proven use, configuration and unknown. Run the full test suite and a
secret scan before every release.

## License

MIT. See `LICENSE`.
