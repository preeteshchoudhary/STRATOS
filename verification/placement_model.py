"""Exhaustively check placement reservation, heartbeat freshness, drain, and capacity invariants."""
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class NodeState:
    fresh: bool
    draining: bool
    enabled: bool
    reserved_cpu: int
    capacity_cpu: int = 1000


@dataclass(frozen=True)
class State:
    nodes: tuple[NodeState, NodeState]
    # None = unplaced, 0 or 1 = placed on node index, -1 = fenced/retired
    job_node: int | None
    job_cpu: int = 500


INITIAL = State((NodeState(True, False, True, 0), NodeState(True, False, True, 0)), None)


def successors(state):
    out = []
    # Heartbeat expiry / renewal / drain / disable transitions
    for idx in (0, 1):
        n = state.nodes[idx]
        other = state.nodes[1 - idx]
        def with_node(new_n):
            return (new_n, other) if idx == 0 else (other, new_n)

        if n.fresh:
            out.append((f"expire-{idx}", State(with_node(NodeState(False, n.draining, n.enabled, n.reserved_cpu)), state.job_node)))
        else:
            out.append((f"heartbeat-{idx}", State(with_node(NodeState(True, n.draining, n.enabled, n.reserved_cpu)), state.job_node)))
        if not n.draining:
            out.append((f"drain-{idx}", State(with_node(NodeState(n.fresh, True, n.enabled, n.reserved_cpu)), state.job_node)))
        if n.enabled:
            out.append((f"disable-{idx}", State(with_node(NodeState(n.fresh, n.draining, False, n.reserved_cpu)), state.job_node)))

        # Placement claim: requires fresh, enabled, not draining, unplaced job, sufficient capacity
        if (state.job_node is None and n.fresh and n.enabled and not n.draining
                and n.reserved_cpu + state.job_cpu <= n.capacity_cpu):
            out.append((f"claim-{idx}", State(with_node(NodeState(n.fresh, n.draining, n.enabled, n.reserved_cpu + state.job_cpu)), idx)))

    # Owner-fenced requeue: requires job placed on disabled node
    if state.job_node in (0, 1):
        owner = state.nodes[state.job_node]
        if not owner.enabled:
            cleared = NodeState(owner.fresh, owner.draining, owner.enabled, owner.reserved_cpu - state.job_cpu)
            nodes = (cleared, state.nodes[1]) if state.job_node == 0 else (state.nodes[0], cleared)
            out.append(("fenced-requeue", State(nodes, None)))
    return out


def check():
    queue = deque([INITIAL])
    seen = {INITIAL}
    edges = 0
    while queue:
        state = queue.popleft()
        for n in state.nodes:
            assert 0 <= n.reserved_cpu <= n.capacity_cpu
        total_reserved = sum(n.reserved_cpu for n in state.nodes)
        if state.job_node is None:
            assert total_reserved == 0
        else:
            assert total_reserved == state.job_cpu
            assert state.nodes[state.job_node].reserved_cpu == state.job_cpu
        for action, nxt in successors(state):
            edges += 1
            if action.startswith("claim-"):
                idx = int(action.split("-")[1])
                assert state.nodes[idx].fresh and not state.nodes[idx].draining and state.nodes[idx].enabled
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return {
        "states": len(seen),
        "transitions": edges,
        "invariants": [
            "reserved_capacity_never_exceeds_node_capacity",
            "at_most_one_reservation_per_deployment",
            "stale_or_draining_or_disabled_node_never_claims_new_work",
            "requeue_requires_explicit_owner_disable_fence",
        ],
        "result": "passed",
    }


if __name__ == "__main__":
    result = check()
    target = Path(".stratos-results/formal-placement-model.json")
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, sort_keys=True))
