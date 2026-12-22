#!/usr/bin/env python3
"""Gamejam creator client for the gamejam-compatibility and gamejam-publish skills.

Copyright (c) 2026 Sentifold Inc. MIT License; see LICENSE.txt at the repository root.
Run as `python3 -I -S lib/gamejam.py <command>`. Standard library only. The commands
are described in skills/gamejam-compatibility/references/client.md.
"""
from __future__ import annotations

import argparse
import errno
import functools
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import ssl
import stat
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from typing import NamedTuple

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import fcntl

DEFAULT_ORIGIN = "https://api.sentifold.ai"
LOOPBACK = frozenset(("localhost", "127.0.0.1", "::1"))
USER_AGENT = "gamejam-skills/1"
DEVICE_CLIENT = {"name": "Gamejam skills", "version": "1"}
LOCK_SECONDS = 20
WAIT_SECONDS = 60
FOLLOW_SECONDS = 5
# Bodies go to http.client as readers, which it writes in blocks: the timeout then bounds a block, not a body.
SOCKET_SECONDS = 30
POLL_SOCKET_SECONDS = 10
ROUNDS = 3
ANSWER_LIMIT = 32 << 20
ART_ROLES = ("poster", "hero", "logo", "backdrop", "trailer")
B64TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
FIELD_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
USER_CODE = re.compile(r"[!-~]{1,64}")
URL_TEXT = re.compile(r"[!-~]+")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
REFUSED_HEADERS = frozenset(("authorization", "cookie", "proxy-authorization", "transfer-encoding"))
STATES = ("queued", "building", "published", "passed", "failed")
FAILURES = ("rejected", "infrastructure")
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
BINARY = getattr(os, "O_BINARY", 0)
NAME_SURROGATE = 0x20000000
CONTENTION = (PermissionError,) if WINDOWS else (BlockingIOError,)
DONE, FAILED, USAGE, PENDING = 0, 1, 2, 3
SECRETS: set[str] = set()


class Failure(Exception):
    def __init__(self, message: str, **details):
        super().__init__(message)
        self.details = details


class Usage(Failure):
    pass


class Malformed(Failure):
    def __init__(self, what: str = "the server"):
        super().__init__(f"malformed answer from {what}")


class NetworkFailure(Failure):
    def __init__(self, message: str, sent: bool):
        super().__init__(message)
        self.sent = sent


class HTTPFailure(Failure):
    def __init__(self, message: str, status: int, code=None, field=None, candidates=None):
        super().__init__(message, status=status, code=code, field=field, candidates=candidates)
        self.status, self.code, self.field = status, code, field


class Replan(Failure):
    pass


class Origin(NamedTuple):
    scheme: str
    host: str
    port: int | None
    text: str


class Entry(NamedTuple):
    path: str
    sha256: str
    size: int
    location: str


class Inventory(NamedTuple):
    root: str
    manifest: bytes
    title: str | None
    game: str | None
    dist: str
    files: list
    snapshot: str


class Upload(NamedTuple):
    entry: Entry
    parts: urllib.parse.SplitResult
    pairs: list
    has_host: bool
    add_length: bool


def scrub(value):
    if isinstance(value, str):
        for secret in sorted(SECRETS - {""}, key=len, reverse=True):
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def emit(value: dict) -> None:
    sys.stdout.write(json.dumps(scrub(value), ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def progress(text: str) -> None:
    sys.stderr.write(scrub(text) + "\n")
    sys.stderr.flush()


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unique_members(pairs):
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise ValueError("duplicate member")
    return dict(pairs)


def address(text: str):
    """The parts of a printable ASCII URL with a host and no user information, or None."""
    if not URL_TEXT.fullmatch(text):
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        parts.port  # a port that is not a number in range raises here
    except ValueError:
        return None
    return parts if parts.hostname and parts.username is None else None


def allowed_scheme(scheme: str, host: str, what: str) -> None:
    if scheme != "https" and not (scheme == "http" and host in LOOPBACK):
        raise Failure(f"{what} must use https (http only on localhost)")


@functools.cache
def origin() -> Origin:
    parts = address(os.environ.get("GAMEJAM_API_URL") or DEFAULT_ORIGIN)
    if parts is None or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise Failure("GAMEJAM_API_URL must hold only a scheme, a host and an optional port")
    scheme, host, port = parts.scheme, parts.hostname, parts.port
    allowed_scheme(scheme, host, "GAMEJAM_API_URL")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if scheme == "https" else 80):
        netloc += f":{port}"
    return Origin(scheme, host, port, f"{scheme}://{netloc}")


@functools.cache
def tls() -> ssl.SSLContext:
    return ssl.create_default_context()


def connection(scheme: str, host: str, port: int | None, timeout: float):
    # http.client reads a port out of a bare IPv6 host when none is given.
    if scheme == "https":
        return http.client.HTTPSConnection(host, 443 if port is None else port, timeout=timeout, context=tls())
    return http.client.HTTPConnection(host, 80 if port is None else port, timeout=timeout)


def reason(error: Exception) -> str:
    detail = getattr(error, "strerror", None)
    return f"{type(error).__name__}: {detail}" if detail else type(error).__name__


def parse_answer(data: bytes, route: str):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique_members)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Malformed(route) from None


def api(method: str, route: str, payload: bytes | None = None, token: str | None = None,
        timeout: float = SOCKET_SECONDS):
    if token is not None and not route.startswith("/api/creator/"):
        raise AssertionError("the credential goes only to creator routes")
    where = origin()
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(payload))
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    conn = connection(where.scheme, where.host, where.port, timeout)
    sent = False
    try:
        conn.connect()
        sent = True
        conn.request(method, route, body=None if payload is None else io.BytesIO(payload), headers=headers)
        response = conn.getresponse()
        data = response.read(ANSWER_LIMIT + 1)
    except (OSError, http.client.HTTPException) as error:
        raise NetworkFailure(f"{method} {route}: network failure ({reason(error)})", sent) from None
    finally:
        conn.close()
    status, whole = response.status, len(data) <= ANSWER_LIMIT
    if 200 <= status < 300:
        if not whole:
            raise Malformed(route)
        return status, parse_answer(data, route) if data else None
    if 300 <= status < 400:
        raise HTTPFailure(f"{method} {route}: redirect {status} not followed", status)
    fields, candidates = {}, None
    try:
        body = parse_answer(data, route) if data and whole else None
        if isinstance(body, dict):
            if isinstance(body.get("error"), dict):
                fields = {name: value for name, value in body["error"].items() if isinstance(value, str)}
            if status == 409 and "candidates" in body:
                candidates = candidate_views(body["candidates"])
    except Malformed:
        pass
    code, text = fields.get("code"), fields.get("message")
    message = f"{method} {route}: {status}" + (f" {code}" if code else "") + (f": {text}" if text else "")
    hint = {401: "sign in again: run login", 403: "this account has no creator access"}.get(status)
    if hint and token is not None:
        message += f" ({hint})"
    raise HTTPFailure(message, status, code, fields.get("field"), candidates)


def need(value, name: str, kind, nullable: bool = False, choices=None):
    if not isinstance(value, dict) or name not in value:
        raise Malformed()
    item = value[name]
    if item is None and nullable:
        return None
    if (not isinstance(item, kind) or kind is int and isinstance(item, bool)
            or choices is not None and item not in choices):
        raise Malformed()
    return item


def candidate_views(items) -> list:
    if not isinstance(items, list):
        raise Malformed()
    return [{"game": need(item, "game", str), "title": need(item, "title", str),
             "reason": need(item, "reason", str)} for item in items]


def release_view(release: dict) -> dict:
    view = {"releaseCounter": need(release, "releaseCounter", int), "version": need(release, "version", str),
            "audience": need(release, "audience", str)}
    if "createdAt" in release:
        view["createdAt"] = need(release, "createdAt", str)
    return view


def builder_view(value) -> dict:
    builder = need(value, "builder", dict)
    return {"id": need(builder, "id", str), "revision": need(builder, "revision", str),
            "hostContract": need(builder, "hostContract", int)}


def submission_view(value) -> dict:
    release = need(value, "release", dict, nullable=True)
    diagnostics = [{"rule": need(item, "rule", str, nullable=True), "severity": need(item, "severity", str),
                    "message": need(item, "message", str), "file": need(item, "file", str, nullable=True),
                    "line": need(item, "line", int, nullable=True) if "line" in item else None}
                   for item in need(value, "diagnostics", list)]
    return {
        "id": need(value, "id", str), "mode": need(value, "mode", str),
        "game": need(value, "game", str, nullable=True), "state": need(value, "state", str, choices=STATES),
        "failure": need(value, "failure", str, nullable=True, choices=FAILURES),
        "builder": builder_view(value),
        "release": release_view(release) if release is not None else None,
        "diagnostics": diagnostics,
        "createdAt": need(value, "createdAt", str), "finishedAt": need(value, "finishedAt", str, nullable=True),
    }


def is_link(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & NAME_SURROGATE)


def state_directory() -> str:
    if WINDOWS:
        base = os.environ.get("LOCALAPPDATA", "")
        drive, rest = os.path.splitdrive(base)
        if not drive or not rest.startswith(("\\", "/")):
            raise Failure("LOCALAPPDATA must be a full path with a drive and a root")
    else:
        base = os.environ.get("XDG_CONFIG_HOME", "")
        if not os.path.isabs(base):
            home = os.environ.get("HOME", "")
            if not os.path.isabs(home):
                raise Failure("HOME must be an absolute path")
            base = os.path.join(home, ".config")
    # `..` is resolved here, so the placement check and every later use name one directory.
    return os.path.normpath(os.path.join(base, "gamejam"))


def check_placement(directory: str) -> None:
    existing = directory
    while not os.path.lexists(existing):
        parent = os.path.dirname(existing)
        if parent == existing:
            break
        existing = parent
    current = os.path.realpath(existing)
    if not os.path.isdir(current):
        raise Failure(f"{current} is not a directory, so the client's state cannot live below it")
    while True:
        try:
            os.lstat(os.path.join(current, "gamejam.json"))
        except FileNotFoundError:
            pass
        except OSError as error:
            raise Failure(f"cannot check {current} for gamejam.json ({type(error).__name__})") from None
        else:
            raise Failure(f"the client's state at {directory} would be inside the Gamejam project at {current}; "
                          "point the configuration directory outside every project")
        parent = os.path.dirname(current)
        if parent == current:
            return
        current = parent


def check_private_directory(path: str) -> None:
    info = os.lstat(path)
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise Failure(f"{path} must be a directory, not a link")
    if not WINDOWS:
        if info.st_uid != os.getuid():
            raise Failure(f"{path} is owned by another user")
        if info.st_mode & 0o077:
            raise Failure(f"{path} is open to group or others; run chmod 700 on it")


def open_state_file(path: str, flags: int) -> int:
    if WINDOWS:
        try:
            if is_link(os.lstat(path)):
                raise Failure(f"{path} is a link")
        except FileNotFoundError:
            pass
    try:
        fd = os.open(path, flags | NOFOLLOW | NONBLOCK | BINARY, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise Failure(f"{path} is a link") from None
        raise
    info = os.fstat(fd)
    problem = None
    if not stat.S_ISREG(info.st_mode):
        problem = "is not a regular file"
    elif info.st_nlink != 1:
        problem = "has another name (a hard link); remove the other name"
    elif not WINDOWS and info.st_uid != os.getuid():
        problem = "is owned by another user"
    elif not WINDOWS and info.st_mode & 0o077:
        problem = "is open to group or others; run chmod 600 on it"
    if problem:
        os.close(fd)
        raise Failure(f"{path} {problem}")
    return fd


def parse_state(raw: bytes, path: str) -> dict:
    numbers = (int, float)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_members)
        if not isinstance(data, dict) or set(data) != {"origins"} or not isinstance(data["origins"], dict):
            raise ValueError
        for entry in data["origins"].values():
            if not isinstance(entry, dict) or set(entry) - {"credential", "pending"}:
                raise ValueError
            shapes = {"credential": {"token": str, "expiresAt": numbers, "signIn": str},
                      "pending": {"signIn": str, "deviceCode": str, "userCode": str, "verificationUri": str,
                                  "verificationUriComplete": str, "expiresAt": numbers, "interval": numbers,
                                  "nextPollAt": numbers}}
            for name, shape in shapes.items():
                if name in entry and (not isinstance(entry[name], dict) or set(entry[name]) != set(shape)
                                      or any(not isinstance(entry[name][key], kind) for key, kind in shape.items())):
                    raise ValueError
        return data
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Failure(f"the state file {path} is not valid; remove it and sign in again") from None


class Store:
    """The state file, read and changed only while the lock on state.lock is held."""

    def __enter__(self) -> "Store":
        self.directory = state_directory()
        check_placement(self.directory)
        os.makedirs(os.path.dirname(self.directory), exist_ok=True)
        try:
            os.mkdir(self.directory, 0o700)
        except FileExistsError:
            pass
        check_private_directory(self.directory)
        self.lock = open_state_file(os.path.join(self.directory, "state.lock"), os.O_RDWR | os.O_CREAT)
        try:
            self._acquire()
        except BaseException:
            os.close(self.lock)
            raise
        return self

    def _acquire(self) -> None:
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                if WINDOWS:
                    os.lseek(self.lock, 0, os.SEEK_SET)
                    msvcrt.locking(self.lock, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except CONTENTION:
                if time.monotonic() >= deadline:
                    raise Failure(f"another run holds the client's state in {self.directory}; try again") from None
                time.sleep(0.1)

    def __exit__(self, *exc) -> None:
        try:
            if WINDOWS:
                os.lseek(self.lock, 0, os.SEEK_SET)
                msvcrt.locking(self.lock, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self.lock, fcntl.LOCK_UN)
        finally:
            os.close(self.lock)

    def read(self) -> dict:
        """The state as stored. Every expiry judgment under the lock uses self.moment, as write's pruning does."""
        self.moment = time.time()
        path = os.path.join(self.directory, "state.json")
        try:
            fd = open_state_file(path, os.O_RDONLY)
        except FileNotFoundError:
            return {"origins": {}}
        with os.fdopen(fd, "rb") as handle:
            return parse_state(handle.read(), path)

    def write(self, data: dict) -> None:
        origins = data["origins"]
        for key in list(origins):
            entry = origins[key]
            # A credential leaves only through revoke(); an expired sign-in needs nothing from the server.
            if "pending" in entry and entry["pending"]["expiresAt"] <= self.moment:
                del entry["pending"]
            if not entry:
                del origins[key]
        temporary = os.path.join(self.directory, "state.json.tmp")
        try:
            info = os.lstat(temporary)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISDIR(info.st_mode) and not is_link(info):
                raise Failure(f"{temporary} is a directory; remove it")
            os.unlink(temporary)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | BINARY, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(json_bytes(data) + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, os.path.join(self.directory, "state.json"))
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


def entry_of(data: dict) -> dict:
    return data["origins"].setdefault(origin().text, {})


def check_addresses(uri: str, complete: str, user_code: str) -> None:
    parts = address(uri)
    if (parts is None or parts.scheme != "https" or "#" in uri or not USER_CODE.fullmatch(user_code)
            or complete != uri + "#" + user_code):
        raise Failure("the server returned verification addresses that are not https or do not carry the code; "
                      "nothing is shown")


def cmd_login(args) -> int:
    if args.wait is not None:
        return login_wait(args.wait)
    with Store() as store:
        data = store.read()
        _, body = api("POST", "/api/auth/device", json_bytes({"client": DEVICE_CLIENT}))
        device_code = need(body, "deviceCode", str)
        SECRETS.add(device_code)
        user_code, uri = need(body, "userCode", str), need(body, "verificationUri", str)
        complete = need(body, "verificationUriComplete", str)
        lifetime, interval = need(body, "expiresIn", int), max(1, need(body, "interval", int))
        if lifetime <= 0:
            raise Malformed("/api/auth/device")
        check_addresses(uri, complete, user_code)
        sign_in = secrets.token_hex(12)
        moment = store.moment
        entry_of(data)["pending"] = {"signIn": sign_in, "deviceCode": device_code, "userCode": user_code,
                                     "verificationUri": uri, "verificationUriComplete": complete,
                                     "expiresAt": moment + lifetime, "interval": interval,
                                     "nextPollAt": moment + interval}
        store.write(data)
    emit({"signIn": sign_in, "userCode": user_code, "verificationUri": uri, "verificationUriComplete": complete,
          "expiresAt": iso(moment + lifetime), "origin": origin().text, "next": f"login --wait {sign_in}"})
    return DONE


def login_wait(sign_in: str) -> int:
    deadline = time.monotonic() + WAIT_SECONDS
    replaced = None
    while True:
        with Store() as store:
            data = store.read()
            entry = entry_of(data)
            moment = store.moment
            credential, pending = entry.get("credential"), entry.get("pending")
            if credential and credential["signIn"] == sign_in and credential["expiresAt"] > moment:
                break
            if not pending or pending["signIn"] != sign_in or pending["expiresAt"] <= moment:
                emit({"status": "ended"})
                return FAILED
            delay = pending["nextPollAt"] - moment
            if delay <= 0:
                SECRETS.add(pending["deviceCode"])
                pending["nextPollAt"] = moment + pending["interval"]
                store.write(data)
                try:
                    _, body = api("POST", "/api/auth/device/token", json_bytes({"deviceCode": pending["deviceCode"]}),
                                  timeout=POLL_SOCKET_SECONDS)
                    result = need(body, "status", str)
                except HTTPFailure as failure:
                    if failure.status != 429:
                        raise
                    result = "pending"
                if result == "approved":
                    token = need(body, "token", str)
                    if not B64TOKEN.fullmatch(token):
                        raise Failure("the server returned a malformed credential; it was not stored")
                    SECRETS.add(token)
                    try:
                        expires = datetime.fromisoformat(need(body, "expiresAt", str))
                    except ValueError:
                        raise Malformed("/api/auth/device/token") from None
                    if expires.tzinfo is None:
                        raise Malformed("/api/auth/device/token")
                    if expires.timestamp() <= moment:
                        raise Failure("the server returned a credential that has already expired; it was not stored")
                    replaced = entry.get("credential")
                    entry["credential"] = {"token": token, "expiresAt": expires.timestamp(), "signIn": sign_in}
                    del entry["pending"]
                    store.write(data)
                    break
                if result in ("denied", "expired"):
                    del entry["pending"]
                    store.write(data)
                    emit({"status": "denied" if result == "denied" else "ended"})
                    return FAILED
                if result != "pending":
                    raise Malformed("/api/auth/device/token")
                pending["nextPollAt"] = time.time() + pending["interval"]
                store.write(data)
                delay = pending["interval"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            emit({"status": "pending", "signIn": sign_in, "next": f"login --wait {sign_in}"})
            return PENDING
        time.sleep(min(delay, remaining))
    emit({"status": "approved", "origin": origin().text, "revoked": revoke(replaced)})
    return DONE


def revoke(credential: dict | None) -> bool | None:
    if credential is None:
        return None
    token = credential["token"]
    if not B64TOKEN.fullmatch(token):
        return False
    SECRETS.add(token)
    try:
        api("DELETE", "/api/creator/session", token=token)
    except Failure:
        return False
    return True


def cmd_logout(args) -> int:
    with Store() as store:
        data = store.read()
        entry = entry_of(data)
        credential = entry.pop("credential", None)
        entry.pop("pending", None)
        store.write(data)
    emit({"signedOut": True, "revoked": revoke(credential), "origin": origin().text})
    return DONE


def signed_in(account: str | None) -> tuple[str, dict]:
    with Store() as store:
        credential = entry_of(store.read()).get("credential")
    if credential is None or credential["expiresAt"] <= store.moment:
        raise Failure("not signed in: run login", next="login")
    token = credential["token"]
    if not B64TOKEN.fullmatch(token):
        raise Failure("the stored credential is malformed: run logout, then login")
    SECRETS.add(token)
    _, body = api("GET", "/api/creator/me", token=token)
    user = {"userId": need(body, "userId", str), "email": need(body, "email", str)}
    if account is not None and user["userId"] != account:
        raise Failure(f"the signed-in account is {user['userId']}, not {account}: confirm the account with whoami",
                      account=user["userId"])
    return token, user


def cmd_whoami(args) -> int:
    _, user = signed_in(None)
    emit({**user, "origin": origin().text})
    return DONE


def cmd_reference(args) -> int:
    _, body = api("GET", "/api/creator/compatibility")
    view, document = builder_view(body), need(body, "document", str)
    if not document.strip():
        raise Failure("the server returned an empty reference")
    try:
        data = document.encode("utf-8")
    except UnicodeEncodeError:
        raise Malformed("/api/creator/compatibility") from None
    progress(json_bytes({"builder": view}).decode("ascii"))
    sys.stdout.buffer.write(data)
    sys.stdout.flush()
    return DONE


def cmd_games(args) -> int:
    token, _ = signed_in(args.account)
    _, body = api("GET", "/api/creator/games", token=token)
    games = []
    for item in need(body, "games", list):
        latest = need(item, "latestRelease", dict, nullable=True)
        games.append({"game": need(item, "game", str), "title": need(item, "title", str),
                      "latestRelease": release_view(latest) if latest is not None else None,
                      "public": need(item, "public", bool)})
    emit({"games": games})
    return DONE


def cmd_submissions(args) -> int:
    token, _ = signed_in(args.account)
    _, body = api("GET", "/api/creator/submissions", token=token)
    emit({"submissions": [submission_view(item) for item in need(body, "submissions", list)]})
    return DONE


def cmd_wait(args) -> int:
    deadline = time.monotonic() + WAIT_SECONDS
    token, _ = signed_in(args.account)
    route = "/api/creator/submissions/" + urllib.parse.quote(args.id, safe="")
    while True:
        _, body = api("GET", route, token=token)
        submission = submission_view(need(body, "submission", dict))
        if submission["state"] in ("published", "passed", "failed"):
            emit({"submission": submission})
            return DONE if submission["state"] != "failed" else FAILED
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            emit({"submission": submission, "next": f"wait {submission['id']} --account {args.account}"})
            return PENDING
        time.sleep(min(FOLLOW_SECONDS, remaining))


NUMBER = object()


def refuse_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def parse_manifest(raw: bytes) -> dict:
    if raw.startswith(b"\xef\xbb\xbf"):
        raise Failure("gamejam.json starts with a byte-order mark; save it without one")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Failure("gamejam.json is not UTF-8") from None
    try:
        # Numbers stay unconverted: the manifest is sent as its bytes, never re-encoded.
        manifest = json.loads(text, object_pairs_hook=unique_members, parse_constant=refuse_constant,
                              parse_int=lambda _: NUMBER, parse_float=lambda _: NUMBER)
        json.dumps(manifest, ensure_ascii=False, default=lambda _: 0).encode("utf-8")
    except RecursionError:
        raise Failure("gamejam.json is nested too deeply") from None
    except UnicodeEncodeError:
        raise Failure("gamejam.json holds a lone surrogate escape") from None
    except ValueError as error:
        raise Failure(f"gamejam.json is not valid JSON: {error}") from None
    if not isinstance(manifest, dict):
        raise Failure("gamejam.json must hold one JSON object")
    return manifest


def valid_path(path: str) -> bool:
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if not encoded or len(encoded) > 512 or "\\" in path or CONTROL.search(path):
        return False
    return all(part not in ("", ".", "..") and len(part.encode("utf-8")) <= 255 for part in path.split("/"))


def named_art(manifest: dict) -> set:
    card = manifest.get("card")
    cover = card.get("cover") if isinstance(card, dict) else None
    if not isinstance(cover, dict):
        return set()
    references = [cover.get(role) for role in ART_ROLES]
    if isinstance(cover.get("screenshots"), list):
        references.extend(cover["screenshots"])
    return {item["file"] for item in references if isinstance(item, dict) and isinstance(item.get("file"), str)}


def kept_art(path: str) -> bool:
    return valid_path(path) and ":" not in path and path.startswith("card/")


def identity(info) -> tuple:
    if not info.st_ino:
        raise Failure("this volume does not identify directories; move the project to another volume")
    return info.st_dev, info.st_ino


def open_regular(location: str, name: str):
    """A binary reader of a regular file, opened without following a final link or waiting on a pipe."""
    fd = os.open(location, os.O_RDONLY | NOFOLLOW | NONBLOCK | BINARY)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Failure(f"{name} is not a regular file")
    return os.fdopen(fd, "rb")


def hashed(location: str, path: str, size: int) -> Entry:
    with open_regular(location, path) as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        count = handle.tell()
    if count != size:
        raise Failure(f"{path} changed while it was read; take the inventory again")
    return Entry(path, digest, size, location)


def walk_dist(root: str, dist: str) -> list:
    seen = [identity(os.stat(root))]
    card = os.path.join(root, "card")
    try:
        card_info = os.lstat(card)
        if stat.S_ISDIR(card_info.st_mode) and not is_link(card_info):
            seen.append(identity(card_info))
    except FileNotFoundError:
        pass
    current = root
    for part in dist.split("/"):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            raise Failure(f"the output directory {dist} does not exist; build the project first") from None
        if is_link(info):
            raise Failure(f"the output directory {dist} passes through a link at {part}")
        if not stat.S_ISDIR(info.st_mode):
            raise Failure(f"the output directory {dist} is not a directory")
        if identity(info) in seen:
            raise Failure(f"the output directory {dist} names the project, its card folder or one of its own parents")
        seen.append(identity(info))
    files, pending = [], [(current, dist)]
    while pending:
        directory, relative = pending.pop()
        with os.scandir(directory) as entries:
            children = list(entries)
        for child in children:
            path = f"{relative}/{child.name}"
            if not valid_path(path):
                raise Failure(f"{path!r} is not a valid submission path (UTF-8, at most 512 bytes, no backslash "
                              "or control character, components of at most 255 bytes)")
            info = os.lstat(child.path)
            if is_link(info):
                raise Failure(f"{path} is a link; links are never sent")
            if stat.S_ISDIR(info.st_mode):
                pending.append((child.path, path))
            elif stat.S_ISREG(info.st_mode):
                files.append(hashed(child.path, path, info.st_size))
            else:
                raise Failure(f"{path} is not a regular file or a directory")
    return files


def art_entry(root: str, path: str) -> Entry | None:
    current, parts = root, path.split("/")
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if is_link(info):
            raise Failure(f"art {path} passes through a link at {part}")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            return None
    if not stat.S_ISREG(info.st_mode):
        raise Failure(f"art {path} is not a regular file")
    return hashed(current, path, info.st_size)


def take_inventory(project: str) -> Inventory:
    root = os.path.abspath(project)
    if not os.path.isdir(root):
        raise Failure(f"{root} is not a directory")
    manifest_path = os.path.join(root, "gamejam.json")
    try:
        info = os.lstat(manifest_path)
    except FileNotFoundError:
        raise Failure(f"{root} has no gamejam.json") from None
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise Failure("gamejam.json must be a regular file, not a link")
    with open_regular(manifest_path, "gamejam.json") as handle:
        raw = handle.read()
    manifest = parse_manifest(raw)
    dist, game = manifest.get("dist"), manifest.get("game")
    if not isinstance(dist, str):
        raise Failure("gamejam.json must name its output directory as a string dist")
    if game is not None and not isinstance(game, str):
        raise Failure("gamejam.json game must be a string")
    if not valid_path(dist) or ":" in dist or dist.split("/")[0] == "card":
        raise Failure(f"dist {dist!r} must be a relative path with / separators, outside card/, with no colon, "
                      "backslash, control character, empty, . or .. component")
    files = walk_dist(root, dist)
    for path in sorted(path for path in named_art(manifest) if kept_art(path)):
        entry = art_entry(root, path)
        if entry is not None:
            files.append(entry)
    files.sort(key=lambda entry: entry.path)
    records = [[entry.path, entry.sha256, entry.size] for entry in files]
    snapshot = hashlib.sha256(json_bytes({"files": records, "manifest": hashlib.sha256(raw).hexdigest()})).hexdigest()
    title = manifest.get("title")
    return Inventory(root, raw, title if isinstance(title, str) else None, game, dist, files, snapshot)


def reviewed(project: str, snapshot: str) -> Inventory:
    inventory = take_inventory(project)
    if inventory.snapshot != snapshot:
        raise Failure("the project changed since the reviewed inventory; take the inventory again and review it",
                      snapshot=inventory.snapshot)
    return inventory


def file_list(inventory: Inventory) -> list:
    return [{"path": entry.path, "sha256": entry.sha256, "bytes": entry.size} for entry in inventory.files]


def cmd_inventory(args) -> int:
    inventory = take_inventory(args.project)
    emit({"project": inventory.root, "title": inventory.title, "game": inventory.game, "dist": inventory.dist,
          "files": file_list(inventory),
          "totals": {"files": len(inventory.files), "bytes": sum(entry.size for entry in inventory.files)},
          "snapshot": inventory.snapshot})
    return DONE


def cmd_match(args) -> int:
    inventory = reviewed(args.project, args.snapshot)
    token, _ = signed_in(args.account)
    request = json_bytes({"title": inventory.title or "", "files": file_list(inventory)})
    _, body = api("POST", "/api/creator/games/match", request, token=token)
    emit({"candidates": candidate_views(need(body, "candidates", list))})
    return DONE


def checked_upload(entry: Entry, method: str, url: str, pairs: list) -> Upload:
    if method != "PUT":
        raise Failure("an upload instruction is not a PUT; nothing more was sent")
    parts = address(url)
    if parts is None or parts.fragment:
        raise Failure("an upload instruction holds a malformed address; nothing more was sent")
    allowed_scheme(parts.scheme, parts.hostname, "an upload address")
    names, length = set(), None
    for name, value in pairs:
        if (not isinstance(value, str) or not FIELD_NAME.fullmatch(name)
                or any(character != "\t" and not " " <= character <= "~" for character in value)):
            raise Failure("an upload instruction holds a malformed header; nothing more was sent")
        lower = name.lower()
        if lower in names:
            raise Failure("an upload instruction repeats a header; nothing more was sent")
        if lower in REFUSED_HEADERS:
            raise Failure(f"an upload instruction carries {name}; nothing more was sent")
        names.add(lower)
        if lower == "content-length":
            length = value
    if length is not None and length != str(entry.size):
        raise Failure("an upload instruction gives a length other than the file's; nothing more was sent")
    return Upload(entry, parts, pairs, "host" in names, length is None)


def put(upload: Upload) -> None:
    entry, parts = upload.entry, upload.parts
    with open_regular(entry.location, entry.path) as handle:
        data = handle.read(entry.size + 1)
    if len(data) != entry.size or hashlib.sha256(data).hexdigest() != entry.sha256:
        raise Failure(f"{entry.path} changed since the inventory; take the inventory again")
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    conn = connection(parts.scheme, parts.hostname, parts.port, SOCKET_SECONDS)
    try:
        conn.putrequest("PUT", target, skip_host=upload.has_host, skip_accept_encoding=True)
        for name, value in upload.pairs:
            conn.putheader(name, value)
        if upload.add_length:
            conn.putheader("Content-Length", str(entry.size))
        conn.endheaders()
        conn.send(io.BytesIO(data))
        response = conn.getresponse()
        response.read(1 << 16)
    except (OSError, http.client.HTTPException) as error:
        raise Failure(f"uploading {entry.path} failed ({reason(error)})") from None
    finally:
        conn.close()
    if 200 <= response.status < 300:
        return
    if response.status in (409, 412):
        raise Replan(f"uploading {entry.path} was refused with status {response.status}")
    if 300 <= response.status < 400:
        raise Failure(f"uploading {entry.path} answered a redirect ({response.status}), which is not followed")
    raise Failure(f"uploading {entry.path} failed with status {response.status}")


def submission_body(members: dict, inventory: Inventory) -> bytes:
    # The manifest goes byte for byte: the server compares numbers by their spelling.
    return (json_bytes(members)[:-1] + b',"manifest":' + inventory.manifest
            + b',"files":' + json_bytes(file_list(inventory)) + b"}")


def submit(token: str, inventory: Inventory, members: dict, target: str | None, account: str) -> int:
    if not inventory.files:
        raise Failure(f"the output directory {inventory.dist} holds no files; build the project first")
    by_digest = {}
    for entry in inventory.files:
        by_digest.setdefault(entry.sha256, entry)
    distinct = [{"sha256": digest, "bytes": entry.size} for digest, entry in by_digest.items()]
    last = None
    for _ in range(ROUNDS):
        if last is not None:
            progress(f"{last}; asking for uploads again")
        _, body = api("POST", "/api/creator/uploads", json_bytes({"files": distinct}), token=token)
        uploads = []
        for item in need(body, "missing", list):
            given = need(item, "upload", dict)
            url = need(given, "url", str)
            SECRETS.add(url)
            entry = by_digest.get(need(item, "sha256", str))
            if entry is None:
                raise Failure("the server listed a file that was not asked for; nothing more was sent")
            uploads.append(checked_upload(entry, need(given, "method", str), url,
                                          list(need(given, "headers", dict).items())))
        progress(f"uploads: {len(uploads)} of {len(distinct)} distinct files missing")
        try:
            for upload in uploads:
                put(upload)
        except Replan as replan:
            last = replan
            continue
        if uploads:
            progress(f"uploaded {len(uploads)} files")
        try:
            status, answer = api("POST", "/api/creator/submissions", submission_body(members, inventory), token=token)
        except Malformed as failure:
            raise may_have_accepted(failure) from None
        except NetworkFailure as failure:
            if failure.sent:
                raise may_have_accepted(failure) from None
            raise
        except HTTPFailure as failure:
            if failure.status == 400 and failure.code == "VALIDATION" and failure.field == "files":
                last = failure
                continue
            if failure.status >= 500 and failure.status != 503:
                raise may_have_accepted(failure) from None
            raise
        try:
            if status == 200 and need(answer, "unchanged", bool):
                emit({"unchanged": True, "game": target, "release": release_view(need(answer, "release", dict))})
                return DONE
            submission = submission_view(need(answer, "submission", dict))
        except Malformed as failure:
            raise may_have_accepted(failure) from None
        progress(f"accepted submission {submission['id']}")
        emit({"submission": submission, "next": f"wait {submission['id']} --account {account}"})
        return PENDING
    raise last


def may_have_accepted(cause: Failure) -> Failure:
    return Failure(f"{cause}; the server may have accepted the submission: list submissions before submitting again",
                   **cause.details, mayHaveAccepted=True)


def cmd_check(args) -> int:
    inventory = reviewed(args.project, args.snapshot)
    token, _ = signed_in(args.account)
    return submit(token, inventory, {"mode": "check"}, None, args.account)


def cmd_publish(args) -> int:
    if args.allow_duplicate and not args.new:
        raise Usage("--allow-duplicate is accepted only with --new")
    inventory = reviewed(args.project, args.snapshot)
    if not inventory.game:
        raise Usage("gamejam.json names no game: record the confirmed target in it first")
    if args.new:
        new_game = {"game": inventory.game, **({"allowDuplicate": True} if args.allow_duplicate else {})}
        members = {"mode": "publish", "newGame": new_game}
    else:
        members = {"mode": "publish", "game": inventory.game}
    token, _ = signed_in(args.account)
    return submit(token, inventory, members, inventory.game, args.account)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage(message)


def parser() -> Parser:
    root = Parser(prog="gamejam.py", description="Gamejam creator client")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("login").add_argument("--wait", metavar="SIGN_IN")
    for name in ("logout", "whoami", "reference"):
        commands.add_parser(name)
    for name in ("games", "submissions"):
        commands.add_parser(name).add_argument("--account", required=True)
    commands.add_parser("inventory").add_argument("project")
    for name in ("match", "check", "publish"):
        command = commands.add_parser(name)
        command.add_argument("project")
        command.add_argument("--snapshot", required=True)
        command.add_argument("--account", required=True)
        if name == "publish":
            command.add_argument("--new", action="store_true")
            command.add_argument("--allow-duplicate", action="store_true")
    wait = commands.add_parser("wait")
    wait.add_argument("id")
    wait.add_argument("--account", required=True)
    return root


COMMANDS = {"login": cmd_login, "logout": cmd_logout, "whoami": cmd_whoami, "reference": cmd_reference,
            "games": cmd_games, "submissions": cmd_submissions, "inventory": cmd_inventory, "match": cmd_match,
            "check": cmd_check, "publish": cmd_publish, "wait": cmd_wait}


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        return COMMANDS[args.command](args)
    except Failure as failure:
        details = {key: value for key, value in failure.details.items() if value is not None}
        emit({"error": {"message": str(failure), **details}})
        return USAGE if isinstance(failure, Usage) else FAILED
    except OSError as error:
        emit({"error": {"message": f"{type(error).__name__}: {error.strerror or 'operating system error'}",
                        **({"path": error.filename} if isinstance(error.filename, str) else {})}})
        return FAILED
    except Exception as error:
        emit({"error": {"message": f"unexpected {type(error).__name__}"}})
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
