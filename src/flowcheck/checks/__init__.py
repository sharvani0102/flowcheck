"""Check registry. Each check takes an ``Analysis`` and returns findings."""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from ..dataflow import FeasibilityOracle
from ..findings import Finding
from ..ir import Workflow
from . import (fc001_undefined, fc002_maybe_undefined, fc003_scope_leak,
               fc004_isolated_context, fc005_runtime_trap, fc006_discarded_output)
from .common import Analysis

CHECKS: Dict[str, Callable[[Analysis], List[Finding]]] = {
    fc001_undefined.RULE: fc001_undefined.check,
    fc002_maybe_undefined.RULE: fc002_maybe_undefined.check,
    fc003_scope_leak.RULE: fc003_scope_leak.check,
    fc004_isolated_context.RULE: fc004_isolated_context.check,
    fc005_runtime_trap.RULE: fc005_runtime_trap.check,
    fc006_discarded_output.RULE: fc006_discarded_output.check,
}


def run_checks(wf: Workflow, rules: Optional[List[str]] = None,
               oracle: Optional[FeasibilityOracle] = None,
               path_sensitive: bool = True,
               assume_parameters: bool = False) -> List[Finding]:
    """Run the selected rules.

    ``path_sensitive=False`` reproduces phase one, which assumes every branch
    can be taken and every loop can run zero times. ``assume_parameters=True``
    lets the path analysis use the YAML's parameter values (see paths.py).
    """
    an = Analysis(wf, oracle, path_sensitive=path_sensitive,
                  assume_parameters=assume_parameters)
    out: List[Finding] = []
    seen = set()
    for rule, fn in CHECKS.items():
        if rules is not None and rule not in rules:
            continue
        for f in fn(an):
            if f.key in seen:
                continue
            seen.add(f.key)
            out.append(f)
    out.sort(key=lambda f: (f.line or 0, f.rule_id, f.node_id, f.variable or ""))
    return out
