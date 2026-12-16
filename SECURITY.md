# Security

## Threat model

Skill metadata is untrusted input. A malicious or damaged `skill.yaml` must
not execute code, escape its configured root, exhaust memory, inject HTML or
script into the dashboard, or leak fields outside the collector allowlist.

Controls include a restricted YAML scalar parser, strict names and bounds,
root resolution, symlink and path escape checks, duplicate detection,
escaped rendering, hashed content security policy entries, no network calls,
no runtime dependencies and atomic writes to named outputs only.

The generated JSON and HTML are personal outputs. Review them before sharing.
This project cannot prove a skill was used when no canonical timestamp is
supplied, and it does not infer usage counts.

## Reporting

Please report suspected vulnerabilities privately to the repository owner
through the hosting platform's private vulnerability reporting feature when
available. Do not include personal skill inventories, credentials or private
paths in a report. A synthetic reproduction is enough.
