# Sentifold skills onboarding

Goal: `/orchestrate` in the Claude desktop app or a HAPI session works in a participant's own
project, including its checks and an independent review.

1. **Access and version.** The participant checks Python 3.11+, Bash and the
   CLI of each runtime they use.
   They use the release the team agreed on (a tag or `main`).
   Authentication stays personal.
2. **Sources.** Run `install.py plan --runtime both` (or one runtime) and read the
   real source/destination paths. With dotfiles in place, transfer ownership of
   the shared packages only, as the README describes. Folders with personal
   edits are preserved; `--adopt NAME` is for explicitly chosen links.
3. **Install.** Run `apply`, then `doctor` with the same home/runtime roots.
   `doctor` checks the legacy duplicates in `~/.codex/skills` and, for Codex,
   `features.multi_agent` in `config.toml`; copies of the
   shared packages inside a project are checked by that project's own test.
   Installer state lives in
   `~/.local/share/sentifold-skills-state/` (the receipt and, during `apply`, the
   journal); an interrupted `apply` is recovered by the next `plan`/`apply`.
   The installer never changes model, auth, MCP or approval settings.
4. **New session.** Open the project and confirm that orchestrate and
   review-agent are discovered. Before implementing anything the agent must
   name the right project, base branch and checks.
5. **CLI check.** Select an available model explicitly. The helper records the
   actual CLI path/version and run ID. If the PATH binary does not support the
   selected model, check the installation; switching binaries is explicit. For
   the app distribution the `codex-code-mode-host` companion must ship with the
   same CLI. Neither the model nor a personal routing wrapper is replaced
   automatically.
6. **A real task.** Complete a small fix with a verifiable result, the real
   project checks and a review in both runtimes in use. Test the second
   provider separately. An unavailable CLI/auth, an early child finish and a
   missing SendMessage must produce recovery or an honest INCOMPLETE, never a
   hang or a fake successful review.
7. **Update and rollback.** Install a newer version from another checkout, then
   return to the previous one through its `install.py apply`. Run the usual
   dotfiles sync and `doctor` again: the old sources must not take the links
   back; if they do, `plan` names the entry and the action (restore, delete the
   recreated legacy link, or repeat `--adopt NAME`).
8. **Feedback.** The shared workflow is fixed by a PR to skills; product gates by
   a PR to the project; machine setup in its own configuration. Never edit the
   installed release in the middle of a product task.

## Connect a project

The procedure for any consumer. Every path below is inside the project
checkout.

1. **Install the pinned release per the README.** From a `sentifold/skills`
   checkout at a reviewed commit: `python3 install.py plan --runtime both`, then
   `apply` and `doctor` with the same `--home`/`--runtime`. The project's README
   says only that the shared skills must be installed; it carries no copy, pin
   or bootstrap of its own.
2. **Create the profile.** Copy `templates/project-workflow.md` from the release
   to the project's `.agents/project-workflow.md` (create `.agents/` if missing)
   and replace every `<placeholder>` with facts of that checkout: its base
   branch and the checks its `AGENTS.md` names. Delete an item that does not
   apply instead of leaving a guess; a profile never imports another project's
   commands. A filled example: `examples/project-workflow.md`.
3. **Codex: allow agents.** The review-agent topology
   (caller → `review-orchestrator`) needs `[features] multi_agent = true` in
   `config.toml`: the user-level `~/.codex/config.toml` (checked by `doctor`) or
   the project's `.codex/config.toml` (not read by `doctor`). Claude Code needs
   no configuration.
4. **Smoke.** Open a new session in the project in the Claude desktop app or
   HAPI and run `/orchestrate` on a tiny documentation change. In HAPI, a
   project whose `.mcp.json` server cannot connect names in its profile the
   setting that disables it in each lane worktree.
   Expected: the agent reads the profile and names the project's base and
   checks; it records `not-applicable:` with a reason for the runtime smoke;
   Final Review runs its own pass and each selected review engine's leg or ends honestly with
   `REVIEW INCOMPLETE` and a reason. If `## Provider policy` is left as `ask`
   or lacks the counterpart line, the run stops and asks for the engine, model
   and effort; that is expected. Answer explicitly or fill the section. An
   optional `Review engines:` line there names the engines that review, one
   or both, while the counterpart alone writes.
5. **Update and rollback.** A new revision: `install.py apply` from the new
   checkout with the same roots. Rollback: `install.py apply` from the previous
   checkout. Then `doctor` and the smoke from step 4. Sandbox and CI containers
   with their own home install the same release into that home.
6. **Where fixes go.** The shared workflow, scripts and template: a PR to
   `sentifold/skills`. A project's base, checks, executors and report paths: a
   PR to its `.agents/project-workflow.md`.

For a first project, record: participant, project, runtime and CLI version, skills
commit, check commands, a link to the real task/PR, the second-provider result,
and update/rollback. An empty item means an unverified part, not a PASS.

## Game authors

The Gamejam skills check a game against the platform's compatibility reference
and publish it. They need Python 3.11+ and nothing else from this list: what
`doctor` reports about git, gh, the Codex and Claude CLIs and Codex
`multi_agent` concerns the other skills.

1. **Install.** A fresh installation for an author:
   `python3 install.py plan --package gamejam-publish`, then `apply` and
   `doctor` with the same arguments. That also installs
   `gamejam-compatibility`. An installation made with the default selection
   picks both packages up on its next `apply`. One made with `--package` must
   name `gamejam-publish` together with the packages it already selects,
   because the selection is the desired state; run `plan` first and read it.
2. **Use.** In a new session in the game's directory, ask to check the game for
   Gamejam or to publish it. The agent signs the author in through the browser
   with a code. No password passes through the agent.
3. **Where things live.** The client is `lib/gamejam.py` in this checkout. It
   keeps the sign-in in `$XDG_CONFIG_HOME/gamejam` when that is an absolute
   path, else `~/.config/gamejam` (`%LOCALAPPDATA%\gamejam` on Windows), never
   inside a project. Uninstalling leaves the sign-in: ask the agent to sign out
   first.
