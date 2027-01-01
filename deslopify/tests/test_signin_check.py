"""A new Codex must keep a sign-in before it is used (app/signin_check.py), and a
question gets one that cannot be lost. Made-up sign-ins and stand-ins only."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from atelier import access, codex_signin
from atelier.providers.codex import CodexAdapter
from deslopify.app import agents, explain, keeper, signin_check
from test_app import app_cfg  # noqa: F401

AGENT = agents.Agent(account="codex", provider="codex", model="gpt-5.5", effort="low")


def codex_that(tmp_path: Path, app_server: str = "", ask: str = "") -> str:
    """A Codex whose two uses run the given Python; `post(path, body, bearer)`
    reaches the stand-in it was pointed at."""
    exe = tmp_path / "codex"
    exe.write_text(f"""#!{sys.executable}
import json, os, sys, urllib.request, urllib.error
from pathlib import Path
auth = Path(os.environ["CODEX_HOME"], "auth.json")
data = json.loads(auth.read_text())
base = os.environ["CODEX_REFRESH_TOKEN_URL_OVERRIDE"].rsplit("/", 1)[0]
def post(path, body, bearer=""):
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(
            base + path, json.dumps(body).encode(), {{"Authorization": "Bearer " + bearer}})))
    except urllib.error.HTTPError:
        return {{}}
def renew():
    return post("/refresh", {{"refresh_token": data["tokens"]["refresh_token"]}})
if sys.argv[1] == "app-server":
    {app_server or 'pass'}
else:
    {ask or 'pass'}
""")
    exe.chmod(0o755)
    return str(exe)


SAVES = 'data["tokens"].update(renew()); auth.write_text(json.dumps(data))'
ASKS = 'post("/v1/responses", {}, data["tokens"]["access_token"])'


@pytest.mark.parametrize(("app_server", "ask", "trouble"), [
    (SAVES, ASKS, ""),
    ("renew()", ASKS, "does not save"),                     # 0.179.0's fault
    ('print(json.dumps({"id": 2, "error": {"message": "unknown variant `account/read`"}}))',
     ASKS, "can no longer be asked"),
    (SAVES, "renew()", "does not accept"),                  # insists on renewing
    (SAVES, 'post("/v1/responses", {}, "another")', "does not accept"),
    ("", "", ""),                                           # nothing seen: accepted
])
def test_a_codex_is_refused_only_for_a_fault_that_was_seen(
        tmp_path, monkeypatch, app_server, ask, trouble):
    monkeypatch.setattr("atelier.access.sandbox_command", lambda argv, **kwargs: argv)
    monkeypatch.setattr(sys, "platform", "darwin")
    said = signin_check.signin_trouble(codex_that(tmp_path, app_server, ask))
    assert trouble in said if trouble else said == ""


def test_the_updater_refuses_a_codex_that_loses_sign_ins(monkeypatch):
    from deslopify.app import catalog, ready

    monkeypatch.setattr(catalog, "program_version", lambda exe: (9, 9, 9))
    for name in ("codex_unfit", "codex_incomplete"):
        monkeypatch.setattr(ready, name, lambda exe: "")
    monkeypatch.setattr(ready, "codex_host_issue", lambda exe, version: "")
    monkeypatch.setattr(signin_check, "signin_trouble", lambda exe: "loses it")
    assert keeper.codex_checks(Path("/x/codex"), (9, 9, 9)) == "Codex 9.9.9 loses it."


# -- a question --------------------------------------------------------------


def signed_in(cfg, folder: Path, left: float):
    folder.mkdir()
    signin_check.made_up_signin(folder, expires=time.time() + left, refresh="R-SECRET")
    return replace(cfg, accounts={**cfg.accounts, "codex": replace(
        cfg.accounts["codex"], config_dir=folder)})


async def test_a_question_is_lent_a_pass_and_the_sandbox_no_sign_in(
        app_cfg, tmp_path, monkeypatch):  # noqa: F811
    cfg, given = signed_in(app_cfg, tmp_path / "s", 5 * 86_400), {}

    def sandbox(argv, *, read, write, **kwargs):
        given["paths"] = [Path(p).resolve() for p in [*read, *write]]
        return argv

    monkeypatch.setattr("atelier.access.sandbox_command", sandbox)
    exe = tmp_path / "codex"
    exe.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.stdin.read()
auth = Path(os.environ["CODEX_HOME"], "auth.json")
text = json.dumps([str(auth), auth.is_symlink(), json.loads(auth.read_text())["tokens"]])
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{}}}}))
""")
    exe.chmod(0o755)
    monkeypatch.setattr(CodexAdapter, "executable", staticmethod(lambda: str(exe)))
    got = [x async for x in explain.call(cfg, AGENT, "system", "question")]
    path, linked, tokens = json.loads(got[-1][1].text)
    assert not linked and tokens["refresh_token"] == "" and tokens["access_token"]
    assert not Path(path).exists()                          # gone with the call
    signin = (tmp_path / "s").resolve()
    assert not [p for p in given["paths"] if signin in (p, *p.parents) or p in signin.parents]


async def test_a_question_renews_first_and_says_plainly_when_it_cannot(
        app_cfg, tmp_path, monkeypatch, capsys):  # noqa: F811
    from test_explain import _fake_cli

    cfg = signed_in(app_cfg, tmp_path / "s", -60)
    exe = _fake_cli(tmp_path, [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Whole."}},
        {"type": "turn.completed", "usage": {}}])
    monkeypatch.setattr("atelier.access.sandbox_command", lambda argv, **kwargs: argv)
    monkeypatch.setattr(CodexAdapter, "executable", staticmethod(lambda: exe))
    asked = []

    def ensure(result):
        def fake(exe, folder):
            asked.append(folder)
            return result
        return fake

    monkeypatch.setattr(codex_signin, "ensure_fresh",
                        ensure(codex_signin.Freshness(usable=False, trouble="offline")))
    with pytest.raises(explain.ExplainError, match="could not be renewed.*Getting.*offline"):
        [x async for x in explain.call(cfg, AGENT, "system", "question")]
    logged = capsys.readouterr().err                        # for "Copy a report"
    assert "could not be renewed: offline" in logged and "R-SECRET" not in logged
    monkeypatch.setattr(codex_signin, "ensure_fresh",
                        ensure(codex_signin.Freshness(renewed=True)))
    got = [x async for x in explain.call(cfg, AGENT, "system", "question")]
    assert got[-1][1].text == "Whole." and asked == [tmp_path / "s"] * 2


@pytest.mark.parametrize("auth", ["subscription", "api_key"])
async def test_claude_renews_its_sign_in_outside_the_sandbox_first(
        app_cfg, tmp_path, monkeypatch, auth):  # noqa: F811
    from atelier.providers.claude import ClaudeAdapter

    log, exe = tmp_path / "log", tmp_path / "claude"
    exe.write_text(f"""#!/bin/sh
echo "$1 $2 sandboxed=${{UNPACMAN_RESTRICTED_JOB:-no}} home=$CLAUDE_CONFIG_DIR" >> {log}
[ "$1" = auth ] && exit 1
cat > /dev/null
echo '{{"type": "result", "is_error": false, "result": "Fine.", "usage": {{}}}}'
""")
    exe.chmod(0o755)
    monkeypatch.setattr("atelier.access.sandbox_command", lambda argv, **kwargs: argv)
    monkeypatch.setattr(ClaudeAdapter, "executable", staticmethod(lambda: str(exe)))
    own = tmp_path / "own"
    cfg = replace(app_cfg, accounts={**app_cfg.accounts, "default": replace(
        app_cfg.accounts["default"], auth=auth, config_dir=own)})
    agent = agents.Agent(account="default", provider="claude", model="claude-haiku-4-5",
                         effort="low")
    got = [x async for x in explain.call(cfg, agent, "system", "question")]
    assert got[-1][1].text == "Fine."                   # a failed status stops nothing
    said = log.read_text().splitlines()
    assert said[-1].endswith(f"sandboxed=1 home={own}")
    assert said[:-1] == ([f"auth status sandboxed=no home={own}"]
                         if auth == "subscription" else [])


# -- the real program, asked for with UNPACMAN_SANDBOX_TEST=1 ----------------


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("codex")
                    or os.environ.get("UNPACMAN_SANDBOX_TEST") != "1",
                    reason="opt-in: the installed Codex, made-up sign-ins, stand-in host")
def test_live_codex_keeps_a_sign_in_and_asks_with_a_pass(tmp_path, monkeypatch):
    hosts = []

    class Watched(signin_check.StandIn):
        def __init__(self):
            super().__init__()
            hosts.append(self)

    monkeypatch.setattr(signin_check, "StandIn", Watched)
    assert signin_check.signin_trouble(shutil.which("codex")) == ""
    renewal, question = hosts                               # and both were seen:
    assert renewal.spent == ["made-up-1"]
    assert question.asked and question.spent == []


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("codex")
                    or os.environ.get("UNPACMAN_SANDBOX_TEST") != "1",
                    reason="opt-in: the installed Codex, made-up sign-ins, stand-in host")
async def test_live_questions_at_once_with_an_expired_sign_in_keep_it(
        app_cfg, tmp_path, monkeypatch):  # noqa: F811
    """What happened on 2026-12-29, whole: an expired sign-in, several questions
    at once, the real Codex in the real sandbox. The stand-in refuses to answer,
    so each question fails; the sign-in must come out of it renewed and saved."""
    import asyncio

    cfg, folder = signed_in(app_cfg, tmp_path / "s", -60), tmp_path / "s"
    real, sandbox = codex_signin.ask_codex_to_renew, access.sandbox_command
    with signin_check.StandIn().running() as host:
        monkeypatch.setattr(codex_signin, "ask_codex_to_renew", lambda exe, where, **k: real(
            exe, where, options=host.options, env={"HOME": str(tmp_path), **host.env}, **k))
        monkeypatch.setattr(access, "sandbox_command", lambda argv, **k: sandbox(
            [*argv[:-1], *host.options, argv[-1]], **k))
        monkeypatch.setenv("CODEX_REFRESH_TOKEN_URL_OVERRIDE", host.env[
            "CODEX_REFRESH_TOKEN_URL_OVERRIDE"])

        async def ask():
            return [x async for x in explain.call(cfg, AGENT, "system", "question", timeout=40)]

        said = await asyncio.gather(*(ask() for _ in range(3)), return_exceptions=True)
    assert all(isinstance(s, explain.ExplainError) for s in said)
    # Given an expired sign-in Codex 0.180.0 renews twice, one after the other (as
    # it loads it, then as asked): what matters is that no token is spent twice
    # and that the one saved has not been spent.
    tokens = json.loads((folder / "auth.json").read_text())["tokens"]
    assert host.spent[0] == "R-SECRET" and len(set(host.spent)) == len(host.spent)
    assert tokens["refresh_token"] not in ("", *host.spent)
    assert set(host.asked) == {f"Bearer {tokens['access_token']}"}
    assert (folder / "auth.json").stat().st_mode & 0o077 == 0
