"""Restart the Codex desktop app around a Codex account switch (macOS).

The desktop app (bundle ID ``com.openai.codex``; shipped as ``Codex.app`` and,
in newer releases, ``ChatGPT.app``) runs a bundled ``codex app-server`` that
holds the login in memory and writes refreshed tokens back to
``$CODEX_HOME/auth.json``. Replacing ``auth.json`` underneath it therefore
does nothing until a restart, and a stale writer could even put the old login
back. The handoff here is:

1. find exactly one running desktop instance of this user, and wait while
   another Codex process outside it shares the same ``CODEX_HOME`` (not at the
   limit: those sessions then keep the old login until restarted);
2. wait while any turn started in this app lifetime is still ``inProgress`` in
   Codex's thread history (or the history was written moments ago, or cannot
   be read) -- idle is never assumed, except at the limit;
3. record the top-level turns still running, ask the app to quit normally
   (Apple Event, like Cmd-Q) and wait for it and every child it had to exit --
   no signals, no kill;
4. switch ``auth.json`` with the regular locked/lineage-checked
   :meth:`CodexAccountSwitcher._switch_auth`;
5. reopen exactly the bundle that was running and confirm the selected login.

With ``codex.resumeAfterRestart`` the threads the usage limit stopped and the
turns the quit interrupted are continued afterwards (:func:`resume_threads`):
one ``continue`` each, queued with the bundled ``codex queue`` and woken by
deep link so the app itself sends it, recorded once queued so it is never
sent twice. The interrupted turns are kept on disk for 6 hours, so a restart
that fails or is cut short leaves them to the next one. A small marker file
records an in-flight handoff (bundle path, slot number and the recorded
thread/turn ids, no secrets) so an interrupted ccswap reopens the app once
instead of leaving it closed.
"""

from __future__ import annotations

import json
import logging
import os
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ccswap import spawn
from ccswap.exceptions import SwitchError
from ccswap.locking import FileLock
from ccswap.settings import atomic_write_json

if TYPE_CHECKING:
    from ccswap.codex import CodexAccountSwitcher

_logger = logging.getLogger("ccswap")  # The logger logging_config gives a file.

BUNDLE_ID = "com.openai.codex"
MARKER_FILENAME = "desktop_handoff.json"
QUIT_TIMEOUT_S = 30.0
LAUNCH_TIMEOUT_S = 30.0
# A turn that started or ended this recently counts as activity even without an
# inProgress row (covers a projection that has not caught up yet).
QUIET_S = 60.0
_POLL_S = 0.5
RESUME_PROMPT = "continue"
RESUME_WINDOW_S = 6 * 3600.0  # Older limit stops are left to the user.
# Threads per restart; each spends the new account's quota. The 2026-12-10
# at-limit handoff cut off 14 turns at once.
RESUME_MAX = 20
RESUME_LEDGER = "resumed_turns.json"
RESUME_PENDING = "interrupted_turns.json"  # Turns a quit cut off, kept until continued.
# Once for all threads, before a turn the quit interrupted gets a continue: the
# relaunched app continues some by itself (active-goal threads 32 s after the
# 2026-12-10 23:33 relaunch; every top-level thread back within 70 s at 21:28).
RESUME_GRACE_S = 75.0
RESUME_WAKE_S = 30.0  # A woken thread started its queued turn within 2 s (2026-12-12).
RESUME_TAKE_S = 20.0  # How long one thread may take to leave the queue.
_LEDGER_KEEP_S = 7 * 86400.0
# Codex holds auth.lock only for a local load-compare-save, never a request.
AUTH_LOCK_S = 5.0


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    uid: int
    started: float
    exe: str


@dataclass(frozen=True)
class DesktopApp:
    pid: int
    started: float
    bundle: str
    # Descendant ``codex`` processes (app-servers): the ones that write auth.json.
    writers: tuple[tuple[int, float], ...] = ()

    @property
    def server(self) -> int | None:
        return self.writers[0][0] if self.writers else None


@dataclass
class DesktopScan:
    apps: list[DesktopApp] = field(default_factory=list)
    others: list[int] = field(default_factory=list)  # outside Codex writers
    issues: list[str] = field(default_factory=list)

    @property
    def app(self) -> DesktopApp | None:
        return self.apps[0] if len(self.apps) == 1 else None

    def problem(self, allow: list[int] | tuple[int, ...] = ()) -> str | None:
        """Why a handoff cannot go ahead; outside writers in ``allow`` are accepted."""
        if self.issues:
            return "; ".join(self.issues)
        if len(self.apps) > 1:
            return f"{len(self.apps)} Codex desktop instances are running"
        others = [pid for pid in self.others if pid not in allow]
        if others:
            pids = ", ".join(map(str, others))
            return (f"another Codex process (PID {pids}) shares this CODEX_HOME; "
                    "quit it first so it cannot write the old login back")
        return None


# ---- process inspection --------------------------------------------------

def _ps() -> list[Proc]:
    out = spawn.run(
        ["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,comm="],
        capture_output=True, text=True, check=True, timeout=10,
        env={**os.environ, "LC_ALL": "C"},
    ).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 8)
        if len(parts) != 9:
            continue
        try:
            # ponytail: local-time lstart is ambiguous in a DST fall-back hour; read
            # p_starttime via sysctl if that ever matters.
            started = time.mktime(time.strptime(" ".join(parts[3:8]), "%a %b %d %H:%M:%S %Y"))
            rows.append(Proc(int(parts[0]), int(parts[1]), int(parts[2]), started, parts[8]))
        except ValueError:
            continue
    return rows


_PLIST_CACHE: dict[str, tuple[str, str]] = {}


def _bundle_info(bundle: str) -> tuple[str, str]:
    """(CFBundleIdentifier, CFBundleExecutable) of an .app, "" when unreadable."""
    if bundle not in _PLIST_CACHE:
        try:
            with open(Path(bundle) / "Contents/Info.plist", "rb") as handle:
                info = plistlib.load(handle)
            _PLIST_CACHE[bundle] = (str(info.get("CFBundleIdentifier", "")),
                                    str(info.get("CFBundleExecutable", "")))
        except (OSError, ValueError, plistlib.InvalidFileException):
            return "", ""
    return _PLIST_CACHE[bundle]


def _desktop_bundle(exe: str) -> str | None:
    """Return the top-level .app path when ``exe`` is the desktop's main binary."""
    head, sep, name = exe.rpartition(".app/Contents/MacOS/")
    if not sep or "/" in name or ".app/" in head or not exe.startswith("/"):
        return None
    bundle = head + ".app"
    return bundle if _bundle_info(bundle) == (BUNDLE_ID, name) else None


def _env_codex_home(pid: int) -> tuple[bool, str | None]:
    """(readable, CODEX_HOME value or None) for one process of this user."""
    from ccswap.process_detection import (
        CTL_KERN, KERN_PROCARGS2, _codex_macos_environment, _codex_macos_sysctl,
    )

    try:
        env, _ = _codex_macos_environment(_codex_macos_sysctl((CTL_KERN, KERN_PROCARGS2, pid)))
    except (OSError, ValueError, RuntimeError):
        return False, None
    for item in env.split(b"\0"):
        if item.startswith(b"CODEX_HOME="):
            return True, os.fsdecode(item[len(b"CODEX_HOME="):])
    return True, None


def _is_codex(proc: Proc) -> bool:
    return Path(proc.exe).name == "codex"


def _same_home(value: str | None, home: Path) -> bool:
    path = Path(os.path.expanduser(value)) if value else Path.home() / ".codex"
    try:
        return path.resolve() == home.resolve()
    except OSError:
        return True  # Unresolvable counts as shared: never assume isolation.


def scan_desktop(home: Path) -> DesktopScan:
    """Find this user's desktop instances and outside Codex writers of ``home``."""
    scan = DesktopScan()
    if sys.platform != "darwin":
        return scan
    try:
        rows = _ps()
    except (OSError, subprocess.SubprocessError) as exc:
        scan.issues.append(f"process list unavailable ({type(exc).__name__})")
        return scan
    uid = os.getuid()
    mine = [p for p in rows if p.uid == uid]
    children: dict[int, list[Proc]] = {}
    for proc in mine:
        children.setdefault(proc.ppid, []).append(proc)
    inside: set[int] = set()
    for proc in mine:
        bundle = _desktop_bundle(proc.exe)
        if bundle is None:
            continue
        stack, tree = [proc.pid], []
        while stack:
            for child in children.get(stack.pop(), []):
                tree.append(child)
                stack.append(child.pid)
        inside.update([proc.pid, *(c.pid for c in tree)])
        app = DesktopApp(proc.pid, proc.started, bundle,
                         tuple((c.pid, c.started) for c in tree if _is_codex(c)))
        scan.apps.append(app)
        readable, value = _env_codex_home(app.server) if app.server else (True, None)
        if not readable or not _same_home(value, home):
            scan.issues.append(f"Codex desktop does not use CODEX_HOME {home}")
    for proc in mine:
        if proc.pid in inside or proc.pid == os.getpid() or not _is_codex(proc):
            continue
        readable, value = _env_codex_home(proc.pid)
        if not readable or _same_home(value, home):
            scan.others.append(proc.pid)
    return scan


def _alive(pairs: list[tuple[int, float]]) -> list[int]:
    try:
        current = {(p.pid, p.started) for p in _ps()}
    except (OSError, subprocess.SubprocessError):
        return [pid for pid, _ in pairs]  # Unknown is alive: never assume an exit.
    return [pid for pid, started in pairs if (pid, started) in current]


def _terminate(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def stop_idle_daemon(home: Path, pids: list[int]) -> bool:
    """Stop Codex's managed app-server daemon when it alone blocks a handoff.

    The daemon (``$CODEX_HOME/packages/app-server-daemon``) runs detached from
    the desktop and outlives it, so every switch used to wait on it forever.
    Only when every outside writer is that daemon and no turn started since it
    did is still running, it is asked to stop with its own
    ``app-server daemon stop``; the pid-update-loop that command leaves behind
    then gets a SIGTERM. Codex starts the daemon again on next use, on the
    new login. Anything else (a CLI run) keeps the handoff waiting.
    """
    root = (home / "packages" / "app-server-daemon").resolve()
    try:
        procs = [p for p in _ps() if p.pid in pids]
    except (OSError, subprocess.SubprocessError):
        return False
    if not procs or len(procs) != len(pids):
        return False
    if not all(Path(p.exe).resolve().is_relative_to(root) for p in procs):
        return False
    if desktop_activity(home, min(p.started for p in procs))[0] != "idle":
        return False
    try:
        spawn.run([procs[0].exe, "app-server", "daemon", "stop"],
                  capture_output=True, text=True, timeout=QUIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    pairs = [(p.pid, p.started) for p in procs]
    for pid in _alive(pairs):
        _terminate(pid)
    deadline = time.monotonic() + QUIT_TIMEOUT_S
    while _alive(pairs):
        if time.monotonic() > deadline:
            return False
        time.sleep(_POLL_S)
    _logger.info("Stopped Codex's idle app-server daemon (PID %s) for an account switch",
                 ", ".join(map(str, pids)))
    return True


@contextmanager
def auth_lock(home: Path) -> Iterator[None]:
    """Hold Codex's own ``$CODEX_HOME/auth.lock`` around an ``auth.json`` switch.

    Codex takes an exclusive flock on that file (created if missing) for every
    token-refresh commit, so holding it keeps a refresh from interleaving with
    ccswap's read-check-write. A lock that stays busy is a warning, not a hang.
    """
    lock = FileLock(home / "auth.lock", timeout=AUTH_LOCK_S)
    try:
        held = lock.acquire()
    except OSError:
        held = False
    if not held:
        _logger.warning("Codex auth.lock in %s stayed busy for %.0fs; switching without it",
                        home, AUTH_LOCK_S)
    try:
        yield
    finally:
        lock.release()


# ---- activity --------------------------------------------------------------

def _latest_db(home: Path, stem: str) -> Path | None:
    """Newest ``<stem>_<N>.sqlite`` in ``home`` (Codex bumps N on migrations)."""
    def version(path: Path) -> int:
        suffix = path.stem.rpartition("_")[2]
        return int(suffix) if suffix.isdecimal() else -1

    dbs = sorted(home.glob(f"{stem}_*.sqlite"), key=version)
    return dbs[-1] if dbs else None


def desktop_activity(home: Path, since: float, now: float | None = None) -> tuple[str, str]:
    """Return ("idle"|"busy"|"unknown", detail) for turns since app start."""
    now = time.time() if now is None else now
    db = _latest_db(home, "thread_history")
    if db is None:
        return "unknown", "Codex thread history not found"
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            count, last = con.execute(
                "SELECT SUM(status = 'inProgress' AND started_at >= ?),"
                " MAX(MAX(COALESCE(started_at, 0)), MAX(COALESCE(completed_at, 0)))"
                " FROM thread_turns",
                (int(since),),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return "unknown", f"Codex thread history unreadable ({exc.__class__.__name__})"
    if count:
        return "busy", f"{count} Codex turn(s) in progress"
    # Turn timestamps, not the file's mtime: the app touches the history
    # database about once a minute even with nothing running.
    if last and now - last < QUIET_S:
        return "busy", f"Codex was active {max(0, int(now - last))}s ago"
    return "idle", ""


# ---- app control -------------------------------------------------------------

def _gone(app: DesktopApp) -> bool:
    return not _alive([(app.pid, app.started)])


def quit_app(app: DesktopApp, timeout: float | None = None) -> str | None:
    """Ask ``app`` to quit normally; None once it and its app-servers exited.

    Other descendants (MCP servers, background jobs) may outlive the app; they
    cannot write ``auth.json``, so they are not waited for.
    """
    timeout = QUIT_TIMEOUT_S if timeout is None else timeout
    try:
        done = spawn.run(
            ["osascript", "-e", "on run argv", "-e", "tell application (item 1 of argv) to quit",
             "-e", "end run", app.bundle],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"quit request failed ({type(exc).__name__})"
    if done.returncode != 0:
        if "-1743" in done.stderr:
            return ("macOS denied permission to control Codex; allow it under System "
                    "Settings > Privacy & Security > Automation")
        return f"quit request failed ({done.stderr.strip()[:120] or done.returncode})"
    tracked = [(app.pid, app.started), *app.writers]
    deadline = time.monotonic() + timeout
    while _alive(tracked):
        if time.monotonic() > deadline:
            return f"Codex desktop did not exit within {timeout:.0f}s (it may be asking to confirm)"
        time.sleep(_POLL_S)
    return None


def launch_app(bundle: str, home: Path, timeout: float | None = None) -> DesktopApp | None:
    """Open ``bundle``; return the instance it started once its app-server runs.

    Only an instance absent before ``open`` counts, so an app someone reopened
    on the old login is never mistaken for the relaunch.
    """
    timeout = LAUNCH_TIMEOUT_S if timeout is None else timeout
    before = {(a.pid, a.started) for a in scan_desktop(home).apps}
    try:
        spawn.run(["open", bundle], capture_output=True, timeout=timeout, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        scan = scan_desktop(home)
        app = next((a for a in scan.apps if a.bundle == bundle
                    and (a.pid, a.started) not in before), None)
        if app is not None and app.server is not None and not scan.issues:
            return app
        time.sleep(_POLL_S)
    return None


# ---- resume ------------------------------------------------------------------

def _query(db: Path, sql: str, args: tuple) -> list[tuple]:
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


# A thread a handoff may continue is a top-level desktop thread: a subagent is
# continued by its parent, and agent-created threads and CLI runs are not the
# desktop's to restart. Looked up by the id thread_turns files its turns under:
# the thread's own, or for rollout-<ts>-<id>_<history>.jsonl (14 live threads)
# <history>, the turns left under <id> being past ones. The app's queue, goals
# and links use <id>. Returns (id, archived, title).
_TOP_LEVEL = r"""
    SELECT id, archived, substr(COALESCE(NULLIF(name, ''), title), 1, 80) FROM threads
    WHERE (id = ?1 AND rollout_path NOT LIKE '%-' || ?1 || '\_%' ESCAPE '\'
           OR rollout_path LIKE '%\_' || ?1 || '.jsonl' ESCAPE '\')
      AND source NOT LIKE '%"subagent"%' AND source NOT IN ('cli', 'exec')
      AND COALESCE(thread_source, '') NOT IN ('agent_created_thread', 'subagent')"""


def inflight_threads(home: Path, since: float, cut_since: float = float("inf")
                     ) -> list[tuple[str, str]]:
    """(thread, turn) running in top-level threads since ``since``, newest first.

    The :func:`desktop_activity` rule, minus a row its thread has since moved
    past (a killed turn stays ``inProgress`` for good), plus the turns marked
    ``interrupted`` from ``cut_since`` on (what a quit begun then cut off).
    """
    history, state = _latest_db(home, "thread_history"), _latest_db(home, "state")
    if history is None or state is None:
        return []
    turns = _query(history, """
        SELECT t.thread_id, t.turn_id FROM thread_turns t
        WHERE t.started_at >= ? AND (t.status = 'inProgress'
                                     OR t.status = 'interrupted' AND t.completed_at >= ?)
          AND NOT EXISTS (SELECT 1 FROM thread_turns n WHERE n.thread_id = t.thread_id
                          AND n.rollout_ordinal > t.rollout_ordinal)
        ORDER BY t.started_at DESC""", (int(since), cut_since))
    return [(thread, turn) for thread, turn in turns if _query(state, _TOP_LEVEL, (thread,))]


def _turn(history: Path, thread: str, turn: str) -> tuple[str | None, bool]:
    """(status of ``turn``, whether its thread has started a later turn)."""
    rows = _query(history, """
        SELECT t.status, EXISTS (SELECT 1 FROM thread_turns n WHERE n.thread_id = t.thread_id
                                 AND n.rollout_ordinal > t.rollout_ordinal)
        FROM thread_turns t WHERE t.thread_id = ? AND t.turn_id = ?""", (thread, turn))
    return (rows[0][0], bool(rows[0][1])) if rows else (None, False)


# A turn a quit cut off, with no later one: marked interrupted, or still
# inProgress because the projection is behind its rollout (2026-12-13: a turn
# aborted in a 1.4 GB rollout still read inProgress 8 s later and got no continue).
_CUT = (("interrupted", False), ("inProgress", False))


def _written_since(state: Path | None, thread: str, since: float) -> bool:
    """Whether the thread's rollout was written after ``since``: another process
    is running its turn. An unreadable rollout counts as not written."""
    try:
        rows = _query(state, "SELECT rollout_path FROM threads WHERE id = ?", (thread,))
        return bool(rows) and os.path.getmtime(rows[0][0]) > since
    except (OSError, TypeError, sqlite3.Error):
        return False


def _read_ledger(path: Path, now: float) -> dict[str, float]:
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ledger = {}
    return {turn: at for turn, at in (ledger.items() if isinstance(ledger, dict) else ())
            if isinstance(at, (int, float)) and now - at < _LEDGER_KEEP_S}


def _resume_plan(home: Path, ledger: dict, inflight: Iterable[tuple[str, str]], now: float
                 ) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Threads a restart continues, and the ones it leaves alone by reason.

    Candidates are threads whose latest turn hit the usage limit, then the
    ``inflight`` (thread, turn) pairs a quit interrupts. A turn already in the
    ledger, an active /goal (the app continues those itself) and anything not
    top-level are skipped silently.
    """
    history, state = _latest_db(home, "thread_history"), _latest_db(home, "state")
    if history is None or state is None:
        return [], {}
    goals = _latest_db(home, "goals")
    try:
        goals = {row[0] for row in _query(
            goals, "SELECT thread_id FROM thread_goals WHERE status = 'active'", ())} if goals else set()
    except sqlite3.Error:
        goals = set()  # Unknown goals cost at most a duplicate continue.
    stops = [(thread, turn, "limit", at) for thread, turn, at in _query(history, """
        SELECT t.thread_id, t.turn_id, t.completed_at FROM thread_turns t
        WHERE t.status = 'failed'
          AND json_extract(t.error_json, '$.codexErrorInfo') = 'usageLimitExceeded'
          AND t.completed_at >= ?
          AND t.rollout_ordinal = (SELECT MAX(rollout_ordinal) FROM thread_turns
                                   WHERE thread_id = t.thread_id)
        ORDER BY t.completed_at DESC""", (int(now - _LEDGER_KEEP_S),))]
    stops += [(thread, turn, "interrupted", now) for thread, turn in inflight]
    plan: list[dict[str, Any]] = []
    left: dict[str, list[str]] = {"archived": [], "stopped over 6 h ago": []}
    seen = set()
    for thread, turn, reason, at in stops:
        row = [] if turn in ledger else _query(state, _TOP_LEVEL, (thread,))
        if not row or row[0][0] in seen or row[0][0] in goals:
            continue
        sid, archived, title = row[0]
        seen.add(sid)
        if archived:
            left["archived"].append(sid)
        elif now - at > RESUME_WINDOW_S:
            left["stopped over 6 h ago"].append(sid)
        else:  # "history": the id thread_turns keeps this turn under.
            plan.append({"id": sid, "turn": turn, "title": title, "reason": reason,
                         "history": thread})
    left[f"over the {RESUME_MAX}-thread cap"] = [p["id"] for p in plan[RESUME_MAX:]]
    return plan[:RESUME_MAX], {why: ids for why, ids in left.items() if ids}


def _pending(switcher: CodexAccountSwitcher, now: float) -> list[list]:
    """[thread, turn, at] a quit cut off in the last RESUME_WINDOW_S and still
    stopped there (a thread continued since, by hand or by the app, drops out)."""
    history = _latest_db(switcher.codex_home, "thread_history")
    try:
        rows = json.loads((switcher.provider_dir / RESUME_PENDING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if history is None or not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, list) and len(r) == 3
            and isinstance(r[2], (int, float)) and now - r[2] < RESUME_WINDOW_S
            and _turn(history, str(r[0]), str(r[1])) in _CUT]


def _remember_cut(switcher: CodexAccountSwitcher, app: DesktopApp,
                  inflight: list[tuple[str, str]], quit_at: float) -> list[tuple[str, str]]:
    """``inflight`` plus what the quit marked interrupted (a turn can start after
    ``inflight`` was read), kept on disk until a restart continues it: a handoff
    that fails, or never gets to :func:`resume_threads`, leaves it to the next."""
    with suppress(sqlite3.Error):
        inflight = list(dict.fromkeys([*map(tuple, inflight), *inflight_threads(
            switcher.codex_home, app.started, int(quit_at))]))
    try:
        now = time.time()
        rows = _pending(switcher, now)
        rows += [[*pair, now] for pair in inflight if [*pair] not in [r[:2] for r in rows]]
        atomic_write_json(switcher.provider_dir / RESUME_PENDING, rows)
    except (OSError, sqlite3.Error):
        _logger.warning("could not record the Codex turns the restart cut off", exc_info=True)
    return inflight


def _bundled_cli(bundle: str) -> str | None:
    """The desktop's own CLI (same version as the app-server), else PATH codex."""
    cli = Path(bundle) / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    return str(cli) if cli.is_file() else shutil.which("codex")


def _queued(home: Path, thread: str) -> bool:
    db = _latest_db(home, "queue")
    try:
        return db is not None and bool(_query(
            db, "SELECT 1 FROM queued_items WHERE thread_id = ? LIMIT 1", (thread,)))
    except sqlite3.Error:
        return False


def _wait(done, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        time.sleep(_POLL_S)


def _open_link(url: str) -> None:
    try:
        spawn.run(["open", "-g", url], capture_output=True, timeout=LAUNCH_TIMEOUT_S, check=True)
    except (OSError, subprocess.SubprocessError):
        _logger.warning("could not open %s", url)


def resume_threads(switcher: CodexAccountSwitcher, bundle: str,
                   inflight: Iterable[tuple[str, str]] = ()) -> list[dict[str, Any]]:
    """Continue limit-stopped threads and the ``inflight`` turns a quit interrupted.

    ``continue`` goes into the app's own message queue (``codex queue``) and a
    background ``codex://threads/wake/<id>`` link has the app send it, so the
    turn runs, with the thread's own model, visibly and controllably in the
    desktop (a separate ``codex exec`` would lock the thread). Returns one entry
    per thread: id, turn, title, reason (limit|interrupted) and status
    (delivered: a new turn started | pending: queued, not started yet | failed:
    not queued, so the next restart tries again).
    """
    home = switcher.codex_home
    ledger_path = switcher.provider_dir / RESUME_LEDGER
    now = time.time()
    ledger = _read_ledger(ledger_path, now)
    plan, left = _resume_plan(
        home, ledger, [*inflight, *(r[:2] for r in _pending(switcher, now))], now)
    if left:
        _logger.warning("Codex resume leaves threads alone: %s", "; ".join(
            f"{len(ids)} {why} ({', '.join(ids)})" for why, ids in left.items()))
    history = _latest_db(home, "thread_history")

    def moved_on(p: dict) -> bool:  # A read error only cuts a wait short; the links still go.
        try:
            return _turn(history, p["history"], p["turn"])[1]
        except sqlite3.Error:
            return False

    # Only a turn the quit really cut off, not one that finished just before it.
    plan = [p for p in plan if p["reason"] == "limit"
            or _turn(history, p["history"], p["turn"]) in _CUT]
    cut = [p for p in plan if p["reason"] == "interrupted"]
    if cut:
        _wait(lambda: all(map(moved_on, cut)), RESUME_GRACE_S)
        state = _latest_db(home, "state")
        # Still inProgress with its rollout growing: a Codex CLI is running it.
        plan = [p for p in plan if not moved_on(p) and not (
            p["reason"] == "interrupted"
            and _turn(history, p["history"], p["turn"])[0] == "inProgress"
            and _written_since(state, p["id"], now))]
    cli = _bundled_cli(bundle)
    env = {**os.environ, "CODEX_HOME": str(home)}
    for p in plan:
        p["status"] = "failed"
        try:
            if cli is None:
                raise FileNotFoundError("codex")
            spawn.run([cli, "queue", "--thread", p["id"], "--message", RESUME_PROMPT],
                      env=env, stdin=subprocess.DEVNULL, capture_output=True,
                      timeout=LAUNCH_TIMEOUT_S, check=True)
        except (OSError, subprocess.SubprocessError):
            continue
        p["status"] = "pending"
        ledger[p["turn"]] = now
        atomic_write_json(ledger_path, ledger)  # Only once queued: a failure is retried.
    queued = [p for p in plan if p["status"] == "pending"]
    for p in queued:  # Wakes are kept in a set in the app, so all go at once.
        _open_link(f"codex://threads/wake/{p['id']}")
    _wait(lambda: all(map(moved_on, queued)), RESUME_WAKE_S)
    # ponytail: up to RESUME_TAKE_S per thread when the app takes nothing; bound
    # the whole loop if that ever shows up.
    for p in queued:
        if not moved_on(p):
            # The thread link (proven live) has one pending slot in the app, so
            # one at a time, each given time to leave the queue.
            _open_link(f"codex://threads/{p['id']}")
            _wait(lambda: not _queued(home, p["id"]), RESUME_TAKE_S)  # noqa: B023
        if moved_on(p):
            p["status"] = "delivered"
    for p in plan:
        # A pending continue stays in the app's queue and runs once the thread idles.
        waits = p["status"] == "pending"
        _logger.log(logging.WARNING if waits else logging.INFO,
                    "Codex resume: %s %s thread %s %r%s", p["status"], p["reason"], p["id"],
                    p["title"], " (a queued continue waits in it)" if waits else "")
    if not plan:
        _logger.info("Codex resume: no stopped thread to continue")
    return plan


# ---- handoff marker ---------------------------------------------------------

# Phases in which ccswap had confirmed the app closed; only these are recovered.
_CLOSED_PHASES = ("closed", "switching", "launching")
MARKER_MAX_AGE_S = 3600.0


def _marker_path(switcher: CodexAccountSwitcher) -> Path:
    return switcher.provider_dir / MARKER_FILENAME


def _write_marker(switcher: CodexAccountSwitcher, **fields: Any) -> None:
    switcher._setup_directories()
    atomic_write_json(_marker_path(switcher), {
        "schemaVersion": 1, "pid": os.getpid(), "startedAt": time.time(), **fields})


def _clear_marker(switcher: CodexAccountSwitcher) -> None:
    _marker_path(switcher).unlink(missing_ok=True)


def pending_handoff(switcher: CodexAccountSwitcher) -> dict | None:
    try:
        data = json.loads(_marker_path(switcher).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def recover(switcher: CodexAccountSwitcher) -> str | None:
    """Reopen the desktop once after an interrupted handoff; caller holds the lock."""
    marker = pending_handoff(switcher)
    if marker is None:
        return None
    _clear_marker(switcher)  # One attempt only: never a restart loop.
    bundle, started = marker.get("bundle"), marker.get("startedAt")
    # Holding the lock proves the marker's writer died mid-handoff. A stale
    # marker, or one from before the app was confirmed closed, reopens nothing.
    if (marker.get("phase") not in _CLOSED_PHASES or not isinstance(bundle, str)
            or not isinstance(started, (int, float))
            or time.time() - started > MARKER_MAX_AGE_S
            or _bundle_info(bundle)[0] != BUNDLE_ID
            or scan_desktop(switcher.codex_home).apps):
        return None
    relaunched = launch_app(bundle, switcher.codex_home)
    # Before the login moved a continue only fails on the spent login again; the
    # cut-off turns stay on disk for the switch that follows (_remember_cut).
    if (relaunched is not None and switcher.resume_after_restart
            and switcher.current_account_number() == str(marker.get("to"))):
        inflight = [tuple(pair) for pair in marker.get("inflight") or ()
                    if isinstance(pair, list) and len(pair) == 2
                    and all(isinstance(part, str) for part in pair)]
        try:
            resume_threads(switcher, bundle, inflight)
        except (OSError, sqlite3.Error):
            _logger.warning("resuming Codex threads after an interrupted switch failed",
                            exc_info=True)
    return f"Reopened Codex desktop after an interrupted switch ({bundle})"


def recover_pending(switcher: CodexAccountSwitcher) -> str | None:
    """Run :func:`recover` unless a handoff currently owns the lock."""
    if pending_handoff(switcher) is None:
        return None
    lock = FileLock(switcher.backup_dir / ".codex_desktop.lock", timeout=0)
    if not lock.acquire():
        return None
    try:
        return recover(switcher)
    finally:
        lock.release()


# ---- orchestration -----------------------------------------------------------

def _stay(switcher: CodexAccountSwitcher, reason: str, message: str,
          json_output: bool) -> dict[str, Any]:
    if not json_output:
        print(message)
    current = switcher.current_account_number()
    ref = {"number": int(current) if current else None, "email": ""}
    return {"switched": False, "from": ref, "to": dict(ref), "reason": reason,
            "message": message, "desktop": {"state": reason, "message": message}}


def _plan_now(switcher: CodexAccountSwitcher, app: DesktopApp) -> tuple[int, list[dict]]:
    """(top-level turns a handoff now cuts off, threads it continues afterwards)."""
    home, now = switcher.codex_home, time.time()
    try:
        inflight = inflight_threads(home, app.started)
        return len(inflight), _resume_plan(
            home, _read_ledger(switcher.provider_dir / RESUME_LEDGER, now),
            [*inflight, *(r[:2] for r in _pending(switcher, now))], now)[0]
    except sqlite3.Error:
        return 0, []


def _busy(switcher: CodexAccountSwitcher, number: str, app: DesktopApp, why: str,
          json_output: bool) -> dict[str, Any]:
    """desktop-busy, saying what ``codex switch N --now`` would do instead of waiting."""
    cut, plan = _plan_now(switcher, app)
    then = (f"continues {len(plan)} stopped thread(s) afterwards"
            if switcher.resume_after_restart else
            "continues none of them (codex.resumeAfterRestart is off)")
    return _stay(switcher, "desktop-busy",
                 f"Waiting for {why}; account unchanged. 'ccswap codex switch {number} --now' "
                 f"switches now: it interrupts {cut} running thread(s) and {then}.", json_output)


def status(switcher: CodexAccountSwitcher) -> dict[str, Any]:
    """Read-only report for ``ccswap codex desktop`` and the menu bar."""
    scan = scan_desktop(switcher.codex_home)
    app = scan.app
    activity = desktop_activity(switcher.codex_home, app.started) if app else ("", "")
    resumable = [{key: p[key] for key in ("id", "title", "reason")}
                 for p in _plan_now(switcher, app)[1]] if app else []
    return {
        "restartDesktop": switcher.restart_desktop,
        "running": bool(scan.apps),
        "bundle": app.bundle if app else None,
        "pid": app.pid if app else None,
        "activity": activity[0] or None,
        "detail": activity[1] or None,
        "blocked": scan.problem() if scan.apps or scan.issues else None,
        "otherCodexPids": scan.others,
        "pendingHandoff": pending_handoff(switcher),
        "resumeAfterRestart": switcher.resume_after_restart,
        # What a handoff now would continue: turns it would cut off, limit stops.
        "resumable": resumable,
    }


def plan(switcher: CodexAccountSwitcher, urgent: bool = False) -> str:
    """Describe, without side effects, what a switch would do to the desktop."""
    report = status(switcher)
    blocked = report["blocked"]
    if urgent and report["bundle"]:  # At the limit Codex CLI sessions do not hold it.
        blocked = scan_desktop(switcher.codex_home).problem(report["otherCodexPids"])
    if blocked:
        return f"would refuse the desktop handoff: {blocked}"
    if not report["running"]:
        return "Codex desktop is not running; it will not be opened"
    if report["activity"] != "idle" and not urgent:
        return f"would wait for Codex desktop to go idle ({report['detail']})"
    return f"would quit and reopen Codex desktop ({report['bundle']})"


def switch_with_desktop(
    switcher: CodexAccountSwitcher, identifier: str, json_output: bool = False,
    urgent: bool = False,
) -> dict[str, Any]:
    """Switch ``auth.json`` and restart a running, idle Codex desktop around it.

    ``urgent`` (the active login is at its limit) skips the idle wait and the
    wait for Codex CLI sessions sharing ``CODEX_HOME``: every turn is already
    failing, and the restart resumes the stopped ones."""
    from ccswap.codex import _codex_restart_hint

    lock = FileLock(switcher.backup_dir / ".codex_desktop.lock", timeout=1.0)
    if not lock.acquire():
        return _stay(switcher, "desktop-switch-in-progress",
                     "Another Codex desktop switch is in progress.", json_output)
    try:
        recovered = recover(switcher)
        data = switcher._read_sequence()
        number = switcher._resolve(identifier, data)
        if switcher.current_account_number() == number:
            return switcher._switch_auth(identifier, json_output=json_output)
        scan = scan_desktop(switcher.codex_home)
        if scan.issues:
            raise SwitchError(f"Codex desktop handoff refused: {scan.problem()}; account unchanged")
        if not scan.apps:
            result = switcher._switch_auth(identifier, json_output=json_output)
            result["desktop"] = {"state": "not-running", "message": _codex_restart_hint()}
            return result
        if (len(scan.apps) == 1 and scan.others
                and stop_idle_daemon(switcher.codex_home, scan.others)):
            scan = scan_desktop(switcher.codex_home)
        # At the limit every turn already fails, so open Codex CLI sessions (an
        # idle TUI can stay open for days) no longer hold the switch; they keep
        # the old login until restarted, and Codex's guarded refresh refuses to
        # write it back over the new one.
        shared = list(scan.others) if urgent and len(scan.apps) == 1 else []
        if len(scan.apps) == 1 and scan.others and not shared:
            # A CLI run (or a thread we resumed) is transient: wait, not an error.
            return _busy(switcher, number, scan.app, scan.problem(), json_output)
        problem = scan.problem(shared)
        if problem:
            raise SwitchError(f"Codex desktop handoff refused: {problem}; account unchanged")
        app = scan.app
        state, detail = desktop_activity(switcher.codex_home, app.started)
        if state != "idle" and not urgent:
            return _busy(switcher, number, app, f"Codex desktop to go idle ({detail})",
                         json_output)
        # Everything _switch_auth could refuse, checked before costing a restart.
        switcher._switch_preflight(identifier)

        # Recorded before the quit, completed after it and kept on disk, so the
        # turns it cuts off are continued after this restart or a later one.
        try:
            inflight = inflight_threads(switcher.codex_home, app.started)
        except sqlite3.Error:
            inflight = []
        handoff = {"bundle": app.bundle, "to": int(number), "inflight": inflight}
        _logger.info("Codex desktop handoff to Account %s: quitting %s (%s; %d top-level "
                     "turn(s) running)", number, app.bundle, detail or state, len(inflight))
        quit_at = time.time()
        failure = quit_app(app)
        if failure is None:
            handoff["inflight"] = inflight = _remember_cut(switcher, app, inflight, quit_at)
            try:
                _write_marker(switcher, phase="closed", **handoff)
            except OSError as exc:
                failure = f"could not record the handoff ({exc.__class__.__name__})"
        if failure is None:
            after = scan_desktop(switcher.codex_home)  # Immediately before the write.
            if urgent:  # A Codex CLI started during the quit keeps the old login too.
                shared = sorted({*shared, *after.others})
            failure = ("Codex desktop reopened during the switch" if after.apps
                       else after.problem(shared))
        if failure:
            _clear_marker(switcher)
            if _gone(app) and not scan_desktop(switcher.codex_home).apps:
                launch_app(app.bundle, switcher.codex_home)  # Unchanged login.
            raise SwitchError(f"Codex desktop handoff stopped: {failure}; account unchanged")

        try:
            _write_marker(switcher, phase="switching", **handoff)
            result = switcher._switch_auth(identifier, json_output=True)
        except Exception:
            launch_app(app.bundle, switcher.codex_home)  # Back on the unchanged login.
            _clear_marker(switcher)
            raise
        try:
            _write_marker(switcher, phase="launching", **handoff)
        except OSError:
            pass  # The switch is done; a missing marker only skips crash recovery.
        relaunched = launch_app(app.bundle, switcher.codex_home)
        _clear_marker(switcher)
        active = switcher.current_account_number()
        running = scan_desktop(switcher.codex_home).apps
        if active != number:
            message = (f"Codex login is Account {active}, not {number}, after the restart; "
                       "check 'ccswap codex status'")
            state = "verify-failed"
        elif relaunched is not None and len(running) > 1:
            message = ("A Codex desktop instance from before the switch is still running on "
                       "the old login; quit Codex and open it again.")
            state = "verify-failed"
        elif relaunched is None:
            message = (f"Switched, but Codex desktop did not reopen; open {app.bundle} manually."
                       if not running else
                       "Switched, but a Codex desktop instance opened before the switch "
                       "finished may hold the old login; quit Codex and open it again.")
            state = "relaunch-failed"
        else:
            message = f"Codex desktop restarted on Account {number}."
            state = "restarted"
        report: list[dict[str, Any]] = []
        if state == "restarted" and switcher.resume_after_restart:
            try:
                report = resume_threads(switcher, app.bundle, inflight)
            except (OSError, sqlite3.Error):
                _logger.warning("resuming stopped Codex threads failed", exc_info=True)
        resumed = [p["id"] for p in report if p["status"] != "failed"]
        if resumed:
            pending = sum(p["status"] == "pending" for p in report)
            message += (f" Continuing {len(resumed)} stopped thread(s) in Codex desktop"
                        + (f", {pending} not confirmed." if pending else "."))
        if len(report) > len(resumed):
            message += (f" Could not queue a continue for {len(report) - len(resumed)} "
                        "thread(s); the next restart tries again.")
        if shared:
            message += (f" Codex CLI sessions (PID {', '.join(map(str, shared))}) keep the "
                        "old login until restarted.")
            _logger.warning("Codex switch went ahead past Codex CLI sessions sharing "
                            "CODEX_HOME (PID %s)", ", ".join(map(str, shared)))
        if report:
            result["resumed"] = report
        result["desktop"] = {"state": state, "message": message, "bundle": app.bundle,
                             **({"recovered": recovered} if recovered else {}),
                             **({"otherCodexPids": shared} if shared else {}),
                             **({"resumed": resumed} if resumed else {})}
        if not json_output:
            print(f"Switched to Codex Account {number}: {result['to']['email']}")
            print(message)
            for p in report:
                print(f"  {p['status']}: {p['title']} ({p['reason']}, {p['id']})")
        return result
    finally:
        lock.release()
