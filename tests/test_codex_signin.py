"""Codex's sign-in: renewed early, once, in one place; lent without its renewing
part (atelier.codex_signin). Every sign-in here is made up, and "Codex" a script."""
from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from atelier import codex_signin

DAY = 86_400.0


def token(expires: float) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(expires)}).encode())
    return f"e30.{claims.rstrip(b'=').decode()}.c2ln"


def signin(folder: Path, left: float, refresh: str = "R0") -> Path:
    """A sign-in whose access token has `left` seconds to go."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "auth.json"
    path.write_text(json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {
        "id_token": "id", "access_token": token(time.time() + left),
        "refresh_token": refresh, "account_id": "a"}}))
    path.chmod(0o600)
    return path


def fake_codex(tmp_path: Path, *, renews: bool = True) -> str:
    """A `codex app-server` that renews as the real one does: it notes each
    token it spends, takes a moment, and saves the new pair."""
    exe = tmp_path / "fake-codex"
    exe.write_text(f"""#!{sys.executable}
import json, os, sys, time
sys.path.insert(0, {str(Path(__file__).parent)!r})
from test_codex_signin import signin
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
for line in sys.stdin:
    if json.loads(line).get("method") != "account/read":
        continue
    old = json.loads((home / "auth.json").read_text())["tokens"]["refresh_token"]
    with open({str(tmp_path / 'spent')!r}, "a") as f:
        f.write(old + "\\n")
    if {renews!r}:
        time.sleep(0.3)
        signin(home, 10 * {DAY}, "R%d" % (int(old[1:]) + 1))
        # What the real one answers when a later look-up fails: still renewed.
    print(json.dumps({{"id": 2, "error": {{"code": -32603, "message": "refused"}}}}), flush=True)
""")
    exe.chmod(0o755)
    return str(exe)


def spent(tmp_path: Path) -> list[str]:
    path = tmp_path / "spent"
    return path.read_text().split() if path.exists() else []


def refresh_token(folder: Path) -> str:
    return json.loads((folder / "auth.json").read_text())["tokens"]["refresh_token"]


# -- when a renewal is due ---------------------------------------------------


@pytest.mark.parametrize("data", [
    {}, {"OPENAI_API_KEY": "sk-x"}, {"tokens": None}, {"tokens": {"access_token": token(1)}},
    {"tokens": {"access_token": "not a token", "refresh_token": "R0"}},
    {"tokens": {"access_token": "a.!!!.c", "refresh_token": "R0"}},
    {"tokens": {"access_token": "a.W10.c", "refresh_token": "R0"}},      # claims: []
])
def test_what_cannot_be_renewed_or_read_is_left_to_codex(data, tmp_path):
    assert codex_signin.expires_at(data) is None
    (tmp_path / "auth.json").write_text(json.dumps(data))
    assert codex_signin.ensure_fresh("/nonexistent", tmp_path) == codex_signin.Freshness()


def test_an_absurd_file_raises_nothing(tmp_path):
    for raw in (b"[" * 200_000, b"\xff\xfe", b"", b"[]"):
        (tmp_path / "auth.json").write_bytes(raw)
        assert codex_signin.ensure_fresh("/nonexistent", tmp_path).usable
        assert codex_signin.lend(tmp_path, tmp_path / "home") is False


def test_a_sign_in_with_days_left_starts_nothing(tmp_path):
    path = signin(tmp_path / "s", 2 * DAY)
    before = path.read_bytes()
    assert codex_signin.ensure_fresh(fake_codex(tmp_path), path.parent) == \
        codex_signin.Freshness()
    assert spent(tmp_path) == [] and path.read_bytes() == before


@pytest.mark.parametrize("left", [3600.0, -3600.0])
def test_one_about_to_expire_or_expired_is_renewed(tmp_path, left):
    folder = signin(tmp_path / "s", left).parent
    fresh = codex_signin.ensure_fresh(fake_codex(tmp_path), folder)
    assert fresh.usable and fresh.renewed and not fresh.trouble
    assert spent(tmp_path) == ["R0"] and refresh_token(folder) == "R1"
    assert os.listdir(folder) == ["auth.json"]          # nothing of ours beside it


# -- one at a time -----------------------------------------------------------


def test_many_at_once_spend_the_token_once(tmp_path):
    # Codex itself does not prevent it (0.180.0: two processes, both sent R0).
    folder, exe = signin(tmp_path / "s", 60).parent, fake_codex(tmp_path)
    got: list[codex_signin.Freshness] = []
    threads = [threading.Thread(target=lambda: got.append(
        codex_signin.ensure_fresh(exe, folder))) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert spent(tmp_path) == ["R0"]
    assert len(got) == 5 and all(g.usable and not g.trouble for g in got)
    assert sum(g.renewed for g in got) == 1


def test_two_copies_of_unpacman_spend_the_token_once(tmp_path):
    folder, exe = signin(tmp_path / "s", 60).parent, fake_codex(tmp_path)
    code = ("import sys; from pathlib import Path; from atelier import codex_signin as c; "
            "f = c.ensure_fresh(sys.argv[1], Path(sys.argv[2])); sys.exit(not f.usable)")
    procs = [subprocess.Popen([sys.executable, "-c", code, exe, str(folder)])
             for _ in range(3)]
    assert [p.wait(30) for p in procs] == [0, 0, 0]
    assert spent(tmp_path) == ["R0"]


def test_unpacman_killed_and_opened_again_waits_for_the_renewal_under_way(tmp_path):
    folder, exe = signin(tmp_path / "s", 60).parent, fake_codex(tmp_path)
    slow = Path(exe)
    slow.write_text(slow.read_text().replace("time.sleep(0.3)", "time.sleep(2)"))
    code = ("import sys; from pathlib import Path; from atelier import codex_signin as c; "
            "c.ensure_fresh(sys.argv[1], Path(sys.argv[2]))")
    first = subprocess.Popen([sys.executable, "-c", code, exe, str(folder)])
    deadline = time.monotonic() + 20
    while not spent(tmp_path) and time.monotonic() < deadline:
        time.sleep(0.02)
    first.kill()
    first.wait()
    assert codex_signin.ensure_fresh(exe, folder).usable
    assert spent(tmp_path) == ["R0"] and refresh_token(folder) == "R1"


# -- when it fails -----------------------------------------------------------


def test_a_failure_while_the_sign_in_works_is_said_and_not_repeated_at_once(tmp_path):
    folder, exe = signin(tmp_path / "s", 3600).parent, fake_codex(tmp_path, renews=False)
    first = codex_signin.ensure_fresh(exe, folder)
    assert first.usable and not first.renewed and first.trouble == "refused"
    again = codex_signin.ensure_fresh(exe, folder)
    assert again.usable and again.trouble and len(spent(tmp_path)) == 1
    signin(folder, 1800, "R7")                          # signed in again: tried again
    codex_signin.ensure_fresh(exe, folder)
    assert spent(tmp_path) == ["R0", "R7"]


def test_a_failure_once_expired_is_not_usable_and_is_always_tried_again(tmp_path):
    folder, exe = signin(tmp_path / "s", -60).parent, fake_codex(tmp_path, renews=False)
    for _ in range(2):
        assert not codex_signin.ensure_fresh(exe, folder).usable
    assert len(spent(tmp_path)) == 2


def test_a_codex_that_says_nothing_or_is_missing_does_not_hang(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_signin, "RENEW_TIMEOUT", 0.5)
    silent = tmp_path / "silent"
    silent.write_text("#!/bin/sh\nexec sleep 60\n")
    silent.chmod(0o755)
    folder = signin(tmp_path / "s", -60).parent
    began = time.monotonic()
    for exe in (str(silent), str(tmp_path / "none")):
        fresh = codex_signin.ensure_fresh(exe, folder)
        assert not fresh.usable and fresh.trouble
    assert time.monotonic() - began < 5


def test_a_folder_reached_by_a_link_is_renewed_in_place_under_the_same_lock(tmp_path):
    folder, exe = signin(tmp_path / "s", 60).parent, fake_codex(tmp_path)
    (tmp_path / "link").symlink_to(folder)
    got: list[codex_signin.Freshness] = []
    threads = [threading.Thread(target=lambda p=p: got.append(codex_signin.ensure_fresh(exe, p)))
               for p in (folder, tmp_path / "link")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert spent(tmp_path) == ["R0"] and all(g.usable for g in got)
    assert (tmp_path / "link").is_symlink() and refresh_token(folder) == "R1"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may open anything")
def test_a_folder_that_cannot_be_opened_raises_nothing(tmp_path):
    folder, exe = signin(tmp_path / "s", 60).parent, fake_codex(tmp_path)
    folder.chmod(0o300)                                 # entered, not listed: no lock
    try:
        fresh = codex_signin.ensure_fresh(exe, folder)
    finally:
        folder.chmod(0o700)
    assert fresh.usable and "could not be used" in fresh.trouble
    assert spent(tmp_path) == []                        # without the lock, never spent


# -- the pass a sandboxed call is lent ---------------------------------------


def test_a_pass_holds_no_refresh_token_and_leaves_the_sign_in_alone(tmp_path):
    path = signin(tmp_path / "s", 5 * DAY, "R-SECRET")
    data = json.loads(path.read_text())
    data["another_place"] = [{"refresh_token": "R-SECRET"}]
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    home = tmp_path / "call" / "codex"
    assert codex_signin.lend(path.parent, home)
    lent = home / "auth.json"
    assert not lent.is_symlink() and stat.S_IMODE(lent.stat().st_mode) == 0o600
    assert "R-SECRET" not in lent.read_text()
    assert json.loads(lent.read_text())["tokens"]["access_token"] == \
        data["tokens"]["access_token"]
    assert path.read_bytes() == before
    assert codex_signin.lend(tmp_path / "nowhere", tmp_path / "other") is False


def test_a_pass_is_never_written_through_a_link(tmp_path):
    path, home = signin(tmp_path / "s", 5 * DAY), tmp_path / "home"
    home.mkdir()
    (tmp_path / "victim").write_text("mine")
    (home / "auth.json").symlink_to(tmp_path / "victim")
    with pytest.raises(FileExistsError):
        codex_signin.lend(path.parent, home)
    assert (tmp_path / "victim").read_text() == "mine"


# -- a reading's step --------------------------------------------------------


@pytest.fixture
async def codex_step(tmp_cfg, tmp_db, sample_problem, tmp_path, monkeypatch):
    """A Codex reading's first step, its sign-in about to expire."""
    from atelier.compile import plan_run
    from atelier.events import EventHub
    from atelier.harnesses import get_harness
    from atelier.providers.codex import CodexAdapter
    from atelier.runner import RunHandle
    from atelier.spec import RunSpec

    exe = fake_codex(tmp_path)
    monkeypatch.setattr(CodexAdapter, "executable", staticmethod(lambda: exe))
    folder = signin(tmp_path / "s", 3600).parent
    cfg = replace(tmp_cfg, accounts={**tmp_cfg.accounts, "codex": replace(
        tmp_cfg.accounts["codex"], config_dir=folder)})
    sample_problem.ensure_scaffold()
    (sample_problem.progress_dir / "math.tex").write_text(
        r"\documentclass{article}\begin{document}A source paper.\end{document}")
    harness = get_harness(cfg.harnesses_dir, "deslopify-nonexpert")
    plan = plan_run(cfg, sample_problem, harness, RunSpec(
        problem=sample_problem.slug, harness=harness.id, provider="codex",
        account="codex", model="test-model", max_minutes=40), isolate_reading=True)
    assert plan.first.argv[0] == exe                    # never the real one
    handle = RunHandle(cfg, plan, EventHub(), tmp_db)
    handle.loop_state = object()
    launched, ended = [], []

    async def launch(*args, **kwargs):
        launched.append(refresh_token(folder))
        raise OSError("not in this test")

    async def finalize(state, reason):
        handle.state = state
        ended.append(reason)

    monkeypatch.setattr("atelier.runner.asyncio.create_subprocess_exec", launch)
    monkeypatch.setattr(handle, "_finalize", finalize)
    return handle, launched, ended


async def test_a_step_starts_with_a_renewed_sign_in(codex_step, tmp_path):
    handle, launched, _ = codex_step
    await handle._begin_pass(handle.plan.first)
    assert spent(tmp_path) == ["R0"] and launched == ["R1"]


async def test_a_step_whose_sign_in_cannot_be_renewed_still_starts(
        codex_step, tmp_path, monkeypatch):
    handle, launched, _ = codex_step
    said = []
    monkeypatch.setattr(handle, "notice", lambda message, **k: said.append(message))
    fake_codex(tmp_path, renews=False)                  # Codex says itself what is wrong
    await handle._begin_pass(handle.plan.first)
    assert launched == ["R0"] and "was not renewed" in said[0]


async def test_stop_pressed_during_a_renewal_starts_nothing(codex_step, monkeypatch):
    import asyncio

    handle, launched, ended = codex_step
    renewing, go_on = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def slow(exe, folder):
        loop.call_soon_threadsafe(renewing.set)
        go_on.wait(5)
        return codex_signin.Freshness(renewed=True)

    monkeypatch.setattr(codex_signin, "ensure_fresh", slow)
    beginning = asyncio.create_task(handle._begin_pass(handle.plan.first))
    await asyncio.wait_for(renewing.wait(), 5)
    await handle.stop()
    go_on.set()
    await beginning
    assert launched == [] and ended == ["stopped by user"]
