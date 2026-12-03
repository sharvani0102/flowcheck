"""Path facts: which branches the runtime can actually take (phase two).

Phase one assumed every ``if`` arm can be taken and every ``while`` loop can
run zero times. That caused every FC002 false positive on the benchmarks:
a loop like

    - set_variable: {name: attempt, value: 0}
    - while:
        condition: "attempt < max_attempts"     # max_attempts: 3

always runs at least once, so a value written in its body is defined after it.

This module decides such cases exactly. It runs a value-set analysis over the
CFG for the variables that conditions depend on, then evaluates each
condition with AgentSPEX's own rules (``parsing/conditions.py:84-252``) over
every combination of possible values. The result is a set of ``PathFacts``
that the *must* (definite-assignment) analysis uses to ignore edges the
runtime never takes. Only FC002 depends on the must analysis, so these facts
can remove maybe-undefined warnings and never add findings.

Value model (``docs/agentspex-semantics.md`` §3.3, §3.4, §8):

- ``set_variable`` with a ``value``: the value is template-expanded, then
  ``eval()``'d, falling back to the string (``variables.py:88-96``).
  FlowCheck mirrors that with ``ast.literal_eval`` and gives up (unknown)
  for anything ``eval`` might compute.
- ``increment``: ``int(current)``, or 0 if that fails, plus one
  (``variables.py:57-61``).
- ``parameters``: unknown by default, because they are the workflow's
  inputs. Benchmark runners overwrite them before every run (Lean4Agent's
  ``experiments/elaipbench/instance.py:137-142`` sets ``question_type``), and
  a caller passes its own values to a module. With
  ``assume_parameter_values=True`` (CLI ``--assume-parameters``) the YAML
  values are used, except those written with ``${VAR...}``, which the
  environment can change.
- every other write (LLM output, loop variables, module results): unknown.

Unknown values make a condition undecided, and undecided conditions are
treated as phase one did (both outcomes possible), so the analysis stays
sound: it only removes an edge when every possible value says it is not taken.
"""

from __future__ import annotations

import ast
import builtins
import itertools
import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from .ir import EdgeKind, Node, Workflow
from .templates import AND_SPLIT, COMPARISON_RE, OR_SPLIT, TEMPLATE_RE

#: Largest value set kept per variable before giving up (widening).
MAX_VALUES = 8
#: Largest number of value combinations a condition is evaluated over.
MAX_COMBOS = 512


class _Undef:
    """The variable is not in the context."""

    def __repr__(self) -> str:
        return "<undefined>"


UNDEF = _Undef()


class Val:
    """A concrete runtime value, hashable even when the value is a list/dict."""

    __slots__ = ("value", "key")

    def __init__(self, value: Any, key: Tuple[str, str]) -> None:
        self.value = value
        self.key = key

    @staticmethod
    def of(v: Any) -> "Val":
        return Val(v, (type(v).__name__, repr(v)))

    def __hash__(self) -> int:
        return hash(self.key)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Val) and self.key == other.key

    def __repr__(self) -> str:
        return f"Val({self.value!r})"


UNDEF_VAL = Val(UNDEF, ("undef", ""))
#: ``None`` as a value set means "unknown" (any value).
ValueSet = Optional[FrozenSet[Val]]
State = Dict[str, ValueSet]


@dataclass
class PathFacts:
    """Edges the runtime provably never takes.

    ``dead_edges`` holds ``(src, dst, kind)`` triples of ``if``/``switch``
    edges that are never taken. ``loops_run`` holds the ids of ``while``
    headers whose condition is true on every first arrival, so their exit
    edge is only taken after at least one iteration.
    """

    dead_edges: Set[Tuple[int, int, str]] = field(default_factory=set)
    loops_run: Set[int] = field(default_factory=set)
    #: Human-readable reason for each fact, keyed by header node id.
    reasons: Dict[int, str] = field(default_factory=dict)

    def is_dead(self, src: int, dst: int, kind: EdgeKind) -> bool:
        return (src, dst, kind.value) in self.dead_edges

    def __bool__(self) -> bool:
        return bool(self.dead_edges or self.loops_run)


# -- operations on values ---------------------------------------------------

def _join(a: ValueSet, b: ValueSet) -> ValueSet:
    if a is None or b is None:
        return None
    u = a | b
    return u if len(u) <= MAX_VALUES else None


def _eval_like_runtime(text: str) -> ValueSet:
    """What ``eval(text)`` gives, falling back to ``text`` on any exception
    (``variables.py:93-96``). Unknown when ``eval`` would run real code."""
    try:
        return frozenset({Val.of(ast.literal_eval(text))})
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        pass
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return frozenset({Val.of(text)})  # eval raises SyntaxError -> the string
    body = tree.body
    if isinstance(body, ast.Name) and not hasattr(builtins, body.id):
        return frozenset({Val.of(text)})  # NameError -> the string
    return None  # eval could compute something: don't guess


def _expand(text: str, state: State) -> Optional[List[str]]:
    """Every string ``expand_template_variables`` can produce from ``text``
    (``templates.py:12-20``); ``None`` if a placeholder's value is unknown."""
    parts = TEMPLATE_RE.split(text)
    choices: List[List[str]] = []
    for i, part in enumerate(parts):
        if i % 2 == 0:
            choices.append([part])
            continue
        if "." in part:
            return None  # dotted paths parse JSON from values: not modelled
        vals = state.get(part)
        if vals is None:
            return None
        opts = []
        for v in vals:
            opts.append("{{" + part + "}}" if v is UNDEF_VAL else str(v.value))
        choices.append(opts)
    out = []
    for combo in itertools.product(*choices):
        out.append("".join(combo))
        if len(out) > MAX_VALUES:
            return None
    return out


def _set_variable_values(node: Node, state: State) -> ValueSet:
    if not node.extra.get("has_value"):
        return None  # uses prev_output (variables.py:89)
    texts = _expand(str(node.extra.get("value")), state)
    if texts is None:
        return None
    acc: ValueSet = frozenset()
    for t in texts:
        acc = _join(acc, _eval_like_runtime(t))
        if acc is None:
            return None
    return acc


def _increment_values(current: ValueSet) -> ValueSet:
    if current is None:
        return None
    out = set()
    for v in current:
        try:
            n = 0 if v is UNDEF_VAL else int(v.value)
        except Exception:  # noqa: BLE001 - mirrors variables.py:57-60
            n = 0
        out.add(Val.of(n + 1))
    return frozenset(out) if len(out) <= MAX_VALUES else None


# -- conditions, exactly as conditions.py evaluates them --------------------

_SENTINEL = object()


def _resolve_operand(op: str, ctx: Dict[str, Any]) -> Any:
    op = op.strip()
    if (op.startswith('"') and op.endswith('"')) or (op.startswith("'") and op.endswith("'")):
        return op[1:-1]
    if "." in op and (op[0].isalpha() or op[0] == "_"):
        raise _Unknown  # dotted path into a value: not modelled
    try:
        return float(op) if "." in op else int(op)
    except ValueError:
        pass
    v = ctx.get(op, UNDEF)
    return op if v is UNDEF else v


class _Unknown(Exception):
    pass


def _single(cond: str, ctx: Dict[str, Any]) -> bool:
    cond = cond.strip()
    if not cond:
        return False
    m = COMPARISON_RE.match(cond)
    if m:
        lhs, op, rhs = m.groups()
        a, b = _resolve_operand(lhs, ctx), _resolve_operand(rhs, ctx)
        try:
            x = a if isinstance(a, (int, float)) else float(a)
            y = b if isinstance(b, (int, float)) else float(b)
        except (ValueError, TypeError):
            x, y = str(a), str(b)
        return {"==": x == y, "!=": x != y, "<": x < y, ">": x > y,
                "<=": x <= y, ">=": x >= y}[op]
    if "." in cond and (cond[0].isalpha() or cond[0] == "_"):
        raise _Unknown
    v = ctx.get(cond, UNDEF)
    return False if v is UNDEF else bool(v)


def _evaluate(condition: str, ctx: Dict[str, Any]) -> bool:
    if not condition:
        return False
    for clause in OR_SPLIT.split(condition.strip()):
        if all(_single(c, ctx) for c in AND_SPLIT.split(clause)):
            return True
    return False


def condition_names(condition: str) -> Set[str]:
    """Plain (undotted) names a condition can look up, after or before
    template expansion."""
    names = {m.group(1) for m in TEMPLATE_RE.finditer(condition)}
    for tok in re.findall(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", TEMPLATE_RE.sub(" ", condition)):
        if tok not in ("and", "or"):
            names.add(tok.split(".", 1)[0])
    return names


def decide(condition: str, state: State) -> Optional[bool]:
    """``True``/``False`` if the condition has that value for every possible
    combination of variable values in ``state``; ``None`` if undecided."""
    names = sorted(n for n in condition_names(condition) if n in state)
    if any(state[n] is None for n in names):
        return None
    pools = [sorted(state[n], key=lambda v: v.key) for n in names]  # type: ignore[arg-type]
    seen: Set[bool] = set()
    for i, combo in enumerate(itertools.product(*pools)):
        if i >= MAX_COMBOS:
            return None
        ctx = {n: v.value for n, v in zip(names, combo) if v is not UNDEF_VAL}
        texts = _expand(condition, {n: frozenset({v}) for n, v in zip(names, combo)})
        if texts is None:
            return None
        try:
            for t in texts:
                seen.add(_evaluate(t, ctx))
        except _Unknown:
            return None
        if len(seen) > 1:
            return None
    return seen.pop() if len(seen) == 1 else None


# -- the analysis ------------------------------------------------------------

def _tracked_names(wf: Workflow) -> Set[str]:
    """Variables conditions depend on, plus what their set_variable values read."""
    names: Set[str] = set()
    for n in wf.nodes.values():
        if n.type in ("if", "while"):
            names |= condition_names(n.extra.get("condition", ""))
        elif n.type == "switch" and isinstance(n.extra.get("variable"), str):
            names.add(n.extra["variable"])
    changed = True
    while changed:
        changed = False
        for n in wf.nodes.values():
            if n.type == "set_variable" and n.extra.get("var") in names:
                for m in TEMPLATE_RE.finditer(str(n.extra.get("value", ""))):
                    if m.group(1) not in names:
                        names.add(m.group(1))
                        changed = True
    return names


def _initial_state(wf: Workflow, tracked: Set[str], assume_params: bool) -> State:
    env_params: Set[str] = getattr(wf, "env_parameters", set())
    st: State = {}
    for name in tracked:
        if name in wf.parameters:
            v = wf.parameters[name]
            known = assume_params and name not in env_params
            st[name] = frozenset({Val.of(v)}) if known else None
        elif name in wf.builtins:
            st[name] = None
        else:
            st[name] = frozenset({UNDEF_VAL})
    return st


def _transfer(wf: Workflow, node: Node, st: State) -> State:
    out = dict(st)
    for w in node.writes:
        if w.pattern is not None:
            for name in out:
                if re.match(w.pattern, name):
                    out[name] = None
            continue
        if w.name not in out:
            continue
        if w.kind == "set_variable":
            out[w.name] = _set_variable_values(node, st)
        elif w.kind == "increment":
            out[w.name] = _increment_values(st[w.name])
        else:
            out[w.name] = None
    return out


def _merge(states: Iterable[Optional[State]]) -> Optional[State]:
    acc: Optional[State] = None
    for s in states:
        if s is None:
            continue
        if acc is None:
            acc = dict(s)
        else:
            for k in acc:
                acc[k] = _join(acc[k], s[k])
    return acc


def value_states(wf: Workflow, assume_parameter_values: bool = False
                 ) -> Tuple[Dict[int, Optional[State]], Dict[int, Optional[State]]]:
    """IN and OUT value states of every node (``None``: not reached)."""
    tracked = _tracked_names(wf)
    ins: Dict[int, Optional[State]] = {n: None for n in wf.nodes}
    outs: Dict[int, Optional[State]] = {n: None for n in wf.nodes}
    init = _initial_state(wf, tracked, assume_parameter_values)
    order = sorted(wf.nodes)
    changed = True
    while changed:
        changed = False
        for n in order:
            node = wf.nodes[n]
            if n == wf.entry:
                new_in: Optional[State] = init
            else:
                new_in = _merge(outs[e.src] for e in wf.pred_edges(n))
            fork = node.extra.get("fork") if node.type == "join" else None
            if fork is not None:
                new_out = outs[fork]  # parallel children's writes are discarded
            else:
                new_out = None if new_in is None else _transfer(wf, node, new_in)
            if new_in != ins[n] or new_out != outs[n]:
                ins[n], outs[n] = new_in, new_out
                changed = True
    return ins, outs


def _max_iterations(node: Node) -> Optional[int]:
    raw = node.extra.get("max_iterations", 25)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def path_facts(wf: Workflow, assume_parameter_values: bool = False) -> PathFacts:
    """Decide every ``if``/``switch``/``while`` condition that can be decided."""
    facts = PathFacts()
    _, outs = value_states(wf, assume_parameter_values)
    for h in wf.nodes.values():
        if h.type == "if":
            st = _merge(outs[e.src] for e in wf.pred_edges(h.id))
            if st is None:
                continue
            val = decide(h.extra.get("condition", ""), st)
            if val is None:
                continue
            dead = EdgeKind.BRANCH_FALSE if val else EdgeKind.BRANCH_TRUE
            for e in wf.succ_edges(h.id):
                if e.kind == dead:
                    facts.dead_edges.add((e.src, e.dst, e.kind.value))
            facts.reasons[h.id] = (f"`{h.extra.get('condition')}` is always "
                                   f"{'true' if val else 'false'} (line {h.line})")
        elif h.type == "switch":
            var = h.extra.get("variable")
            st = _merge(outs[e.src] for e in wf.pred_edges(h.id))
            if not isinstance(var, str) or st is None or st.get(var) is None:
                continue
            values = st[var]
            assert values is not None
            labels = {e.label for e in wf.succ_edges(h.id) if e.kind == EdgeKind.BRANCH_TRUE}
            # Exact dict lookup on the value (control.py:405-417); case keys
            # are strings, so only string values can match.
            hits = {v.value for v in values if v is not UNDEF_VAL
                    and isinstance(v.value, str) and v.value in labels}
            default_possible = any(v is UNDEF_VAL or not isinstance(v.value, str)
                                   or v.value not in labels for v in values)
            for e in wf.succ_edges(h.id):
                taken = (e.label in hits) if e.kind == EdgeKind.BRANCH_TRUE else default_possible
                if not taken:
                    facts.dead_edges.add((e.src, e.dst, e.kind.value))
        elif h.type == "while":
            mi = _max_iterations(h)
            if mi is None or mi < 1:
                continue
            first = _merge(outs[e.src] for e in wf.pred_edges(h.id)
                           if e.kind != EdgeKind.LOOP_BACK)
            if first is None:
                continue
            if decide(h.extra.get("condition", ""), first) is True:
                facts.loops_run.add(h.id)
                facts.reasons[h.id] = (f"`while {h.extra.get('condition')}` always runs at "
                                       f"least once (line {h.line})")
    return facts
