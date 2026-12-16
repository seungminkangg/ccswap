"""Tests for restarting the Codex desktop app around a Codex switch.

Everything macOS-specific is faked: the process table, ``osascript`` quits,
``open`` launches, process environments and Codex's thread-history database.
Accounts are synthetic and go through the real locked ``_switch_auth``.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import time

import pytest

from ccswap import codex, codex_autoswitch, codex_desktop
from ccswap.autoswitch import TickOutcome
from ccswap.codex_autoswitch import STATE_FILENAME, CodexAutoSwitchEngine
from ccswap.codex_desktop import Proc
from ccswap.exceptions import SwitchError
from ccswap.settings import AutoSwitchSettings, set_setting
from tests.test_codex import _auth

BUNDLE = "/Applications/ChatGPT.app"
MAIN = f"{BUNDLE}/Contents/MacOS/ChatGPT"
SERVER = f"{BUNDLE}/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
NOW = time.time()


class FakeMac:
    """Process table plus the two commands the handoff runs."""

    def __init__(self) -> None:
        self.procs: list[Proc] = []
        self.env: dict[int, str | None] = {}
        self.calls: list[list[str]] = []
        self.quit_mode = "ok"  # ok | refuse | denied | hang | reopen
        self.launch_ok = True
        self.run_override = None
        self.on_run = None  # Sees every argv first: the app's side effects, or a raise.
        self._next = 1000

    def start_app(self, bundle: str = BUNDLE, started: float = NOW - 3600) -> int:
        main = self._spawn(1, f"{bundle}/Contents/MacOS/ChatGPT", started)
        self._spawn(main, f"{bundle}/Contents/Frameworks/X.framework/Helpers/"
                          "Codex (Renderer).app/Contents/MacOS/Codex (Renderer)", started)
        server = self._spawn(main, SERVER.replace(BUNDLE, bundle), started)
        self._spawn(server, "/bin/zsh", started)
        return main

    def _spawn(self, ppid: int, exe: str, started: float = NOW) -> int:
        self._next += 1
        self.procs.append(Proc(self._next, ppid, os.getuid(), started, exe))
        return self._next

    def spawn_cli(self, codex_home: str | None = None) -> int:
        pid = self._spawn(1, "/opt/homebrew/bin/codex")
        self.env[pid] = codex_home
        return pid

    def quit_leaving(self, keep) -> None:
        """Make the next quit exit everything except processes matching ``keep``."""
        def run(argv, **kw):
            if argv[0] != "osascript":
                return FakeMac.run(self, argv, **kw)
            self.calls.append(list(argv))
            self.procs = [p for p in self.procs if keep(p)]
            return subprocess.CompletedProcess(argv, 0, "", "")
        self.run_override = run

    def apps(self) -> list[int]:
        return [p.pid for p in self.procs if p.exe.endswith(".app/Contents/MacOS/ChatGPT")]

    def run(self, argv, **_kw):
        self.calls.append(list(argv))
        if self.on_run:
            self.on_run(argv)
        if argv[0] == "osascript":
            if self.quit_mode == "refuse":
                return subprocess.CompletedProcess(argv, 1, "", "execution error (-128)")
            if self.quit_mode == "denied":
                return subprocess.CompletedProcess(argv, 1, "", "Not authorized (-1743)")
            if self.quit_mode in ("ok", "reopen"):
                self.procs = []
                if self.quit_mode == "reopen":
                    self.start_app()
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "pgrep":  # _codex_restart_hint's liveness probe
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        if argv[0] == "/fake/codex" or argv[:2] == ["open", "-g"]:  # resume: queue + deep link
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[0] == "open":
            if not self.launch_ok:
                raise subprocess.CalledProcessError(1, argv)
            self.start_app(argv[1], started=time.time())
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        raise AssertionError(f"unexpected command {argv}")

    def commands(self) -> list[str]:
        return [call[0] for call in self.calls]


@pytest.fixture
def mac(monkeypatch):
    fake = FakeMac()
    monkeypatch.setattr(codex_desktop.sys, "platform", "darwin")
    monkeypatch.setattr(codex_desktop, "_ps", lambda: list(fake.procs))
    monkeypatch.setattr(codex_desktop, "_env_codex_home",
                        lambda pid: (True, fake.env.get(pid)))
    run = lambda argv, **kw: (fake.run_override or fake.run)(argv, **kw)  # noqa: E731
    monkeypatch.setattr(codex_desktop.subprocess, "run", run)
    monkeypatch.setattr(codex_desktop.spawn, "run", run)  # The fake sees the bare argv.
    monkeypatch.setattr(
        codex_desktop, "_bundle_info",
        lambda bundle: (codex_desktop.BUNDLE_ID, "ChatGPT") if bundle.endswith("ChatGPT.app")
        else ("com.example.helper", ""),
    )
    monkeypatch.setattr(codex_desktop, "_POLL_S", 0)
    monkeypatch.setattr(codex_desktop, "QUIT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(codex_desktop, "LAUNCH_TIMEOUT_S", 0.05)
    return fake


def _history(home, *turns, written_ago: float = 3600) -> None:
    db = home / "thread_history_1.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal"
                " INTEGER, status TEXT, started_at INTEGER, completed_at INTEGER)")
    con.executemany("INSERT INTO thread_turns VALUES ('t', ?, ?, ?, ?, NULL)",
                    [(str(i), i, status, int(started))
                     for i, (status, started) in enumerate(turns)])
    con.commit()
    con.close()
    stamp = time.time() - written_ago
    os.utime(db, (stamp, stamp))


@pytest.fixture
def accounts(tmp_path, monkeypatch, mac):
    backup = tmp_path / "backup"
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(codex, "get_backup_root", lambda: backup)
    monkeypatch.setattr(codex_desktop, "_same_home",
                        lambda value, _home: value in (None, str(home)))
    switcher = codex.CodexAccountSwitcher()
    for email, account in (("one@example.com", "acct-1"), ("two@example.com", "acct-2")):
        (home / "auth.json").write_text(json.dumps(_auth(email, account)), encoding="utf-8")
        switcher.add_account(assume_yes=True)
    switcher.restart_desktop = True
    _history(home, ("completed", NOW - 600))
    return switcher, home


def _live(home) -> dict:
    return json.loads((home / "auth.json").read_text(encoding="utf-8"))


def test_idle_desktop_is_quit_switched_and_reopened(accounts, mac):
    switcher, home = accounts
    old_main = mac.start_app()

    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] == "restarted"
    assert result["desktop"]["bundle"] == BUNDLE
    assert mac.commands() == ["osascript", "open"]
    assert mac.calls[0][-1] == BUNDLE and mac.calls[1] == ["open", BUNDLE]
    assert old_main not in mac.apps() and len(mac.apps()) == 1
    assert _live(home) == _auth("one@example.com", "acct-1")
    assert codex_desktop.pending_handoff(switcher) is None


def test_handoff_logs_reach_the_ccswap_logger(accounts, mac, caplog):
    # Only "ccswap" has the file handler since the package rename; lines sent to
    # "claude-swap" were dropped from Dec 4 on.
    switcher, _home = accounts
    mac.start_app()
    caplog.set_level(logging.INFO, logger="ccswap")

    switcher.switch_to("1", json_output=True)

    assert any(r.name == "ccswap" and "Codex desktop handoff" in r.getMessage()
               for r in caplog.records)


def test_desktop_not_running_switches_without_launching(accounts, mac):
    switcher, home = accounts

    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] == "not-running"
    assert "osascript" not in mac.commands() and "open" not in mac.commands()
    assert mac.apps() == []
    assert _live(home) == _auth("one@example.com", "acct-1")


def test_already_selected_account_leaves_the_app_alone(accounts, mac):
    switcher, _home = accounts
    mac.start_app()

    result = switcher.switch_to("2", json_output=True)

    assert not result["switched"] and result["reason"] == "already-active"
    assert mac.calls == []


@pytest.mark.parametrize("turns, written_ago, detail", [
    ((("inProgress", NOW - 60),), 3600, "1 Codex turn(s) in progress"),
    ((("completed", NOW - 30),), 3600, "was active"),
])
def test_busy_desktop_waits_without_touching_anything(accounts, mac, turns, written_ago, detail):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, *turns, written_ago=written_ago)
    mac.start_app()
    before = _live(home)

    result = switcher.switch_to("1", json_output=True)

    assert not result["switched"] and result["reason"] == "desktop-busy"
    assert detail in result["message"]
    assert mac.calls == [] and _live(home) == before


def test_history_file_touched_without_recent_turns_counts_as_idle(accounts, mac):
    # The app writes the history database about once a minute even when idle;
    # with a 60 s poll that mtime alone kept auto-switch waiting forever.
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("completed", NOW - 3600), written_ago=5)
    mac.start_app()

    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] == "restarted"


def test_stale_in_progress_turn_from_a_previous_launch_is_ignored(accounts, mac):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 7200))  # Before the app started.
    mac.start_app(started=NOW - 3600)

    assert switcher.switch_to("1", json_output=True)["switched"]


def test_unreadable_history_is_not_treated_as_idle(accounts, mac):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    mac.start_app()

    result = switcher.switch_to("1", json_output=True)

    assert result["reason"] == "desktop-busy" and "not found" in result["message"]
    assert mac.calls == []


@pytest.mark.parametrize("setup, needle", [
    (lambda mac: (mac.start_app(), mac.start_app("/Applications/Codex2/ChatGPT.app")),
     "2 Codex desktop instances"),
    (lambda mac: (mac.start_app(), mac.env.__setitem__(
        next(p.pid for p in mac.procs if p.exe == SERVER), "/elsewhere")),
     "does not use CODEX_HOME"),
])
def test_ambiguous_environments_are_refused(accounts, mac, setup, needle):
    switcher, home = accounts
    setup(mac)
    before = _live(home)

    with pytest.raises(SwitchError, match=needle):
        switcher.switch_to("1", json_output=True)

    assert "osascript" not in mac.commands() and _live(home) == before


def test_codex_cli_sharing_the_home_waits_instead_of_failing(accounts, mac):
    switcher, home = accounts
    mac.start_app()
    mac.spawn_cli(None)
    before = _live(home)

    result = switcher.switch_to("1", json_output=True)

    assert result["reason"] == "desktop-busy" and "shares this CODEX_HOME" in result["message"]
    assert "osascript" not in mac.commands() and _live(home) == before


def test_urgent_switch_goes_through_a_sharing_codex_cli_with_a_warning(accounts, mac):
    # 2026-12-12: three idle Codex CLI TUIs held every switch, at the limit too.
    switcher, home = accounts
    mac.start_app()
    cli = mac.spawn_cli(None)

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert result["switched"] and result["desktop"]["state"] == "restarted"
    assert f"PID {cli}" in result["desktop"]["message"]
    assert "keep the old login" in result["desktop"]["message"]
    assert result["desktop"]["otherCodexPids"] == [cli]
    assert _live(home) == _auth("one@example.com", "acct-1")


def test_urgent_switch_goes_through_a_codex_cli_started_during_the_quit(accounts, mac):
    # Aborting here relaunched the app on the spent login after the quit had
    # already cut off every running turn; the new CLI keeps the old login just
    # like the ones open before the quit.
    switcher, home = accounts
    mac.start_app()
    mac.spawn_cli(None)
    mac.quit_leaving(lambda p: False)
    original, late = mac.run_override, []

    def run(argv, **kw):
        result = original(argv, **kw)
        if argv[0] == "osascript":
            late.append(mac.spawn_cli(None))  # A `codex exec` from a swarm.
        return result

    mac.run_override = run

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert result["switched"] and result["desktop"]["state"] == "restarted"
    assert late[0] in result["desktop"]["otherCodexPids"]
    assert _live(home) == _auth("one@example.com", "acct-1")


def test_auto_switch_at_the_limit_goes_through_a_sharing_codex_cli(accounts, mac, monkeypatch):
    switcher, _home = accounts
    mac.start_app()
    mac.spawn_cli(None)
    _over_limit(monkeypatch, switcher, active_pct=100)
    events = []

    assert _engine(switcher, events).tick() is TickOutcome.SWITCHED

    assert switcher.current_account_number() == "1"
    assert "keep the old login" in events[-1].warnings[0]


def _spawn_daemon(mac, home) -> tuple[int, int]:
    """Codex's managed app-server daemon: a pid-update-loop and its server."""
    exe = str(home / "packages/app-server-daemon/releases/0.169.1/bin/codex")
    loop = mac._spawn(1, exe, NOW - 7200)
    server = mac._spawn(loop, exe, NOW - 7200)

    def run(argv, **kw):
        if argv[1:] == ["app-server", "daemon", "stop"]:
            mac.calls.append(list(argv))
            mac.procs = [p for p in mac.procs if p.pid != server]  # The loop stays.
            return subprocess.CompletedProcess(argv, 0, "", "")
        return FakeMac.run(mac, argv, **kw)

    mac.run_override = run
    return loop, server


def test_idle_managed_daemon_is_stopped_and_the_switch_goes_through(accounts, mac, monkeypatch):
    switcher, home = accounts
    mac.start_app()
    loop, _server = _spawn_daemon(mac, home)
    terminated = []

    def terminate(pid):
        terminated.append(pid)
        mac.procs = [p for p in mac.procs if p.pid != pid]

    monkeypatch.setattr(codex_desktop, "_terminate", terminate)

    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] == "restarted"
    assert mac.calls[0][1:] == ["app-server", "daemon", "stop"] and terminated == [loop]
    assert _live(home) == _auth("one@example.com", "acct-1")


def test_managed_daemon_beside_a_cli_run_still_waits(accounts, mac, monkeypatch):
    switcher, home = accounts
    mac.start_app()
    _spawn_daemon(mac, home)
    mac.spawn_cli(None)
    monkeypatch.setattr(codex_desktop, "_terminate", lambda pid: pytest.fail("signalled"))
    before = _live(home)

    result = switcher.switch_to("1", json_output=True)

    assert result["reason"] == "desktop-busy" and "shares this CODEX_HOME" in result["message"]
    assert mac.calls == [] and _live(home) == before


def test_codex_cli_in_another_home_does_not_block(accounts, mac):
    switcher, _home = accounts
    mac.start_app()
    mac.spawn_cli("/tmp/other-codex-home")

    assert switcher.switch_to("1", json_output=True)["switched"]


@pytest.mark.parametrize("mode, needle", [
    ("refuse", "quit request failed"),
    ("denied", "Automation"),
    ("hang", "did not exit"),
    ("reopen", "reopened during the switch"),
])
def test_failed_quit_keeps_the_login_and_clears_the_marker(accounts, mac, mode, needle):
    switcher, home = accounts
    mac.start_app()
    mac.quit_mode = mode
    before = _live(home)

    with pytest.raises(SwitchError, match=needle):
        switcher.switch_to("1", json_output=True)

    assert _live(home) == before
    assert "open" not in mac.commands()
    assert codex_desktop.pending_handoff(switcher) is None


def test_late_switch_failure_reopens_the_app_on_the_old_login(accounts, mac, monkeypatch):
    switcher, home = accounts
    mac.start_app()
    before = _live(home)

    def boom(*_a, **_kw):
        raise SwitchError("Codex state changed during switch; retry")

    monkeypatch.setattr(switcher, "_switch_auth", boom)
    with pytest.raises(SwitchError, match="state changed"):
        switcher.switch_to("1", json_output=True)

    assert mac.commands() == ["osascript", "open"] and len(mac.apps()) == 1
    assert _live(home) == before
    assert codex_desktop.pending_handoff(switcher) is None


def test_relaunch_failure_is_reported_after_a_completed_switch(accounts, mac):
    switcher, home = accounts
    mac.start_app()
    mac.launch_ok = False

    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] == "relaunch-failed"
    assert _live(home) == _auth("one@example.com", "acct-1")


def test_interrupted_handoff_reopens_the_app_once(accounts, mac):
    switcher, _home = accounts
    codex_desktop._write_marker(switcher, phase="launching", bundle=BUNDLE, to=1)

    assert "Reopened" in codex_desktop.recover_pending(switcher)
    assert mac.commands() == ["open"] and len(mac.apps()) == 1
    assert codex_desktop.recover_pending(switcher) is None
    assert mac.commands() == ["open"]


def test_interrupted_handoff_does_not_open_a_second_instance(accounts, mac):
    switcher, _home = accounts
    mac.start_app()
    codex_desktop._write_marker(switcher, phase="switching", bundle=BUNDLE, to=1)

    assert codex_desktop.recover_pending(switcher) is None
    assert mac.calls == [] and codex_desktop.pending_handoff(switcher) is None


def test_concurrent_handoff_is_refused(accounts, mac):
    switcher, home = accounts
    mac.start_app()
    holder = codex_desktop.FileLock(switcher.backup_dir / ".codex_desktop.lock")
    assert holder.acquire()
    try:
        result = switcher.switch_to("1", json_output=True)
    finally:
        holder.release()

    assert result["reason"] == "desktop-switch-in-progress" and mac.calls == []
    assert _live(home) == _auth("two@example.com", "acct-2")


def test_marker_holds_no_credentials(accounts, mac, monkeypatch):
    switcher, _home = accounts
    mac.start_app()
    seen = []
    real = codex_desktop._write_marker

    def spy(sw, **fields):
        real(sw, **fields)
        seen.append(codex_desktop._marker_path(sw).read_text(encoding="utf-8"))

    monkeypatch.setattr(codex_desktop, "_write_marker", spy)
    switcher.switch_to("1", json_output=True)

    assert [json.loads(text)["phase"] for text in seen] == ["closed", "switching", "launching"]
    for text in seen:
        assert "token" not in text and "@" not in text
    if sys.platform != "win32":
        assert codex_desktop._marker_path(switcher).parent.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(sys.platform == "win32", reason="flock")
def test_auth_json_is_written_under_codex_own_auth_lock(accounts, monkeypatch):
    # codex-rs login/src/auth/storage.rs lock_for_write: flock(LOCK_EX) on
    # $CODEX_HOME/auth.lock around every refresh's load-compare-save.
    import fcntl

    switcher, home = accounts
    switcher.restart_desktop = False
    real, seen = switcher._write_json, []

    def spy(path, data):
        if path == switcher.auth_file:
            with open(home / "auth.lock", "a") as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except BlockingIOError:
                    seen.append("held")
        return real(path, data)

    monkeypatch.setattr(switcher, "_write_json", spy)
    assert switcher.switch_to("1", json_output=True)["switched"]
    assert seen == ["held"]


def test_busy_codex_auth_lock_delays_the_switch_then_warns(accounts, monkeypatch, caplog):
    switcher, home = accounts
    switcher.restart_desktop = False
    monkeypatch.setattr(codex_desktop, "AUTH_LOCK_S", 0.05)
    caplog.set_level(logging.WARNING, logger="ccswap")
    holder = codex_desktop.FileLock(home / "auth.lock")
    assert holder.acquire()
    try:
        result = switcher.switch_to("1", json_output=True)
    finally:
        holder.release()

    assert result["switched"] and _live(home) == _auth("one@example.com", "acct-1")
    assert "auth.lock" in caplog.text


def test_setting_enables_the_handoff_for_new_switchers(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    monkeypatch.setattr(codex, "get_backup_root", lambda: backup)
    assert codex.CodexAccountSwitcher().restart_desktop is False
    set_setting(backup, "codex.restartDesktop", "true")
    assert codex.CodexAccountSwitcher().restart_desktop is True


def _engine(switcher, events, **kw):
    settings = AutoSwitchSettings(threshold=80, cooldown_seconds=600)
    return CodexAutoSwitchEngine(switcher, settings, events.append, **kw)


def _over_limit(monkeypatch, switcher, active_pct=95):
    from ccswap.models import AccountSnapshot, AccountsSnapshot
    from ccswap.usage_store import UsageEntry

    def snap(fetch=None):
        rows = tuple(
            AccountSnapshot(number=n, email=f"{n}@example.com", org_name="Codex", org_uuid=n,
                            is_active=n == "2", kind="oauth", switchable=True,
                            usage=UsageEntry(last_good={"five_hour": {"pct": pct}}))
            for n, pct in (("1", 10), ("2", active_pct))
        )
        return AccountsSnapshot("2", rows, taken_at=0)

    monkeypatch.setattr(switcher, "accounts_snapshot", snap)


def test_auto_switch_waits_for_a_busy_desktop_without_cooldown(accounts, mac, monkeypatch):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    events = []

    assert _engine(switcher, events).tick() is TickOutcome.NO_ACTION

    assert events[-1].kind == "no-switch" and events[-1].reason == "desktop-busy"
    assert not (switcher.backup_dir / STATE_FILENAME).exists()
    assert mac.calls == []


def test_auto_switch_at_the_limit_does_not_wait_for_a_busy_desktop(accounts, mac, monkeypatch):
    # 2026-12-03: 13-21 turns kept the app "busy" for 20 minutes while the
    # active login ran from 90% to 100%; at the limit those turns already fail.
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    _over_limit(monkeypatch, switcher, active_pct=100)
    events = []

    assert _engine(switcher, events).tick() is TickOutcome.SWITCHED

    assert switcher.current_account_number() == "1"


def test_a_proactive_switch_stops_waiting_for_a_desktop_that_never_idles(accounts, mac,
                                                                         monkeypatch):
    # 2026-12-14: 7 turns and three idle Codex CLI TUIs held the switch from 96%
    # until the login ran out; the desktop of a busy user is never idle.
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    events, clock = [], [1000.0]
    engine = _engine(switcher, events, clock=lambda: clock[0])

    assert engine.tick() is TickOutcome.NO_ACTION
    clock[0] += codex_autoswitch.HOLD_MAX_S - 1
    assert engine.tick() is TickOutcome.NO_ACTION
    assert events[-1].reason == "desktop-busy"
    clock[0] += 1
    assert engine.tick() is TickOutcome.SWITCHED

    assert switcher.current_account_number() == "1"


def test_a_hold_from_an_earlier_stretch_does_not_shorten_the_next_wait(accounts, mac,
                                                                      monkeypatch):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    events, clock = [], [1000.0]
    engine = _engine(switcher, events, clock=lambda: clock[0])

    assert engine.tick() is TickOutcome.NO_ACTION
    clock[0] += 10 * codex_autoswitch.HOLD_MAX_S  # Back under the threshold meanwhile.
    assert engine.tick() is TickOutcome.NO_ACTION


def test_auto_switch_restarts_an_idle_desktop(accounts, mac, monkeypatch):
    switcher, home = accounts
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    events = []

    assert _engine(switcher, events).tick() is TickOutcome.SWITCHED

    assert events[-1].kind == "switch"
    assert "restarted on Account 1" in events[-1].warnings[0]
    assert mac.commands() == ["osascript", "open"]
    assert _live(home) == _auth("one@example.com", "acct-1")


def test_auto_dry_run_only_describes_the_desktop_plan(accounts, mac, monkeypatch):
    switcher, home = accounts
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    events = []

    assert _engine(switcher, events, dry_run=True).tick() is TickOutcome.SWITCHED

    assert events[-1].dry_run and "would quit and reopen" in events[-1].warnings[0]
    assert mac.calls == [] and _live(home) == _auth("two@example.com", "acct-2")


def test_desktop_bundle_matches_only_the_main_binary(monkeypatch):
    monkeypatch.setattr(
        codex_desktop, "_bundle_info",
        lambda bundle: (codex_desktop.BUNDLE_ID, "ChatGPT")
        if bundle == BUNDLE else ("com.openai.codex.helper", "x"),
    )
    assert codex_desktop._desktop_bundle(MAIN) == BUNDLE
    assert codex_desktop._desktop_bundle(SERVER) is None
    assert codex_desktop._desktop_bundle(f"{BUNDLE}/Contents/MacOS/Other") is None
    assert codex_desktop._desktop_bundle("ChatGPT.app/Contents/MacOS/ChatGPT") is None


def test_preflight_refusal_never_quits_the_app(accounts, mac, monkeypatch):
    from ccswap import codex_session

    switcher, home = accounts
    mac.start_app()
    real = codex_session.slot_custody
    monkeypatch.setattr(codex_session, "slot_custody", lambda sw, n, **kw: (
        codex_session.Custody("live", "running") if n == "1" else real(sw, n, **kw)))

    with pytest.raises(SwitchError, match="session conflict"):
        switcher.switch_to("1", json_output=True)

    assert mac.calls == [] and _live(home) == _auth("two@example.com", "acct-2")


def test_lingering_helper_does_not_hold_up_the_handoff(accounts, mac):
    switcher, home = accounts
    mac.start_app()
    mac.quit_leaving(lambda p: p.exe == "/bin/zsh")  # A background job outlives the app.

    assert switcher.switch_to("1", json_output=True)["desktop"]["state"] == "restarted"
    assert _live(home) == _auth("one@example.com", "acct-1")


@pytest.mark.parametrize("keep, needle", [
    (lambda p: p.exe == SERVER, "did not exit"),  # The app-server could still write.
    (None, "shares this CODEX_HOME"),  # A new codex appeared after the quit.
])
def test_failure_after_the_quit_reopens_the_app(accounts, mac, keep, needle):
    switcher, home = accounts
    mac.start_app()
    if keep is None:
        mac.quit_leaving(lambda p: False)
        original = mac.run_override

        def run(argv, **kw):
            result = original(argv, **kw)
            if argv[0] == "osascript":
                mac.spawn_cli(None)
            return result
        mac.run_override = run
    else:
        mac.quit_leaving(keep)

    with pytest.raises(SwitchError, match=needle):
        switcher.switch_to("1", json_output=True)

    assert _live(home) == _auth("two@example.com", "acct-2")
    assert "open" in mac.commands() and mac.apps()  # Not left closed.
    assert codex_desktop.pending_handoff(switcher) is None


def test_old_instance_reopened_mid_switch_is_not_reported_as_restarted(
        accounts, mac, monkeypatch):
    switcher, _home = accounts
    mac.start_app()
    real = switcher._switch_auth

    def reopen_then_switch(*a, **kw):
        mac.start_app(started=time.time() - 1)  # Loaded the old auth.json.
        return real(*a, **kw)

    monkeypatch.setattr(switcher, "_switch_auth", reopen_then_switch)
    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] != "restarted"
    assert "old login" in result["desktop"]["message"]


def test_rotation_skips_conflicting_candidates_without_restarts(accounts, mac, monkeypatch):
    from ccswap import codex_session

    switcher, home = accounts
    (home / "auth.json").write_text(json.dumps(_auth("three@example.com", "acct-3")))
    switcher.add_account(assume_yes=True)  # Active is now 3; rotation tries 1, then 2.
    mac.start_app()
    preflight = switcher._switch_preflight

    def refuse_one(identifier):
        if identifier == "1":
            raise SwitchError("Codex session conflict: Account 1 session is live")
        return preflight(identifier)

    monkeypatch.setattr(switcher, "_switch_preflight", refuse_one)
    monkeypatch.setattr(codex_session, "slot_custody",
                        lambda *a, **kw: codex_session.Custody("none", "no_session_home"))

    result = switcher.switch(strategy=None, json_output=True)

    assert result["to"]["number"] == 2
    assert mac.commands().count("osascript") == 1


def test_auto_backs_off_after_a_failed_handoff(accounts, mac, monkeypatch):
    switcher, home = accounts
    mac.start_app()
    _over_limit(monkeypatch, switcher)

    def boom(*_a, **_kw):
        raise SwitchError("Codex state changed during switch; retry")

    monkeypatch.setattr(switcher, "_switch_auth", boom)
    events = []
    engine = _engine(switcher, events)
    assert engine.tick() is TickOutcome.ERROR
    stamp = time.time() - 3600
    os.utime(home / "thread_history_1.sqlite", (stamp, stamp))
    assert engine.tick() is TickOutcome.NO_ACTION

    assert events[-1].reason == "desktop-backoff"
    assert mac.commands().count("osascript") == 1


def test_in_progress_refusal_is_printed(accounts, mac, capsys):
    switcher, _home = accounts
    mac.start_app()
    holder = codex_desktop.FileLock(switcher.backup_dir / ".codex_desktop.lock")
    assert holder.acquire()
    try:
        switcher.switch_to("1")
    finally:
        holder.release()
    assert "in progress" in capsys.readouterr().out


def test_cli_codex_without_a_desktop_does_not_block(accounts, mac):
    switcher, home = accounts
    mac.spawn_cli(None)

    result = switcher.switch_to("1", json_output=True)

    assert result["switched"] and result["desktop"]["state"] == "not-running"
    assert mac.calls == [["pgrep", "-x", "codex"]]


@pytest.mark.parametrize("fields", [
    {"phase": "quitting"},  # The app was never confirmed closed.
    {"phase": "closed", "startedAt": NOW - 2 * 3600},  # Stale.
])
def test_recovery_ignores_unconfirmed_or_stale_markers(accounts, mac, fields):
    switcher, _home = accounts
    codex_desktop._write_marker(switcher, bundle=BUNDLE, to=1, **fields)

    assert codex_desktop.recover_pending(switcher) is None
    assert mac.calls == [] and codex_desktop.pending_handoff(switcher) is None


def test_same_home_defaults_to_dot_codex(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_desktop.Path, "home", lambda: tmp_path)
    (tmp_path / ".codex").mkdir()
    assert codex_desktop._same_home(None, tmp_path / ".codex")
    assert codex_desktop._same_home(str(tmp_path / ".codex"), tmp_path / ".codex")
    assert not codex_desktop._same_home(str(tmp_path / "other"), tmp_path / ".codex")


def test_restart_setting_is_reread_by_long_lived_switchers(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    monkeypatch.setattr(codex, "get_backup_root", lambda: backup)
    switcher = codex.CodexAccountSwitcher()
    set_setting(backup, "codex.restartDesktop", "true")
    assert switcher.restart_desktop is True


LIMIT = json.dumps({"message": "You've hit your usage limit.",
                    "codexErrorInfo": "usageLimitExceeded"})


def _threads(home, *rows, written_ago: float = 3600) -> None:
    """Newer thread history + state DBs: (thread, ordinal, status, error, ago, extra).

    ``ago`` is when the turn ended, or for an ``inProgress`` turn when it started.
    ``extra["history"]`` stores the turns under that id, as Codex does for a
    thread whose rollout is ``rollout-<ts>-<thread>_<history>.jsonl``.
    """
    history = sqlite3.connect(home / "thread_history_2.sqlite")
    history.execute("CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal"
                    " INTEGER, status TEXT, error_json TEXT, started_at INTEGER,"
                    " completed_at INTEGER)")
    state = sqlite3.connect(home / "state_5.sqlite")
    state.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT,"
                  " archived INTEGER, thread_source TEXT, source TEXT, model TEXT,"
                  " reasoning_effort TEXT, title TEXT, name TEXT)")
    for thread, ordinal, status, error, ago, extra in rows:
        at = int(time.time() - ago)
        started, done = (at, None) if status == "inProgress" else (at - 5, at)
        turns_of = extra.get("history", thread)
        history.execute("INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (turns_of, f"{turns_of}-{ordinal}", ordinal, status, error, started, done))
        rollout = (f"{home}/sessions/rollout-2026-12-12T00-00-00-{thread}"
                   + (f"_{turns_of}" if turns_of != thread else "") + ".jsonl")
        state.execute("INSERT OR IGNORE INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (thread, rollout, str(home), extra.get("archived", 0),
                       extra.get("thread_source"), extra.get("source", "vscode"), "gpt-test",
                       "high", f"Title {thread}", extra.get("name")))
    for con in (history, state):
        con.commit()
        con.close()
    stamp = time.time() - written_ago
    os.utime(home / "thread_history_2.sqlite", (stamp, stamp))


def _turns(home, sql: str, *args) -> None:
    con = sqlite3.connect(home / "thread_history_2.sqlite")
    con.execute(sql, args)
    con.commit()
    con.close()


def _start_turn(home, thread: str) -> None:
    """The app starts the next turn of ``thread``."""
    _turns(home, "INSERT INTO thread_turns SELECT thread_id, thread_id || '-' ||"
                 " (MAX(rollout_ordinal) + 1), MAX(rollout_ordinal) + 1, 'inProgress', NULL,"
                 " ?, NULL FROM thread_turns WHERE thread_id = ?", int(time.time()), thread)


def _goals(home, *rows) -> None:
    con = sqlite3.connect(home / "goals_1.sqlite")
    con.execute("CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY, status TEXT)")
    con.executemany("INSERT INTO thread_goals VALUES (?, ?)", rows)
    con.commit()
    con.close()


@pytest.fixture
def sent(mac, monkeypatch):
    """Resume commands the fake Mac received: codex queue and deep link argvs."""
    monkeypatch.setattr(codex_desktop, "_bundled_cli", lambda bundle: "/fake/codex")
    for name in ("RESUME_GRACE_S", "RESUME_WAKE_S", "RESUME_TAKE_S"):
        monkeypatch.setattr(codex_desktop, name, 0.05)
    calls = mac.calls
    return lambda: [c for c in calls if c[0] == "/fake/codex" or c[:2] == ["open", "-g"]]


def _queue(thread: str) -> list[str]:
    return ["/fake/codex", "queue", "--thread", thread, "--message", "continue"]


def test_restart_resumes_limit_stopped_threads_once(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home,
             ("stopped", 0, "completed", None, 900, {}),
             ("stopped", 1, "failed", LIMIT, 600, {}),
             ("later-ok", 0, "failed", LIMIT, 600, {}),
             ("later-ok", 1, "completed", None, 300, {}),  # Already continued by hand.
             ("old", 0, "failed", LIMIT, 7 * 3600, {}),
             ("other-error", 0, "failed", json.dumps({"codexErrorInfo": "other"}), 600, {}),
             ("archived", 0, "failed", LIMIT, 600, {"archived": 1}),
             ("created", 0, "failed", LIMIT, 600, {"thread_source": "agent_created_thread"}),
             ("cli", 0, "failed", LIMIT, 600, {"source": "cli"}),  # The TUI owns it.
             ("subagent", 0, "failed", LIMIT, 600,
              {"source": '{"subagent":{"thread_spawn":{"depth":1}}}'}))
    mac.start_app()

    result = switcher.switch_to("1", json_output=True)

    assert result["desktop"]["state"] == "restarted"
    assert result["desktop"]["resumed"] == ["stopped"]
    assert result["resumed"] == [{"id": "stopped", "turn": "stopped-1", "title": "Title stopped",
                                  "reason": "limit", "history": "stopped", "status": "pending"}]
    assert "Continuing 1 stopped thread" in result["desktop"]["message"]
    # Queued in the app's own queue, then woken there; no separate `codex exec`.
    # No new turn showed up, so the proven thread link followed the wake.
    assert sent() == [_queue("stopped"), ["open", "-g", "codex://threads/wake/stopped"],
                      ["open", "-g", "codex://threads/stopped"]]

    switcher.switch_to("2", json_output=True)  # Same stopped turn: never sent twice.
    assert len(sent()) == 3


def test_resume_waits_for_the_app_to_take_each_thread(accounts, mac, sent, monkeypatch):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("a", 0, "failed", LIMIT, 600, {}), ("b", 0, "failed", LIMIT, 500, {}))
    queue = sqlite3.connect(home / "queue_1.sqlite")
    queue.execute("CREATE TABLE queued_items (thread_id TEXT)")
    queue.execute("INSERT INTO queued_items VALUES ('b')")  # The app has not taken b yet.
    queue.commit()
    queue.close()
    monkeypatch.setattr(codex_desktop, "RESUME_TAKE_S", 0.2)
    mac.start_app()

    result = switcher.switch_to("1", json_output=True)

    assert result["desktop"]["resumed"] == ["b", "a"]  # Newest stop first; b's wait timed out.
    links = [c[2] for c in sent() if c[0] == "open"]
    assert links[2:] == ["codex://threads/b", "codex://threads/a"]  # One at a time.


def test_urgent_handoff_continues_the_turns_it_interrupted(accounts, mac, sent, monkeypatch,
                                                           caplog):
    # 2026-12-10 21:28: the at-limit handoff quit the app with 14 turns running,
    # none of them stopped by the limit, and continued none of them.
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home,
             ("user", 0, "inProgress", None, 120, {}),
             ("self", 0, "inProgress", None, 110, {}),  # The app continues it itself.
             ("goal", 0, "inProgress", None, 100, {}),  # Active goal the app goes on with.
             ("moved", 0, "inProgress", None, 900, {}),  # Superseded: a dead row.
             ("moved", 1, "completed", None, 300, {}),
             ("before", 0, "inProgress", None, 7200, {}),  # Before this app launch.
             ("shelved", 0, "inProgress", None, 90, {"archived": 1}),
             ("cli", 0, "inProgress", None, 80, {"source": "cli"}),
             ("created", 0, "inProgress", None, 70, {"thread_source": "agent_created_thread"}),
             ("subagent", 0, "inProgress", None, 60,
              {"source": '{"subagent":{"thread_spawn":{"depth":1}}}'}))
    _goals(home, ("goal", "active"))
    mac.start_app()
    markers = []
    real = codex_desktop._write_marker
    monkeypatch.setattr(codex_desktop, "_write_marker",
                        lambda sw, **fields: (markers.append(fields), real(sw, **fields)))

    def app(argv):
        if argv[0] == "osascript":  # A clean quit marks running turns interrupted.
            _turns(home, "UPDATE thread_turns SET status = 'interrupted'"
                         " WHERE status = 'inProgress' AND thread_id != 'cli'")
        elif argv == ["open", BUNDLE]:
            _start_turn(home, "self")
            _start_turn(home, "goal")
        elif argv[:2] == ["open", "-g"] and "/wake/" in argv[2]:
            _start_turn(home, argv[2].rpartition("/")[2])

    mac.on_run = app
    caplog.set_level(logging.INFO, logger="ccswap")

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert result["desktop"]["state"] == "restarted"
    assert [list(pair) for pair in markers[0]["inflight"]] == [
        ["shelved", "shelved-0"], ["goal", "goal-0"], ["self", "self-0"], ["user", "user-0"]]
    assert result["resumed"] == [{"id": "user", "turn": "user-0", "title": "Title user",
                                  "reason": "interrupted", "history": "user",
                                  "status": "delivered"}]
    assert sent() == [_queue("user"), ["open", "-g", "codex://threads/wake/user"]]
    assert "1 archived (shelved)" in caplog.text
    assert "Codex resume: delivered interrupted thread user" in caplog.text


def test_a_handoff_that_stops_is_in_the_switch_log(accounts, mac, monkeypatch):
    # A `ccswap codex switch` process has no log file until something gives it one.
    switcher, _ = accounts
    logging.getLogger("ccswap").handlers.clear()
    mac.start_app()
    monkeypatch.setattr(codex_desktop, "quit_app", lambda app: "it did not quit")

    with pytest.raises(SwitchError):
        switcher.switch_to("1", json_output=True)

    assert "Codex desktop handoff to Account 1: quitting" in (
        switcher.backup_dir / "claude-swap.log").read_text(encoding="utf-8")


def test_an_active_goal_thread_the_app_leaves_stopped_is_continued(accounts, mac, sent):
    # The relaunched app goes on with an active goal only once its thread is loaded:
    # goal threads cut off on 2026-12-13 15:23 and 2026-12-15 14:35 were skipped and
    # stayed stopped for 22 and 33 minutes.
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("goal", 0, "inProgress", None, 100, {}))
    _goals(home, ("goal", "active"))
    mac.start_app()

    def app(argv):
        if argv[0] == "osascript":
            _quit_cuts(home)
        elif argv == ["open", "-g", "codex://threads/wake/goal"]:
            _start_turn(home, "goal")

    mac.on_run = app

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert [(p["id"], p["status"]) for p in result["resumed"]] == [("goal", "delivered")]
    assert sent() == [_queue("goal"), ["open", "-g", "codex://threads/wake/goal"]]


def _quit_cuts(home, keep_running: str = "") -> None:
    """A clean quit marks the running turns interrupted (``keep_running`` aside)."""
    _turns(home, "UPDATE thread_turns SET status = 'interrupted', completed_at = ?"
                 " WHERE status = 'inProgress' AND thread_id != ?", int(time.time()), keep_running)


def test_a_thread_whose_turns_carry_its_rollout_history_id_is_continued(accounts, mac, sent):
    # 14 live threads have a rollout-<ts>-<id>_<history>.jsonl: thread_turns keys
    # their turns by <history>, while the threads row, goals, the app's queue and
    # its links use <id>. One of them was cut off on 2026-12-10 and never continued.
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("split", 1, "inProgress", None, 60, {"history": "hist"}),
             ("split", 0, "failed", LIMIT, 600, {}))  # Its turns from before the split.
    mac.start_app()

    def app(argv):
        if argv[0] == "osascript":
            _quit_cuts(home)
        elif argv == ["open", "-g", "codex://threads/wake/split"]:
            _start_turn(home, "hist")

    mac.on_run = app

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert result["resumed"] == [{"id": "split", "turn": "hist-1", "title": "Title split",
                                  "reason": "interrupted", "history": "hist",
                                  "status": "delivered"}]
    assert sent() == [_queue("split"), ["open", "-g", "codex://threads/wake/split"]]


def test_only_captured_turns_the_quit_interrupted_get_a_continue(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("cut", 0, "inProgress", None, 60, {}),
             ("finished", 0, "inProgress", None, 50, {}),
             ("cli-owned", 0, "inProgress", None, 40, {}))  # Still running elsewhere.
    _rollout(home, "cli-owned", written_ago=-60)  # Whoever runs it keeps writing.
    mac.start_app()

    def app(argv):
        if argv[0] == "osascript":
            _turns(home, "UPDATE thread_turns SET status = 'completed', completed_at = ?"
                         " WHERE thread_id = 'finished'", int(time.time()))
            _quit_cuts(home, keep_running="cli-owned")

    mac.on_run = app

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert [p["id"] for p in result["resumed"]] == ["cut"]
    assert [c[3] for c in sent() if c[0] == "/fake/codex"] == ["cut"]


def _rollout(home, thread: str, written_ago: float) -> None:
    path = home / "sessions" / f"rollout-2026-12-12T00-00-00-{thread}.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.touch()
    stamp = time.time() - written_ago
    os.utime(path, (stamp, stamp))


def test_a_cut_turn_the_projection_still_shows_running_is_continued(accounts, mac, sent):
    # A turn killed with its app, or whose projection is behind, still reads
    # inProgress. Nothing writes the rollout of a turn whose app is gone.
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("lagging", 0, "inProgress", None, 60, {}))
    _rollout(home, "lagging", written_ago=30)
    mac.start_app()

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert [(p["id"], p["status"]) for p in result["resumed"]] == [("lagging", "pending")]
    assert _queue("lagging") in sent()


def test_a_turn_that_starts_during_the_quit_is_continued_too(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("late", 0, "completed", None, 600, {}))
    mac.start_app()

    def app(argv):
        if argv[0] == "osascript":  # A queued item drained just as the quit began.
            _start_turn(home, "late")
            _quit_cuts(home)

    mac.on_run = app

    result = switcher.switch_to("1", json_output=True, urgent=True)

    assert [(p["id"], p["turn"]) for p in result["resumed"]] == [("late", "late-1")]


def test_turns_cut_off_by_a_handoff_that_did_not_reopen_are_continued_by_the_next(
        accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("user", 0, "inProgress", None, 60, {}))
    mac.start_app()
    mac.launch_ok = False
    mac.on_run = lambda argv: argv[0] == "osascript" and _quit_cuts(home)

    assert switcher.switch_to("1", json_output=True, urgent=True)["desktop"]["state"] == \
        "relaunch-failed"
    assert sent() == []

    mac.launch_ok = True
    mac.start_app()  # The owner reopens Codex by hand.
    result = switcher.switch_to("2", json_output=True, urgent=True)

    assert [(p["id"], p["reason"]) for p in result["resumed"]] == [("user", "interrupted")]
    assert [c[3] for c in sent() if c[0] == "/fake/codex"] == ["user"]


def test_a_cut_off_turn_whose_queue_failed_is_retried_at_the_next_restart(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("user", 0, "inProgress", None, 60, {}))
    mac.start_app()

    def app(argv):
        if argv[0] == "osascript":
            _quit_cuts(home)
        elif argv == _queue("user"):
            raise subprocess.CalledProcessError(1, argv)

    mac.on_run = app
    result = switcher.switch_to("1", json_output=True, urgent=True)
    assert [(p["id"], p["status"]) for p in result["resumed"]] == [("user", "failed")]

    mac.on_run = None
    assert [p["id"] for p in codex_desktop.resume_threads(switcher, BUNDLE)] == ["user"]
    assert [c[3] for c in sent() if c[0] == "/fake/codex"] == ["user", "user"]


def test_a_history_read_error_after_queueing_still_opens_the_thread_link(
        accounts, mac, sent, monkeypatch):
    switcher, home = accounts
    _threads(home, ("a", 0, "failed", LIMIT, 600, {}))
    real, queued = codex_desktop._turn, []

    def turn(*args):
        if queued:  # The app checkpoints right after the queue took the item.
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(codex_desktop, "_turn", turn)
    mac.on_run = lambda argv: argv == _queue("a") and queued.append(argv)

    report = codex_desktop.resume_threads(switcher, BUNDLE)

    assert [(p["id"], p["status"]) for p in report] == [("a", "pending")]
    assert ["open", "-g", "codex://threads/a"] in sent()


def test_unanswered_wake_falls_back_and_a_failed_queue_is_retried(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("a", 0, "failed", LIMIT, 600, {}), ("b", 0, "failed", LIMIT, 500, {}),
             ("c", 0, "failed", LIMIT, 400, {}))
    mac.start_app()

    def app(argv):
        if argv == _queue("c"):
            raise subprocess.CalledProcessError(1, argv)
        if argv == ["open", "-g", "codex://threads/b"]:
            _start_turn(home, "b")

    mac.on_run = app

    result = switcher.switch_to("1", json_output=True)

    assert [(p["id"], p["status"]) for p in result["resumed"]] == [
        ("c", "failed"), ("b", "delivered"), ("a", "pending")]
    assert result["desktop"]["resumed"] == ["b", "a"]
    assert "Could not queue a continue for 1 thread" in result["desktop"]["message"]
    assert [c[2] for c in sent() if c[0] == "open"] == [
        "codex://threads/wake/b", "codex://threads/wake/a",
        "codex://threads/b", "codex://threads/a"]
    ledger = json.loads((switcher.provider_dir / codex_desktop.RESUME_LEDGER).read_text())
    assert set(ledger) == {"a-0", "b-0"}  # Only what the queue took.

    mac.on_run = None
    codex_desktop.resume_threads(switcher, BUNDLE)
    assert [c[3] for c in sent() if c[0] == "/fake/codex"] == ["c", "b", "a", "c"]


def test_resume_cap_age_window_and_archived_threads_are_logged(accounts, mac, sent, monkeypatch,
                                                               caplog):
    switcher, home = accounts
    monkeypatch.setattr(codex_desktop, "RESUME_MAX", 1)
    _threads(home, ("first", 0, "failed", LIMIT, 300, {}), ("second", 0, "failed", LIMIT, 400, {}),
             ("stale", 0, "failed", LIMIT, 7 * 3600, {}),
             ("shelved", 0, "failed", LIMIT, 500, {"archived": 1}),
             ("ancient", 0, "failed", LIMIT, 8 * 86400, {}))  # Past the ledger week: silent.
    caplog.set_level(logging.WARNING, logger="ccswap")

    report = codex_desktop.resume_threads(switcher, BUNDLE)

    assert [(p["id"], p["status"]) for p in report] == [("first", "pending")]
    left, pending = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "(second)" in left and "(stale)" in left and "(shelved)" in left
    assert "ancient" not in left
    # A continue the app never took still waits in the thread's queue.
    assert "pending limit thread first" in pending and "queued continue waits" in pending


def test_recovery_continues_the_turns_an_interrupted_handoff_captured(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("user", 0, "interrupted", None, 30, {}))
    codex_desktop._write_marker(switcher, phase="switching", bundle=BUNDLE, to=2,
                                inflight=[["user", "user-0"], "junk"])  # Account 2 is live.

    assert "Reopened" in codex_desktop.recover_pending(switcher)
    assert sent()[0] == _queue("user")


def test_recovery_before_the_login_moved_leaves_the_turns_to_the_next_switch(
        accounts, mac, sent):
    # A continue on the old, spent login only fails again with usageLimitExceeded.
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("user", 0, "interrupted", None, 30, {}))
    codex_desktop._write_marker(switcher, phase="closed", bundle=BUNDLE, to=1,
                                inflight=[["user", "user-0"]])

    assert "Reopened" in codex_desktop.recover_pending(switcher)
    assert sent() == []


def test_desktop_status_lists_the_threads_a_handoff_would_continue(accounts, mac):
    switcher, home = accounts
    _threads(home, ("running", 0, "inProgress", None, 60, {}),
             ("stopped", 0, "failed", LIMIT, 600, {"name": "Renamed"}),
             ("subagent", 0, "inProgress", None, 60, {"source": '{"subagent":{}}'}))
    mac.start_app()

    report = codex_desktop.status(switcher)

    assert report["resumable"] == [
        {"id": "stopped", "title": "Renamed", "reason": "limit"},
        {"id": "running", "title": "Title running", "reason": "interrupted"},
    ]
    assert mac.calls == []


def test_resume_with_nothing_to_continue_still_leaves_a_log_line(accounts, mac, sent, caplog):
    switcher, home = accounts
    _threads(home, ("done", 0, "completed", None, 600, {}))
    caplog.set_level(logging.INFO, logger="ccswap")

    assert codex_desktop.resume_threads(switcher, BUNDLE) == []
    assert "Codex resume: no stopped thread to continue" in caplog.text


def test_resume_is_off_by_default(accounts, mac, sent):
    switcher, home = accounts
    _threads(home, ("stopped", 0, "failed", LIMIT, 600, {}))
    mac.start_app()

    result = switcher.switch_to("1", json_output=True)

    assert result["desktop"]["state"] == "restarted" and "resumed" not in result["desktop"]
    assert sent() == []


def test_no_resume_without_a_confirmed_restart(accounts, mac, sent):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("stopped", 0, "failed", LIMIT, 600, {}))
    mac.start_app()
    mac.launch_ok = False

    result = switcher.switch_to("1", json_output=True)

    assert result["desktop"]["state"] == "relaunch-failed" and sent() == []


def test_polled_process_scan_takes_the_no_fork_spawn_path(monkeypatch):
    # The menu bar scans every refresh; a forked ps re-arms libmalloc's
    # MallocStackLogging hook and spams its stderr log (claude-swap #517).
    from ccswap import spawn

    calls = []
    monkeypatch.setattr(spawn.sys, "platform", "darwin")
    monkeypatch.setattr(spawn, "_inheritable_fds_above_stdio", lambda: False)
    monkeypatch.setattr(spawn.subprocess, "run", lambda argv, **kw: calls.append(
        (argv, kw)) or subprocess.CompletedProcess(argv, 0, "", ""))

    codex_desktop._ps()

    (argv, kw), = calls
    assert os.path.isabs(argv[0]) and argv[1:3] == ["-axww", "-o"]
    assert kw["close_fds"] is False


# ---- what the owner sees: holds, --now, the menu bar --------------------------

from tests.test_menubar_controller import env  # noqa: E402, F401  (fixture)


def test_engine_hold_and_switch_lines_reach_the_ccswap_logger(accounts, mac, monkeypatch, caplog):
    # codex_autoswitch logged to "claude-swap", which has no handler since the
    # rename, so no hold or auto-switch line reached the log from Dec 4 on.
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    caplog.set_level(logging.INFO, logger="ccswap")
    engine = _engine(switcher, [])

    assert engine.tick() is TickOutcome.NO_ACTION
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("completed", NOW - 600))
    assert engine.tick() is TickOutcome.SWITCHED

    lines = [r.getMessage() for r in caplog.records if r.name == "ccswap"]
    assert any("Codex switch to 1 held" in line for line in lines)
    assert any("Codex auto-switched 2 -> 1" in line for line in lines)


def test_hold_is_logged_once_while_its_live_counts_change(accounts, mac, monkeypatch, caplog):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    _over_limit(monkeypatch, switcher)
    caplog.set_level(logging.INFO, logger="ccswap")
    engine = _engine(switcher, [])

    assert engine.tick() is TickOutcome.NO_ACTION
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10), ("inProgress", NOW - 5))  # Another turn started.
    assert engine.tick() is TickOutcome.NO_ACTION

    assert sum("held" in r.getMessage() for r in caplog.records) == 1


def test_busy_hold_says_what_switching_now_would_cost(accounts, mac):
    switcher, home = accounts
    _threads(home, ("running", 0, "inProgress", None, 60, {}),
             ("stopped", 0, "failed", LIMIT, 600, {}))
    mac.start_app()

    message = switcher.switch_to("1", json_output=True)["message"]
    assert "'ccswap codex switch 1 --now'" in message
    assert "interrupts 1 running thread(s)" in message
    assert "codex.resumeAfterRestart is off" in message

    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    assert "continues 2 stopped thread(s)" in switcher.switch_to("1", json_output=True)["message"]

    mac.spawn_cli(None)  # Held by a Codex CLI instead: --now goes past that too.
    message = switcher.switch_to("1", json_output=True)["message"]
    assert "shares this CODEX_HOME" in message and "--now" in message
    assert mac.calls == []


def test_switch_prints_each_resumed_thread(accounts, mac, sent, capsys):
    switcher, home = accounts
    set_setting(switcher.backup_dir, "codex.resumeAfterRestart", "true")
    _threads(home, ("stopped", 0, "failed", LIMIT, 600, {}))
    mac.start_app()

    switcher.switch_to("1")

    out = capsys.readouterr().out
    assert "Continuing 1 stopped thread(s) in Codex desktop, 1 not confirmed." in out
    assert "  pending: Title stopped (limit, stopped)" in out


def test_dry_run_at_the_limit_describes_the_handoff_it_would_make(accounts, mac, monkeypatch):
    switcher, home = accounts
    (home / "thread_history_1.sqlite").unlink()
    _history(home, ("inProgress", NOW - 10))
    mac.start_app()
    mac.spawn_cli(None)
    _over_limit(monkeypatch, switcher, active_pct=100)
    events = []

    assert _engine(switcher, events, dry_run=True).tick() is TickOutcome.SWITCHED

    assert "would quit and reopen" in events[-1].warnings[0]
    assert mac.calls == []


def test_switch_now_runs_the_at_limit_handoff_by_hand(monkeypatch):
    from unittest.mock import MagicMock

    from ccswap import cli

    switcher = MagicMock(restart_desktop=False)
    switcher.switch_to.return_value = {"switched": True}
    monkeypatch.setattr(cli, "CodexAccountSwitcher", lambda **_kw: switcher)

    cli._codex_command(["switch", "2", "--now", "--json"])

    switcher.switch_to.assert_called_once_with("2", json_output=True, urgent=True)
    assert switcher.restart_desktop is True


@pytest.mark.parametrize("argv, needle", [
    (["switch", "2", "--now", "--no-restart-desktop"], "--no-restart-desktop"),
    (["switch", "--now"], "NUM|EMAIL"),
])
def test_switch_now_misuse_is_an_error(monkeypatch, capsys, argv, needle):
    from ccswap import cli

    monkeypatch.setattr(cli, "CodexAccountSwitcher", lambda **_kw: pytest.fail("no switcher"))
    with pytest.raises(SystemExit) as raised:
        cli._codex_command(argv)
    assert raised.value.code == 2 and needle in capsys.readouterr().err


def test_desktop_status_prints_what_a_handoff_would_continue(monkeypatch, capsys):
    from ccswap import cli

    monkeypatch.setattr(codex_desktop, "status", lambda _sw: {
        "restartDesktop": True, "running": True, "bundle": BUNDLE, "pid": 1,
        "activity": "busy", "detail": "1 Codex turn(s) in progress", "blocked": None,
        "pendingHandoff": None, "resumeAfterRestart": True,
        "resumable": [{"id": "t1", "title": "Fix it", "reason": "interrupted"}]})

    cli._codex_desktop_status(object(), False)

    assert "continue: Fix it (interrupted, t1)" in capsys.readouterr().out


def test_menu_switch_held_by_the_desktop_says_why(env, monkeypatch):  # noqa: F811
    held = {"switched": False, "reason": "desktop-busy",
            "message": "Waiting for Codex desktop to go idle; account unchanged."}
    monkeypatch.setattr(env.sw["codex"], "switch_to", lambda _identifier: held)

    assert env.ctl.switch_to("codex", 1) is False
    assert env.notes == [("ccswap", "Codex account not switched", held["message"])]


def test_a_menu_click_switches_the_codex_desktop_without_waiting(env, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(env.sw["codex"], "restart_desktop", True, raising=False)
    monkeypatch.setattr(env.sw["codex"], "switch_to",
                        lambda identifier, **kw: seen.append((identifier, kw)) or {})

    env.ctl.switch_to("codex", 1)

    assert seen == [("1", {"urgent": True})]


def test_engine_hold_notifies_once_per_hold_and_the_handoff_sums_up(env):  # noqa: F811
    from ccswap.autoswitch import NoSwitchEvent, SwitchEvent

    def tick(*events):
        for event in events:
            env.ctl._on_engine_event("codex", event)
        env.ctl.tick()

    tick(NoSwitchEvent("desktop-busy", "Waiting A"), NoSwitchEvent("desktop-busy", "Waiting B"))
    tick(NoSwitchEvent("desktop-busy", "Waiting C"))
    tick(NoSwitchEvent("below-threshold"))  # The hold ended without a switch.
    tick(NoSwitchEvent("desktop-busy", "Waiting D"))
    summary = ("Codex desktop restarted on Account 1. "
               "Continuing 2 stopped thread(s) in Codex desktop, 1 not confirmed.")
    tick(SwitchEvent(trigger="at-limit", from_ref={"number": 2},
                     to_ref={"number": 1, "email": "a@x.com"}, warnings=[summary]),
         NoSwitchEvent("desktop-busy", "Waiting E"))

    assert [note[1:] for note in env.notes] == [
        ("Codex switch waiting", "Waiting A"),
        ("Codex switch waiting", "Waiting D"),
        ("Codex auto-switched account",
         f"Switched Account-2 -> Account-1 (a@x.com) (at-limit). {summary}"),
        ("Codex switch waiting", "Waiting E"),
    ]


def test_transient_no_switch_reasons_do_not_end_a_hold(env):  # noqa: F811
    from ccswap.autoswitch import NoSwitchEvent

    for event in (NoSwitchEvent("desktop-busy", "Waiting A"),
                  NoSwitchEvent("active-usage-unknown"),  # One failed usage fetch.
                  NoSwitchEvent("desktop-busy", "Waiting B")):
        env.ctl._on_engine_event("codex", event)
        env.ctl.tick()

    assert [note[1:] for note in env.notes] == [("Codex switch waiting", "Waiting A")]


def test_menu_click_on_the_active_account_is_not_a_failure(env, monkeypatch):  # noqa: F811
    noop = {"switched": False, "reason": "already-active", "message": ""}
    monkeypatch.setattr(env.sw["codex"], "switch_to", lambda _identifier: noop)

    assert env.ctl.switch_to("codex", 1) is True
    assert not any("not switched" in note[1] for note in env.notes)


def test_config_set_reaches_a_running_codex_engine_without_a_restart(env, monkeypatch):  # noqa: F811
    # A restart waits at most 120 s for the running tick, and an at-limit
    # handoff tick can run longer; the new engine then stops for good.
    from tests.test_menubar_controller import FakeEngine

    monkeypatch.setattr(FakeEngine, "apply_gates",
                        lambda self, settings: setattr(self, "settings", settings), raising=False)
    ctl = env.ctl
    ctl._spawn = lambda fn, *a: None
    ctl.set_auto("codex", True)  # Writes settings.json too.
    first = ctl.states["codex"].engine

    ctl.tick()
    assert ctl.states["codex"].engine is first and not first.stopped

    set_setting(env.root, "autoswitch.codexThreshold", "70")  # `ccswap config set`
    ctl.tick()

    assert ctl.states["codex"].engine is first and not first.stopped
    assert first.settings.codex_threshold == 70


def test_plan_label_follows_the_saved_login_not_the_plan_recorded_at_add(accounts):
    """An account upgraded after `codex add` kept its old label (support@ read Free while Pro)."""
    from tests.test_codex import _auth_with_plan

    switcher, _home = accounts
    data = switcher._read_sequence()
    data["accounts"]["1"]["planType"] = "free"
    switcher._write_sequence(data)
    switcher._credential_path("1").write_text(
        json.dumps(_auth_with_plan("one@example.com", "acct-1", "pro")), encoding="utf-8")

    assert switcher._account_plan("1", switcher._read_sequence()["accounts"]["1"], "2") == "pro"
