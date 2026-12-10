"""Exhaustively check autoscaling replica bounds, cooldown, and SLO error-budget invariants."""
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class State:
    replicas: int
    cooldown_left: int
    budget_exhausted: bool


MIN_R = 2
MAX_R = 6
COOLDOWN = 2
INITIAL = State(2, 0, False)


def successors(state):
    out = []
    if state.cooldown_left > 0:
        out.append(("tick", State(state.replicas, state.cooldown_left - 1, state.budget_exhausted)))
    out.append(("toggle-budget", State(state.replicas, state.cooldown_left, not state.budget_exhausted)))
    if state.cooldown_left == 0:
        if state.replicas < MAX_R:
            step = min(MAX_R, state.replicas + 2)
            out.append(("scale-up", State(step, COOLDOWN, state.budget_exhausted)))
        if state.replicas > MIN_R and not state.budget_exhausted:
            out.append(("scale-down", State(state.replicas - 1, COOLDOWN, state.budget_exhausted)))
    return out


def check():
    queue = deque([INITIAL])
    seen = {INITIAL}
    edges = 0
    while queue:
        state = queue.popleft()
        assert MIN_R <= state.replicas <= MAX_R
        assert 0 <= state.cooldown_left <= COOLDOWN
        for action, nxt in successors(state):
            edges += 1
            if action == "scale-down":
                assert not state.budget_exhausted and state.cooldown_left == 0
            if action == "scale-up":
                assert state.cooldown_left == 0
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return {
        "states": len(seen),
        "transitions": edges,
        "invariants": [
            "replicas_always_within_min_max_bounds",
            "cooldown_prevents_oscillation",
            "scale_down_blocked_during_error_budget_burn",
        ],
        "result": "passed",
    }


if __name__ == "__main__":
    result = check()
    target = Path(".stratos-results/formal-autoscale-model.json")
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, sort_keys=True))
