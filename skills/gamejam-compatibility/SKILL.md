---
name: gamejam-compatibility
description: "Check a game project against the Gamejam platform's compatibility reference and, on the author's word, run a server check of its build. Use when the user asks whether a game works on Gamejam, or to check, review or prepare a game for Gamejam. Not for general game development, engine questions or gameplay changes."
---

# Check a game for Gamejam

The authority is the reference the Gamejam API serves, fetched fresh. Never
review from memory. The client and its commands are described in the
[client reference](references/client.md). Read it before the first command.

`PROJECT` is the game's directory, the one that holds `gamejam.json` or will.

## Flow

1. **Reference.** Run `reference`. When it fails, say that the reference is
   unavailable and stop.
2. **Review.**
   - **With a build and `gamejam.json`:** run `inventory "$PROJECT"`. Apply
     every rule's `Detect:` to the built output and the sources.
   - **Otherwise:** review what exists, and name the rules left unevaluated
     because they need a build or the manifest.
3. **Report by rule:** id, status, where, and the reference's `Fix:`. An
   `unsupported` finding blocks publishing.
4. **Server check.** Offer it. It needs `gamejam.json`, a build and a sign-in,
   and it uploads the built files. Run it only on the author's word:
   1. Run `inventory`, if it has not been run on this build. Show the files.
      Its `snapshot` is `S`.
   2. Run `whoami`. If it fails because nobody is signed in, sign in as the
      client reference describes. Then run `whoami` again, and show the account
      and origin. Its `userId` is `U`.
   3. Run `check "$PROJECT" --snapshot S --account U`, then
      `wait <id> --account U` while it exits 3.
      - **`mayHaveAccepted`, or `check` cut off by its timeout:** it may have
        submitted. Show `submissions --account U`, and follow with `wait` only
        the submission the author recognizes as this check.
      - **Refused with `429`:** report the limit its message names. Another
        submission in progress is not this check.
   4. Report the diagnostics as below.

## Diagnostics

- Report every diagnostic by rule id, severity, `file` and `line`, with its
  `message` as the fix. Never expect the offending value in `message`.
- Inspect the local files only when `inventory` still gives the snapshot that
  was submitted, and apply a rule's `Detect:` only when the fetched reference
  has the rule.
  - Read `file` at `line`, and apply the rule's `Detect:` there.
  - When `file` or `line` is null, locate the fault with the rule's `Detect:`.
- When the submission's builder revision differs from the fetched reference,
  say so.
- When the last diagnostic counts the ones not shown, find the rest with your
  own review against the reference.
- `failure: infrastructure` is a failure on Gamejam's side, not the author's.
  Say so; it may need an admin.

A server check never publishes. Checking is not consent to publish: that is the
[publishing skill](../gamejam-publish/SKILL.md)'s flow.
