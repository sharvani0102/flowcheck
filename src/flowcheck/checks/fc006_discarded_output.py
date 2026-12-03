"""FC006 discarded-output: a ``task`` inside a loop whose answer is thrown away.

A ``task`` keeps no conversation history (semantics §3.2), so its answer
survives only through ``save_as`` or ``prev_output``. Inside a loop body
``prev_output`` is overwritten by the very next sub-step (``control.py:212,
366``). So a looped task with no ``save_as`` whose answer no following node
reads loses every iteration's result. Lean4Agent reports this pattern twice
(SWE-Bench ``failed_workflow_2`` ``probe_edge_case`` and ``failed_workflow_3``
``inspect_candidate``).

``prev_output`` counts as read by a ``{{prev_output}}`` placeholder, a
``set_variable`` with no ``value``, or a bare ``return``. After a loop that is
a top-level step, ``prev_output`` holds every iteration's output joined
(``agent.py:711``), so a reader right after the loop also counts.

A warning, not an error: a task can do its work through tools (editing files,
running commands) and not need its answer kept. ``step`` nodes are not
checked, because their answer stays in the shared conversation history.
"""

from __future__ import annotations

from collections import deque
from typing import List, Set

from ..findings import WARNING, Finding
from ..ir import SYNTHETIC_TYPES, CONTROL_TYPES, Node
from .common import Analysis, finding

RULE = "FC006"


def _reads_prev_output(n: Node) -> bool:
    if any(r.name == "prev_output" for r in n.reads):
        return True
    return n.type == "set_variable" and not n.extra.get("has_value", True)


def _consumed_after(an: Analysis, start: int) -> bool:
    """Does a node that runs next after ``start`` read ``prev_output``?

    Walks forward through synthetic and control-header nodes (which don't
    overwrite ``prev_output`` before their first sub-step) and stops at the
    first real step on every path. Reaching the workflow exit counts as
    consumed: the last output is the workflow's result.
    """
    wf = an.wf
    seen: Set[int] = set()
    todo = deque(e.dst for e in wf.succ_edges(start))
    while todo:
        m = todo.popleft()
        if m in seen:
            continue
        seen.add(m)
        node = wf.nodes[m]
        if m == wf.exit:
            return True
        if _reads_prev_output(node):
            return True
        if node.type in SYNTHETIC_TYPES or node.type in CONTROL_TYPES:
            todo.extend(e.dst for e in wf.succ_edges(m))
    return False


def check(an: Analysis) -> List[Finding]:
    wf = an.wf
    out = []
    for node in wf.nodes.values():
        if node.type != "task" or node.writes:
            continue
        chain = wf.scope_chain(node.scope)
        if any(wf.scopes[s].discards_writes for s in chain):
            continue  # inside a parallel child: nothing it writes survives anyway
        loops = [wf.scopes[s].header for s in chain
                 if wf.scopes[s].kind == "loop_body" and wf.scopes[s].header is not None]
        if not loops:
            continue
        if _consumed_after(an, node.id):
            continue
        # The loop's joined output becomes prev_output after the loop.
        exits = [x.id for x in wf.nodes.values()
                 if x.type == "loop_exit" and x.extra.get("header") in loops]
        if any(_consumed_after(an, x) for x in exits):
            continue
        header = wf.nodes[loops[0]]
        out.append(finding(
            RULE, WARNING, node,
            f"this task runs inside `{header.name}` (line {header.line}) but has no "
            "save_as, and nothing reads prev_output after it, so its answer is "
            "discarded on every iteration",
            "add save_as (a templated name such as 'notes_{{item}}' keeps one per "
            "iteration), or ignore this if the task only acts through tools"))
    return out
