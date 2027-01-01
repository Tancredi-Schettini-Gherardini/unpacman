"""Keeping the programs unpacman reads with up to date, by themselves — safely.

Every AI unpacman offers reads through one of two programs: **Codex** for
ChatGPT, and **Claude Code** for Claude and for the open-weight models
(OpenRouter, DeepSeek, Ollama: `atelier.providers.openweight`). A model newer
than the program is refused (2026-12-17: GPT-6.2 Sol, asked through the Codex
0.162.1 Getting ready had installed in October, answered "not supported when
using Codex with a ChatGPT account"), and neither program updates itself while
unpacman drives it. A reader should never have to know that, so a copy started
from its icon brings both up to date by itself — under these rules:

**Nothing is run that has not been verified.** A new Codex is OpenAI's release
package (`codex-package-<target>.tar.gz`), installed here rather than by
OpenAI's install script, so that no script fetched from the internet is ever
run. Before anything of it runs:

1. its SHA-256 must be the digest GitHub publishes for that asset (asked of
   api.github.com over HTTPS: the file was not corrupted or swapped in
   transit or on the download host);
2. it is unpacked with Python's `data` filter — no absolute paths, nothing
   outside its folder, no links leading out, no devices;
3. its manifest must name the version and the computer it was asked for;
4. it must be **OpenAI's own**, by a check independent of GitHub — a release
   swapped on GitHub, with its digest, still fails here:
   - on a Mac, every program in it carries OpenAI's Apple signature
     (Developer ID, team 2DC432GLL2), checked by macOS's `codesign`;
   - on Linux (unpacman under WSL, on Windows), where there is no `codesign`,
     the package's Sigstore signature (`….tar.gz.sigstore`) shows it was
     built by `openai/codex`'s own release workflow for that very tag,
     recorded in Sigstore's public log — checked, before it is unpacked, by
     the `sigstore` package's own command (`python -m sigstore verify
     identity`), installed on Linux only (pyproject.toml);
5. it must pass unpacman's own checks (codex_unfit, codex_incomplete,
   codex_host_issue: the protections a reading runs under are accepted; and
   signin_check: with a made-up sign-in, it saves one it renews).

A new Claude Code comes from Anthropic's own updater (`claude update`, which
verifies its download against Anthropic's checksums); on a Mac the version it
installs must then carry **Anthropic's Apple signature** (team Q6L2SF6YDW)
and run. Off a Mac, Anthropic's updater is the whole check, as it is for
everyone who uses Claude Code there.

**Nothing working is ever replaced by something that is not.** A Codex is
switched in only after every check, by replacing two links in one step each;
Claude Code is switched back to the version it had if its new one fails. The
version before stays on disk, so going back is always possible.

**Nothing is disturbed.** Only while no reading uses that program, and nothing
is installing or signing it in; a busy copy looks again ten minutes later.

**Only what unpacman installed.** A Codex in ~/.local/bin that unpacman (or
OpenAI's installer, through Getting ready) put there, and a Claude Code
installed natively (~/.local/bin/claude → ~/.local/share/claude/versions/…).
A Homebrew or npm install belongs to whoever made it and is left alone.

**Never brand new.** unpacman installs the newest release that has been out
for two days — a broken or withdrawn release is usually replaced within that
time — not merely the newest, which, released every day or two, might never
be two days old.
(The model menu meanwhile offers only what the installed Codex can run:
catalog.py.) *Update Codex* in Getting ready, pressed by a person, does not
wait.

**Only on a copy installed for a reader** (its icon made: `var/unpacman-app.json`,
written on a Mac by mac.py and on Windows by wsl.py) — like unpacman's own
updates, a developer's checkout is never changed behind their back. There
Getting ready only says that a newer Codex is out, and offers *Update Codex*
(which it otherwise offers only for a Codex that cannot read at all).

**On a Mac and on Linux** (Windows, through WSL). Anywhere else, nothing.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import version_of

log = logging.getLogger(__name__)

Version = tuple[int, int, int]

CODEX_API = "https://api.github.com/repos/openai/codex/releases/latest"
# The last releases, newest first: alphas among them, which are skipped.
CODEX_RELEASES = "https://api.github.com/repos/openai/codex/releases?per_page=30"
CODEX_DOWNLOADS = "https://github.com/openai/codex/releases/download/"
# Who must have signed a Linux package: openai/codex's release workflow, for
# the release's own tag, as GitHub's Actions vouch for it to Sigstore.
CODEX_IDENTITY = "https://github.com/openai/codex/.github/workflows/rust-release.yml@refs/tags/{tag}"
GITHUB_ACTIONS = "https://token.actions.githubusercontent.com"
# Apple Developer ID teams: whose signature a program must carry.
OPENAI_TEAM = "2DC432GLL2"
ANTHROPIC_TEAM = "Q6L2SF6YDW"

FIRST_CHECK_AFTER = 120.0       # seconds after start-up: a check never slows it
CHECK_EVERY = 6 * 3600.0        # between checks
BUSY_RETRY = 10 * 60.0          # when a reading was using the program
SETTLE = 2 * 86400.0            # a Codex release this old at least
MAX_PACKAGE = 1 << 30           # bytes: a package larger is refused
TIMEOUT = 20.0

_DIGEST = re.compile(r"sha256:([0-9a-f]{64})\Z")
_MACHO = {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}
_ELF = b"\x7fELF"


class Refused(RuntimeError):
    """A program that is not installed, said plainly: what failed and why."""


# --------------------------------------------------------------------------
# where things are
# --------------------------------------------------------------------------


def codex_target(system: str | None = None, machine: str | None = None) -> str | None:
    """OpenAI's name for this computer's Codex package: a Mac's, or Linux's
    (which is what unpacman runs on under WSL); None elsewhere."""
    system = system or sys.platform
    arch = {"arm64": "aarch64", "aarch64": "aarch64", "x86_64": "x86_64",
            "amd64": "x86_64"}.get((machine or platform.machine()).lower())
    if arch is None:
        return None
    if system == "darwin":
        return f"{arch}-apple-darwin"
    if system.startswith("linux"):
        return f"{arch}-unknown-linux-musl"
    return None


def on_mac(target: str) -> bool:
    return target.endswith("-apple-darwin")


def codex_root(home: Path) -> Path:
    """Where unpacman keeps the Codex releases it installed, one folder each."""
    return home / ".local" / "share" / "unpacman" / "codex"


def bin_dir(home: Path) -> Path:
    return home / ".local" / "bin"


# --------------------------------------------------------------------------
# signatures
# --------------------------------------------------------------------------


def signed_by(path: Path, team: str) -> bool:
    """Whether macOS finds this program signed, intact, with a Developer ID
    certificate of that team."""
    requirement = f'anchor apple generic and certificate leaf[subject.OU] = "{team}"'
    try:
        done = subprocess.run(["/usr/bin/codesign", "--verify", "--strict",
                               f"-R={requirement}", str(path)],
                              capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _is_program(path: Path) -> bool:
    """A Mac or Linux program (Mach-O or ELF), as opposed to a script."""
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return head in _MACHO or head == _ELF


def verify_sigstore(archive: Path, bundle: Path, tag: str, work: Path) -> None:
    """Refused unless `archive` was signed, through Sigstore, by openai/codex's
    release workflow for `tag`. OpenAI publishes the signature as a cosign
    bundle (base64Signature, cert); the `sigstore` package's own command
    checks it — certificate chain, identity, issuer, signature, and the entry
    in Sigstore's public log — rather than code of ours."""
    try:
        data = json.loads(bundle.read_text(encoding="utf-8"))
        signature = str(data["base64Signature"])
        certificate = base64.b64decode(str(data["cert"]), validate=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Refused("The Codex package's signature could not be read. It was not "
                      "used.") from exc
    if not certificate.startswith(b"-----BEGIN CERTIFICATE-----"):
        raise Refused("The Codex package's signature could not be read. It was not used.")
    (work / "codex.sig").write_text(signature, encoding="utf-8")
    (work / "codex.pem").write_bytes(certificate)
    try:
        done = subprocess.run(
            [sys.executable, "-m", "sigstore", "verify", "identity",
             "--certificate", str(work / "codex.pem"), "--signature", str(work / "codex.sig"),
             "--cert-identity", CODEX_IDENTITY.format(tag=tag),
             "--cert-oidc-issuer", GITHUB_ACTIONS, str(archive)],
            capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"The Codex package's signature could not be checked ({exc}). "
                      "It was not used.") from exc
    if done.returncode != 0 or f"OK: {archive}" not in (done.stderr or ""):
        said = ((done.stderr or done.stdout or "").strip().splitlines() or ["no answer"])[-1]
        raise Refused("The Codex package is not signed by OpenAI's release process "
                      f"({said[:200]}). It was not used.")


# --------------------------------------------------------------------------
# Codex: the newest release
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Release:
    version: Version
    tag: str
    url: str
    sha256: str
    published: float
    signature: str = ""          # the package's .sigstore, for Linux

    @property
    def name(self) -> str:
        return ".".join(map(str, self.version))


def _get_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "User-Agent": "unpacman", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:   # noqa: S310
        return json.loads(answer.read(64_000_000))


def _release(data: Any, target: str) -> Release | None:
    """One release's package for this Mac, as GitHub describes the release;
    None unless it is of the expected shape (not a draft or a pre-release, a
    plain version, the package at OpenAI's own address, with a digest)."""
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or "")
    version = version_of(tag) if re.fullmatch(r"rust-v\d+\.\d+\.\d+", tag) else None
    try:
        published = datetime.fromisoformat(
            str(data.get("published_at")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    if version is None:
        return None
    name = f"codex-package-{target}.tar.gz"
    assets = {str(a.get("name")): str(a.get("browser_download_url") or "")
              for a in data.get("assets") or [] if isinstance(a, dict)}
    signature = ""
    if not on_mac(target):
        # Off a Mac the signature is the proof the package is OpenAI's: a
        # release without one is not used.
        signature = f"{CODEX_DOWNLOADS}{tag}/{name}.sigstore"
        if assets.get(f"{name}.sigstore") != signature:
            return None
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict) or asset.get("name") != name:
            continue
        url = str(asset.get("browser_download_url") or "")
        digest = _DIGEST.match(str(asset.get("digest") or ""))
        if url == f"{CODEX_DOWNLOADS}{tag}/{name}" and digest:
            return Release(version, tag, url, digest.group(1), published, signature)
    return None


def codex_releases(fetch: Callable[[str], Any] = _get_json,
                   target: str | None = None) -> list[Release]:
    """The recent finished Codex releases for this Mac, newest version first;
    [] when they cannot be told (offline, say)."""
    target = target or codex_target()
    if target is None:
        return []
    try:
        data = fetch(CODEX_RELEASES)
    except (OSError, ValueError):
        return []
    found = [r for r in (_release(d, target) for d in (data if isinstance(data, list) else []))
             if r is not None]
    return sorted(found, key=lambda r: r.version, reverse=True)


def codex_release(fetch: Callable[[str], Any] = _get_json,
                  target: str | None = None) -> Release | None:
    """The newest Codex release for this Mac — what *Update Codex*, pressed
    by a person, installs; None when it cannot be told."""
    target = target or codex_target()
    if target is None:
        return None
    try:
        return _release(fetch(CODEX_API), target)
    except (OSError, ValueError):
        return None


def settled(releases: list[Release], now: float) -> Release | None:
    """The newest release out for at least SETTLE — what unpacman installs by
    itself. Not merely the newest: OpenAI publishes more often than every two
    days (0.178.0 on 2026-12-15, 0.179.0 on 12-17), so waiting for the newest
    to settle would wait for ever."""
    return next((r for r in releases if now - r.published >= SETTLE), None)


def download(url: str, dest: Path, *, timeout: float = 40 * 60) -> None:
    """Fetch with the Mac's own curl, which trusts what the Mac trusts."""
    try:
        done = subprocess.run(["/usr/bin/curl", "-fL", "--proto", "=https", "--retry", "3",
                               "--silent", "--show-error", "--max-filesize",
                               str(MAX_PACKAGE), "-o", str(dest), url],
                              capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"Codex could not be downloaded ({exc}).") from exc
    if done.returncode != 0 or not dest.is_file():
        raise Refused("Codex could not be downloaded: "
                      + ((done.stderr or "").strip().splitlines() or ["no answer"])[-1][:200])


# --------------------------------------------------------------------------
# Codex: installing a verified package
# --------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_package(archive: Path, release: Release, stage: Path, *,
                   target: str, check: Callable[[Path], str],
                   signature: Path | None = None,
                   sigstore: Callable[[Path, Path, str, Path], None] | None = None) -> Path:
    """Unpack `archive` into `stage` and check everything about it; the
    unpacked release folder. Refused, with the reason, at the first fault.
    Nothing in it has run before its signature is checked; only `check`
    (unpacman's own checks) runs it, last. Off a Mac, the Sigstore
    `signature` is checked before the package is even unpacked."""
    if archive.stat().st_size > MAX_PACKAGE:
        raise Refused("The Codex package is far larger than any release; it was not used.")
    if _sha256(archive) != release.sha256:
        raise Refused("The Codex package is not the one OpenAI published for "
                      f"{release.name}: its checksum differs. It was not used.")
    if not on_mac(target):
        if signature is None or not signature.is_file():
            raise Refused("The Codex package came without its signature. It was not used.")
        (sigstore or verify_sigstore)(archive, signature, release.tag, stage)
    pkg = stage / "release"
    pkg.mkdir(parents=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(pkg, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise Refused(f"The Codex package could not be unpacked safely ({exc}).") from exc
    try:
        manifest = json.loads((pkg / "codex-package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused("The Codex package has no readable description.") from exc
    if (version_of(manifest.get("version")) != release.version
            or manifest.get("target") != target
            or manifest.get("entrypoint") != "bin/codex"):
        raise Refused(f"The Codex package does not describe Codex {release.name} for this "
                      "Mac. It was not used.")
    from .ready import CODE_MODE_HOST

    needed = [pkg / "bin" / "codex", pkg / "bin" / CODE_MODE_HOST]
    # Codex and its command host must be programs (on a Mac, so signed, and
    # checked below) — never a script, which no Apple signature covers.
    if not all(p.is_file() and not p.is_symlink() and _is_program(p) for p in needed):
        raise Refused("The Codex package lacks one of its programs, or holds something "
                      "else in its place. It was not used.")
    programs = [p for p in sorted(pkg.rglob("*"))
                if p.is_file() and not p.is_symlink() and _is_program(p)]
    if on_mac(target):
        for program in programs:
            if not signed_by(program, OPENAI_TEAM):
                raise Refused(f"{program.relative_to(pkg)} in the Codex package is not signed "
                              "by OpenAI. It was not used.")
    for program in programs:
        program.chmod(0o755)
    if (said := check(pkg / "bin" / "codex")):
        raise Refused(said)
    return pkg


def codex_checks(exe: Path, expected: Version) -> str:
    """unpacman's own checks of an unpacked Codex: "" when it passes."""
    from .catalog import program_version
    from .ready import codex_host_issue, codex_incomplete, codex_unfit
    from .signin_check import signin_trouble

    found = program_version(str(exe))
    if found != expected:
        return "The new Codex does not run on this Mac, or says it is another version."
    name = ".".join(map(str, found))
    if codex_unfit(str(exe)):
        return (f"Codex {name} does not accept the protections unpacman puts around a "
                "reading.")
    if codex_incomplete(str(exe)) or codex_host_issue(str(exe), f"codex-cli {name}"):
        return f"Codex {name} lacks a part, or has one from another version."
    if trouble := signin_trouble(str(exe)):
        return f"Codex {name} {trouble}."
    return ""


def _link(link: Path, to: Path) -> None:
    """Point `link` at `to` in one step: it is never missing in between."""
    spare = link.with_name(f".{link.name}.unpacman-{secrets.token_hex(4)}")
    spare.symlink_to(to)
    os.replace(spare, link)


def put_in_place(pkg: Path, release: Release, home: Path, *, mac: bool = True) -> Path:
    """Move a verified release to its folder and point ~/.local/bin at it;
    keep the one before, remove older ones of unpacman's. The release folder."""
    from .ready import CODE_MODE_HOST

    root = codex_root(home)
    dest = root / release.name
    bindir = bin_dir(home)
    before = (bindir / "codex").resolve() if (bindir / "codex").is_symlink() else None
    if dest.exists():
        aside = root / f".old-{release.name}-{secrets.token_hex(4)}"
        dest.rename(aside)
        shutil.rmtree(aside, ignore_errors=True)
    pkg.rename(dest)
    bindir.mkdir(parents=True, exist_ok=True)
    _link(bindir / "codex", dest / "bin" / "codex")
    # Codex finds its command host beside its own real file; OpenAI's
    # installer links it into ~/.local/bin as well on a Mac only.
    if mac:
        _link(bindir / CODE_MODE_HOST, dest / "bin" / CODE_MODE_HOST)
    keep = {dest.resolve()}
    if before is not None and before.is_relative_to(root.resolve()):
        keep.add(before.parent.parent)
    for old in root.iterdir():
        if old.is_dir() and not old.is_symlink() and not old.name.startswith(".") \
                and old.resolve() not in keep:
            shutil.rmtree(old, ignore_errors=True)
    return dest


def install_codex(release: Release, home: Path, *,
                  fetch_file: Callable[[str, Path], None] | None = None,
                  target: str | None = None,
                  check: Callable[[Path], str] | None = None,
                  sigstore: Callable[[Path, Path, str, Path], None] | None = None) -> Path:
    """Download, verify and put in place one Codex release; refused, leaving
    everything as it was, at the first fault."""
    target = target or codex_target()
    if target is None:
        raise Refused("unpacman installs Codex by itself only on a Mac or on Linux.")
    root = codex_root(home)
    root.mkdir(parents=True, exist_ok=True)
    stage = root / f".staging-{secrets.token_hex(6)}"
    stage.mkdir(mode=0o700)
    try:
        archive = stage / "package.tar.gz"
        fetch = fetch_file or download
        fetch(release.url, archive)
        signature = None
        if not on_mac(target):
            if not release.signature:
                raise Refused("The Codex package came without its signature. It was not used.")
            signature = stage / "package.tar.gz.sigstore"
            fetch(release.signature, signature)
        pkg = verify_package(archive, release, stage, target=target,
                             check=check or (lambda exe: codex_checks(exe, release.version)),
                             signature=signature, sigstore=sigstore)
        return put_in_place(pkg, release, home, mac=on_mac(target))
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def codex_is_ours(home: Path) -> bool:
    """Whether the Codex in ~/.local/bin is one unpacman or OpenAI's installer
    put there (a link into one of their release folders), or there is none."""
    exe = bin_dir(home) / "codex"
    if not exe.exists() and not exe.is_symlink():
        return True
    if not exe.is_symlink():
        return False
    real = exe.resolve()
    return (real.is_relative_to(codex_root(home).resolve())
            or real.is_relative_to((home / ".codex" / "packages").resolve()))


# --------------------------------------------------------------------------
# Claude Code
# --------------------------------------------------------------------------


def claude_versions(home: Path) -> Path:
    return home / ".local" / "share" / "claude" / "versions"


def claude_is_native(home: Path) -> bool:
    exe = bin_dir(home) / "claude"
    return exe.is_symlink() and exe.resolve().parent == claude_versions(home).resolve()


def update_claude(home: Path | None = None, *,
                  run: Callable[[list[str]], int] | None = None) -> str:
    """Bring a natively installed Claude Code up to date with Anthropic's own
    updater, then keep the new version only if it carries Anthropic's
    signature and runs; otherwise point back at the version there was. What
    happened, in a sentence."""
    home = home or Path.home()
    link = bin_dir(home) / "claude"
    if not claude_is_native(home):
        return "Claude Code was not installed by unpacman, so it was left as it is."
    before = link.resolve()

    def default_run(argv: list[str]) -> int:
        try:
            return subprocess.run(argv, capture_output=True, timeout=600,
                                  stdin=subprocess.DEVNULL).returncode
        except (OSError, subprocess.SubprocessError):
            return -1

    run = run or default_run
    code = run([str(link), "update"])
    if sys.platform != "darwin":
        # No codesign off a Mac (WSL, on Windows): Anthropic's updater alone,
        # as before 2026-12-17.
        return ("Claude Code is up to date." if code == 0
                else "Claude Code could not be updated this time; it still works as it was.")
    after = link.resolve() if link.is_symlink() else None
    if after == before:
        return ("Claude Code is up to date." if code == 0
                else "Claude Code could not be updated this time; it still works as it was.")
    good = (after is not None and after.is_file() and after.parent == before.parent
            and signed_by(after, ANTHROPIC_TEAM) and run([str(after), "--version"]) == 0)
    if good:
        return f"Claude Code was brought up to date ({after.name})."
    if before.is_file():
        _link(link, before)
    return ("Claude Code's update did not pass unpacman's checks, so the version you had "
            "is still in use.")


# --------------------------------------------------------------------------
# the keeper
# --------------------------------------------------------------------------


class Keeper:
    """Looks now and then for newer Codex and Claude Code, and brings them up
    to date when nothing would be disturbed (the rules: this module's top)."""

    def __init__(self, checker: Any, *, auto: bool,
                 in_use: Callable[[set[str]], bool] = lambda providers: False,
                 clock: Callable[[], float] = time.time,
                 releases: Callable[[], list[Release]] = codex_releases,
                 install: Callable[[Release, Path], Path] | None = None,
                 claude: Callable[[Path], str] | None = None,
                 installed: Callable[[], Version | None] | None = None) -> None:
        self.checker = checker
        self.auto = auto
        self.in_use = in_use
        self.clock = clock
        self.releases = releases
        self.install = install or (lambda r, home: install_codex(r, home))
        self.claude = claude or (lambda home: update_claude(home))
        self._installed = installed
        self.last: dict[str, str] = {}     # program → what the last look found

    @property
    def home(self) -> Path:
        return self.checker.home

    def _busy(self, providers: set[str], suffixes: tuple[str, ...]) -> bool:
        if self.in_use(providers):
            return True
        return any(job.state == "running" and job.kind.endswith(suffixes)
                   for job in self.checker.jobs.values())

    def codex_version(self) -> Version | None:
        if self._installed is not None:
            return self._installed()
        from .catalog import program_version

        exe = bin_dir(self.home) / "codex"
        return program_version(str(exe)) if exe.exists() else None

    async def look_codex(self) -> str:
        """"not ours", "none", "unknown", "current", "too new", "busy",
        "updated", or "refused: <why>"."""
        if not codex_is_ours(self.home):
            return "not ours"
        mine = await asyncio.to_thread(self.codex_version)
        if mine is None:
            return "none"                       # Getting ready installs a first one
        found = await asyncio.to_thread(self.releases)
        if not found:
            return "unknown"
        self._tell(found[0])
        if mine >= found[0].version:
            return "current"
        chosen = settled(found, self.clock())
        if chosen is None or mine >= chosen.version:
            return "too new"
        if self._busy({"codex"}, ("-codex",)):
            return "busy"
        try:
            await asyncio.to_thread(self.install, chosen, self.home)
        except Refused as exc:
            log.warning("Codex %s not installed: %s", chosen.name, exc)
            return f"refused: {exc}"
        self.checker.forget()
        for listener in getattr(self.checker, "on_finish", []):
            with contextlib.suppress(Exception):
                listener(_Done("install-codex"))
        return "updated"

    def _tell(self, newest: Release) -> None:
        """Let Getting ready say that a newer Codex is out (and offer to
        install it), however this look ends."""
        if self.checker.newest.get("codex") != newest.version:
            self.checker.newest["codex"] = newest.version
            self.checker.forget()

    async def learn(self) -> str:
        """Only find out whether a newer Codex is out, for Getting ready to
        say so: what a developer's copy does instead of updating."""
        found = await asyncio.to_thread(self.releases)
        if not found:
            return "unknown"
        self._tell(found[0])
        return "known"

    async def look_claude(self) -> str:
        if not claude_is_native(self.home):
            return "not ours"
        if self._busy({"claude", "open"}, ("-claude",)):
            return "busy"
        said = await asyncio.to_thread(self.claude, self.home)
        self.checker.forget()
        return said

    async def look(self) -> dict[str, str]:
        for name, look in (("codex", self.look_codex), ("claude", self.look_claude)):
            try:
                self.last[name] = await look()
            except Exception as exc:                                # noqa: BLE001
                self.last[name] = f"failed: {type(exc).__name__}: {exc}"
        return dict(self.last)

    async def watch(self) -> None:
        if codex_target() is None:
            return
        if not self.auto:
            # A developer's copy: nothing is installed behind anyone's back,
            # but Getting ready still says when a newer Codex is out.
            while True:
                with contextlib.suppress(Exception):
                    await self.learn()
                await asyncio.sleep(CHECK_EVERY)
        await asyncio.sleep(FIRST_CHECK_AFTER)
        while True:
            found = await self.look()
            await asyncio.sleep(BUSY_RETRY if "busy" in found.values() else CHECK_EVERY)


@dataclass
class _Done:
    """What the keeper tells Getting ready's listeners after an update, in the
    shape of one of its jobs: the model lists are asked again."""
    kind: str
    state: str = "done"
