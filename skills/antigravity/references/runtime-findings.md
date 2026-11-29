# Antigravity runtime findings

Field notes on the `agy` CLI, verified 2026-11-29 on macOS with `agy` 1.5.20.
The helper's own contract is in [SKILL.md](../SKILL.md); the notes on driving
a helper from the Claude Code harness (one `run_in_background` call per run,
the capped watcher wait, the write-mode delegation contract, markers for
structured output) are the `codex` skill's
[runtime findings](../../codex/references/runtime-findings.md) and apply
unchanged, with this skill's script names.

## Models and effort

- `agy models` prints `id<TAB>name`. Gemini 4 Neon is `gemini-4-neon` with
  `--effort low|medium|high|xhigh`, or the suffixed ids `gemini-4-neon-high`
  and so on; it has no `max`. The `init` event, and so the receipt's `model`,
  repeats the id as passed.
- An unknown model or effort fails at once: exit 1, a `result` event with
  `status: ERROR` and `invalid model selection ...`, no `init` event.
- Neon on a plain sign-in needs a paid Google AI Pro or Ultra plan;
  activation can lag some minutes after subscribing.
- A signed-in account has a five-hour and a weekly limit for Gemini models;
  a long multi-lane run can exhaust them. `agy -p /usage` prints both (a
  direct call: the helper disables slash commands).
- The CLI does not need the Antigravity desktop app.

## Permissions and the sandbox

- **A denied tool call ends the run and looks like success.** Headless, a
  call that needs a permission prompt is auto-denied: the turn ends, the exit
  code is 0, `status` is `SUCCESS`, `response` is empty or a stub sentence,
  `denied_actions` names the action and stderr says `jetski: no output
  produced — a tool required the "command" permission`. The helper fails
  such a run.
- **A deny rule is different: the model gets an error and goes on.** Under
  the read-only settings an edit attempt returns `Permission denied for
  write_file(...). Matches user-configured deny rule.` to the model; the run
  continued, ran its next command and finished `SUCCESS` with no
  `denied_actions`.
- `--sandbox` with `toolPermission: proceed-in-sandbox` and
  `enableTerminalSandbox: true` runs shell commands inside macOS Seatbelt:
  writes only in the workspace and temp directories (a write to `$HOME`
  fails with `Operation not permitted`), no network (DNS fails). A read-only
  run asked to `touch x.txt` did create it; the helper's tree check is what
  failed that run.
- **The sandbox confines writes, not reads.** A read-only run's commands
  read outside the workspace: `head` of a file in another repository under
  the home folder and `ls` of another repository both worked. Another
  worktree can so be handed over as read-only context by its path; equally,
  only the CLI's documented blocks on `~/.ssh` and `.env` protect what lies
  outside.
- `cargo test` builds and runs inside the sandbox for a crate without
  dependencies; no network is needed. In a repository without a `.gitignore`
  it leaves `Cargo.lock` and `target/`, which fails a read-only run's tree
  check.
- **Each command runs in a process group of its own.** A signal to the CLI's
  group does not reach it: after a timeout a `sleep 300` stayed behind,
  reparented to pid 1. The helper lists the CLI's descendants before it
  signals, and again right after TERM, and stops their groups as well; a
  command started after that second listing can still escape.
- **A read-only run must have the checkout to itself.** The tree check
  cannot tell who wrote: an `xhigh` review (904 s, 416k tokens, 5.6M
  cache-read tokens) ended `FAILED` with `tree_check: changed` only because
  another session was editing the same checkout while it read. Review a ref
  that holds still, or a detached worktree of it.
- Adding `--mode accept-edits` makes the edit tools work too. Without the
  `toolPermission` setting, `--mode accept-edits --sandbox` edits files but
  denies commands.
- `--dangerously-skip-permissions` bypasses the sandbox even next to
  `--sandbox`: it wrote to `$HOME` and reached the network.
- Not used, and why: `--mode plan` denies shell commands, which ends a
  review; `--mode auto` answers "not available for this account"; an allow
  list (`permissions.allow: ["command(git diff)", ...]`) breaks on the first
  chained command with an unlisted word; `permissions.allow:
  ["write_file(*)"]` widens sandbox writes to everywhere.
- Rule grammar: `permissions.allow|ask|deny` hold `action(target)` —
  `command(prefix)`, `command(regex:..)`, `read_file(..)`, `write_file(..)`,
  `read_url(domain)`, `mcp(server/tool)`; deny beats ask beats allow.
  `--settings` takes inline JSON or a file path, for the session only; the
  helper writes a file in the run directory.

## CLI behaviour

- `agy --help` prints on stderr and exits 0; `--version` prints on stdout.
- `-p` takes the next argument as the prompt, whatever it is, and stdin is
  not read (`-p ""` with a piped prompt: `empty prompt`). The helper passes
  `--print=<prompt>`, which also carries a prompt that begins with `--`.
- `--output-format stream-json` emits NDJSON: `init` (model, cwd, tools),
  `step_update` lines as the turn proceeds, then `result` with the same
  envelope `--output-format json` prints (`conversation_id`, `status`,
  `response`, `error`, `usage`, `denied_actions`). The json envelope alone
  has no model field.

## Checklist

- [ ] Always go through the helper, with an explicit `--model`.
- [ ] Default to `--sandbox read-only`; `workspace-write --cd <repo>` only when edits are required.
- [ ] Pre-fetch dependencies before a write handoff: the sandbox has no network.
- [ ] Judge a run by its receipt: `status`, `diagnostic`, `denied_actions`, `tree_check`, `model`.
- [ ] Write-mode spec: surgical edits, DO NOT commit, run named tests, print summary; then re-verify and commit yourself.
