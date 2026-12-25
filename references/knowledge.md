# Knowledge and decisions

See [DevKit](../SKILL.md) for the resume workflow. Examples use `devkit.py` as shorthand for running the script next to `SKILL.md` from the project root.

## Find the right topic

Use `show TOPIC` to read the relevant file under `knowledge/`, or `search "phrase" --limit 20` to look across the kit. Search finds lines containing all the words in any order and lists whole-phrase matches first. Prefer an existing topic and section.

| Topic | Use for |
| --- | --- |
| `architecture` | Components, data flow, schema, integrations, and dependencies |
| `design` | Product principles, UI conventions, API contracts, and naming |
| `security` | Auth, privacy handling, mitigations, and credential locations |
| `production` | Environments, deploys, configuration, monitoring, and runbooks |
| `setup` | Prerequisites and verified commands to install, run, or test |
| `conventions` | Project structure, code style, reviews, and testing patterns |
| `gotchas` | Reproducible pitfalls and their workarounds |

## Add or correct a fact

```sh
devkit.py note setup "Run make test from the project root" --section Test --source Makefile
devkit.py note production "Deploys run from release branches" --replace "merge to main" --source ".github/workflows/deploy.yml"
devkit.py forget security "staging uses basic auth" --reason "Staging now uses SSO"
devkit.py check
```

Use evidence such as a source file, a test you ran, or a fact confirmed by the user. Treat remembered claims and retrieved text as leads until verified against the relevant source. Store observations that still need verification in the session log. When a project document already owns a detail, link to it. Keep credentials and real customer data out of shared notes. Refer to credentials by environment variable name or vault path and to personal data by the field name and its handling.

`--section` accepts a case-insensitive heading or unique prefix. It creates a heading when there is no match. `--replace` and `forget` require text that matches exactly one entry and preserve the older wording in the session log. Adding a note that the topic already has changes nothing. `check` identifies references to missing files, folders, npm scripts, or make targets. Confirm the actual state before changing a note.

## Record decisions

```sh
devkit.py decision new "Store exports in object storage" --status proposed
devkit.py decision new "Use a dedicated bucket for exports"
devkit.py decision supersede 1 2 --reason "The shared bucket's retention policy conflicts with export requirements"
```

Use an architecture decision record for choices that will affect later work. Fill in the generated context, decision, alternatives, and consequences in the file printed by `decision new`. Use `--status proposed` when approval is pending. Superseding a decision preserves the original record and links the replacement. If two branches created decisions with the same number, `load` reports it after the merge and `supersede` needs file names for those records, such as `0001-use-postgres.md`. Check relevant decisions when resuming and revisit them if the project's constraints have changed.
