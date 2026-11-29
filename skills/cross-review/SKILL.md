---
name: cross-review
description: >-
  Review a change with the other engine from Claude Code, read-only: Codex,
  Antigravity, or both in parallel with one merged report, with the engines,
  models and efforts named in the invocation or in the project profile, else
  asked for; there is no default. Use when the user asks for a review by
  Codex or by Neon ("codex review", "ревью кодексом", "neon review", "ревью
  неоном", "ревью обоими", "/cross-review"), optionally
  naming the scope: a branch, a PR, a commit or the uncommitted changes. A
  generic review request that names neither goes to /code-review instead.
license: MIT
metadata:
  author: Sentifold Inc
  version: "2.0.0"
  repository: https://github.com/sentifold/skills
---

# Cross review

One review of one scope by the **review engines**, one or both of `codex`
and `antigravity`, launched from Claude Code through each one's sibling
skill's helper. They are the engines the invocation names
("/cross-review codex neon", "обоими", "on both"), else the profile's
`Review engines:` line, else the profile's **counterpart** alone. With two,
both read-only runs start in parallel on the same scope, in one message,
each with its own log, and there is ONE report; with one, nothing differs
from a single review. **The engine, its model
and its effort have no default.** Each is taken, in this order: from the
invocation, when the person names it there (`codex`; `neon` or `antigravity`;
a model id; an effort); else from the project profile's "Provider policy"
(`.agents/project-workflow.md`); else **ask** the person — one batched
question for everything missing — and offer to create the profile from the
release's `templates/project-workflow.md` with the answer written into its
Provider policy, so the next run does not ask. Never fall back to Codex and
never insert a model. A profile may name, for example, `gpt-6.2-astra` at
`xhigh` for Codex or `gemini-4-neon` at `xhigh` for Antigravity.

What is fixed here, whatever was chosen:

| setting | `codex` | `antigravity` |
| --- | --- | --- |
| sandbox | `read-only` | `read-only` |
| mode | `--review` (`codex exec review`) | none: the prompt carries the review |
| deadline | `--timeout 3600` | `--timeout 3600` |

Do not substitute another model, effort or engine, not even after a failure.
Read each chosen engine's `SKILL.md` and runtime findings
([codex](../codex/references/runtime-findings.md),
[antigravity](../antigravity/references/runtime-findings.md)) once before the
first run; this skill adds only the choice above, the scope and the report.

## 1. Scope

Resolve exactly one scope in the target repository and name it in the prompt:

- **The user named a PR**: `gh pr view <n> --json baseRefName,headRefName,headRefOid`.
  Review `origin/<base>...<headRefOid>` (fetch first). If the head is not the
  current checkout, review it by those refs without checking it out.
- **The user named a commit**: that commit's own diff (`git show <sha>`).
- **The user said "uncommitted"**: staged, unstaged and untracked changes only.
- **Nothing named (default)**: the current branch against its base, plus any
  uncommitted changes. The base is the open PR's base when the branch has one
  (`gh pr view --json baseRefName`), otherwise the remote's default branch
  (`git symbolic-ref --short refs/remotes/origin/HEAD`). Use the merge base:
  `git diff origin/<base>...HEAD`.

An empty scope is not reviewed: tell the user there is nothing to review.
Review a ref that holds still, or a detached worktree of it: an Antigravity
run fails its tree check when anything else writes in the checkout meanwhile.
Its read-only sandbox lets a shell command write in the checkout and only
detects it afterwards, so when an Antigravity receipt is `FAILED` with
`tree_check: changed`, the other engine's run that read the same checkout
meanwhile is not coverage either: repeat both on a clean snapshot.

## 2. Launch

One command per selected engine, each with that engine's own helper path, a
log whose name carries the engine, and its own unused `--out`:

```bash
RUN="$TMPDIR/cross-review-$(date +%s)"          # one stamp for the whole review
# codex
bash "/absolute/path/to/loaded/codex/scripts/codex-ephemeral.sh" \
  --model <codex-model> --effort <codex-effort> --sandbox read-only --review \
  --timeout 3600 --cd /absolute/repository --out "$RUN-codex.md" \
  -- "<prompt>" > "$RUN-codex.log" 2>&1
# antigravity
bash "/absolute/path/to/loaded/antigravity/scripts/antigravity-ephemeral.sh" \
  --model <antigravity-model> --effort <antigravity-effort> --sandbox read-only \
  --timeout 3600 --cd /absolute/repository --out "$RUN-antigravity.md" \
  -- "<prompt>" > "$RUN-antigravity.log" 2>&1
```

When the profile's Provider policy names a CLI selection for an engine, add
`--cli <that value>` to that engine's command only: the model check
afterwards does not show which installation or account ran it.

Run each selected engine's command as its own `Bash` call with
`run_in_background: true`, never with `&`: one call for one engine, two calls
sent in the same message for two. The harness notifies you when each exits;
the report waits for all of them. Tell the user they are running, on which
engines, models and efforts, what scope they cover, and that a high-effort
review usually takes several minutes and can take up to an hour.

The prompt, in English, filled in for the resolved scope. The Antigravity
helper has no review mode, so its prompt must give every exact ref and diff
command of the scope (for the default scope: the merge-base diff, `git status
--short` and `git diff HEAD`), and it fetches nothing: its sandbox has no
network, so fetch the refs first.

```text
Review <scope in words>, which you can see with `<exact git command>`.
Read the repository's AGENTS.md (and CLAUDE.md, if present) first and hold the
change to the rules they state. Look for bugs the change introduces or makes
worse: wrong behaviour, broken contracts with callers, data loss, security
holes, races, missing error handling, and rule violations. Read the
surrounding code before claiming anything; do not report style preferences.
For each finding give: severity (high / medium / low), file:line, what is
wrong, and a concrete input or sequence that shows it fails. Order findings by
severity. If you find nothing, say "No findings" and list what you checked.
Do not modify any file.
```

## 3. Result

When a run exits, read the `CODEX_RUN_EXIT` or `ANTIGRAVITY_RUN_EXIT` line
in its log, then its `receipt.json`. Every named engine's run must pass these
checks; with two, wait for both and report a failed one beside the other's
findings, never as a review by both:

- `status` must be `DONE`, and the receipt's `model` and `reasoning_effort`
  must equal the model and effort chosen. If either differs, the review did
  not run at the chosen settings: say so and do not present its findings as
  this review. For Antigravity the `model` is verified, from the run's `init`
  event, and the effort is not: its receipt says
  `reasoning_effort_source: requested`, so report the effort as requested and
  unverified.
- A Codex `provider_error` of `Selected model is at capacity` is transient:
  retry once at the same settings with the scope narrowed to the files that
  matter, then report the failure. A run that passed on a narrower scope is
  reported with that coverage: what only the other engine read is named as
  read by it alone, never as the whole scope reviewed by both. An Antigravity receipt that failed on
  `tree_check: changed` or on `denied_actions` is reported with what the run
  changed or was denied. Any other failure (authentication, model not
  available to this account, timeout) is reported as it is, with the
  receipt's `diagnostic`.

## 4. Report

The engine's findings are a second opinion, not verified facts. For each one,
read the cited code and mark it **confirmed**, **not confirmed** (say why) or
**unclear**. Then give the user:

- per engine, the model and effort, the scope it reviewed and the commit it
  was reviewed at;
- the findings, most severe first, each with file:line, the engine's claim
  and your verdict; with two engines, merged and deduped into one list, each
  marked with the engine or engines that raised it;
- per engine, the receipt checks and the path of the full answer (the
  receipt's `output`).

Do not fix anything unless the user asks. A project's own rules (its
`AGENTS.md`) still decide what a fix, a test or a PR comment needs.
