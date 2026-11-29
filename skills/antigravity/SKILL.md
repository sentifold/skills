---
name: antigravity
description: >-
  Run Google's Antigravity CLI (agy) headlessly for an explicitly requested
  second opinion, cross-provider review, or implementation handoff on a Gemini
  model. Requires an explicit model, defaults to read-only, and records a
  bounded run with a verified result receipt. Do not invoke merely because
  another model might be helpful.
license: MIT
metadata:
  author: Sentifold Inc
  version: "1.0.0"
  repository: https://github.com/sentifold/skills
---

# Antigravity

Use the selected Antigravity installation and its saved Google sign-in.
Resolve this skill's absolute directory from the loaded `SKILL.md`; a global
symlink is supported. Keep the target repository as the working directory. The
installed release must include its shared `lib/provider_runtime.py`; copying
this skill folder alone is not a supported installation.

```bash
ANTIGRAVITY_SKILL_DIR="/absolute/path/to/loaded/antigravity"
bash "$ANTIGRAVITY_SKILL_DIR/scripts/antigravity-ephemeral.sh" \
  --model <requested-model> --cd /absolute/repository \
  --out /absolute/unused-answer.md -- "Review the current diff for correctness."
```

The helper keeps the [`codex` skill](../codex/SKILL.md)'s flag names and its
whole run contract, so a caller changes engine by changing the skill name.
That file is the reference for the run directory (here
`$TMPDIR/antigravity-<run_id>-*`), the `--out` reservation, the retention
sweep, deadlines (1800 seconds read-only, 7200 for a write run, `--timeout`),
process-group cleanup, exit codes, platform requirements and the watcher's
statuses; the lifecycle lines are `ANTIGRAVITY_RUN_START` and
`ANTIGRAVITY_RUN_EXIT`, and the watcher is `scripts/antigravity-watch.sh`.
This file states only what differs. Read
[references/runtime-findings.md](references/runtime-findings.md) before
delegating real work.

## Execution

- `--model` is required and never substituted; `agy models` lists the ids.
  `--effort` is passed through when given. An unknown model or an effort the
  model lacks fails the run with the CLI's own message in `provider_error`.
- Choose `--cli /exact/executable` or `ANTIGRAVITY_BIN`; otherwise the first
  PATH `agy`. The preflight requires `agy --version` and the flags the helper
  uses in `agy --help`, with no fallback.
- `--cd` is the run's working directory and workspace.
- `--sandbox read-only` (default) runs `agy --sandbox` with session settings
  `toolPermission: proceed-in-sandbox`, `enableTerminalSandbox: true` and a
  `write_file(*)` deny rule: shell commands run inside the terminal sandbox
  and the edit tools are refused. The sandbox still lets a command write
  inside the workspace and the temp directories, so when `--cd` is a git work
  tree the helper compares `HEAD`, the staged diff, the unstaged diff and
  `git status --porcelain --untracked-files=all` before and after: a changed
  tree is a `FAILED` receipt whose `diagnostic` lists the new entries.
  `tree_check` records `unchanged`, `changed`, `skipped: not a git work tree`
  (decided at entry) or `unverified`: a work tree that cannot be read, before
  or after the run, is `FAILED` too, never a pass. The check runs git with
  external diff, text conversion and fsmonitor off, inside the run's
  deadline (`TIMEOUT` when it runs out). Changes to ignored files and to the
  contents of untracked files are not seen. A read-only run that builds
  or tests therefore needs its outputs gitignored (`target/`, a new lock
  file), or it fails this way; `--out` then stays unpublished and the
  `diagnostic` names the `result.txt` that keeps the complete answer.
- `--sandbox workspace-write` adds `--mode accept-edits` and drops the deny
  rule: edits and commands, writes confined to the workspace and temp
  directories. Use it only for an authorized implementation handoff.
- `--sandbox danger-full-access` passes `--dangerously-skip-permissions`
  alone, which bypasses the sandbox entirely. Explicit choice only; nothing
  escalates to it.
- `--network` is a usage error in the sandboxed modes: the sandbox has no
  network and no verified way to open it. Fetch dependencies (`cargo fetch`,
  `npm ci`) before a write handoff. `--search`/`--no-search` are accepted for
  parity and change nothing. There is no `--review`, `--json` or `--fast`: a
  review is a read-only run whose prompt carries the review instruction.
- Pass the prompt after `--`, or pipe it on stdin. `agy` takes a prompt only
  as an argument, so the helper reads stdin itself, under the run deadline,
  and a prompt over 100,000 bytes is a usage failure (exit 2): put the
  material in a file inside `--cd` and name it. A stdin copy that fails runs
  nothing, and the copy is not kept in the run directory. The prompt is led by one line
  asking for a full answer to another agent, and `--disable-slash-commands`
  keeps a leading `/` from being parsed as a command.

## Result

`result.txt` is the `response` of the final `result` event of
`--output-format stream-json`; the events stay in `provider.stdout`. Beyond
the codex fields the receipt records `model` (from the `init` event),
`reasoning_effort` with `reasoning_effort_source: requested` (the `--effort`
passed, once the CLI accepted it: `agy` validates but does not echo it, so
the effective effort is unverified), `conversation_id`, `usage`,
`tree_check`, `denied_actions` and, for a result whose `status` is not
`SUCCESS`, its `error` as `provider_error`. A result counts only after the
last `init` event, and one that names another conversation is `MISSING`. A run stopped by its deadline or a signal still records
the first three when the `init` event had arrived, so its conversation can be
found.

A run is `FAILED`, whatever the exit code, when the result's `status` is not
`SUCCESS` or when `denied_actions` is not empty: headless `agy` auto-denies a
tool call that needs a permission prompt, ends the turn there and still exits
0 with `SUCCESS`. The `diagnostic` names the denied action. An empty response
is `MISSING`.

`agy` starts each shell command in a process group of its own. On a deadline
or a signal the supervisor stops those groups along with the CLI's, within
the limits the codex skill states: a command already orphaned when cleanup
starts, or started after its last listing, is not found.

## Configuration and access

The helper clears `GEMINI_API_KEY` and `GOOGLE_API_KEY`, so the saved Google
sign-in is used instead of pay-per-use API billing; it **does not guarantee
subscription billing**. Never print keys or settings files to diagnose it.
User settings (`~/.gemini/antigravity-cli/settings.json`), hooks
(`~/.gemini/config/hooks.json`) and MCP servers
(`~/.gemini/config/mcp_config.json`) are inherited: no per-run flag disables
them. `agy` has no ephemeral mode: every run saves a conversation, named by
the receipt's `conversation_id` (`agy conversations list`, `clean`).

Supported on macOS, Linux and WSL; on native Windows the helper refuses to
run, because `agy` takes the prompt only as an argument. Verified on macOS
with `agy` 1.5.20; the terminal sandbox on Linux is unverified.
