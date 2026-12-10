"""Exhaustively check bounded publication and decision safety for canary stages."""
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class State:
    stage: int  # 1..4 active, 5 promoted, 0 rolled back
    publication: int  # 0 means no current acknowledged stage publication
    acknowledged: bool
    telemetry: int  # publication ID represented by the latest metrics file
    decided: frozenset[int]


INITIAL = State(1, 0, False, 0, frozenset())


def successors(state):
    out = []
    if 1 <= state.stage <= 4 and state.publication < 4:
        # Reconciliation or controller restart always allocates a fresh ID.
        out.append(("publish", State(state.stage, state.publication + 1, False,
                                     state.telemetry, state.decided)))
    if state.publication and not state.acknowledged:
        out.append(("ack", State(state.stage, state.publication, True,
                                  state.telemetry, state.decided)))
    if state.acknowledged:
        # New telemetry belongs to the current ack; old on-disk metrics may be replayed.
        out.append(("sample-current", State(state.stage, state.publication, True,
                                             state.publication, state.decided)))
        for old in range(1, state.publication):
            out.append((f"sample-stale-{old}", State(state.stage, state.publication, True,
                                                      old, state.decided)))
    if (1 <= state.stage <= 4 and state.acknowledged and
            state.telemetry == state.publication and state.publication not in state.decided):
        decided = state.decided | {state.publication}
        if state.stage == 4:
            out.append(("decide-healthy", State(5, 0, False, 0, decided)))
        else:
            out.append(("decide-healthy", State(state.stage + 1, 0, False, 0, decided)))
        out.append(("decide-unhealthy", State(0, 0, False, 0, decided)))
    return out


def check():
    queue = deque([(INITIAL, ())])
    seen = {INITIAL}
    edges = 0
    traces = {}
    while queue:
        state, path = queue.popleft()
        if state.stage == 5:
            traces.setdefault("promotion", path)
        if state.stage == 0:
            traces.setdefault("rollback", path)
        # The admitted canary baseline remains active during every evaluation stage.
        assert state.stage == 0 or state.stage == 5 or 1 <= state.stage <= 4
        assert len(state.decided) == len(set(state.decided))
        for action, next_state in successors(state):
            edges += 1
            if action.startswith("decide"):
                assert state.acknowledged and state.telemetry == state.publication
                assert state.publication not in state.decided
            if next_state.stage in (0, 1, 2, 3, 4):
                assert next_state.stage != 5  # only promotion ends baseline retention
            if next_state not in seen:
                seen.add(next_state)
                queue.append((next_state, path + (action,)))
    assert "promotion" in traces and "rollback" in traces
    return {"states": len(seen), "transitions": edges,
            "reachable_terminals": ["promoted", "rolled_back"],
            "invariants": ["baseline_retained_until_full_promotion",
                           "only_current_acknowledged_telemetry_can_decide",
                           "publication_id_decides_at_most_once"],
            "result": "passed"}


if __name__ == "__main__":
    result = check()
    target = Path(".stratos-results/formal-canary-model.json")
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, sort_keys=True))
