"""The Gamejam client and skills, exercised against a local fake of the creator API."""
from __future__ import annotations

import base64
from contextlib import redirect_stdout
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

import install


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "lib" / "gamejam.py"
PACKAGES = ("gamejam-compatibility", "gamejam-publish")
POSIX = os.name != "nt"
SLACK = 0.05
DEVICE, TOKEN, ME, SESSION = "/api/auth/device", "/api/auth/device/token", "/api/creator/me", "/api/creator/session"
COMPATIBILITY, GAMES, MATCH = "/api/creator/compatibility", "/api/creator/games", "/api/creator/games/match"
UPLOADS, SUBMISSIONS, PUT = "/api/creator/uploads", "/api/creator/submissions", "/upload/"
BUILDER = {"id": "a" * 64, "revision": "r1", "hostContract": 1}
DRIVER = ("import json, sys\n"
          "sys.path.insert(0, sys.argv[1])\n"
          "import gamejam\n"
          "exec(sys.argv[2])\n"
          "sys.exit(gamejam.main(sys.argv[3:]))\n")
FULL_DISK = "import os\ndef full(*args):\n    raise OSError(28, 'No space left on device')\nos.replace = full\n"
BLOCK = 16 << 10
BLOCK_WRITES = ("import socket\n"
                "whole = socket.socket.sendall\n"
                "def sendall(self, data, *rest):\n"
                f"    if len(data) > {BLOCK}:\n"
                "        raise AssertionError('one write carried a whole body')\n"
                "    return whole(self, data, *rest)\n"
                "socket.socket.sendall = sendall\n")


def iso(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def error(status: int, code: str, message: str = "", **members):
    return status, {"error": {"code": code, "message": message, **members}}


def closed(value, required, optional=()) -> bool:
    return isinstance(value, dict) and set(required) <= set(value) <= set(required) | set(optional)


def entries(value, members=("path", "sha256", "bytes")) -> bool:
    return isinstance(value, list) and all(closed(item, members) for item in value)


def matches(request, method, route) -> bool:
    return request.method == method and (request.route == route or route.endswith("/") and request.route.startswith(route))


def tree(root: Path) -> dict:
    found = {}
    for directory, folders, files in os.walk(root):
        for name in folders + files:
            path = Path(directory, name)
            info = path.lstat()
            found[path.relative_to(root).as_posix()] = path.read_bytes() if stat.S_ISREG(info.st_mode) else info.st_mode
    return found


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Request:
    def __init__(self, handler):
        length = handler.headers.get("Content-Length")
        self.method, self.target = handler.command, handler.path
        self.route = self.target.split("?", 1)[0]
        self.headers = list(handler.headers.items())
        self.body = handler.rfile.read(int(length)) if length else b""
        self.at = time.time()

    def header(self, name):
        return next((value for key, value in self.headers if key.lower() == name.lower()), None)

    @property
    def json(self):
        return json.loads(self.body, parse_int=lambda text: int(text) if len(text) < 30 else text, parse_float=str)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.fake.serve(self)

    do_POST = do_PUT = do_DELETE = do_GET


class Fake:
    """The creator API in the wire's shapes, with hooks for the answers a test needs."""

    def __init__(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.fake = self
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.lock = threading.Lock()
        self.requests, self.hooks, self.polls, self.urls, self.devices = [], [], [], [], []
        self.tokens, self.submissions, self.stored = {}, {}, set()
        self.games, self.candidates, self.unchanged = [], [], None
        self.user, self.user_code, self.expires_in, self.interval = "user-1", "WXYZ-2345", 600, 1
        self.uri, self.complete = "https://example.com/device", None
        self.document = "# Compatibility\n"
        self.instruction = self.default_instruction
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def reset(self):
        with self.lock:
            self.requests.clear()
        self.hooks.clear()
        self.stored.clear()
        self.submissions.clear()
        self.instruction = self.default_instruction

    def issue(self, user="user-1"):
        token = f"tok-{secrets.token_urlsafe(18)}"
        self.tokens[token] = user
        return token

    def on(self, method, route, answer, times=None):
        """Answer matching requests with answer, or with what it returns for the request (None falls through)."""
        left = [times]

        def hook(request):
            if not matches(request, method, route):
                return None
            if left[0] is not None:
                if not left[0]:
                    return None
                left[0] -= 1
            return answer(request) if callable(answer) else answer

        self.hooks.append(hook)

    def seen(self, method, route):
        return [request for request in self.requests if matches(request, method, route)]

    def serve(self, handler):
        request = Request(handler)
        with self.lock:
            self.requests.append(request)
        answer = None
        for hook in list(self.hooks):
            answer = hook(request)
            if answer is not None:
                break
        self.send(handler, self.answer(request) if answer is None else answer)

    def send(self, handler, answer):
        handler.close_connection = True
        if answer == "drop":
            return
        truncate = answer[0] == "truncate"
        status, body, headers = (tuple(answer[1:] if truncate else answer) + ({},))[:3]
        data = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode()
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(data)))
        if data:
            handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        handler.wfile.write(data[:len(data) // 2] if truncate else data)

    def answer(self, r):
        if r.method == "PUT" and r.route.startswith(PUT):
            digest = r.route[len(PUT):]
            if digest in self.stored:
                return 412, None
            if sha(r.body) != digest:
                return 400, None
            self.stored.add(digest)
            return 200, None
        if r.method == "POST" and r.header("Content-Type") != "application/json":
            return error(415, "VALIDATION", "JSON content type required")
        if (r.method, r.route) == ("POST", DEVICE):
            return self.device(r.json)
        if (r.method, r.route) == ("POST", TOKEN):
            return self.poll(r)
        if (r.method, r.route) == ("GET", COMPATIBILITY):
            return 200, {"builder": BUILDER, "document": self.document}
        bearer = r.header("Authorization") or ""
        if (r.method, r.route) == ("DELETE", SESSION):
            return (204, None) if bearer else error(401, "UNAUTHORIZED")
        user = self.tokens.get(bearer[len("Bearer "):]) if bearer.startswith("Bearer ") else None
        if user is None:
            return error(401, "UNAUTHORIZED", "a creator sign-in is required")
        body = r.json if r.body else None
        if (r.method, r.route) == ("GET", ME):
            return 200, {"userId": user, "email": f"{user}@example.com"}
        if (r.method, r.route) == ("GET", GAMES):
            return 200, {"games": self.games}
        if (r.method, r.route) == ("POST", MATCH):
            if not closed(body, ["title", "files"]) or not entries(body["files"]):
                return error(400, "VALIDATION", "invalid match request")
            return 200, {"candidates": self.candidates}
        if (r.method, r.route) == ("POST", UPLOADS):
            if not closed(body, ["files"]) or not entries(body["files"], ("sha256", "bytes")):
                return error(400, "VALIDATION", "invalid uploads request")
            return self.uploads(body["files"])
        if (r.method, r.route) == ("POST", SUBMISSIONS):
            return self.submit(user, body)
        if (r.method, r.route) == ("GET", SUBMISSIONS):
            return 200, {"submissions": [item["view"] for item in self.submissions.values() if item["user"] == user][::-1]}
        if r.method == "GET" and r.route.startswith(SUBMISSIONS + "/"):
            found = self.submissions.get(r.route[len(SUBMISSIONS) + 1:])
            if found is None or found["user"] != user:
                return error(404, "NOT_FOUND", "submission not found")
            return 200, {"submission": found["view"]}
        return error(404, "NOT_FOUND", "no such route")

    def device(self, body):
        if not closed(body, ["client"]) or not closed(body["client"], ["name", "version"]):
            return error(400, "VALIDATION", "invalid device request")
        code = f"dev-{secrets.token_urlsafe(18)}"
        self.devices.append(code)
        complete = self.uri + "#" + self.user_code if self.complete is None else self.complete
        return 200, {"deviceCode": code, "userCode": self.user_code, "verificationUri": self.uri,
                     "verificationUriComplete": complete, "expiresIn": self.expires_in, "interval": self.interval}

    def poll(self, r):
        if not closed(r.json, ["deviceCode"]):
            return error(400, "VALIDATION", "invalid token request")
        answer = self.polls.pop(0) if self.polls else "pending"
        answer = answer(r) if callable(answer) else answer
        if answer == "approved":
            return 200, {"status": "approved", "token": self.issue(self.user), "expiresAt": iso(time.time() + 30 * 86400)}
        return (200, {"status": answer}) if answer in ("pending", "denied", "expired") else answer

    def default_instruction(self, digest, size):
        headers = [("Host", f"127.0.0.1:{self.port}"), ("If-None-Match", "*"),
                   ("X-Amz-Checksum-Sha256", base64.b64encode(bytes.fromhex(digest)).decode())]
        if size:
            headers.append(("Content-Length", str(size)))
        return "PUT", f"{self.origin}{PUT}{digest}?X-Amz-Credential=a%2Fb%3D&X-Amz-Signature={secrets.token_hex(16)}", headers

    def uploads(self, files):
        items, listed = [], set()
        for item in files:
            digest = item["sha256"]
            if digest in listed or digest in self.stored:
                continue
            listed.add(digest)
            method, url, headers = self.instruction(digest, item["bytes"])
            self.urls.append(url)
            pairs = ",".join(f"{json.dumps(name)}:{json.dumps(value)}" for name, value in headers)
            items.append(f'{{"sha256":"{digest}","upload":{{"method":{json.dumps(method)},"url":{json.dumps(url)},'
                         f'"headers":{{{pairs}}},"expiresAt":"{iso(time.time() + 900)}"}}}}')
        return 200, ('{"missing":[' + ",".join(items) + "]}").encode()

    def submit(self, user, body):
        envelopes = {"publish": (["mode", "game", "manifest", "files"], ["mode", "newGame", "manifest", "files"]),
                     "check": (["mode", "manifest", "files"],)}
        mode = body.get("mode") if isinstance(body, dict) else None
        if (not any(closed(body, members) for members in envelopes.get(mode, ()))
                or "newGame" in body and not closed(body["newGame"], ["game"], ["allowDuplicate"])
                or not isinstance(body["manifest"], dict) or "dist" not in body["manifest"]
                or not body["files"] or not entries(body["files"])):
            return error(400, "VALIDATION", "invalid submission request")
        missing = {item["sha256"] for item in body["files"]} - self.stored
        if missing:
            return error(400, "VALIDATION", f"{len(missing)} inputs are missing", field="files")
        if mode == "publish" and self.unchanged is not None:
            return 200, {"unchanged": True, "release": self.unchanged}
        if any(item["user"] == user and item["view"]["state"] in ("queued", "building") for item in self.submissions.values()):
            return error(429, "RATE_LIMITED", "one active submission per author")
        return 201, {"submission": self.accept(user, body)}

    def accept(self, user, body):
        with self.lock:
            identifier = f"sub-{len(self.submissions) + 1:04d}"
            target = body.get("game") or body.get("newGame", {}).get("game")
            view = {"id": identifier, "mode": body["mode"], "game": target if body["mode"] == "publish" else None,
                    "state": "queued", "failure": None, "builder": BUILDER, "release": None, "diagnostics": [],
                    "createdAt": iso(time.time()), "finishedAt": None}
            self.submissions[identifier] = {"user": user, "view": view}
        return view

    def finish(self, identifier, state, failure=None, release=None, diagnostics=()):
        self.submissions[identifier]["view"].update(state=state, failure=failure, release=release,
                                                    diagnostics=list(diagnostics), finishedAt=iso(time.time()))


class Run:
    def __init__(self, code, out, err):
        self.code, self.out, self.err = code, out, err

    @property
    def data(self):
        return json.loads(self.out)

    @property
    def message(self):
        return self.data["error"]["message"]


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gamejam ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.config = self.home / "config"
        self.home.mkdir()
        self.state = self.config / "gamejam"
        self.fake = self.start_fake()

    def start_fake(self):
        fake = Fake()
        self.addCleanup(fake.stop)
        return fake

    def env(self, origin=None, config=None, **extra):
        env = {key: value for key, value in os.environ.items() if key not in ("SSLKEYLOGFILE", "GAMEJAM_API_URL")}
        config = str(config or self.config)
        env.update(HOME=str(self.home), XDG_CONFIG_HOME=config, LOCALAPPDATA=config,
                   GAMEJAM_API_URL=origin or self.fake.origin, **extra)
        return env

    def command(self, args, prelude):
        return [sys.executable, "-I", "-S", "-c", DRIVER, str(CLIENT.parent), prelude, *map(str, args)]

    def client(self, *args, prelude="", env=None):
        result = subprocess.run(self.command(args, prelude), env=env or self.env(), capture_output=True, timeout=120)
        return Run(result.returncode, result.stdout, result.stderr)

    def spawn(self, *args, prelude="", env=None):
        process = subprocess.Popen(self.command(args, prelude), env=env or self.env(),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.reap, process)
        return process

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
        for pipe in (process.stdout, process.stderr):
            pipe.close()
        process.wait()

    @staticmethod
    def finish(process):
        out, err = process.communicate(timeout=120)
        return Run(process.returncode, out, err)

    def hold_lock(self):
        holder = self.spawn(prelude="import time\nwith gamejam.Store():\n    print('held', flush=True)\n    time.sleep(120)\n")
        self.assertEqual(holder.stdout.readline().strip(), b"held")
        return holder

    def symlink(self, link, target):
        try:
            os.symlink(target, link, target_is_directory=Path(target).is_dir())
        except OSError as failure:
            self.skipTest(f"symbolic links are unavailable: {failure}")

    def project(self, manifest=None, files=None, name="game"):
        root = self.base / name
        root.mkdir()
        self.write_manifest(root, {"title": "Example game", "dist": "dist"} if manifest is None else manifest)
        for path, data in ({"dist/index.html": b"<html></html>\n"} if files is None else files).items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return root

    @staticmethod
    def write_manifest(root, manifest):
        (root / "gamejam.json").write_bytes(manifest if isinstance(manifest, bytes) else json.dumps(manifest, indent=2).encode())

    def inventory(self, root):
        run = self.client("inventory", root)
        self.assertEqual(run.code, 0, run.out + run.err)
        return run.data

    def publish(self, root, *extra, snapshot=None):
        snapshot = snapshot or self.inventory(root)["snapshot"]
        return self.client("publish", root, "--snapshot", snapshot, "--account", "user-1", *extra)

    def check(self, root, snapshot=None):
        return self.client("check", root, "--snapshot", snapshot or self.inventory(root)["snapshot"], "--account", "user-1")

    def read_state(self):
        path = self.state / "state.json"
        return json.loads(path.read_bytes()) if path.exists() else None

    def write_state(self, state):
        self.state.mkdir(parents=True, exist_ok=True)
        if POSIX:
            os.chmod(self.state, 0o700)
        fd = os.open(self.state / "state.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle)

    def sign_in(self, user="user-1", token=None):
        token = token or self.fake.issue(user)
        state = self.read_state() or {"origins": {}}
        state["origins"][self.fake.origin] = {"credential": {"token": token, "expiresAt": time.time() + 86400, "signIn": "fixture"}}
        self.write_state(state)
        return token

    @staticmethod
    def pending(sign_in, expires_at=None):
        return {"signIn": sign_in, "deviceCode": f"dev-{secrets.token_urlsafe(9)}", "userCode": "WXYZ-2345",
                "verificationUri": "https://example.com/device", "verificationUriComplete": "https://example.com/device#WXYZ-2345",
                "expiresAt": expires_at or time.time() + 600, "interval": 1, "nextPollAt": 0}


class LoginTests(Case):
    """login"""

    def test_login_shows_the_code_and_both_addresses_and_polls_nothing(self):
        self.sign_in()
        run = self.client("login")
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(run.data["userCode"], self.fake.user_code)
        self.assertEqual(run.data["verificationUriComplete"], f"{self.fake.uri}#{self.fake.user_code}")
        self.assertEqual(run.data["next"], f"login --wait {run.data['signIn']}")
        [request] = self.fake.requests
        self.assertEqual((request.method, request.route, request.json),
                         ("POST", DEVICE, {"client": {"name": "Gamejam skills", "version": "1"}}))
        self.assertIsNone(request.header("Authorization"))
        self.assertNotIn(self.fake.devices[0].encode(), run.out + run.err)

    def test_unsafe_verification_addresses_are_refused_and_nothing_is_shown(self):
        cases = {"plain http": ("http://example.com/device", None),
                 "user information": ("https://someone@example.com/device", None),
                 "fragment": ("https://example.com/device#x", None),
                 "another complete address": ("https://example.com/device", "https://other.example.com/device#WXYZ-2345"),
                 "code missing": ("https://example.com/device", "https://example.com/device"),
                 "non-ASCII character": ("https://example.com/d\u00e9vice", None),
                 "control character": ("https://example.com/de\tvice", None)}
        for name, (uri, complete) in cases.items():
            with self.subTest(name):
                self.fake.uri, self.fake.complete = uri, complete
                run = self.client("login")
                self.assertEqual(run.code, 1)
                self.assertNotIn(b"example", run.out)
                self.assertNotIn(self.fake.user_code.encode(), run.out)
                self.assertIsNone(self.read_state())

    def test_wait_polls_at_the_stored_time_and_an_interval_after_each_receipt(self):
        stored = []

        def delayed(request):
            stored.append(self.read_state()["origins"][self.fake.origin]["pending"]["nextPollAt"])
            time.sleep(0.5)
            return "pending"

        self.fake.polls = [delayed, error(429, "RATE_LIMITED"), "approved"]
        sign_in = self.client("login").data["signIn"]
        run = self.client("login", "--wait", sign_in)
        self.assertEqual((run.code, run.data["status"]), (0, "approved"), run.err)
        [device], polls = self.fake.seen("POST", DEVICE), self.fake.seen("POST", TOKEN)
        self.assertEqual(len(polls), 3)
        self.assertGreaterEqual(polls[0].at, device.at + 1 - SLACK)
        self.assertGreater(stored[0], polls[0].at)
        self.assertGreaterEqual(polls[1].at, polls[0].at + 1.5 - SLACK)
        self.assertGreaterEqual(polls[2].at, polls[1].at + 1 - SLACK)
        self.assertTrue(all(request.header("Authorization") is None for request in self.fake.requests))
        self.assertEqual(self.read_state()["origins"][self.fake.origin]["credential"]["signIn"], sign_in)

    def test_a_sign_in_that_replaces_a_credential_asks_the_server_to_end_it(self):
        def approve():
            sign_in = self.client("login").data["signIn"]
            self.fake.polls = ["approved"]
            return self.client("login", "--wait", sign_in)

        def stored():
            return self.read_state()["origins"][self.fake.origin]["credential"]["token"]

        first = approve()
        self.assertEqual((first.code, first.data.get("revoked")), (0, None))
        self.assertEqual(self.fake.seen("DELETE", SESSION), [])
        old = stored()
        second = approve()
        self.assertEqual((second.code, second.data.get("revoked")), (0, True))
        [revocation] = self.fake.seen("DELETE", SESSION)
        self.assertEqual(revocation.header("Authorization"), f"Bearer {old}")
        self.assertNotEqual(stored(), old)
        self.assertNotIn(old.encode(), second.out + second.err)
        self.fake.on("DELETE", SESSION, "drop")
        third = approve()
        self.assertEqual((third.code, third.data.get("revoked")), (0, False))
        self.assertEqual(len(self.fake.seen("DELETE", SESSION)), 2)

    def test_an_old_approval_never_satisfies_a_new_sign_in_with_the_same_code(self):
        self.fake.polls = ["approved"]
        first = self.client("login").data
        self.assertEqual(self.client("login", "--wait", first["signIn"]).code, 0)
        old = self.read_state()["origins"][self.fake.origin]["credential"]["token"]
        second = self.client("login").data
        self.assertEqual(second["userCode"], first["userCode"])
        run = self.client("login", "--wait", second["signIn"], prelude="gamejam.WAIT_SECONDS = 1.3")
        self.assertEqual((run.code, run.data["status"]), (3, "pending"))
        self.fake.polls = ["approved"]
        run = self.client("login", "--wait", second["signIn"])
        self.assertEqual((run.code, run.data["status"]), (0, "approved"))
        credential = self.read_state()["origins"][self.fake.origin]["credential"]
        self.assertNotEqual(credential["token"], old)
        self.assertEqual(credential["signIn"], second["signIn"])
        polled = [request.json["deviceCode"] for request in self.fake.seen("POST", TOKEN)]
        self.assertEqual(polled[1:], [self.fake.devices[1]] * (len(polled) - 1))

    def test_a_sign_in_or_a_credential_that_has_already_expired_is_never_stored(self):
        self.fake.expires_in = 0
        run = self.client("login")
        self.assertEqual(run.code, 1)
        self.assertIsNone(self.read_state())
        self.write_state({"origins": {self.fake.origin: {"pending": self.pending("late")}}})
        self.fake.polls = [(200, {"status": "approved", "token": self.fake.issue(), "expiresAt": iso(time.time() - 60)})]
        run = self.client("login", "--wait", "late")
        self.assertEqual(run.code, 1)
        self.assertIn("already expired", run.message)
        self.assertNotIn("credential", self.read_state()["origins"][self.fake.origin])

    def test_an_expired_credential_never_answers_approved(self):
        credential = {"token": self.fake.issue(), "expiresAt": time.time() - 1, "signIn": "earlier"}
        self.write_state({"origins": {self.fake.origin: {"credential": credential}}})
        run = self.client("login", "--wait", "earlier")
        self.assertEqual((run.code, run.data["status"]), (1, "ended"))
        self.assertEqual(self.fake.requests, [])


class LoginDeniedAndExpiredTests(Case):
    """login denied and expired"""

    def test_denied_and_expired_drop_only_their_own_sign_in(self):
        other = self.fake.origin.replace("127.0.0.1", "localhost")
        for answer, status in (("denied", "denied"), ("expired", "ended")):
            with self.subTest(answer):
                self.assertEqual(self.client("login", env=self.env(origin=other)).code, 0)
                sign_in = self.client("login").data["signIn"]
                self.fake.polls = [answer]
                run = self.client("login", "--wait", sign_in)
                self.assertEqual((run.code, run.data["status"]), (1, status))
                origins = self.read_state()["origins"]
                self.assertNotIn(self.fake.origin, origins)
                self.assertIn("pending", origins[other])

    def test_a_local_expiry_answers_ended_before_any_poll_and_writes_nothing(self):
        self.write_state({"origins": {self.fake.origin: {"pending": self.pending("lapsed", time.time() - 1)}}})
        before = (self.state / "state.json").read_bytes()
        run = self.client("login", "--wait", "lapsed")
        self.assertEqual((run.code, run.data["status"]), (1, "ended"))
        self.assertEqual(self.fake.requests, [])
        self.assertEqual((self.state / "state.json").read_bytes(), before)

    def test_a_clock_step_after_the_read_changes_nothing_the_wait_decided_or_stores(self):
        self.write_state({"origins": {self.fake.origin: {"pending": self.pending("stepped")}}})
        self.fake.polls = ["approved"]
        prelude = ("import time\n"
                   "real, calls = time.time, []\n"
                   "time.time = lambda: (calls.append(1), real() + (3600 if len(calls) > 1 else 0))[1]\n")
        run = self.client("login", "--wait", "stepped", prelude=prelude)
        self.assertEqual((run.code, run.data.get("status")), (0, "approved"), run.out)
        self.assertEqual(len(self.fake.seen("POST", TOKEN)), 1)
        self.assertEqual(self.read_state()["origins"][self.fake.origin]["credential"]["signIn"], "stepped")

    def test_two_waiters_make_one_poll_and_both_are_approved(self):
        self.fake.polls = [lambda request: (time.sleep(0.5), "approved")[1]]
        sign_in = self.client("login").data["signIn"]
        waiters = [self.spawn("login", "--wait", sign_in) for _ in range(2)]
        for run in map(self.finish, waiters):
            self.assertEqual((run.code, run.data["status"]), (0, "approved"), run.err)
        self.assertEqual(len(self.fake.seen("POST", TOKEN)), 1)
        self.assertEqual(self.read_state()["origins"][self.fake.origin]["credential"]["signIn"], sign_in)

    def test_a_replaced_or_signed_out_sign_in_answers_ended_and_polls_nothing(self):
        first = self.client("login").data["signIn"]
        second = self.client("login").data["signIn"]
        run = self.client("login", "--wait", first)
        self.assertEqual((run.code, run.data["status"]), (1, "ended"))
        self.assertEqual(self.read_state()["origins"][self.fake.origin]["pending"]["signIn"], second)
        self.assertEqual(self.client("logout").code, 0)
        run = self.client("login", "--wait", second)
        self.assertEqual((run.code, run.data["status"]), (1, "ended"))
        self.assertEqual(self.fake.seen("POST", TOKEN), [])

    def test_login_and_logout_during_a_poll_wait_for_its_commit_or_get_the_busy_answer(self):
        polling, release = threading.Event(), threading.Event()
        self.fake.polls = [lambda request: (polling.set(), release.wait(30), "pending")[2]]
        self.write_state({"origins": {self.fake.origin: {"pending": self.pending("first")}}})
        waiter = self.spawn("login", "--wait", "first", prelude="gamejam.WAIT_SECONDS = 0.3")
        self.assertTrue(polling.wait(30))
        busy = self.client("logout", prelude="gamejam.LOCK_SECONDS = 0.3")
        self.assertEqual(busy.code, 1)
        self.assertIn("another run holds", busy.message)
        later = self.spawn("login")
        time.sleep(0.5)
        released = time.time()
        release.set()
        self.assertEqual(self.finish(waiter).data["status"], "pending")
        second = self.finish(later).data["signIn"]
        self.assertEqual(self.read_state()["origins"][self.fake.origin]["pending"]["signIn"], second)
        [device] = self.fake.seen("POST", DEVICE)
        self.assertGreaterEqual(device.at, released)
        self.assertEqual(self.fake.seen("DELETE", SESSION), [])

    def test_a_waiter_killed_after_redemption_or_failing_its_commit_answers_ended_next(self):
        waiters = []

        def redeem_and_kill(request):
            waiters[0].kill()
            waiters[0].wait()
            return "drop"

        self.fake.polls = [redeem_and_kill, "expired"]
        sign_in = self.client("login").data["signIn"]
        waiters.append(self.spawn("login", "--wait", sign_in))
        waiters[0].wait(60)
        run = self.client("login", "--wait", sign_in)
        self.assertEqual((run.code, run.data["status"]), (1, "ended"))
        temporary = self.state / "state.json.tmp"

        def approve_and_block(request):
            temporary.mkdir()
            return "approved"

        self.fake.polls = [approve_and_block, "expired"]
        sign_in = self.client("login").data["signIn"]
        self.assertEqual(self.client("login", "--wait", sign_in).code, 1)
        temporary.rmdir()
        run = self.client("login", "--wait", sign_in)
        self.assertEqual((run.code, run.data["status"]), (1, "ended"))
        self.assertNotIn("credential", self.read_state()["origins"].get(self.fake.origin, {}))


class CredentialFileTests(Case):
    """credential file bound to origin, user-only"""

    def test_the_credential_is_bound_to_its_origin(self):
        self.sign_in()
        other = self.start_fake()
        for origin in (other.origin, self.fake.origin.replace("127.0.0.1", "localhost")):
            with self.subTest(origin):
                run = self.client("whoami", env=self.env(origin=origin))
                self.assertEqual(run.code, 1)
                self.assertIn("not signed in", run.message)
        self.assertEqual(other.requests + self.fake.requests, [])

    @unittest.skipUnless(POSIX, "owner and mode protect the state on macOS and Linux")
    def test_state_objects_that_are_not_private_regular_and_singly_linked_are_refused(self):
        self.sign_in()
        self.assertEqual(self.client("whoami").code, 0)
        lock, state, aside = self.state / "state.lock", self.state / "state.json", self.base / "aside"

        def refused(expected, prelude=""):
            sent = len(self.fake.requests)
            run = self.client("whoami", prelude=prelude)
            self.assertEqual(run.code, 1, run.out)
            self.assertIn(expected, run.message)
            self.assertEqual(len(self.fake.requests), sent)

        os.chmod(self.state, 0o750)
        refused("chmod 700")
        os.chmod(self.state, 0o700)
        for path in (lock, state):
            os.chmod(path, 0o640)
            refused("chmod 600")
            os.chmod(path, 0o600)
            path.rename(aside)
            path.symlink_to(aside)
            refused("is a link")
            path.unlink()
            aside.rename(path)
        os.link(state, aside)
        refused("another name")
        aside.unlink()
        state.rename(aside)
        state.mkdir()
        refused("not a regular file")
        state.rmdir()
        aside.rename(state)
        refused("owned by another user", prelude="import os\nos.getuid = lambda: 2 ** 31 - 7\n")
        self.assertEqual(self.client("whoami").code, 0)

    def test_state_inside_a_project_is_refused_by_every_command_and_nothing_is_created(self):
        project = self.project({"title": "Example game", "dist": "dist", "game": "example-game"})
        (project / "settings").mkdir()
        snapshot = self.inventory(project)["snapshot"]
        reviewed = [project, "--snapshot", snapshot, "--account", "user-1"]
        commands = [["login"], ["login", "--wait", "x"], ["logout"], ["whoami"], ["games", "--account", "user-1"],
                    ["submissions", "--account", "user-1"], ["wait", "sub-0001", "--account", "user-1"],
                    ["match", *reviewed], ["check", *reviewed], ["publish", *reviewed, "--new"]]
        before = tree(project)

        def refused_everywhere(config):
            for command in commands:
                with self.subTest(config=str(config.relative_to(self.base)), command=command[0]):
                    run = self.client(*command, env=self.env(config=config))
                    self.assertEqual(run.code, 1, run.out)
                    self.assertIn("inside the Gamejam project", run.message)
            self.assertEqual(tree(project), before)
            self.assertEqual(self.fake.requests, [])

        refused_everywhere(project / "deeper" / "config")
        outside = self.base / "outside"
        refused_everywhere(outside / "new" / ".." / ".." / project.name / "config")
        self.assertFalse(outside.exists())
        linked = self.base / "linked"
        self.symlink(linked, project / "settings")
        refused_everywhere(linked)

    def test_simultaneous_changes_to_several_origins_all_land_and_readers_see_whole_state(self):
        fakes = [self.fake] + [self.start_fake() for _ in range(3)]
        writers = [self.spawn("login", env=self.env(origin=fake.origin)) for fake in fakes]
        readers = [self.spawn("login", "--wait", "nobody") for _ in range(4)]
        for run in map(self.finish, writers):
            self.assertEqual(run.code, 0, run.err)
        for run in map(self.finish, readers):
            self.assertEqual(run.data, {"status": "ended"})
        origins = self.read_state()["origins"]
        self.assertEqual(sorted(origins), sorted(fake.origin for fake in fakes))
        self.assertTrue(all("pending" in entry for entry in origins.values()))

    def test_a_held_lock_makes_others_wait_their_bound_and_a_killed_holder_frees_it(self):
        holder = self.hold_lock()
        started = time.monotonic()
        run = self.client("whoami", prelude="gamejam.LOCK_SECONDS = 0.5")
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertEqual(run.code, 1)
        self.assertIn("another run holds", run.message)
        holder.kill()
        holder.wait()
        self.assertIn("not signed in", self.client("whoami").message)

    def test_failed_changes_keep_the_previous_state_and_remove_only_their_own_files(self):
        self.assertEqual(self.client("login").code, 0)
        state, temporary = self.state / "state.json", self.state / "state.json.tmp"
        previous = state.read_bytes()
        self.assertEqual(self.client("login", prelude=FULL_DISK).code, 1)
        self.assertEqual(state.read_bytes(), previous)
        self.assertFalse(temporary.exists())
        racing = ("import os\nreal = os.open\n"
                  "def racing(path, flags, *rest):\n"
                  "    if str(path).endswith('state.json.tmp') and flags & os.O_EXCL:\n"
                  "        os.close(real(path, os.O_WRONLY | os.O_CREAT, 0o600))\n"
                  "    return real(path, flags, *rest)\n"
                  "os.open = racing\n")
        self.assertEqual(self.client("login", prelude=racing).code, 1)
        self.assertTrue(temporary.exists())
        self.assertEqual(state.read_bytes(), previous)
        self.assertEqual(self.client("login").code, 0)
        self.assertFalse(temporary.exists())
        kept = self.base / "kept"
        kept.write_text("kept")
        self.symlink(temporary, kept)
        self.assertEqual(self.client("login").code, 0)
        self.assertFalse(os.path.lexists(temporary))
        self.assertEqual(kept.read_text(), "kept")

    def test_expired_sign_ins_and_empty_origins_are_pruned_but_never_a_credential(self):
        lapsed = time.time() - 1
        kept = {"token": "old", "expiresAt": lapsed, "signIn": "old"}
        self.write_state({"origins": {
            "https://old.example.com": {"credential": kept},
            "https://stale.example.com": {"pending": self.pending("stale", lapsed)}}})
        self.assertEqual(self.client("login").code, 0)
        origins = self.read_state()["origins"]
        self.assertEqual(sorted(origins), sorted(["https://old.example.com", self.fake.origin]))
        self.assertEqual(origins["https://old.example.com"], {"credential": kept})

    def test_401_asks_for_a_new_sign_in_403_says_no_creator_access_and_5xx_says_neither(self):
        self.sign_in()
        previous = (self.state / "state.json").read_bytes()
        hints = ("sign in again", "no creator access")
        for status, code, expected in ((401, "UNAUTHORIZED", hints[0]), (403, "FORBIDDEN", hints[1]),
                                       (500, "INTERNAL", None), (503, "UNAVAILABLE", None)):
            with self.subTest(status):
                self.fake.on("GET", GAMES, error(status, code), times=1)
                run = self.client("games", "--account", "user-1")
                self.assertEqual(run.code, 1)
                for hint in hints:
                    (self.assertIn if hint == expected else self.assertNotIn)(hint, run.message)
                self.assertEqual((self.state / "state.json").read_bytes(), previous)
        self.fake.on("GET", COMPATIBILITY, error(403, "FORBIDDEN"), times=1)
        run = self.client("reference")
        self.assertEqual(run.code, 1)
        self.assertNotIn(hints[1], run.message)


class LogoutTests(Case):
    """logout"""

    def test_logout_clears_locally_then_revokes(self):
        token = self.sign_in()
        during = []
        self.fake.on("DELETE", SESSION, lambda request: (during.append(self.read_state()), (204, None))[1])
        run = self.client("logout")
        self.assertEqual(run.data, {"signedOut": True, "revoked": True, "origin": self.fake.origin})
        self.assertEqual(during, [{"origins": {}}])
        [revocation] = self.fake.seen("DELETE", SESSION)
        self.assertEqual(revocation.header("Authorization"), f"Bearer {token}")
        self.assertNotIn(token.encode(), run.out + run.err)

    def test_logout_revokes_a_credential_that_the_local_clock_holds_expired(self):
        token = self.fake.issue()
        credential = {"token": token, "expiresAt": time.time() - 60, "signIn": "fixture"}
        self.write_state({"origins": {self.fake.origin: {"credential": credential}}})
        run = self.client("logout")
        self.assertEqual(run.data, {"signedOut": True, "revoked": True, "origin": self.fake.origin})
        [revocation] = self.fake.seen("DELETE", SESSION)
        self.assertEqual(revocation.header("Authorization"), f"Bearer {token}")
        self.assertEqual(self.read_state(), {"origins": {}})

    def test_confirmed_unconfirmed_and_absent_revocations_are_reported_apart(self):
        self.sign_in()
        self.fake.on("DELETE", SESSION, "drop")
        run = self.client("logout")
        self.assertEqual((run.code, run.data["signedOut"], run.data["revoked"]), (0, True, False))
        self.assertEqual(self.read_state(), {"origins": {}})
        self.assertIsNone(self.client("logout").data["revoked"])

    def test_a_busy_lock_or_a_failed_commit_keeps_the_credential_and_sends_nothing(self):
        self.sign_in()
        previous = (self.state / "state.json").read_bytes()
        holder = self.hold_lock()
        self.assertEqual(self.client("logout", prelude="gamejam.LOCK_SECONDS = 0.3").code, 1)
        holder.kill()
        holder.wait()
        self.assertEqual(self.client("logout", prelude=FULL_DISK).code, 1)
        self.assertEqual((self.state / "state.json").read_bytes(), previous)
        self.assertEqual(self.fake.seen("DELETE", SESSION), [])


class ReferenceFetchTests(Case):
    """reference fetch"""

    def test_the_reference_is_fetched_without_a_bearer_and_written_exactly(self):
        self.sign_in()
        self.fake.document = "# Compatibilité\r\n\nRule — ✓\n"
        run = self.client("reference")
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(run.out, self.fake.document.encode("utf-8"))
        self.assertEqual(json.loads(run.err), {"builder": BUILDER})
        [request] = self.fake.requests
        self.assertIsNone(request.header("Authorization"))

    def test_an_unavailable_reference_is_an_error_never_an_empty_document(self):
        cases = {"unreachable": None,
                 "store unconfigured": error(503, "UNAVAILABLE", "creator store is unconfigured"),
                 "no active builder": error(503, "UNAVAILABLE", "no builder is active"),
                 "empty document": (200, {"builder": BUILDER, "document": " \n"})}
        for name, answer in cases.items():
            with self.subTest(name):
                env = self.env(origin=f"http://127.0.0.1:{unused_port()}") if answer is None else None
                if answer is not None:
                    self.fake.on("GET", COMPATIBILITY, answer, times=1)
                run = self.client("reference", env=env)
                self.assertEqual(run.code, 1)
                self.assertIn("error", run.data)


class InventoryTests(Case):
    """inventory"""

    def test_inventory_lists_exactly_the_output_and_the_kept_art(self):
        cover = {"poster": {"file": "card/poster.png"}, "hero": {"file": "card/missing.png"}, "logo": {"file": "art/logo.png"},
                 "backdrop": {"file": "card"}, "trailer": {"file": "card/../dist/index.html"},
                 "screenshots": [{"file": "card/shot.png"}, {"file": "card/shot.png"}, {"file": "card:shot.png"}]}
        manifest = {"title": "Example game", "dist": "dist", "description": "Art lives in card/free.png", "card": {"cover": cover}}
        files = {"dist/index.html": b"<html></html>\n", "dist/js/app.js": b"run()\n", "card/poster.png": b"poster",
                 "card/shot.png": b"<html></html>\n", "card/free.png": b"free", "art/logo.png": b"logo"}
        data = self.inventory(self.project(manifest, files))
        paths = [item["path"] for item in data["files"]]
        self.assertEqual(paths, ["card/poster.png", "card/shot.png", "dist/index.html", "dist/js/app.js"])
        digests = {item["path"]: item["sha256"] for item in data["files"]}
        self.assertEqual(digests["card/shot.png"], digests["dist/index.html"])
        self.assertEqual(data["totals"], {"files": 4, "bytes": sum(len(files[path]) for path in paths)})
        self.assertEqual((data["title"], data["game"], data["dist"]), ("Example game", None, "dist"))

    def test_unsafe_outputs_are_refused_before_any_request(self):
        self.sign_in()
        project = self.project()
        for dist in ("", ".", "..", "/out", "card", "card/x", "D:out", "a:b", "a\\b", "a\x01b", "a//b", "dist/", "x" * 256, 7):
            with self.subTest(dist=dist):
                self.write_manifest(project, {"dist": dist, "game": "example-game"})
                self.assertEqual(self.client("inventory", project).code, 1)
        run = self.check(project, "0" * 64)
        self.assertEqual(run.code, 1)
        self.assertEqual(self.fake.requests, [])

    def test_links_and_special_entries_are_refused(self):
        manifest = {"dist": "dist", "card": {"cover": {"poster": {"file": "card/poster.png"}}}}
        project = self.project(manifest, {"dist/index.html": b"x", "card/poster.png": b"p", "elsewhere/index.html": b"y"})
        dist, poster, real = project / "dist", project / "card" / "poster.png", project / "real"

        def refused(expected):
            run = self.client("inventory", project)
            self.assertEqual(run.code, 1, run.out)
            self.assertIn(expected, run.message)

        dist.rename(real)
        self.symlink(dist, real)
        refused("passes through a link")
        dist.unlink()
        real.rename(dist)
        self.symlink(dist / "shortcut", project / "elsewhere")
        refused("is a link")
        (dist / "shortcut").unlink()
        poster.rename(real)
        self.symlink(poster, real)
        refused("passes through a link")
        poster.unlink()
        real.rename(poster)
        if POSIX:
            os.mkfifo(dist / "pipe")
            refused("not a regular file or a directory")
            (dist / "pipe").unlink()
            strange = os.fsencode(dist) + b"/\xff.bin"
            try:
                os.close(os.open(strange, os.O_WRONLY | os.O_CREAT, 0o600))
            except OSError:
                pass
            else:
                refused("not a valid submission path")
                os.remove(strange)
        self.assertEqual(self.client("inventory", project).code, 0)

    def test_only_links_and_junctions_count_as_links_among_windows_reparse_points(self):
        tags = {"junction": 0xA0000003, "symbolic link": 0xA000000C, "cloud file": 0x9000001A, "compressed file": 0x80000017}
        prelude = ("import stat, types\n"
                   f"tags = {tags!r}\n"
                   "print(json.dumps({name: gamejam.is_link(types.SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=tag))"
                   " for name, tag in tags.items()}), file=sys.stderr)\n")
        run = self.client("whoami", prelude=prelude)
        self.assertEqual(json.loads(run.err), {"junction": True, "symbolic link": True, "cloud file": False, "compressed file": False})

    def test_an_output_that_is_the_card_folder_under_another_spelling_is_refused(self):
        project = self.project({"dist": "Card"}, {"card/poster.png": b"p"})
        if not (project / "CARD").exists():
            self.skipTest("the volume tells names apart by case")
        run = self.client("inventory", project)
        self.assertEqual(run.code, 1)
        self.assertIn("card folder", run.message)

    @unittest.skipUnless(os.name == "nt", "only Windows drops trailing dots from names")
    def test_trailing_dot_spellings_of_the_card_folder_and_the_project_are_refused(self):
        project = self.project({"dist": "card."}, {"card/poster.png": b"p"})
        for dist in ("card.", "..."):
            with self.subTest(dist):
                self.write_manifest(project, {"dist": dist})
                self.assertEqual(self.client("inventory", project).code, 1)

    def test_the_snapshot_follows_paths_sizes_digests_and_manifest_bytes_not_enumeration_order(self):
        manifest = b'{"dist": "dist", "n": 1.0}'
        project = self.project(manifest, {"dist/a.txt": b"alpha", "dist/b.txt": b"beta"})
        base = self.inventory(project)["snapshot"]
        a, b, c, new = (project / "dist" / name for name in ("a.txt", "b.txt", "c.txt", "new.txt"))
        changes = {"path": (lambda: a.rename(c), lambda: c.rename(a)),
                   "size": (lambda: a.write_bytes(b"alpha!"), lambda: a.write_bytes(b"alpha")),
                   "digest": (lambda: a.write_bytes(b"alphA"), lambda: a.write_bytes(b"alpha")),
                   "manifest whitespace": (lambda: self.write_manifest(project, manifest + b" "),
                                           lambda: self.write_manifest(project, manifest)),
                   "number spelling": (lambda: self.write_manifest(project, manifest.replace(b"1.0", b"1.00")),
                                       lambda: self.write_manifest(project, manifest)),
                   "addition": (lambda: new.write_bytes(b""), new.unlink),
                   "deletion": (b.unlink, lambda: b.write_bytes(b"beta"))}
        for name, (change, undo) in changes.items():
            with self.subTest(name):
                change()
                self.assertNotEqual(self.inventory(project)["snapshot"], base)
                undo()
                self.assertEqual(self.inventory(project)["snapshot"], base)
        reordered = self.project(manifest, {"dist/b.txt": b"beta", "dist/a.txt": b"alpha"}, name="reordered")
        self.assertEqual(self.inventory(reordered)["snapshot"], base)

    def test_a_stale_snapshot_sends_nothing(self):
        self.sign_in()
        project = self.project({"dist": "dist", "game": "example-game"})
        snapshot = self.inventory(project)["snapshot"]
        (project / "dist" / "index.html").write_bytes(b"changed")
        current = self.inventory(project)["snapshot"]
        for command in (["match"], ["check"], ["publish", "--new"]):
            with self.subTest(command[0]):
                run = self.client(command[0], project, "--snapshot", snapshot, "--account", "user-1", *command[1:])
                self.assertEqual(run.code, 1)
                self.assertEqual(run.data["error"]["snapshot"], current)
        self.assertEqual(self.fake.requests, [])


class UploadTests(Case):
    """uploads"""

    def setUp(self):
        super().setUp()
        self.token = self.sign_in()

    def counts(self):
        return [len(self.fake.seen("POST", UPLOADS)), len(self.fake.seen("PUT", PUT)), len(self.fake.seen("POST", SUBMISSIONS))]

    def test_only_listed_digests_are_uploaded_and_a_repeated_digest_once(self):
        manifest = {"dist": "dist", "card": {"cover": {"poster": {"file": "card/poster.png"}}}}
        project = self.project(manifest, {"card/poster.png": b"same", "dist/a.bin": b"same", "dist/b.bin": b"same", "dist/c.bin": b"stored"})
        self.fake.stored.add(sha(b"stored"))
        run = self.check(project)
        self.assertEqual(run.code, 3, run.out)
        [uploads] = self.fake.seen("POST", UPLOADS)
        self.assertEqual(uploads.json, {"files": [{"sha256": sha(b"same"), "bytes": 4}, {"sha256": sha(b"stored"), "bytes": 6}]})
        self.assertEqual([request.route for request in self.fake.seen("PUT", PUT)], [PUT + sha(b"same")])
        self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)[0].json["files"]), 4)

    def test_the_supplied_headers_arrive_exactly_with_one_length_added_only_when_none_is_supplied(self):
        project = self.project(None, {"dist/a.bin": b"data", "dist/b.bin": b"more", "dist/empty.txt": b""})
        snapshot = self.inventory(project)["snapshot"]
        host = f"127.0.0.1:{self.fake.port}"
        for lengths in ({sha(b"data")}, {sha(b"data"), sha(b"")}):
            with self.subTest(empty_file_length=sha(b"") in lengths):
                self.fake.reset()
                supplied = {}

                def instruction(digest, size):
                    headers = [("host", host), ("x-amz-checksum-sha256", "c3VtCg=="), ("If-None-Match", "*")]
                    headers += [("Content-Length", str(size))] if digest in lengths else []
                    headers = headers[1:] if digest == sha(b"") else headers
                    url = f"{self.fake.origin}{PUT}{digest}?X-Amz-Credential=a%2Fb%3D&X-Amz-Signature={secrets.token_hex(8)}"
                    supplied[digest] = headers, url
                    return "PUT", url, headers

                self.fake.instruction = instruction
                self.assertEqual(self.check(project, snapshot).code, 3)
                received = {request.route[len(PUT):]: request for request in self.fake.seen("PUT", PUT)}
                for data in (b"data", b"more", b""):
                    expected = [("Host", host)] if not data else []
                    expected += supplied[sha(data)][0]
                    expected += [] if sha(data) in lengths else [("Content-Length", str(len(data)))]
                    self.assertEqual(received[sha(data)].headers, expected)
                for digest, request in received.items():
                    parts = urllib.parse.urlsplit(supplied[digest][1])
                    self.assertEqual(request.target, f"{parts.path}?{parts.query}")
                    self.assertNotIn(self.token, repr(request.headers))

    def test_unsafe_upload_instructions_are_refused_with_no_request_sent(self):
        project = self.project(None, {"dist/a.bin": b"data"})
        snapshot = self.inventory(project)["snapshot"]
        host, length = ("Host", f"127.0.0.1:{self.fake.port}"), ("Content-Length", "4")
        plain = self.fake.origin + PUT + "{}"
        cases = {"name repeated in the answer": ("PUT", plain, [host, host, length]),
                 "name repeated in another case": ("PUT", plain, [host, ("host", host[1]), length]),
                 "transfer encoding": ("PUT", plain, [host, ("Transfer-Encoding", "chunked"), length]),
                 "authorization": ("PUT", plain, [host, ("Authorization", "Bearer x"), length]),
                 "cookie": ("PUT", plain, [host, ("Cookie", "a=b"), length]),
                 "proxy authorization": ("PUT", plain, [host, ("Proxy-Authorization", "Basic eA=="), length]),
                 "bad name": ("PUT", plain, [host, ("Bad Name", "x"), length]),
                 "line break in a value": ("PUT", plain, [host, ("X-Note", "a\r\nX-Injected: 1"), length]),
                 "delete character in a value": ("PUT", plain, [host, ("X-Note", "a\x7f"), length]),
                 "malformed length": ("PUT", plain, [host, ("Content-Length", "+4")]),
                 "wrong length": ("PUT", plain, [host, ("Content-Length", "5")]),
                 "another method": ("POST", plain, [host, length]),
                 "fragment": ("PUT", plain + "#part", [host, length]),
                 "user information": ("PUT", plain.replace("//", "//someone@", 1), [host, length]),
                 "non-ASCII character in the address": ("PUT", plain + "/\u00e9", [host, length]),
                 "control character in the address": ("PUT", plain + "/a\tb", [host, length]),
                 "plain http to another host": ("PUT", "http://example.com" + PUT + "{}", [length])}
        for name, (method, url, headers) in cases.items():
            with self.subTest(name):
                self.fake.instruction = lambda digest, size, method=method, url=url, headers=headers: (
                    method, url.format(digest), headers)
                run = self.check(project, snapshot)
                self.assertEqual(run.code, 1, run.out)
                self.assertNotIn("unexpected", run.message)
                self.assertEqual(self.counts()[1:], [0, 0])

    def test_an_upload_writes_its_file_in_blocks_so_the_socket_timeout_bounds_a_block(self):
        content = os.urandom(1 << 20)
        project = self.project(None, {"dist/big.bin": content})
        run = self.client("check", project, "--snapshot", self.inventory(project)["snapshot"], "--account", "user-1",
                          prelude=BLOCK_WRITES)
        self.assertEqual(run.code, 3, run.out)
        self.assertEqual(self.fake.seen("PUT", PUT)[0].body, content)

    def test_an_api_request_writes_its_body_in_blocks_too(self):
        files = {f"dist/{'chapter-one/' * 4}{index:03}.bin": str(index).encode() for index in range(256)}
        project = self.project(None, files)
        run = self.client("check", project, "--snapshot", self.inventory(project)["snapshot"], "--account", "user-1",
                          prelude=BLOCK_WRITES)
        self.assertEqual(run.code, 3, run.out)
        for route in (UPLOADS, SUBMISSIONS):
            [request] = self.fake.seen("POST", route)
            self.assertGreater(len(request.body), BLOCK)

    def test_an_unsafe_instruction_anywhere_in_the_answer_stops_every_upload(self):
        project = self.project(None, {"dist/a.bin": b"data", "dist/b.bin": b"more"})
        default = self.fake.default_instruction

        def last_unsafe(digest, size):
            method, url, headers = default(digest, size)
            return method, url + ("#part" if digest == sha(b"more") else ""), headers

        self.fake.instruction = last_unsafe
        run = self.check(project)
        self.assertEqual(run.code, 1, run.out)
        self.assertIn("nothing more was sent", run.message)
        self.assertEqual(self.counts(), [1, 0, 0])

    def test_a_redirect_answer_is_never_followed(self):
        self.fake.on("PUT", PUT, (307, None, {"Location": f"{self.fake.origin}/elsewhere"}))
        self.assertEqual(self.check(self.project()).code, 1)
        self.assertEqual(len(self.fake.seen("PUT", PUT)), 1)
        self.assertEqual([request for request in self.fake.requests if request.route == "/elsewhere"], [])

    def test_a_file_changed_since_the_inventory_is_not_sent_and_does_not_alter_the_submission(self):
        project = self.project({"dist": "dist"}, {"dist/a.bin": b"alpha", "dist/b.bin": b"stored"})
        snapshot = self.inventory(project)["snapshot"]
        reviewed = (project / "gamejam.json").read_bytes()

        def grow(request):
            (project / "dist" / "a.bin").write_bytes(b"alpha, grown")

        self.fake.on("POST", UPLOADS, grow, times=1)
        run = self.check(project, snapshot)
        self.assertEqual(run.code, 1)
        self.assertIn("changed since the inventory", run.message)
        self.assertEqual(self.fake.seen("PUT", PUT), [])
        (project / "dist" / "a.bin").write_bytes(b"alpha")
        self.fake.stored.update({sha(b"alpha"), sha(b"stored")})

        def rewrite(request):
            (project / "dist" / "b.bin").write_bytes(b"rewritten")
            self.write_manifest(project, {"dist": "dist", "title": "Another"})

        self.fake.on("POST", UPLOADS, rewrite, times=1)
        run = self.check(project, snapshot)
        self.assertEqual(run.code, 3, run.out)
        [submission] = self.fake.seen("POST", SUBMISSIONS)
        self.assertIn(b'"manifest":' + reviewed + b',"files":', submission.body)
        self.assertIn({"path": "dist/b.bin", "sha256": sha(b"stored"), "bytes": 6}, submission.json["files"])

    def test_refused_uploads_and_missing_inputs_start_another_round(self):
        project = self.project()
        snapshot = self.inventory(project)["snapshot"]
        digest = sha(b"<html></html>\n")

        def already_stored(request):
            self.fake.stored.add(digest)
            return 412, None

        cases = {"412, then an empty replan": ("PUT", PUT, already_stored, [2, 1, 1]),
                 "409": ("PUT", PUT, (409, None), [2, 2, 1]),
                 "missing inputs": ("POST", SUBMISSIONS, error(400, "VALIDATION", "1 inputs are missing", field="files"), [2, 1, 2])}
        for name, (method, route, answer, expected) in cases.items():
            with self.subTest(name):
                self.fake.reset()
                self.fake.on(method, route, answer, times=1)
                run = self.check(project, snapshot)
                self.assertEqual(run.code, 3, run.out)
                self.assertEqual(self.counts(), expected)

    def test_unavailability_stops_at_once_and_exhaustion_reports_the_last_failure(self):
        project = self.project()
        snapshot = self.inventory(project)["snapshot"]
        for route in (UPLOADS, SUBMISSIONS):
            with self.subTest(route):
                self.fake.reset()
                self.fake.on("POST", route, error(503, "UNAVAILABLE", "no builder is active"))
                run = self.check(project, snapshot)
                self.assertEqual(run.code, 1)
                self.assertNotIn("mayHaveAccepted", run.data["error"])
                self.assertEqual(len(self.fake.seen("POST", route)), 1)
        self.fake.reset()
        self.fake.on("PUT", PUT, (412, None))
        run = self.check(project, snapshot)
        self.assertEqual(run.code, 1)
        self.assertIn("412", run.message)
        self.assertEqual(self.counts(), [3, 3, 0])


class PublishNewGameTests(Case):
    """publish a new game: clean match, 201"""

    def setUp(self):
        super().setUp()
        self.sign_in()

    def test_a_clean_match_creates_the_game_the_manifest_names_and_wait_reports_published(self):
        project = self.project()

        def leaves_the_project(*args):
            before = tree(project)
            run = self.client(*args)
            self.assertEqual(tree(project), before)
            return run

        first = leaves_the_project("inventory", project).data
        run = leaves_the_project("match", project, "--snapshot", first["snapshot"], "--account", "user-1")
        self.assertEqual(run.data, {"candidates": []})
        self.assertEqual(self.fake.seen("POST", MATCH)[0].json["title"], "Example game")
        manifest = project / "gamejam.json"
        manifest.write_bytes(manifest.read_bytes().replace(b"{", b'{"game": "example-game", ', 1))
        second = leaves_the_project("inventory", project).data
        self.assertEqual((second["files"], second["game"]), (first["files"], "example-game"))
        run = leaves_the_project("publish", project, "--snapshot", second["snapshot"], "--account", "user-1", "--new")
        self.assertEqual(run.code, 3, run.out)
        submission = run.data["submission"]
        self.assertEqual((submission["state"], submission["game"], run.data["next"]),
                         ("queued", "example-game", f"wait {submission['id']} --account user-1"))
        self.assertIn(submission["id"].encode(), run.err)
        files = json.dumps(second["files"], separators=(",", ":")).encode()
        [request] = self.fake.seen("POST", SUBMISSIONS)
        self.assertEqual(request.body, b'{"mode":"publish","newGame":{"game":"example-game"},"manifest":'
                         + manifest.read_bytes() + b',"files":' + files + b"}")
        release = {"releaseCounter": 1, "version": "1.0.0", "audience": "private"}
        self.fake.finish(submission["id"], "published", release=release)
        run = leaves_the_project("wait", submission["id"], "--account", "user-1")
        self.assertEqual((run.code, run.data["submission"]["state"], run.data["submission"]["release"]), (0, "published", release))
        self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)), 1)

    def test_a_lost_answer_says_the_server_may_have_accepted_and_submissions_lists_it(self):
        project = self.project({"dist": "dist", "game": "example-game"})
        snapshot = self.inventory(project)["snapshot"]
        def accept_then_lose(request, loss):
            view = self.fake.accept(self.fake.user, request.json)
            return "drop" if loss == "drop" else ("truncate", 201, {"submission": view})

        for loss in ("drop", "truncate"):
            with self.subTest(loss):
                self.fake.reset()
                self.fake.on("POST", SUBMISSIONS, lambda request, loss=loss: accept_then_lose(request, loss), times=1)
                run = self.publish(project, "--new", snapshot=snapshot)
                self.assertEqual(run.code, 1)
                self.assertIs(run.data["error"]["mayHaveAccepted"], True)
                self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)), 1)
                listed = self.client("submissions", "--account", "user-1").data["submissions"]
                self.assertEqual([item["game"] for item in listed], ["example-game"])

    def test_an_account_changed_after_acceptance_is_reported_by_wait_and_nothing_is_resubmitted(self):
        run = self.publish(self.project({"dist": "dist", "game": "example-game"}), "--new")
        self.assertEqual(run.code, 3)
        self.sign_in(user="user-2")
        run = self.client("wait", run.data["submission"]["id"], "--account", "user-1")
        self.assertEqual((run.code, run.data["error"]["account"]), (1, "user-2"))
        self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)), 1)

    def test_a_second_overlapping_publish_is_refused_by_the_one_active_rule(self):
        project = self.project({"dist": "dist", "game": "example-game"})
        self.assertEqual(self.publish(project, "--new").code, 3)
        run = self.publish(project)
        self.assertEqual((run.code, run.data["error"]["status"]), (1, 429))
        self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)), 2)


class ConflictTests(Case):
    """conflict"""

    def setUp(self):
        super().setUp()
        self.sign_in()
        self.game = self.project({"dist": "dist", "game": "example-game"})
        self.before = tree(self.game)

    def tearDown(self):
        self.assertEqual(tree(self.game), self.before)

    def test_candidates_are_surfaced_and_a_duplicate_is_allowed_only_explicitly_for_a_new_game(self):
        candidates = [{"game": "example-game-2", "title": "Example game", "reason": "files"}]
        self.fake.on("POST", SUBMISSIONS, (409, {"error": {"code": "CONFLICT", "message": "similar games"}, "candidates": candidates}), times=1)
        run = self.publish(self.game, "--new")
        self.assertEqual((run.code, run.data["error"]["status"], run.data["error"]["candidates"]), (1, 409, candidates))
        self.assertEqual(self.client("publish", self.game, "--snapshot", "0" * 64, "--account", "user-1", "--allow-duplicate").code, 2)
        self.assertEqual(self.publish(self.game, "--new", "--allow-duplicate").code, 3)
        bodies = [request.json for request in self.fake.seen("POST", SUBMISSIONS)]
        self.assertEqual([body["newGame"] for body in bodies], [{"game": "example-game"}, {"game": "example-game", "allowDuplicate": True}])
        self.assertTrue(all("game" not in body and "allowDuplicate" not in body for body in bodies))

    def test_a_conflict_without_candidates_carries_none_also_with_allow_duplicate(self):
        self.fake.on("POST", SUBMISSIONS, error(409, "CONFLICT", "that game name is unavailable"))
        for extra in ([], ["--allow-duplicate"]):
            with self.subTest(extra):
                run = self.publish(self.game, "--new", *extra)
                self.assertEqual((run.code, run.data["error"]["status"]), (1, 409))
                self.assertNotIn("candidates", run.data["error"])

    def test_a_conflict_with_malformed_candidates_is_still_a_conflict(self):
        self.fake.on("POST", SUBMISSIONS, (409, {"error": {"code": "CONFLICT", "message": "similar games"},
                                                 "candidates": [{"game": "example-game-2"}]}))
        run = self.publish(self.game, "--new")
        self.assertEqual((run.code, run.data["error"]["status"]), (1, 409))
        self.assertNotIn("mayHaveAccepted", run.data["error"])
        self.assertNotIn("candidates", run.data["error"])

    def test_an_update_of_a_game_that_is_not_the_authors_is_reported_and_never_turned_into_a_new_game(self):
        self.fake.on("POST", SUBMISSIONS, error(404, "NOT_FOUND", "target game not found"))
        run = self.publish(self.game)
        self.assertEqual((run.code, run.data["error"]["status"]), (1, 404))
        [request] = self.fake.seen("POST", SUBMISSIONS)
        self.assertEqual((request.json["game"], "newGame" in request.json), ("example-game", False))


class PublishUpdateTests(Case):
    """publish an update by the game in gamejam.json"""

    def setUp(self):
        super().setUp()
        self.sign_in()

    def test_the_manifest_leaves_as_its_bytes(self):
        manifest = ('  {\r\n  "game": "example-game",\r\n  "title": "Écran ✓",\r\n  "dist": "dist",\r\n'
                    '  "a": 1.0, "b": 1e3, "c": ' + "7" * 5000 + ', "d": 1e9999999999999999999\r\n}\r\n  ').encode("utf-8")
        project = self.project(manifest)
        files = json.dumps(self.inventory(project)["files"], separators=(",", ":")).encode()
        self.assertEqual(self.publish(project).code, 3)
        [request] = self.fake.seen("POST", SUBMISSIONS)
        self.assertEqual(request.body, b'{"mode":"publish","game":"example-game","manifest":' + manifest + b',"files":' + files + b"}")

    def test_an_unchanged_publication_is_reported_with_the_target_sent(self):
        release = {"releaseCounter": 4, "version": "1.2.0", "audience": "public"}
        self.fake.unchanged = release
        run = self.publish(self.project({"dist": "dist", "game": "example-game"}))
        self.assertEqual((run.code, run.data), (0, {"unchanged": True, "game": "example-game", "release": release}))

    def test_manifests_that_are_not_one_strict_json_object_are_refused_before_any_request(self):
        project = self.project()
        cases = {"byte-order mark": b'\xef\xbb\xbf{"dist": "dist", "game": "g"}',
                 "duplicate member": b'{"dist": "dist", "game": "g", "game": "h"}',
                 "escaped duplicate": b'{"dist": "dist", "game": "g", "\\u0067ame": "h"}',
                 "nested duplicate": b'{"dist": "dist", "game": "g", "card": {"x": 1, "x": 2}}',
                 "lone surrogate in a value": b'{"dist": "dist", "game": "g", "note": "\\ud800"}',
                 "lone surrogate in a name": b'{"dist": "dist", "game": "g", "\\udc00": 1}',
                 "NaN": b'{"dist": "dist", "game": "g", "n": NaN}',
                 "Infinity": b'{"dist": "dist", "game": "g", "n": Infinity}',
                 "negative Infinity": b'{"dist": "dist", "game": "g", "n": -Infinity}',
                 "not an object": b'["dist"]',
                 "numeric dist": b'{"dist": 7, "game": "g"}',
                 "numeric game": b'{"dist": "dist", "game": 7}',
                 "not UTF-8": b'{"dist": "dist", "game": "\xff"}'}
        for name, manifest in cases.items():
            with self.subTest(name):
                self.write_manifest(project, manifest)
                self.assertEqual(self.client("publish", project, "--snapshot", "0" * 64, "--account", "user-1").code, 1)
        for manifest in (b'{"dist": "dist", "note": "\\ud83d\\ude00"}', b'{"dist": "dist", "note": "\\\\ud800"}'):
            self.write_manifest(project, manifest)
            self.assertEqual(self.client("inventory", project).code, 0)
        self.write_manifest(project, {"dist": "dist"})
        self.assertEqual(self.publish(project).code, 2)
        self.assertEqual(self.fake.requests, [])

    def test_an_account_mismatch_sends_no_project_data(self):
        project = self.project({"dist": "dist", "game": "example-game"})
        run = self.client("publish", project, "--snapshot", self.inventory(project)["snapshot"], "--account", "user-2")
        self.assertEqual((run.code, run.data["error"]["account"]), (1, "user-1"))
        self.assertEqual([(request.method, request.route) for request in self.fake.requests], [("GET", ME)])


class CheckModeTests(Case):
    """check mode"""

    def setUp(self):
        super().setUp()
        self.sign_in()

    def submitted(self, project):
        run = self.check(project)
        self.assertEqual(run.code, 3, run.out)
        return run.data["submission"]["id"]

    def test_a_check_names_no_target_whatever_the_manifest_says(self):
        for name, manifest in (("without", {"dist": "dist"}), ("with", {"dist": "dist", "game": "example-game"})):
            with self.subTest(name):
                self.fake.reset()
                self.submitted(self.project(manifest, name=name))
                [request] = self.fake.seen("POST", SUBMISSIONS)
                self.assertEqual((set(request.json), request.json["mode"]), ({"mode", "manifest", "files"}, "check"))

    def test_a_passed_check_exits_0_with_no_game_or_release(self):
        identifier = self.submitted(self.project())
        self.fake.finish(identifier, "passed")
        run = self.client("wait", identifier, "--account", "user-1")
        submission = run.data["submission"]
        self.assertEqual((run.code, submission["state"], submission["game"], submission["release"]), (0, "passed", None, None))

    def test_a_rejected_build_prints_every_diagnostic_field_by_field(self):
        identifier = self.submitted(self.project())
        diagnostics = [{"rule": "card.art-missing", "severity": "error", "message": "Fix: add the named art.",
                        "file": "gamejam.json", "line": index + 1} for index in range(47)]
        diagnostics += [{"rule": None, "severity": "error", "message": "Fix: see the reference.", "file": None, "line": None},
                        {"rule": "host.storage", "severity": "error", "message": "Fix: use host storage.", "file": "dist/index.html"},
                        {"rule": None, "severity": "error", "message": "12 more diagnostics are not shown.", "file": None, "line": None}]
        self.fake.finish(identifier, "failed", failure="rejected", diagnostics=diagnostics)
        run = self.client("wait", identifier, "--account", "user-1")
        self.assertEqual(run.code, 1)
        self.assertEqual(run.data["submission"]["diagnostics"], [{"line": None, **item} for item in diagnostics])

    def test_an_infrastructure_failure_is_reported_and_never_retried(self):
        identifier = self.submitted(self.project())
        self.fake.finish(identifier, "failed", failure="infrastructure")
        run = self.client("wait", identifier, "--account", "user-1")
        self.assertEqual((run.code, run.data["submission"]["failure"]), (1, "infrastructure"))
        self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)), 1)

    def test_bounded_waits_exit_3_at_their_deadline_with_a_next_that_runs_and_never_submit_again(self):
        run = self.check(self.project())
        identifier = run.data["submission"]["id"]
        for _ in range(2):
            self.assertEqual((run.code, run.data["next"]), (3, f"wait {identifier} --account user-1"))
            started = time.monotonic()
            run = self.client(*run.data["next"].split(), prelude="gamejam.WAIT_SECONDS = 0.4\ngamejam.FOLLOW_SECONDS = 0.1\n")
            self.assertGreaterEqual(time.monotonic() - started, 0.4)
        self.assertEqual((run.code, run.data["next"]), (3, f"wait {identifier} --account user-1"))
        self.assertGreaterEqual(len(self.fake.seen("GET", SUBMISSIONS + "/")), 2)
        self.assertEqual(len(self.fake.seen("POST", SUBMISSIONS)), 1)

    def test_usage_errors_are_one_json_object_with_exit_2(self):
        for args in (["wait", "sub-0001"], ["check", "."], ["unknown"], []):
            with self.subTest(args):
                run = self.client(*args)
                self.assertEqual(run.code, 2, run.err)
                self.assertTrue(run.data["error"]["message"])
        self.assertEqual(self.fake.requests, [])


class SecretTests(Case):
    """secrets"""

    def assertHidden(self, run, *hidden):
        for secret in hidden:
            self.assertNotIn(secret.encode(), run.out + run.err)

    def test_the_credential_device_codes_and_upload_addresses_never_reach_output(self):
        token = self.sign_in()
        self.fake.on("GET", GAMES, error(500, "INTERNAL", f"failed for {token}"), times=1)
        run = self.client("games", "--account", "user-1")
        self.assertIn("[redacted]", run.message)
        self.assertHidden(run, token)
        project = self.project()
        self.fake.on("POST", SUBMISSIONS, lambda request: error(400, "VALIDATION", f"refused {self.fake.urls[-1]} for {token}"), times=1)
        run = self.check(project)
        self.assertEqual(run.code, 1)
        self.assertHidden(run, token, *self.fake.urls)
        run = self.check(project)
        self.assertEqual(run.data["submission"]["builder"]["hostContract"], 1)
        identifier = run.data["submission"]["id"]
        echoed = [{"rule": "x.y", "severity": "error", "message": f"Fix: {token}", "file": f"dist/{token}.js", "line": None}]
        self.fake.finish(identifier, "failed", failure="rejected", diagnostics=echoed)
        self.assertHidden(self.client("wait", identifier, "--account", "user-1"), token)
        self.fake.reset()
        self.fake.instruction = lambda digest, size: ("PUT", f"{self.fake.origin}{PUT}{digest}?X-Amz-Signature={secrets.token_hex(8)}", [("Content-Length", 7)])
        run = self.check(project)
        self.assertEqual(run.code, 1)
        self.assertHidden(run, *self.fake.urls)
        sign_in = self.client("login").data["signIn"]
        self.fake.polls = [error(400, "VALIDATION", f"unknown code {self.fake.devices[-1]}")]
        run = self.client("login", "--wait", sign_in)
        self.assertEqual(run.code, 1)
        self.assertHidden(run, self.fake.devices[-1])
        self.write_state({"origins": {self.fake.origin: {"credential": {"token": "not a b64token canary-7Q", "expiresAt": time.time() + 60, "signIn": "x"}}}})
        run = self.client("whoami")
        self.assertEqual(run.code, 1)
        self.assertHidden(run, "canary-7Q")

    def test_an_empty_secret_leaves_every_output_readable(self):
        self.fake.on("POST", DEVICE, (200, {"deviceCode": "", "userCode": self.fake.user_code, "verificationUri": self.fake.uri,
                                            "verificationUriComplete": f"{self.fake.uri}#{self.fake.user_code}",
                                            "expiresIn": 600, "interval": 1}))
        run = self.client("login")
        self.assertEqual((run.code, run.data["userCode"]), (0, self.fake.user_code))
        self.assertNotIn(b"[redacted]", run.out)

    def test_a_key_log_file_named_by_the_environment_is_never_written(self):
        log = self.base / "keys.log"
        run = self.client("whoami", env=self.env(SSLKEYLOGFILE=str(log)),
                          prelude="gamejam.connection('https', 'example.com', None, 1)\nprint(gamejam.tls().keylog_filename, file=sys.stderr)\n")
        self.assertIn(b"None", run.err)
        self.assertFalse(log.exists())


class PackagingTests(Case):
    """catalog, install plan and real link"""

    def test_both_packages_install_with_the_client_in_both_runtimes(self):
        catalog = {package["name"]: package for package in json.loads((ROOT / "catalog.json").read_text())["packages"]}
        for name in PACKAGES:
            self.assertEqual(sorted(catalog[name]["runtimes"]), ["claude", "codex"])
            self.assertIn("lib/gamejam.py", catalog[name]["required_files"])
            self.assertTrue(all((ROOT / path).is_file() for path in catalog[name]["required_files"]))
        self.assertEqual(catalog["gamejam-publish"]["requires"], {"codex": ["gamejam-compatibility"], "claude": ["gamejam-compatibility"]})
        home = self.base / "home with space"
        arguments = ["--runtime", "both", "--home", str(home), "--codex-home", str(home / ".codex"),
                     "--claude-config-dir", str(home / ".claude"), "--package", "gamejam-publish"]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(install.main(["plan", *arguments]), 0)
            self.assertEqual(install.main(["apply", *arguments]), 0)
        self.assertIn("Packages: claude: gamejam-compatibility, gamejam-publish; codex: gamejam-compatibility, gamejam-publish", output.getvalue())
        project = self.project()
        for skills in (home / ".agents" / "skills", home / ".claude" / "skills"):
            for name in PACKAGES:
                with self.subTest(skills=skills.parent.name, package=name):
                    link = skills / name
                    self.assertTrue(link.is_symlink())
                    resolve = "import os, sys; print(os.path.realpath(sys.argv[1]))"
                    directory = subprocess.run([sys.executable, "-I", "-S", "-c", resolve, str(link)],
                                               capture_output=True, text=True, check=True).stdout.strip()
                    client = os.path.join(directory, "..", "..", "lib", "gamejam.py")
                    run = subprocess.run([sys.executable, "-I", "-S", client, "inventory", str(project)], env=self.env(), capture_output=True)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(json.loads(run.stdout)["files"][0]["path"], "dist/index.html")

    def test_the_client_runs_nothing_from_the_active_python_environment(self):
        sentinel = self.base / "sentinel"
        hook = f"open({str(sentinel)!r}, 'w').close()\n"
        environment, user_base = self.base / "environment", self.base / "user base"
        environment.mkdir()
        site_packages = subprocess.run([sys.executable, "-c", "import site; print(site.getusersitepackages())"],
                                       env=self.env(PYTHONUSERBASE=str(user_base)), capture_output=True, text=True, check=True).stdout.strip()
        Path(site_packages).mkdir(parents=True)
        Path(site_packages, "sentinel.pth").write_text("import os; " + hook)
        for name in ("sitecustomize.py", "usercustomize.py"):
            (environment / name).write_text(hook)
        project = self.project()
        (project / "json.py").write_text(hook)
        env = self.env(PYTHONPATH=str(environment), PYTHONUSERBASE=str(user_base), PYTHONSTARTUP=str(environment / "sitecustomize.py"))
        subprocess.run([sys.executable, str(CLIENT), "inventory", str(project)], cwd=project, env=env, capture_output=True)
        if not sentinel.exists():
            self.skipTest("this interpreter runs none of the planted hooks, so the control proves nothing")
        sentinel.unlink()
        run = subprocess.run([sys.executable, "-I", "-S", str(CLIENT), "inventory", str(project)], cwd=project, env=env, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(sentinel.exists())


class MetadataTests(unittest.TestCase):
    """metadata"""

    def test_the_skills_trigger_only_on_checking_or_publishing_for_gamejam(self):
        for name in PACKAGES:
            with self.subTest(name):
                frontmatter = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
                self.assertIn(f"\nname: {name}\n", frontmatter)
                description = re.search(r'^description: "(.+)"$', frontmatter, re.M).group(1)
                self.assertIn("Gamejam", description)
                self.assertIn("Not for general game development", description)
                self.assertNotIn("disable-model-invocation", frontmatter)
                interface = (ROOT / "skills" / name / "agents" / "openai.yaml").read_text(encoding="utf-8")
                self.assertIn("allow_implicit_invocation: true", interface)
                self.assertIn(f"${name}", interface)

    def test_new_files_name_no_internal_host_email_or_machine_path(self):
        files = [CLIENT, Path(__file__).resolve()]
        files += [path for name in PACKAGES for path in sorted((ROOT / "skills" / name).rglob("*")) if path.is_file()]
        hosts = {"api.sentifold.ai", "example.com", "127.0.0.1", "localhost"}
        machine = ("/" + "Users/", "/" + "home/", "C:" + "\\Users", "/" + "private/var")
        for path in files:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path.relative_to(ROOT).as_posix()):
                for host in re.findall(r"https?://(?:[^/@\s\"']*@)?([A-Za-z0-9.-]+)", text):
                    self.assertTrue(host in hosts or host.endswith(".example.com"), host)
                for domain in re.findall(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", text):
                    self.assertEqual(domain, "example.com")
                for marker in machine:
                    self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
