"""Pure retained-host lifecycle. Effects require a durable journal before execution.

No wall-clock idle accounting: the caller supplies a monotonic clock and resets
observations on process restart. Reconcile safe effects; observe uncertain shutdowns.
"""

import time
from dataclasses import asdict, dataclass, field

HOSTS = frozenset({"primary", "secondary"})
MODES = frozenset({"observe", "wake", "automatic"})


@dataclass
class Observation:
    power: str = "unknown"
    identity_ok: bool = False
    ready: bool = False
    restore_ready: bool = True
    demand: bool = False
    blockers: list[str] = field(default_factory=list)
    complete: bool = False
    retirement_ready: bool = True
    quiesced: bool = False
    vm_stopped: bool = False
    host_empty: bool = False
    maintenance: bool = False
    mains: str = "on"
    mains_retire: bool = False
    mains_transition: bool = False
    restore_mains: bool = False
    cloud_healthy: bool = True
    mains_reason: str = ""
    chat: dict | None = None
    applications: dict = field(default_factory=dict)


@dataclass
class State:
    phase: str = "unknown"
    paused: bool = False
    idle_since: float | None = None
    last_sample: float | None = None
    deadline: float | None = None
    pending: str | None = None
    reason: str = ""
    operation: int = 0
    shutdown_requested: bool = False
    wake_requested: bool = False
    mains_commissioning: bool = False
    operation_started_at: float | None = None

    def restart(self):
        self.idle_since = self.last_sample = self.deadline = None
        if self.phase == "blocked":
            return
        # A shutdown acknowledgement may have been lost. Never resend it on
        # restart: observe its postcondition within a new bounded window.
        if self.pending in {"stop-host", "await-off"}:
            self.phase, self.pending = "stopping", "await-off"
        elif self.pending == "stop-worker":
            self.phase, self.pending = "stopping", None
        elif self.pending == "wake":
            # ensure_on is read-before-write and idempotent. A crash before the
            # BMC call must not strand a host that is still verifiably off.
            self.phase, self.pending = "waking", None
            self.wake_requested = True
        elif self.pending == "await-on":
            self.phase, self.pending = "waking", "await-on"
        else:
            if self.pending == "cancel":
                self.shutdown_requested = False
            # Restore/quiesce use fresh UID/resource-version checks and durable
            # snapshots, so partial execution can be reconciled safely.
            self.pending = None

    def to_dict(self):
        return asdict(self)


def recovery_expired(state: State, now: float, recovery_seconds=1200):
    """Bound recovery even while every external observation is unavailable."""
    if state.phase == "blocked":
        return True
    if state.deadline is None and state.phase in {
        "waking",
        "restoring",
        "draining",
        "stopping",
    }:
        wall_now = time.time()
        if state.operation_started_at is None:
            state.operation_started_at = wall_now
        elapsed = wall_now - state.operation_started_at
        if elapsed < 0:
            elapsed = recovery_seconds
        state.deadline = now + max(0, recovery_seconds - elapsed)
    if state.deadline is not None and now >= state.deadline:
        state.phase = "blocked"
        state.reason = "Recovery deadline exceeded; inspect before resume"
        return True
    return False


def decide(
    state: State,
    obs: Observation,
    now: float,
    *,
    mode="observe",
    idle_seconds=1800,
    recovery_seconds=1200,
    sample_gap=60,
):
    """Return at most one effect. Persist changed state before issuing it.

    Commands: wake (IMM), restore (VM/readiness), quiesce, cancel,
    stop-worker (Talos), stop-host (orderly PVE). Never forced power-off.
    """
    if mode not in MODES:
        raise ValueError("Unknown rollout mode")
    if (
        state.last_sample is None
        or now - state.last_sample > sample_gap
        or now < state.last_sample
    ):
        state.idle_since = None
    state.last_sample = now
    if recovery_expired(state, now, recovery_seconds):
        return None
    if obs.maintenance:
        state.idle_since = None
        state.reason = "Maintenance requested; power changes inhibited"
        return None
    if obs.power not in {"on", "off"} or not obs.identity_ok:
        state.idle_since = None
        state.reason = "Power or registered identity is unknown"
        return None
    if state.pending:
        return None
    demand = obs.demand or state.wake_requested

    def effect(action, phase):
        if mode == "observe" or (
            mode == "wake" and action not in {"wake", "mains-on", "restore", "cancel"}
        ):
            state.reason = "Rollout mode suppresses " + action
            return None
        state.phase, state.pending = phase, action
        if action == "cancel":
            state.shutdown_requested = False
        state.operation += 1
        state.idle_since = None
        state.reason = action
        if state.deadline is None:
            state.operation_started_at = time.time()
            state.deadline = now + recovery_seconds
        return action

    if obs.mains_transition:
        if obs.mains == "off" and not (demand or obs.restore_mains):
            state.phase, state.deadline = "off", None
            return None
        if (demand or obs.restore_mains) and not state.paused and obs.cloud_healthy:
            return effect("mains-on", "waking")
        if obs.mains_retire and not state.paused and not obs.blockers and obs.complete:
            return effect("mains-off", "stopping")
        return None
    if obs.power == "off":
        state.phase = "off"
        state.shutdown_requested = False
        state.idle_since = None
        if demand and not state.paused:
            return effect("wake", "waking")
        if obs.mains_retire and not state.paused and obs.complete and not obs.blockers:
            return effect("mains-off", "stopping")
        state.deadline = None
        state.operation_started_at = None
        state.reason = "Maintenance pause" if state.paused else "No demand"
        return None
    # A committed shutdown finishes even if demand arrives. The following off
    # observation starts wake. This avoids conflicting ACPI and power-on requests.
    if state.phase == "stopping":
        if obs.vm_stopped and obs.host_empty and obs.complete and not obs.blockers:
            return effect("stop-host", "stopping")
        state.reason = "Waiting for worker shutdown and empty host"
        return None
    if state.phase == "draining":
        if (
            demand
            or (state.paused and not state.shutdown_requested)
            or not obs.complete
            or obs.blockers
        ):
            return effect("cancel", "restoring")
        if obs.quiesced and obs.retirement_ready:
            return effect("stop-worker", "stopping")
        return effect("quiesce", "draining")
    if state.paused and not state.shutdown_requested:
        state.idle_since = None
        state.reason = "Maintenance pause"
        return None
    if not obs.ready:
        state.idle_since = None
        if demand or state.phase in {"waking", "restoring"}:
            if not obs.restore_ready:
                state.phase = "waking"
                if state.deadline is None:
                    state.deadline = now + recovery_seconds
                state.reason = "Waiting for Proxmox bootstrap"
                return None
            return effect("restore", "restoring")
        state.reason = "Worker not ready; automatic shutdown prohibited"
        return None
    state.phase, state.deadline = "ready", None
    state.operation_started_at = None
    if not state.shutdown_requested:
        state.mains_commissioning = False
    state.wake_requested = False
    if demand or not obs.complete or obs.blockers:
        state.idle_since = None
        state.reason = "Demand or activity: " + ", ".join(obs.blockers)
        return None
    state.phase = "idle"
    if state.idle_since is None:
        state.idle_since = now
    if any(app.get("background") for app in obs.applications.values()):
        state.reason = "Waiting for application background work"
        return None
    if obs.retirement_ready and (
        state.shutdown_requested or now - state.idle_since >= idle_seconds
    ):
        return effect("quiesce", "draining")
    state.reason = "Verified idle"
    return None


def complete(
    state: State, action: str, *, error: str | None = None, outcome=None, retry=None
):
    if state.pending != action:
        raise ValueError("Effect does not match journal")
    state.pending = None
    if retry:
        # The deadline is deliberately preserved: contention must not extend a
        # recovery forever. Final preflight reads failed before a shutdown write.
        if action in {"stop-worker", "cancel"}:
            state.phase = "restoring"
            state.shutdown_requested = False
        state.reason = retry
    elif outcome == "cancel":
        state.phase = "restoring"
        state.shutdown_requested = False
        state.reason = "Shutdown cancelled after fresh activity observation"
    elif error:
        state.phase, state.reason = "blocked", error
        state.idle_since = None
    elif action == "cancel":
        state.phase = "restoring"
        state.shutdown_requested = False
    elif action == "wake":
        state.pending = "await-on"
    elif action == "stop-host":
        # Do not retry an acknowledged shutdown. Wait for observed IMM off.
        state.pending = "await-off"


def observe_off(state: State, obs: Observation):
    if state.phase == "blocked":
        return
    if state.pending == "await-on" and obs.power == "on" and obs.identity_ok:
        state.pending = None
    if state.pending == "await-off" and obs.power == "off" and obs.identity_ok:
        state.pending = None
        state.phase = "off"
        state.deadline = None
