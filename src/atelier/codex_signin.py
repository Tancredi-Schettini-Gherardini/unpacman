"""Codex's ChatGPT sign-in: renewed in one place, lent without its renewing part.

The sign-in (`auth.json`) holds an *access token*, good for about ten days, and
a *refresh token*, which buys the next pair and **works only once**. Whoever
spends it must save what came back, or the sign-in is lost and every later use
answers "your refresh token was already used" (2026-12-29: explanations run
Codex under unpacman's own macOS sandbox, which let it write `auth.json` and
nothing beside it; that was enough for Codex 0.162.1, not for 0.179.0 and
0.180.0, which spent the token and were refused the save).

So, whatever files a future Codex writes when it saves a sign-in:

* **One place renews** (`ensure_fresh`), before Codex is started for anything:
  Codex itself, outside any sandbox, in the sign-in's own folder, asked through
  its app-server (`account/read` with `refreshToken`). No prompt, paper or model
  is involved, and unpacman never writes the sign-in or sees a new token: what
  happened is read from the file afterwards.
* **Early** (`RENEW_BEFORE`): what is started with the sign-in then has no
  reason to renew it, and a renewal that fails is noticed while the sign-in
  still works.
* **One at a time**: Codex does not prevent two of its processes from spending
  the same token (seen with 0.162.1, 0.179.0 and 0.180.0). The lock is held on
  the sign-in's folder itself, so every copy of unpacman shares it and no file
  is added there. The ChatGPT app and editors do not take it: renewing early
  makes a clash with them unlikely, not impossible.
* **A sandboxed call is lent a pass** (`lend`): a private copy of the sign-in
  whose refresh token is empty. It cannot lose what it was not given.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RENEW_BEFORE = 24 * 3600.0      # renew a sign-in with less than this left
RENEW_TIMEOUT = 30.0            # for Codex to answer; it takes about a second
EXIT_TIMEOUT = 30.0             # for it to end by itself afterwards; killed only then
LOCK_TIMEOUT = RENEW_TIMEOUT + EXIT_TIMEOUT + 5.0
RETRY_AFTER = 10 * 60.0         # after a failure, while the sign-in still works


@dataclass(frozen=True, slots=True)
class Freshness:
    """What `ensure_fresh` found. `usable` is False only for a sign-in known to
    have expired; `trouble` says why a renewal that was due did not happen."""

    usable: bool = True
    renewed: bool = False
    trouble: str = ""


def folder_of(account: Any | None) -> Path:
    """The folder that holds this account's sign-in."""
    chosen = getattr(account, "config_dir", None)
    return Path(chosen).expanduser() if chosen else Path.home() / ".codex"


def _read(folder: Path) -> dict[str, Any]:
    try:
        data = json.loads((folder / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def expires_at(data: dict[str, Any]) -> float | None:
    """When the access token expires. None when there is nothing to renew (an
    API key, no sign-in) or when it does not say: such a sign-in is left to
    Codex, as it always was."""
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("refresh_token"):
        return None
    try:
        claims = str(tokens["access_token"]).split(".")[1]
        claims += "=" * (-len(claims) % 4)
        return float(json.loads(base64.urlsafe_b64decode(claims))["exp"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


@contextlib.contextmanager
def _only_one(folder: Path) -> Iterator[int | None]:
    """Hold the folder's lock: yields the descriptor that holds it, None if it
    could not be had in time. The system lets go of it when every process that
    has the descriptor has ended."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        deadline, held = time.monotonic() + LOCK_TIMEOUT, False
        while not held:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
        yield fd if held else None
    finally:
        os.close(fd)


def ask_codex_to_renew(exe: str, folder: Path, *, options: Sequence[str] = (),
                       env: dict[str, str] | None = None,
                       lock: int | None = None) -> dict[str, Any]:
    """Have Codex renew the sign-in in `folder`. Returns its answer ({} if it
    gave none), which does not say whether the sign-in was renewed: Codex
    answers with an error when something else it looks up fails after the new
    sign-in is saved. Look at the file.

    Codex is handed the `lock` too: if unpacman is stopped meanwhile, Codex
    still finishes and saves, and an unpacman opened again must wait for it.

    `options` and `env` are for unpacman's check of a new Codex, which points it
    at a stand-in server (deslopify.app.signin_check)."""
    from .access import clean_environment

    full = clean_environment() | (env or {})
    full["CODEX_HOME"] = str(folder)
    try:
        proc = subprocess.Popen(
            [exe, "app-server", *options], cwd=folder, env=full, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=() if lock is None else (lock,))
    except OSError:
        return {}
    answer: dict[str, Any] = {}
    # Ends the wait for an answer. Codex is asked to end (SIGTERM), not killed.
    timer = threading.Timer(RENEW_TIMEOUT, proc.terminate)
    timer.daemon = True
    timer.start()
    try:
        with contextlib.suppress(OSError, ValueError):
            assert proc.stdin is not None and proc.stdout is not None
            for message in (
                {"id": 1, "method": "initialize",
                 "params": {"clientInfo": {"name": "unpacman", "version": "1"}}},
                {"method": "initialized"},
                {"id": 2, "method": "account/read", "params": {"refreshToken": True}},
            ):
                proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                try:
                    got = json.loads(line)
                except ValueError:
                    continue
                if isinstance(got, dict) and got.get("id") == 2:
                    answer = got
                    break
    finally:
        timer.cancel()
        # End of input: Codex finishes what it is doing and exits by itself.
        with contextlib.suppress(OSError):
            proc.stdin.close()
        try:
            proc.wait(EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()
    return answer


# Renewals that failed: folder → (the sign-in's modification time, when). While
# the sign-in still works, not every question should wait for another attempt.
_FAILED: dict[Path, tuple[int, float]] = {}


def ensure_fresh(exe: str, folder: Path) -> Freshness:
    """Renew the sign-in in `folder` if it is about to expire. Blocks — about a
    second, once in nine days; call it in a thread. Never raises."""
    try:
        return _ensure_fresh(exe, folder)
    except OSError as exc:
        until = expires_at(_read(folder))
        return Freshness(usable=until is None or until > time.time(),
                         trouble=f"the sign-in's folder could not be used: {exc}")


def _ensure_fresh(exe: str, folder: Path) -> Freshness:
    def due() -> float | None:
        """When the sign-in expires, if that is soon; None if nothing is due."""
        until = expires_at(_read(folder))
        return until if until is not None and until - time.time() < RENEW_BEFORE else None

    until = due()
    if until is None:
        return Freshness()
    folder = folder.resolve()
    stamp = (folder / "auth.json").stat().st_mtime_ns
    failed = _FAILED.get(folder)
    if (until > time.time() and failed and failed[0] == stamp
            and time.time() - failed[1] < RETRY_AFTER):
        return Freshness(trouble="it could not be renewed a few minutes ago")

    with _only_one(folder) as lock:
        # Another call may have renewed it while this one waited.
        until = due()
        if until is None:
            return Freshness()
        if lock is None:
            return Freshness(usable=until > time.time(),
                             trouble="another renewal is taking too long")
        answer = ask_codex_to_renew(exe, folder, lock=lock)
        after = expires_at(_read(folder))
        if after is not None and after > max(until, time.time()):
            _FAILED.pop(folder, None)
            return Freshness(renewed=True)
        with contextlib.suppress(OSError):
            _FAILED[folder] = ((folder / "auth.json").stat().st_mtime_ns, time.time())
        error = answer.get("error")
        said = str(error.get("message") or "") if isinstance(error, dict) else ""
        return Freshness(usable=until > time.time(),
                         trouble=said[:200] or "Codex did not renew it")


def _without_refresh_token(value: Any) -> Any:
    """The same data with every refresh token emptied, wherever it is kept."""
    if isinstance(value, dict):
        return {k: "" if k == "refresh_token" else _without_refresh_token(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_without_refresh_token(v) for v in value]
    return value


def lend(folder: Path, home: Path) -> bool:
    """Give the private CODEX_HOME `home` a pass: the sign-in in `folder`
    without its refresh token, readable by this user only. The caller deletes
    `home` when the call ends. False if there is no sign-in to lend."""
    data = _read(folder)
    if not data:
        return False
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(home / "auth.json",
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(_without_refresh_token(data), out)
    return True
