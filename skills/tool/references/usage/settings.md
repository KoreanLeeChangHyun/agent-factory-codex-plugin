# `settings.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `show`: Print the settings, the observed models, the fallback tables, account usage and the provider switch state

## `set`: Apply a partial settings document: sections roles, fastModes, sessions, execution, hire, observedModels (a null section or entry removes it) and accountUsage (account -> windows)
One of: `--input-file` | `--json`
- `--input-file INPUT_FILE`: JSON document to apply
- `--json JSON`: Inline JSON document to apply
- `--expected-revision EXPECTED_REVISION`: Refuse the change when the settings changed since this revision

## `import`: Take the extension's former settings once (kind extension-settings); the payload is kept verbatim and values the plugin already holds are kept
One of: `--input-file` | `--json`
- `--input-file INPUT_FILE`: JSON document to apply
- `--json JSON`: Inline JSON document to apply
- `--force`: Import again and let the payload replace the plugin's values
