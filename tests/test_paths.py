"""Unit tests for the phase-two path analysis (paths.py)."""

import textwrap

import pytest

from flowcheck.checks import run_checks
from flowcheck.parser import parse_text
from flowcheck.paths import UNDEF_VAL, Val, _eval_like_runtime, decide, path_facts


def wf(body: str, params: str = ""):
    text = "name: t\ngoal: g\n" + textwrap.dedent(params) + "workflow:\n" + \
        textwrap.indent(textwrap.dedent(body), "  ")
    return parse_text(text)


def vals(*xs):
    return frozenset(Val.of(x) for x in xs)


# -- condition evaluation mirrors conditions.py -------------------------------

@pytest.mark.parametrize("cond,state,expected", [
    ("a < 3", {"a": vals(0)}, True),
    ("a < 3", {"a": vals(0, 1, 2)}, True),
    ("a < 3", {"a": vals(2, 3)}, None),
    ("a < 3", {"a": vals(5)}, False),
    ("a < b", {"a": vals(0), "b": vals(3)}, True),
    ("a < b", {"a": vals(0), "b": None}, None),        # unknown value
    ("a == DONE", {"a": vals("DONE"), "DONE": frozenset({UNDEF_VAL})}, True),
    ('a == "x"', {"a": vals("x")}, True),
    ("a == 1", {"a": vals("1")}, True),                # numeric when both convert
    ("a", {"a": vals("")}, False),                     # truthiness
    ("a", {"a": frozenset({UNDEF_VAL})}, False),       # undefined is falsy
    ("a < 3 and b", {"a": vals(0), "b": vals(True)}, True),
    ("a > 3 or b", {"a": vals(0), "b": vals(1)}, True),
    ("a contains b", {"a": vals("x"), "contains": frozenset({UNDEF_VAL}),
                      "b": frozenset({UNDEF_VAL})}, False),  # unsupported: always false
    ("{{a}} < 3", {"a": vals(1)}, True),               # template expanded first
    ("a.b < 3", {"a": vals({"b": 1})}, None),          # dotted paths are not modelled
])
def test_decide(cond, state, expected):
    assert decide(cond, state) is expected


@pytest.mark.parametrize("text,expected", [
    ("0", vals(0)),
    ("[1, 2]", vals([1, 2])),
    ("false", vals("false")),          # NameError -> string
    ("No previous attempts.", vals("No previous attempts.")),  # SyntaxError -> string
    ("len", None),                     # a builtin: eval returns a function
    ("1 + 1", None),                   # eval would compute: unknown
])
def test_eval_like_runtime(text, expected):
    assert _eval_like_runtime(text) == expected


# -- facts ------------------------------------------------------------------------

LOOP = """
- set_variable: {name: i, value: 0}
- while:
    condition: "i < N"
    steps:
      - task: {name: work, instruction: "Work.", save_as: out}
      - increment: i
- task: {name: use, instruction: "Use {{out}}."}
"""


def test_loop_with_literal_bound_runs():
    w = wf(LOOP.replace("N", "2"))
    assert len(path_facts(w).loops_run) == 1
    assert run_checks(w) == []


def test_parameters_are_unknown_by_default():
    w = wf(LOOP, params="parameters:\n  N: 2\n")
    assert not path_facts(w).loops_run
    assert [f.rule_id for f in run_checks(w)] == ["FC002"]
    # Opting in uses the YAML value.
    assert len(path_facts(w, assume_parameter_values=True).loops_run) == 1
    assert run_checks(w, assume_parameters=True) == []


def test_env_parameters_stay_unknown_even_when_assumed():
    w = wf(LOOP, params='parameters:\n  N: "${N:-2}"\n')
    assert w.env_parameters == {"N"}
    assert not path_facts(w, assume_parameter_values=True).loops_run


def test_max_iterations_zero_never_counts_as_running():
    w = wf(LOOP.replace("N", "2").replace('condition: "i < 2"',
                                          'condition: "i < 2"\n    max_iterations: 0'))
    assert not path_facts(w).loops_run


def test_loop_counter_reassigned_after_loop_still_sound():
    # The second arrival at the header (inside an outer loop) has i == 5, so
    # the inner loop is not proven to run every time.
    w = wf("""
    - set_variable: {name: i, value: 0}
    - for_each:
        variable: x
        in: xs
        steps:
          - while:
              condition: "i < 2"
              steps:
                - task: {name: work, instruction: "Work.", save_as: out}
                - increment: i
          - set_variable: {name: i, value: 5}
    """, params="parameters:\n  xs: [1, 2]\n")
    assert not path_facts(w).loops_run


def test_decided_if_and_switch():
    w = wf("""
    - set_variable: {name: mode, value: "b"}
    - if:
        condition: "mode == a"
        then:
          - task: {name: t1, instruction: "x", save_as: r}
        else:
          - task: {name: t2, instruction: "y", save_as: r2}
    - switch:
        variable: mode
        cases:
          "a": [{task: {name: s1, instruction: "x", save_as: q}}]
          "b": [{task: {name: s2, instruction: "y", save_as: q}}]
    - task: {name: use, instruction: "{{r2}} {{q}}"}
    """)
    facts = path_facts(w)
    # if: then-edge dead; switch: case a and default dead.
    assert len(facts.dead_edges) == 3
    assert run_checks(w) == []
    # Phase-one behaviour still warns on both.
    assert sorted(f.variable for f in run_checks(w, path_sensitive=False)) == ["q", "r2"]


def test_facts_only_remove_fc002():
    """Path facts feed the must analysis only: FC001 (may) is unchanged."""
    w = wf("""
    - set_variable: {name: go, value: 0}
    - if:
        condition: "go == 1"
        then:
          - task: {name: w, instruction: "x", save_as: v}
    - task: {name: use, instruction: "{{v}}"}
    """)
    ins = {(f.rule_id, f.variable) for f in run_checks(w, path_sensitive=False)}
    sen = {(f.rule_id, f.variable) for f in run_checks(w)}
    assert ins == {("FC002", "v")}
    # The then-branch is dead, so v is never written: the warning stays,
    # because the must analysis now sees no path that writes v.
    assert sen == {("FC002", "v")}
