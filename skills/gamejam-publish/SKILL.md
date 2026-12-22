---
name: gamejam-publish
description: "Publish a game to Gamejam: check its compatibility, sign the author in through the browser, settle with the author which game it is, and publish a new version or a new game. Use when the user asks to publish, release, upload or submit a game to Gamejam. Not for general game development, builds, or deploying anywhere else."
---

# Publish a game to Gamejam

This skill requires `gamejam-compatibility`. Its
[client reference](../gamejam-compatibility/references/client.md) describes
every command used here. Read it before the first command.

`PROJECT` is the game's directory. The author decides:
- what is published;
- which game it is;
- whether a new game is created.

Nothing is uploaded or published without the author's word.

## Flow

1. **Reference.** Run `reference`. When it fails, stop.

2. **Manifest.** If `gamejam.json` is missing, prepare it with the author from
   the reference's manifest section, without `game`.

3. **Build and inventory.** Build with the project's own build command. Run
   `inventory "$PROJECT"`, and keep its `files` and `snapshot` as A. Show the
   author the files that will be sent, and the `game` the manifest names, if
   any.

4. **Compatibility.** Run the
   [compatibility review](../gamejam-compatibility/SKILL.md) on this build.
   - On any `unsupported` finding, stop and ask whether to improve
     compatibility. If the author declines, nothing is uploaded or published.
   - After accepted improvements, rebuild, then repeat steps 3 and 4.

5. **Account.** Run `whoami`.
   - **If nobody is signed in:** run `login`, show the code with the link, and
     run `login --wait <signIn>` while it exits 3.
     - On `ended`, say the code is no longer valid and ask before starting
       again.
     - On `denied`, report it.
   - **After any sign-in,** run `whoami` again.
   - Show the account and origin. Its `userId` is `U` for every later command.

6. **Which game.**
   - **The manifest names a game:** look for it in `games --account U`.
     - **Found:** say "this publishes an update to <title> (<slug>)", because a
       project copied from another names that other game. Go on only on the
       author's word.
     - **Not found:** it may come from a copied project, from a first build that
       failed, or from someone else's game. Its absence from the list does not
       make the name free. Ask whether to create it as a new game or to choose
       another target.
   - **The manifest names no game:** run `match "$PROJECT" --snapshot A
     --account U` and `games --account U`.
     - Offer a candidate as "update <title> (<slug>)".
     - Create a new game only on the author's word, with a slug they confirm
       that passes the reference's `manifest.game` rule.

7. **Record the target.**
   - **If the manifest already names the confirmed slug,** change nothing and
     use A.
   - **Otherwise:**
     1. Run `inventory` again. It must still print A's snapshot; if not, the
        project changed since the review, so go back to step 3.
     2. Write `"game": "<slug>"` into `gamejam.json`, as its first member, or by
        replacing the existing `game` value on the author's word. Change no other
        byte, and show the author the change.
     3. Run `inventory` again, as B. Its `files` must equal A's, and its `game`
        must be the slug; otherwise go back to step 3.
     4. Use B.

8. **Publish.** Run `publish "$PROJECT" --snapshot <A or B> --account U`, adding
   `--new` for a new game. On exit 3, run `wait <id> --account U` while it exits
   3. Handle each answer by the command that gave it.
   - **From `publish`:**
     - **The project changed:** take a new inventory, and get the author's
       review again.
     - **A conflict with `candidates`:** the author makes one explicit decision.
       Either update a candidate (go back to step 6 to name and record it), or
       confirm a distinct new game, and only then run with `--allow-duplicate`.
     - **A conflict without candidates:** that game name is unavailable. The
       author picks another slug, and step 7 records it.
     - **`404` on an update:** the named game is not the author's. Go back to
       step 6. Never turn an update into `--new` on your own.
     - **An upload failure:** report it. Running `publish` again is safe.
     - **`mayHaveAccepted`:** show `submissions --account U`. Get the author's
       word before publishing again.
   - **From `wait`:** an account mismatch or a `404` means the submission cannot
     be read under this sign-in. Keep the id and never submit again. Run
     `whoami`, tell the author, and follow the id under the account that made
     it.
   - **An account mismatch anywhere:** show the new account, and repeat the
     decisions made under the old one.

9. **Report** the release counter, version and audience as returned.
   - An `unchanged` release may already be public.
   - A new release is in the private part, visible to accounts with access,
     and an admin makes it public.
   - A rejected build: report the diagnostics as the compatibility skill
     describes, and offer to fix them.
   - `failure: infrastructure`: say it is a failure on Gamejam's side. It may
     need an admin before the same project can succeed.

The game recorded in `gamejam.json` is how later sessions know what this
project publishes to: it was written before the submission, so it stays right
after any interruption.
