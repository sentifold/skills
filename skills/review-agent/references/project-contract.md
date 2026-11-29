# Target project contract

A globally installed skill supplies the method. The target checkout supplies
its product facts and policies. Read the governing instructions and relevant CI
before acting; the optional `.agents/project-workflow.md` gathers local workflow
policy without duplicating the shared skills. Its absence is supported.

Interpret a profile as Markdown instructions, not executable configuration.
Relative paths in the profile resolve against the target repository root.
Relative links in a shared skill resolve against that skill's real installed
location. A project may refer to installed sibling skills by skill name; it
must not assume those packages were copied into its own `.agents/skills`.

Use the runtime's explicit bindings in the session instructions for a shared
skill's tool references only when they preserve the required behavior, gates,
stop conditions and consent boundaries and rely on capabilities actually
exposed.

Useful profile sections:

- Architecture maps and the conditions requiring their updates.
- Compatibility, supported environments, and deployment contracts.
- Scope/base/stack conventions and allowed delivery actions.
- Validation commands by changed surface, required readiness floor, and where
  generated output belongs.
- Runtime-test routing, clean-state isolation, shared machine coordination,
  expensive-operation or device requirements, and profiling authorization.
- Review guidance: project common docs, a mapping from built-in lens names to
  replacement or supplemental paths, and optional measured escape statistics.
- `## Provider policy`: see below.
- PR template, local publishing helper, and artifact/report expectations.

## Provider policy

The shared review's cross-provider leg needs an explicit model: the provider
helpers refuse to run without `--model` and read no config-file default, and
the skill never hardcodes one. A project that wants unattended runs (a chained
orchestrate Final Review gate, CI-style invocations) is expected to carry a
`## Provider policy` section naming, per provider leg, the exact model and
effort, plus an optional CLI selection per engine when its default executable
is wrong:

```markdown
## Provider policy

- Counterpart for a Claude Code driver: `<codex or antigravity>`.
- Review engines: `<codex, antigravity or both>`   # optional, see below
- Codex leg: model `<exact model id>`, effort `<effort>`.
- Claude leg: model `<exact model id>`, effort `<effort>`.
- Codex sandbox: danger-full-access (bubblewrap denied)   # optional, see below
```

A Claude Code driver's counterpart has no default. The policy line
`Counterpart for a Claude Code driver: codex` or `... antigravity` names the
engine, through the skill of that name, with its model and effort on the
`Codex leg:` line or an `Antigravity leg:` line of the same form. The
counterpart validates designs and writes. The optional `Review engines:` line
names the engines that give the cross-provider read at every review step,
each with a leg line of its own; without it they are the counterpart alone.
The two may be disjoint
(`Counterpart: codex`, `Review engines: antigravity`): the legs are then the
native pass plus each named review engine, nothing added. The counterpart
line is needed only by the workflows that design or write: without it
`orchestrate` and `delegate` ask the person on every run that does not name
the engine in its invocation. A standalone review (`cross-review`, a direct
`review-agent`) runs on `Review engines:` alone; with neither line
`cross-review` asks, and `review-agent` from Claude Code, which does not ask
on its own, reports its cross-provider leg blocked unless its caller names
the engine. A CLI selection is per engine.

The skill reads this section, lets the user's explicit instruction for a run
override it, and otherwise asks; without the section every chained gate stops
at that question. Judgment work belongs on strong tiers, so a policy naming a
fast/cheap tier makes every run it drives report itself as degraded.

The optional `Codex sandbox:` line authorizes the review's cross-provider leg
to run Codex under `--sandbox danger-full-access` on Linux hosts where
bubblewrap cannot create user namespaces and a sandboxed run would read
nothing while still answering (see the codex skill's
`references/runtime-findings.md`). It is a per-project statement that the
project's hosts are known to deny namespaces; the leg still puts a hard
read-only constraint in the prompt, checks `git status --porcelain` before and
after, and reports the sandbox as prompt-enforced. Without the line the leg
must stay sandboxed and report INCOMPLETE on such a host.

Keep evidence separate from policy: a list of required checks is not a test
receipt. A measured risk weight from one project is not a generic default.
Read referenced local instructions; do not fabricate missing paths or treat
unavailable checks as waived. Existing user authorization carries across the
workflow, while genuine unresolved scope choices or required approvals remain
with the user.

If profile and root instructions disagree, honor the applicable instruction
hierarchy, surface the conflict and ask only when it affects the task. A profile
cannot grant rights the user or runtime withheld.
