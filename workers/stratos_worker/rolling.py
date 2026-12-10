"""One-step rolling-release decisions over observed replica state."""
from dataclasses import asdict, dataclass
from enum import Enum, auto
import json
from pathlib import Path

from .route_publication import write_snapshot


class Action(Enum):
    WAIT = auto()
    START_NEW = auto()
    WITHDRAW_OLD = auto()
    STOP_DRAINED_OLD = auto()
    COMPLETE = auto()
    TIMED_OUT = auto()


@dataclass(frozen=True)
class Policy:
    desired: int
    max_surge: int
    max_unavailable: int
    min_ready_seconds: float
    timeout_seconds: float
    drain_grace_seconds: float

    def __post_init__(self):
        if not 1 <= self.desired <= 20:
            raise ValueError("desired replicas outside policy")
        if not 0 <= self.max_surge <= self.desired or not 0 <= self.max_unavailable < self.desired:
            raise ValueError("rolling surge or unavailability outside policy")
        if not (self.max_surge or self.max_unavailable):
            raise ValueError("rolling policy cannot make progress")
        if (not 0 <= self.min_ready_seconds < self.timeout_seconds
                or not 0 <= self.drain_grace_seconds < self.timeout_seconds):
            raise ValueError("rolling intervals must fit within the deployment timeout")


@dataclass(frozen=True)
class Drain:
    withdrawn_at: float
    acknowledged: bool


@dataclass(frozen=True)
class Observation:
    started_at: float
    observed_at: float
    # Old replicas use stable IDs. A new replica has None while it is unready.
    old_ready: dict[str, bool]
    new_ready_since: tuple[float | None, ...]
    draining: dict[str, Drain]


@dataclass(frozen=True)
class Decision:
    action: Action
    replica: str | None = None


def next_step(policy, state):
    """Choose one action. Counts include old slots until shutdown completes."""
    now = state.observed_at
    if state.started_at > now or state.old_ready.keys() & state.draining.keys():
        raise ValueError("inconsistent rolling observation")
    if any(timestamp is not None and timestamp > now for timestamp in state.new_ready_since):
        raise ValueError("new replica readiness is in the future")
    if any(drain.withdrawn_at > now for drain in state.draining.values()):
        raise ValueError("route withdrawal is in the future")

    new_started = len(state.new_ready_since)
    new_available = sum(since is not None and now - since >= policy.min_ready_seconds
                        for since in state.new_ready_since)
    if new_available == policy.desired and not state.old_ready and not state.draining:
        return Decision(Action.COMPLETE)
    if now - state.started_at >= policy.timeout_seconds:
        return Decision(Action.TIMED_OUT)

    # Acknowledgement fences container shutdown. A timeout never authorizes
    # deleting a replica that the router might still be serving.
    for replica, drain in sorted(state.draining.items()):
        if drain.acknowledged and now - drain.withdrawn_at >= policy.drain_grace_seconds:
            return Decision(Action.STOP_DRAINED_OLD, replica)
    if state.draining:
        return Decision(Action.WAIT)

    allocated = len(state.old_ready) + new_started
    if new_started < policy.desired and allocated < policy.desired + policy.max_surge:
        return Decision(Action.START_NEW)

    minimum_available = policy.desired - policy.max_unavailable
    available = sum(state.old_ready.values()) + new_available
    for replica, ready in sorted(state.old_ready.items(), key=lambda item: (item[1], item[0])):
        if not ready or available - 1 >= minimum_available:
            return Decision(Action.WITHDRAW_OLD, replica)
    return Decision(Action.WAIT)


@dataclass(frozen=True)
class Result:
    endpoints: tuple
    peak_replicas: int


@dataclass
class Progress:
    old: dict
    new: list
    started_at: float
    peak: int
    pending: dict | None = None


class RollingCheckpoint:
    """Persist progress for one owning controller and one node boot."""

    def __init__(self, path, release_identity, boot_identity):
        self.path = Path(path)
        self.scope = {"releases": release_identity, "boot": boot_identity}

    def load(self, policy, previous, now):
        self.scope.update(policy=asdict(policy), previous=previous)
        try:
            document = json.loads(self.path.read_text())
        except FileNotFoundError:
            progress = Progress(dict(previous), [], now, len(previous))
            self.save(progress)
            return progress
        if document["scope"] != self.scope:
            raise ValueError("rolling checkpoint does not match the releases, policy or node boot")
        return Progress(**document["progress"])

    def save(self, progress):
        write_snapshot(self.path, {"scope": self.scope, "progress": asdict(progress)})


def execute(policy, surface, old, *, monotonic, wait, checkpoint=None):
    """Drive a rollout against a runtime and an acknowledged route publisher.

    The caller retains ownership of all resources on error. In particular, a
    timeout does not authorize deletion of a replica awaiting a route ack.
    Runtime start and stop operations must be idempotent for the same slot.
    """
    if len(old) != policy.desired:
        raise ValueError("a rolling release requires the expected prior replica count")
    now = monotonic()
    if checkpoint is None:
        progress = Progress(dict(old), [], now, len(old))
    else:
        progress = checkpoint.load(policy, old, now)
    # Require fresh observations of continuous readiness after a restart.
    ready_since = [None] * len(progress.new)
    acknowledged = False

    while True:
        old_ready = {identifier: surface.ready(endpoint) for identifier, endpoint in progress.old.items()}
        for index, endpoint in enumerate(progress.new):
            if surface.ready(endpoint):
                if ready_since[index] is None:
                    ready_since[index] = monotonic()
            else:
                ready_since[index] = None
        now = monotonic()
        draining = {}
        if progress.pending is not None:
            pending = progress.pending
            if not acknowledged:
                acknowledged = surface.acknowledged(pending["publication"])
            draining[pending["replica"]] = Drain(pending["withdrawn_at"], acknowledged)
        state = Observation(progress.started_at, now, old_ready, tuple(ready_since), draining)
        action = next_step(policy, state)

        if action.action is Action.COMPLETE:
            return Result(tuple(progress.new), progress.peak)
        if action.action is Action.TIMED_OUT:
            raise TimeoutError("rolling release exceeded its deployment deadline")
        if action.action is Action.START_NEW:
            progress.new.append(surface.start(len(progress.new)))
            ready_since.append(None)
            progress.peak = max(progress.peak, len(progress.old) + len(progress.new) + len(draining))
        elif action.action is Action.WITHDRAW_OLD:
            identifier = action.replica
            endpoints = [endpoint for name, endpoint in progress.old.items()
                         if name != identifier and old_ready[name]]
            endpoints.extend(endpoint for endpoint, since in zip(progress.new, ready_since)
                             if since is not None and now - since >= policy.min_ready_seconds)
            publication = surface.publish(endpoints)
            del progress.old[identifier]
            progress.pending = {
                "replica": identifier, "publication": publication, "withdrawn_at": monotonic()
            }
        elif action.action is Action.STOP_DRAINED_OLD:
            surface.stop(action.replica)
            progress.pending = None
            acknowledged = False
        else:
            remaining = policy.timeout_seconds - (now - progress.started_at)
            wait(min(0.5, max(0, remaining)))
            continue
        if checkpoint is not None:
            checkpoint.save(progress)
