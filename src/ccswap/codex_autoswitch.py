"""Quota-based switching for file-backed Codex accounts.

Codex has a separate credential store and does not share Claude Code's
credential-lock/token-refresh protocol, so it deliberately uses a compact
engine rather than ``AutoSwitchEngine``. It changes ``$CODEX_HOME/auth.json``
for the *next* Codex launch; an already running Codex session must be restarted
to pick up the selected account.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from ccswap import oauth
from ccswap.autoswitch import (
    AllExhaustedEvent,
    AutoSwitchEvent,
    ErrorEvent,
    NoSwitchEvent,
    PollEvent,
    QuotaDisplay,
    SwitchEvent,
    TickOutcome,
    WarmupEvent,
    binding_pct,
    hold_engine_lock,
)
from ccswap.codex import CodexAccountSwitcher, _codex_restart_hint
from ccswap.locking import FileLock
from ccswap.notify import EventNotifier
from ccswap.poll_policy import parse_reset_ts
from ccswap.settings import AutoSwitchSettings, atomic_write_json, gate_thresholds

_logger = logging.getLogger("ccswap")

STATE_FILENAME = "codex_autoswitch_state.json"
STATE_SCHEMA_VERSION = 1
# After a failed desktop handoff, wait this long before quitting Codex again.
DESKTOP_BACKOFF_S = 600.0
# How long a proactive switch waits for the Codex desktop to go idle (and for
# Codex CLI sessions to close) before it restarts the app anyway: with turns
# always running it otherwise waits until the login is spent (2026-12-14, from
# 96%), and the restart continues what it cuts off.
HOLD_MAX_S = 300.0


@dataclass(frozen=True)
class CodexCreditsSpentEvent(AutoSwitchEvent):
    """A Codex account's paid credit balance went down: Codex is drawing
    credits instead of plan quota.

    Sent on every tick that sees a drop; notify repeats it at most hourly
    per account.
    """

    kind: ClassVar[str] = "codex-credits-spent"
    account: dict  # account_ref shape
    previous: float
    balance: float

    @property
    def dedup_key(self) -> str | None:
        return f"{self.account.get('number')}|{self.account.get('email')}"

    def _fields(self) -> dict:
        return {"account": self.account, "previous": self.previous, "balance": self.balance}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return (
            f"Account-{self.account.get('number')} ({self.account.get('email')}): "
            f"Codex spent {self.previous - self.balance:,.2f} credits "
            f"({self.previous:,.2f} -> {self.balance:,.2f} left)"
        )


def _credit_balance(usage: dict | None) -> float | None:
    credits = usage.get("credits") if isinstance(usage, dict) else None
    balance = credits.get("balance") if isinstance(credits, dict) else None
    if isinstance(balance, bool) or not isinstance(balance, (int, float)):
        return None
    return float(balance)


def _ref(number: str, email: str) -> dict:
    return {"number": int(number), "email": email}


def _codex_gates(settings: AutoSwitchSettings, provider: str = "codex") -> dict[str, float]:
    # Claude's 7d gate maps to Codex Weekly; model gates do not apply to Codex.
    gates = {
        ("weekly" if label == "7d" else label): pct
        for label, pct in gate_thresholds(settings).overrides.items()
        if label in ("5h", "7d")
    }
    if provider == "codex" and settings.codex_threshold is not None:
        gates["weekly"] = float(settings.codex_threshold)
    return gates


def _weekly_reset(usage: dict | None, now: float) -> float | None:
    for label, _, resets_at in oauth.relevant_windows(usage):
        if label == "Weekly":
            ts = parse_reset_ts(resets_at)
            return ts if ts is not None and ts > now else None
    return None


class CodexAutoSwitchEngine:
    """Switch saved Codex accounts once their binding quota reaches a limit.

    The quota reading goes through ``_binding_pct``, ``_weekly_reset`` and
    ``_gate_windows`` so another file-backed provider (Antigravity) can reuse
    the same decision rules with its own windows.
    """

    STATE_FILENAME = STATE_FILENAME
    PROVIDER = "codex"  # names the provider in notify.command's message
    NO_ACCOUNT_DETAIL = "log in and run 'ccswap codex add' first"

    def __init__(
        self,
        switcher: CodexAccountSwitcher,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.switcher = switcher
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self._notifier = EventNotifier.for_engine(self._settings_root(), self.PROVIDER, dry_run)
        self.state_path = state_path or (switcher.backup_dir / self.STATE_FILENAME)
        self.clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._warmup = None
        self._last_hold = ""
        self._hold = (0.0, 0.0)  # (start, latest) of the current desktop-busy stretch.

    @property
    def _restart_desktop(self) -> bool:
        return getattr(self.switcher, "restart_desktop", False)

    def _settings_root(self) -> Path:
        """The folder that holds settings.json."""
        return self.switcher.backup_dir

    def _state_lock(self) -> FileLock:
        return FileLock(
            self.state_path.parent / f".{Path(self.STATE_FILENAME).stem}.lock"
        )

    def _read_state(self) -> dict:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _in_cooldown(self, state: dict) -> bool:
        last = state.get("lastSwitchAt")
        return isinstance(last, (int, float)) and (
            self.clock() - last < self.settings.cooldown_seconds
        )

    def _emit(self, event: AutoSwitchEvent) -> None:
        self.on_event(event)
        if self._notifier is not None:
            self._notifier.handle(event)

    def _observe_snapshot(self, snapshot) -> None:
        """Look at every account polled this tick, before any switch decision.

        Runs even when no managed login is active. For Codex: alert when an
        account's paid credit balance drops (see :meth:`_watch_credits`).
        """
        if self.PROVIDER == "codex":
            self._watch_credits(snapshot)

    def _watch_credits(self, snapshot) -> None:
        """Compare each account's credit balance with the last one seen.

        The baseline lives in the state file, so a restart neither forgets a
        drop nor re-alerts an old one. A drop alerts and moves the baseline
        down; a rise (a top-up) moves it up silently; no reading keeps it.
        It is keyed by slot, email and workspace, so a slot reused for
        another login or workspace starts fresh. A dry run reports drops but never moves the baseline,
        so the real engine still sees them.
        """
        balances = {
            f"{account.number}|{account.email}|{account.org_uuid}": (
                str(account.number), account.email, balance)
            for account in snapshot.accounts
            if (balance := _credit_balance(account.usage.last_good)) is not None
        }
        if not balances:
            return
        spent: list[CodexCreditsSpentEvent] = []
        with self._state_lock():
            state = self._read_state()
            seen = state.get("creditBalances")
            seen = dict(seen) if isinstance(seen, dict) else {}
            for key, (number, email, balance) in balances.items():
                previous = seen.get(key)
                if (isinstance(previous, (int, float)) and not isinstance(previous, bool)
                        and balance < previous):
                    spent.append(CodexCreditsSpentEvent(
                        account=_ref(number, email), previous=float(previous), balance=balance,
                    ))
                seen[key] = balance
            if not self.dry_run and seen != state.get("creditBalances"):
                state["schemaVersion"] = STATE_SCHEMA_VERSION
                state["creditBalances"] = seen
                atomic_write_json(self.state_path, state)
        for event in spent:
            self._emit(event)

    def _decision_usage(self, account) -> dict | None:
        return account.usage.last_good if account.usage.sentinel is None else None

    def _binding_pct(
        self, usage: dict | None, now: float, gates: dict[str, float] | None = None
    ) -> float | None:
        del now
        if gates is None:
            return binding_pct(usage)
        return binding_pct(
            usage, gate_thresholds=gates, default_threshold=self.settings.threshold
        )

    def _weekly_reset(self, usage: dict | None, now: float) -> float | None:
        return _weekly_reset(usage, now)

    def _gate_windows(
        self, usage: dict | None, now: float
    ) -> list[tuple[str, float, str | None]]:
        del now
        return oauth.relevant_windows(usage)

    def _earliest_recovery(self, readings: list[dict | None], now: float) -> str | None:
        """When the first exhausted account is usable again, as ISO UTC.

        An account is usable once the last of its windows at 100% resets. An
        exhausted window with no future reset time makes the answer unknown.
        """
        earliest: float | None = None
        for usage in readings:
            blocked = [parse_reset_ts(resets_at)
                       for _, pct, resets_at in self._gate_windows(usage, now) if pct >= 100.0]
            if not blocked:
                continue
            if any(ts is None or ts <= now for ts in blocked):
                return None
            usable_at = max(blocked)
            earliest = usable_at if earliest is None else min(earliest, usable_at)
        if earliest is None:
            return None
        return datetime.fromtimestamp(earliest, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    def _restart_hint(self) -> str:
        return _codex_restart_hint()

    def _poll_windows(self, usage: dict | None, now: float) -> dict[str, float]:
        del usage, now
        return {}

    def tick(self) -> TickOutcome:
        """Fetch usage, choose the best eligible account, and switch if needed."""
        try:
            outcome = self._tick()
            self._warm()
            return outcome
        except Exception as exc:
            self._emit(ErrorEvent(message=f"{type(exc).__name__}: {exc}"))
            return TickOutcome.ERROR

    def _warm(self) -> None:
        # Codex only: subclasses such as Antigravity read other credentials.
        if (self.PROVIDER != "codex" or not self.settings.codex_warmup
                or self._stop.is_set()):
            return
        from ccswap.codex_warmup import CodexWarmupEngine

        if self._warmup is None:
            self._warmup = CodexWarmupEngine(
                self.switcher, self.clock,
                lambda message: self._emit(WarmupEvent(message=message)),
                lambda: self.settings.codex_warmup and not self._stop.is_set(),
            )
        try:
            self._warmup.tick(dry_run=self.dry_run)
        except Exception:
            self._emit(WarmupEvent(message="Warmup unavailable; switching continues"))

    def _tick(self) -> TickOutcome:
        if self._restart_desktop and not self.dry_run:
            from ccswap.codex_desktop import recover_pending

            if recovered := recover_pending(self.switcher):
                self._emit(NoSwitchEvent(reason="desktop-recovered", detail=recovered))
        snapshot = self.switcher.accounts_snapshot(fetch=None)
        self._observe_snapshot(snapshot)
        accounts = {account.number: account for account in snapshot.accounts}
        current = snapshot.active_number
        now = self.clock()
        if current is None or current not in accounts:
            self._emit(PollEvent(active=None, headroom={}, threshold=self.settings.threshold))
            self._emit(
                NoSwitchEvent(
                    reason="no-active-account",
                    detail=self.NO_ACCOUNT_DETAIL,
                )
            )
            return TickOutcome.NO_ACTION

        usage = {
            number: self._decision_usage(account)
            for number, account in accounts.items()
        }
        headroom = {
            number: (100.0 - pct)
            if (pct := self._binding_pct(value, now)) is not None
            else None
            for number, value in usage.items()
        }
        active = accounts[current]
        self._emit(
            PollEvent(
                active=_ref(current, active.email),
                headroom=headroom,
                threshold=self.settings.threshold,
                fetch_errors={
                    number: account.usage.last_error
                    for number, account in accounts.items()
                    if usage[number] is None and account.usage.last_error
                },
                windows={
                    number: windows
                    for number, value in usage.items()
                    if (windows := self._poll_windows(value, now))
                },
            )
        )

        if active.kind == "api_key":
            self._emit(
                NoSwitchEvent(
                    reason="active-api-key",
                    detail="API-key accounts have no subscription quota to watch",
                )
            )
            return TickOutcome.NO_ACTION

        active_headroom = headroom[current]
        if active_headroom is None:
            self._emit(
                NoSwitchEvent(
                    reason="active-usage-unknown",
                    detail="will not switch without a reliable active quota reading",
                )
            )
            return TickOutcome.NO_ACTION
        overrides = _codex_gates(self.settings, self.PROVIDER)
        policy = {
            number: self._binding_pct(value, now, overrides)
            for number, value in usage.items()
        }
        active_pct = policy[current]
        below_threshold = active_pct < self.settings.threshold
        resets = {
            number: self._weekly_reset(value, now) for number, value in usage.items()
        }
        active_reset = resets[current]

        # The active account differs from where the engine last landed: the user
        # switched by hand. Keep that choice past the threshold, not at the limit
        # where it only fails turns; adopt it once usable so a limit still moves on.
        landed_on = self._read_state().get("lastSwitchTo")
        if landed_on is not None and str(landed_on) != str(current):
            if not below_threshold and active_headroom > 0:
                self._emit(NoSwitchEvent(
                    reason="manual-switch",
                    detail=f"keeping account {current}, chosen by hand",
                ))
                return TickOutcome.NO_ACTION
            if not self.dry_run:
                with self._state_lock():
                    state = self._read_state()
                    state["lastSwitchTo"] = current
                    atomic_write_json(self.state_path, state)

        if below_threshold:
            if self.settings.strategy != "consume-first" or active_reset is None:
                return self._below_threshold(usage[current], active_headroom, overrides, now)
            # Burn the soonest-expiring weekly quota first. Only a strictly sooner
            # reset moves, so consume-first cannot ping-pong between accounts.
            trigger = "consume-first"
        else:
            trigger = "at-limit" if active_headroom <= 0 else "proactive"

        state = self._read_state()
        if trigger in ("proactive", "consume-first") and self._in_cooldown(state):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        candidates = [
            account
            for number, account in accounts.items()
            if number != current
            and account.switchable
            and account.kind == "oauth"
            and not account.disabled
        ]
        if not candidates:
            if below_threshold:
                return self._below_threshold(usage[current], active_headroom, overrides, now)
            self._emit(NoSwitchEvent(reason="no-candidates"))
            return TickOutcome.BLOCKED

        qualifying: list[tuple[float, str]] = []
        hysteresis_bar = self.settings.threshold - self.settings.hysteresis_pct
        for account in candidates:
            candidate_headroom = headroom[account.number]
            if candidate_headroom is None or candidate_headroom <= 0:
                continue
            candidate_pct = policy[account.number]
            # With the desktop handoff on, a restart onto an account that is
            # itself past the gate buys almost nothing and costs the desktop
            # its running turns.
            if (trigger == "at-limit" and self._restart_desktop
                    and candidate_pct >= self.settings.threshold):
                continue
            if trigger == "proactive" and (
                candidate_pct > hysteresis_bar
                or candidate_pct >= active_pct
            ):
                continue
            if trigger == "consume-first":
                if account.standby:
                    continue  # a reserve is never a below-the-line nudge target
                reset = resets[account.number]
                if (
                    candidate_pct >= self.settings.threshold
                    or reset is None
                    or reset >= active_reset
                ):
                    continue
            qualifying.append((100.0 - candidate_pct, account.number))
        qualifying.sort(reverse=True)
        if self.settings.strategy == "consume-first":
            qualifying.sort(
                key=lambda item: resets[item[1]] or float("inf")
            )

        # Any regular account with room outranks every standby one; stable, so
        # without standby accounts the order above is untouched.
        qualifying.sort(key=lambda item: accounts[item[1]].standby)

        if not qualifying:
            if below_threshold:
                return self._below_threshold(usage[current], active_headroom, overrides, now)
            if all(
                candidate_headroom is not None and candidate_headroom <= 0
                for candidate_headroom in (headroom[account.number] for account in candidates)
            ):
                self._emit(AllExhaustedEvent(earliest_reset_at=self._earliest_recovery(
                    [usage[current], *(usage[account.number] for account in candidates)], now,
                )))
            else:
                self._emit(NoSwitchEvent(reason="no-qualifying-candidate"))
            return TickOutcome.BLOCKED

        target = accounts[qualifying[0][1]]
        return self._perform(current, active.email, target.number, target.email, trigger)

    def _below_threshold(
        self,
        usage: dict,
        active_headroom: float,
        overrides: dict[str, float],
        now: float,
    ) -> TickOutcome:
        label, pct, threshold = "", 100.0 - active_headroom, self.settings.threshold
        if overrides:
            label, pct, _ = min(
                self._gate_windows(usage, now),
                key=lambda w: (
                    overrides.get(w[0].lower(), self.settings.threshold) - w[1], -w[1]
                ),
            )
            threshold = overrides.get(label.lower(), self.settings.threshold)
        self._emit(NoSwitchEvent.below_threshold(label, pct, threshold, number_format=".0f"))
        return TickOutcome.NO_ACTION

    def _perform(
        self,
        current: str,
        current_email: str,
        target: str,
        target_email: str,
        trigger: str,
    ) -> TickOutcome:
        if self.dry_run:
            if self._restart_desktop:
                from ccswap.codex_desktop import plan

                warning = plan(self.switcher, urgent=trigger == "at-limit")
            else:
                warning = self._restart_hint()
            self._emit(
                SwitchEvent(
                    trigger=trigger,
                    from_ref=_ref(current, current_email),
                    to_ref=_ref(target, target_email),
                    warnings=[warning],
                    dry_run=True,
                )
            )
            return TickOutcome.SWITCHED

        with self._state_lock():
            state = self._read_state()
            if trigger in ("proactive", "consume-first") and self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION
            failed_at = state.get("lastDesktopFailureAt")
            if (self._restart_desktop and isinstance(failed_at, (int, float))
                    and self.clock() - failed_at < DESKTOP_BACKOFF_S):
                self._emit(NoSwitchEvent(
                    reason="desktop-backoff",
                    detail="the last Codex desktop handoff failed; retrying later",
                ))
                return TickOutcome.NO_ACTION
            try:
                # Only the Codex desktop handoff takes `urgent`; other providers
                # (Antigravity shares this engine) have no desktop to wait for.
                now = self.clock()
                since, latest = self._hold
                waiting = latest > 0 and now - latest <= HOLD_MAX_S  # else a new stretch
                overdue = trigger == "proactive" and waiting and now - since >= HOLD_MAX_S
                extra = ({"urgent": True}
                         if self._restart_desktop and (trigger == "at-limit" or overdue) else {})
                result = self.switcher.switch_to(target, json_output=True, **extra)
            except Exception:
                if self._restart_desktop:
                    state["schemaVersion"] = STATE_SCHEMA_VERSION
                    state["lastDesktopFailureAt"] = self.clock()
                    atomic_write_json(self.state_path, state)
                raise
            if not result.get("switched"):
                hold = result.get("reason", "already-active")
                if hold == "desktop-busy":
                    self._hold = (since if waiting else now, now)
                if hold != self._last_hold:  # once per waiting stretch (the message has live counts)
                    self._last_hold = hold
                    _logger.info("Codex switch to %s held (%s: %s)", target, hold,
                                 result.get("message", ""))
                # desktop-busy waits without starting the cooldown.
                self._emit(NoSwitchEvent(
                    reason=result.get("reason", "already-active"),
                    detail=result.get("message", ""),
                ))
                return TickOutcome.NO_ACTION
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = target
            atomic_write_json(self.state_path, state)

        desktop = result.get("desktop")
        self._last_hold = ""
        self._hold = (0.0, 0.0)
        _logger.info(
            "Codex auto-switched %s -> %s (%s): %s", current, target, trigger,
            desktop["message"] if desktop else "no desktop handoff",
        )
        self._emit(
            SwitchEvent(
                trigger=trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=[desktop["message"] if desktop else self._restart_hint()],
            )
        )
        return TickOutcome.SWITCHED

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """Cut the inter-tick sleep short and tick now."""
        self._wake.set()

    # Each tick reads ``self.settings`` live, so a swap takes effect on the
    # next tick (strategy included) with no restart.
    def apply_threshold(self, threshold: float) -> None:
        """Session override from the TUI."""
        self.settings = replace(self.settings, threshold=threshold)

    def apply_gates(self, settings: AutoSwitchSettings) -> None:
        """TUI gate or strategy edit."""
        self.settings = settings

    _engine_lock: FileLock | None = None

    def claim(self) -> None:
        """See :meth:`AutoSwitchEngine.claim`."""
        if self._engine_lock is None:
            self._engine_lock = hold_engine_lock(self._settings_root(), self.PROVIDER, self.dry_run)

    def run_loop(self) -> int:
        self.claim()
        try:
            # Never clear _stop: a stop() before the thread gets here must stick
            # (engines are single-use, as in AutoSwitchEngine).
            while True:
                # Clear before the tick, not after the wait, as AutoSwitchEngine
                # does: a wake() racing the wait's timeout is never lost.
                self._wake.clear()
                if self._stop.is_set():
                    return 0
                self.tick()
                self._wake.wait(self.settings.interval_seconds)
        finally:
            if self._engine_lock is not None:
                self._engine_lock.release()
                self._engine_lock = None
