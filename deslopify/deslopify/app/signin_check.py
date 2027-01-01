"""Can this Codex keep ChatGPT's sign-in? Asked of a new one before it is used.

Codex 0.179.0 passed every check unpacman had and then lost its reader's
sign-in ten days later, when it was first renewed (2026-12-29; the story is in
`atelier.codex_signin`). So the updater now tries, with a **made-up sign-in**
and a stand-in for OpenAI's servers on this computer, the two things unpacman
relies on:

1. asked to renew a sign-in, Codex saves the new one;
2. in unpacman's sandbox, with a pass that cannot be renewed, it puts its
   question to the model with that pass.

Only a fault that was **seen** refuses a Codex. If a later version no longer
lets itself be pointed at a stand-in, nothing can be concluded and it is
accepted: refusing it would leave the reader without new models for good.
Nothing real is at stake either way — every token here is invented.
"""

from __future__ import annotations

import base64
import contextlib
import json
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from atelier import codex_signin

PASS_TIMEOUT = 20.0     # for the question to reach the stand-in; ~1 s if it does


def made_up_token(expires: float) -> str:
    """An access token no server would accept, in the shape Codex reads."""
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    return ".".join((part({"alg": "RS256", "typ": "JWT"}), part({
        "exp": int(expires), "iat": int(expires) - 864_000, "email": "nobody@example.com",
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus",
                                        "chatgpt_account_id": "made-up",
                                        "chatgpt_user_id": "made-up"}}), "c2ln"))


def made_up_signin(folder: Path, *, expires: float, refresh: str = "made-up-1") -> str:
    """Write a made-up sign-in to `folder`; returns its access token."""
    token = made_up_token(expires)
    path = folder / "auth.json"
    path.write_text(json.dumps({
        "auth_mode": "chatgpt", "OPENAI_API_KEY": None,
        "tokens": {"id_token": token, "access_token": token, "refresh_token": refresh,
                   "account_id": "made-up"},
        "last_refresh": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires - 864_000)),
    }), encoding="utf-8")
    path.chmod(0o600)
    return token


class StandIn:
    """OpenAI's servers, as far as this check needs them, on 127.0.0.1."""

    def __init__(self) -> None:
        self.spent: list[str] = []          # refresh tokens, in the order they came
        self.asked: list[str] = []          # Authorization of each question to a model
        self.reached = threading.Event()    # a question has come
        outer, lock = self, threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def answer(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, reply = 400, {"error": {"message": "stand-in"}}
                if self.path == "/refresh":
                    try:
                        token = str(json.loads(body).get("refresh_token") or "")
                    except (ValueError, AttributeError):
                        token = ""
                    with lock:              # each works once, as OpenAI's do
                        good = bool(token) and token not in outer.spent
                        outer.spent.append(token)
                        number = len(outer.spent) + 1
                    if good:
                        fresh = made_up_token(time.time() + 864_000)
                        status, reply = 200, {"id_token": fresh, "access_token": fresh,
                                              "refresh_token": f"made-up-{number}"}
                    else:
                        status, reply = 401, {"error": {"code": "refresh_token_reused",
                                                        "message": "already used"}}
                elif self.path.split("?")[0].endswith("/responses"):
                    outer.asked.append(self.headers.get("Authorization") or "")
                    outer.reached.set()
                out = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(out)

            do_GET = do_POST = answer

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        base = f"http://127.0.0.1:{self._server.server_port}"
        self.options = ["--config", f'chatgpt_base_url="{base}/backend-api"',
                        "--config", f'openai_base_url="{base}/v1"']
        self.env = {"CODEX_REFRESH_TOKEN_URL_OVERRIDE": f"{base}/refresh"}

    @contextlib.contextmanager
    def running(self) -> Iterator[StandIn]:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        try:
            yield self
        finally:
            self._server.shutdown()
            self._server.server_close()


def renewal_trouble(exe: str, work: Path) -> str:
    """Does Codex save a sign-in it is asked to renew?"""
    folder = work / "signin"
    folder.mkdir()
    before = made_up_signin(folder, expires=time.time() + 3600)
    with StandIn().running() as host:
        answer = codex_signin.ask_codex_to_renew(
            exe, folder, options=host.options, env={"HOME": str(work), **host.env})
    try:
        after = json.loads((folder / "auth.json").read_text())["tokens"]
        saved = after["access_token"] != before and after["refresh_token"] not in host.spent
    except (OSError, ValueError, KeyError, TypeError):
        saved = False
    if host.spent:
        return "" if saved else "does not save ChatGPT's sign-in when it renews it"
    error = answer.get("error")
    if isinstance(error, dict) and "unknown variant" in str(error.get("message")):
        return "can no longer be asked to renew ChatGPT's sign-in"
    return ""                               # it never came to the stand-in


def pass_trouble(exe: str, work: Path) -> str:
    """Does Codex, in the sandbox a question runs in, ask with a lent pass?"""
    from atelier.access import clean_environment, protect_provider

    from .explain import _codex_command

    folder, cwd = work / "lender", work / "call"
    state = cwd / "provider-state"
    folder.mkdir()
    token = made_up_signin(folder, expires=time.time() + 5 * 86_400)
    codex_signin.lend(folder, state / "codex")
    with StandIn().running() as host:
        argv = [exe, *_codex_command("gpt-5.5", cwd)[1:-1], *host.options, "-"]
        env = clean_environment() | {"CODEX_HOME": str(state / "codex")}
        argv, env = protect_provider(argv, env, cwd=cwd, state=state, readable=[],
                                     provider="codex")
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env | host.env, text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            return ""
        try:
            with contextlib.suppress(OSError):
                assert proc.stdin is not None
                proc.stdin.write("check\n")
                proc.stdin.close()
            deadline = time.monotonic() + PASS_TIMEOUT
            while (not host.reached.wait(0.1) and proc.poll() is None
                   and time.monotonic() < deadline):
                pass
        finally:
            proc.kill()
            proc.wait()
    if f"Bearer {token}" in host.asked:
        return ""
    if host.asked or host.spent:
        return "does not accept the sign-in unpacman lends it for a question"
    return ""                               # it never came to the stand-in


def signin_trouble(exe: str) -> str:
    """What this Codex does wrong with a sign-in, as a clause; "" if nothing was
    seen. A few seconds; run it in a thread."""
    with tempfile.TemporaryDirectory(prefix="unpacman-signin-check-") as raw:
        work = Path(raw).resolve()
        if found := renewal_trouble(exe, work):
            return found
        # The sandbox a question runs in is macOS's (access.sandbox_command).
        return pass_trouble(exe, work) if sys.platform == "darwin" else ""
