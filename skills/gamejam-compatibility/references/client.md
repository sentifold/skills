# Gamejam client

Both Gamejam skills use one client, `lib/gamejam.py` in this skills checkout. It
talks to the Gamejam creator API and reads projects. It never writes a project
and never opens a browser.

## Running it

`SKILL_DIR` is the real directory of the loaded `SKILL.md`, with symlinks
resolved (an installed skill is a link into the checkout):

```bash
SKILL_DIR=$(python3 -I -S -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "/absolute/path/to/loaded/skill")
GAMEJAM="$SKILL_DIR/../../lib/gamejam.py"
python3 -I -S "$GAMEJAM" whoami
```

**Interpreter.**
- Always run it as `python3 -I -S`. The flags keep the project's Python
  environment, `PYTHON*` variables and startup hooks out of the client.
- `python3` is the author's installed interpreter, Python 3.11 or later. On
  Windows it must be a real interpreter, not the Store alias.

**Environment.**
- The client needs the network.
- It keeps its sign-in under the user's home directory. A sandboxed runtime runs
  it with the permission it asks for.
- Use one environment for a whole conversation. The API origin is
  `https://api.sentifold.ai`, or `GAMEJAM_API_URL` when the author points it
  elsewhere.

**Timeouts.** Give every command a timeout above 90 seconds. `login --wait` and
`wait` return within about 60 seconds, plus at most one lock wait and one request.

## Output and exit codes

Each command prints one JSON object on stdout. `reference` is the exception: it
prints the document. Progress goes to stderr: a submission's id as soon as it is
accepted, and upload counts.

| Exit | Meaning |
| --- | --- |
| 0 | done |
| 1 | failed or refused; `error.message` says why |
| 2 | usage |
| 3 | not finished: run the command in `next` |

Errors carry these fields when they apply:
- `status` and `code`, the server's;
- `candidates`, on a conflict;
- `account`, the signed-in account on a mismatch;
- `snapshot`, the current one when the project changed;
- `mayHaveAccepted`.

On a creator route, `401` means sign in again, and `403` means the account has
no creator access. Upload failures say nothing about either.

## Commands

| Command | Does | Result |
| --- | --- | --- |
| `login` | starts a browser sign-in | `signIn`, `userCode`, `verificationUri`, `verificationUriComplete`, `expiresAt` |
| `login --wait <signIn>` | waits for the person's approval | `status`: `approved` (0), `pending` (3), `denied` (1) or `ended` (1) |
| `logout` | ends this origin's sign-in, whichever account it is | `signedOut`, `revoked` (`null` when there was none) |
| `whoami` | shows the signed-in account | `userId`, `email`, `origin` |
| `reference` | fetches the compatibility reference | the document on stdout; the builder's `id`, `revision`, `hostContract` on stderr |
| `games --account U` | lists the author's games | `game`, `title`, `latestRelease`, `public` |
| `inventory <project>` | lists exactly what would be sent | `title`, `game`, `dist`, `files`, `totals`, `snapshot` |
| `match <project> --snapshot S --account U` | finds the author's games like this project | `candidates`: `game`, `title`, `reason` |
| `check <project> --snapshot S --account U` | uploads and submits a server check | the queued `submission` (3) |
| `publish <project> --snapshot S --account U [--new [--allow-duplicate]]` | uploads and publishes the game the manifest names | `unchanged` (0), the queued `submission` (3), or an error |
| `wait <id> --account U` | follows a submission | `submission`: `published` or `passed` (0), `failed` (1), `queued` or `building` (3) |
| `submissions --account U` | lists the author's 50 newest submissions | `submissions` |

### The account

`U` is the `userId` that `whoami` printed and the author saw.
- Every command that uses the sign-in, except `whoami` and `logout`, takes
  `--account U`.
- It checks that account first and stops when another one is signed in.
- After every sign-in, run `whoami` and show the author the account and origin.

### The snapshot

`inventory` prints `snapshot`, a digest of every listed path, size and content
digest and of the manifest's bytes. `match`, `check` and `publish` take it, and
send nothing when the project no longer matches. Show the author the inventory
that a snapshot stands for before using it.

### Publishing

`publish` targets the game named by `game` in `gamejam.json`, sending the
manifest byte for byte.
- Without `--new`, it updates that game.
- With `--new`, it creates it.
- `--allow-duplicate` goes only with `--new`, after the author's explicit
  decision about the candidates of a conflict.

An `unchanged` answer means that publication is already the game's highest
release.

**A lost answer.** If the answer is lost after the request was sent, the error
says `mayHaveAccepted`. Run `submissions` and ask the author before publishing
again: a second update can make a second release.

### Diagnostics

A failed submission lists up to 50 diagnostics:
- `rule` (or null), `severity`, `message`, `file` (or null) and `line` (or null);
- `message` is the rule's fix from the reference of the builder that built the
  submission, never text from the build;
- when there are more than 50, the last one has a null rule and says how many are
  not shown.

## Signing in

Run `login`, then show the person `userCode` together with
`verificationUriComplete`. Say that the page asks them to confirm that code.
Then run `login --wait <signIn>` while it exits 3.

- Never ask for a password, and never read or copy the client's state file.
- `ended` means the code can no longer be approved: it expired, a later sign-in
  replaced it, or the person signed out. Ask before starting again, because
  another run may be signing in.
- The sign-in lasts 30 days. `logout` ends it locally first, then on the server;
  `revoked` says whether the server confirmed.

## What the client defends, and what it does not

**What it refuses to read or send:**
- an output directory (`dist`) that leaves the project, reaches the `card/`
  folder or aliases it;
- links and anything that is not a regular file or a directory;
- a project that changed since the reviewed snapshot.

**Card art.** It reads only the art the manifest names under `card/`. Art named
elsewhere is not read: the builder judges it.

**Its sign-in.** It keeps the sign-in in a private state directory under the
user's home:
- `$XDG_CONFIG_HOME/gamejam` or `~/.config/gamejam`;
- `%LOCALAPPDATA%\gamejam` on Windows.

The rules for that directory:
- It refuses that state when it would lie inside a Gamejam project, or when a
  state file has a second name (a hard link).
- On macOS and Linux it refuses a state directory or file that is not the user's,
  or that is open to group or others.
- ACL entries are not inspected, and on Windows an existing directory's access
  list is not inspected.

**What it keeps out of every output:** the sign-in token, device codes and upload
addresses. The token is sent only to the API origin that issued it, never to
upload addresses.

**What it sends under the account:** only to the account the author confirmed,
and only files whose digests the author reviewed.

**It does not defend against:**
- another program running as the same user;
- the project's own build, which the agent runs as the author's command;
- an origin the author configured.

The skill records which game a project publishes to; the reference judges
compatibility.
