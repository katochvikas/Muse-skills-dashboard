# Contributing

Thanks for helping improve the Muse Skills Dashboard.

## Privacy rules

Never commit a personal skill inventory, generated personal page, skill
bodies, chat content, memory, account details, local paths, secrets, or
credentials. Use synthetic sample data only in code, tests, screenshots,
and issues. Invent labels and numbers and mark them sample.

## Truth rules

Proven use needs a canonical timestamp. Configured in prompt is not proof
of use. Unknown stays unknown. Preferred unknown is not not preferred.
Invent no usage counts or dates. Overlapping tiles, presets, and matrix
counts must say they must not be added together. Compare shows fields
only, never a score, duplicate claim, or cleanup recommendation.

## Before a pull request

Run the tests:

```bash
python3 -W error -m unittest discover -s tests -v
```

Keep the generator standard library only, offline, and free of credentials.
Never read or execute skill bodies. Escape every supplied value. Render
text through text nodes, not raw HTML. Run CodeQL on every code change.
Add or update tests for behavior changes.

## Security reports

Do not open a public issue for a vulnerability.
Use private vulnerability reporting from the repository Security tab.
