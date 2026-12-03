"""Evaluation (phase two; phase one's outputs are kept unchanged as a record).

    python scripts/evaluate.py

Writes:
  results/phase2_eval.json   source of truth (one record per workflow + summaries)
  docs/phase2-results.md     tables rendered from that JSON (never hand-edit)
  results/demo.txt           CLI output on one failed and one passed workflow

Hand-written review input (validated here, the run fails if it is
incomplete or contradicts the findings):
  results/annotations/lean4agent_problems.yaml
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List

import yaml

ROOT = Path(__file__).resolve().parents[1]
REF = ROOT / "reference" / "Lean4Agent"
sys.path.insert(0, str(ROOT / "src"))

from flowcheck import __version__, check_file  # noqa: E402
from flowcheck.cli import main as cli_main  # noqa: E402
from flowcheck.checks import run_checks  # noqa: E402
from flowcheck.crosscheck import benchmark_pairs, compare_all  # noqa: E402
from flowcheck.mutate import GENERATORS, detected, generate  # noqa: E402
from flowcheck.parser import parse_file, parse_text  # noqa: E402
from flowcheck.paths import path_facts  # noqa: E402

SPEC_RULES = {"FC001", "FC002", "FC003", "FC004"}
OUT_JSON = ROOT / "results" / "phase2_eval.json"
OUT_MD = ROOT / "docs" / "phase2-results.md"
OUT_DEMO = ROOT / "results" / "demo.txt"
ANNOTATIONS = ROOT / "results" / "annotations" / "lean4agent_problems.yaml"
AGENTSPEX_REVIEW = ROOT / "results" / "annotations" / "agentspex_review.yaml"
AGENTSPEX_DIR = REF / "AgentSPEX" / "workflows"
CROSSCHECK = ROOT / "tests" / "crosscheck" / "expected_mismatches.yaml"
DEMO_FILES = ["experiments/SWE_bench_verified/failed_workflow_3.yaml",
              "experiments/SWE_bench_verified/passed_workflow_1.yaml"]


class EvalError(Exception):
    pass


def rel(p: Path) -> str:
    return str(Path(p).resolve().relative_to(REF.resolve()))


def verdict(findings: List[Dict[str, Any]]) -> str:
    if any(f["severity"] == "error" for f in findings):
        return "fail"
    if findings:
        return "warn"
    return "pass"


def reference_commit() -> str:
    out = subprocess.run(["git", "-C", str(REF), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


# -- 4a: benchmark workflows -------------------------------------------------

def run_benchmarks() -> List[Dict[str, Any]]:
    records = []
    for label, yaml_path, _ in benchmark_pairs(REF):
        bench, stem = label.split("/")
        res = check_file(str(yaml_path))
        if res.parse_error:
            raise EvalError(f"{label}: parse error: {res.parse_error}")
        findings = [f.to_dict() for f in res.findings]
        spec = [f for f in findings if f["rule_id"] in SPEC_RULES]
        records.append({
            "id": label,
            "benchmark": {"swe": "SWE-Bench Verified", "elaip": "ELAIP-Bench"}[bench],
            "file": rel(yaml_path),
            "lean4agent_label": "passed" if stem.startswith("passed") else "failed",
            "verdict": verdict(findings),
            "verdict_spec_rules": verdict(spec),
            "counts": dict(Counter(f["rule_id"] for f in findings)),
            "findings": findings,
        })
    return records


def agreement(records: List[Dict[str, Any]], key: str, flag: str) -> Dict[str, int]:
    """Confusion counts with 'failed' as the positive class.

    flag = "errors": flagged means verdict fail; flag = "any": fail or warn.
    """
    flagged_v = {"errors": {"fail"}, "any": {"fail", "warn"}}[flag]
    c = Counter()
    for r in records:
        flagged = r[key] in flagged_v
        pos = r["lean4agent_label"] == "failed"
        c[("TP" if flagged else "FN") if pos else ("FP" if flagged else "TN")] += 1
    return {k: c.get(k, 0) for k in ("TP", "FN", "FP", "TN")}


def _match(f: Dict[str, Any], rule: str, node: str, var: Any = None) -> bool:
    return f["rule_id"] == rule and f["node_name"] == node and (var is None or f["variable"] == var)


def review_problems(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    ann = yaml.safe_load(ANNOTATIONS.read_text())
    by_id = {r["id"]: r for r in records}
    failed_ids = [r["id"] for r in records if r["lean4agent_label"] == "failed"]
    missing = set(failed_ids) - set(ann["problems"])
    if missing:
        raise EvalError(f"no documented-problem review for: {sorted(missing)}")
    out = {}
    for wid, entry in ann["problems"].items():
        findings = by_id[wid]["findings"]
        items = []
        for it in entry["items"]:
            cls = it["classification"]
            if cls not in ("caught", "needs-annotations", "flowcheck-gap"):
                raise EvalError(f"{wid}: bad classification {cls!r}")
            if cls == "caught":
                exp = it.get("expect") or []
                if not exp:
                    raise EvalError(f"{wid}: 'caught' without expected findings: {it['text']}")
                for e in exp:
                    if not any(_match(f, e["rule"], e["node"], e.get("var")) for f in findings):
                        raise EvalError(f"{wid}: claimed caught but no finding {e}")
            items.append(dict(it))
        for x in entry.get("extra_findings") or []:
            if not any(_match(f, x["rule"], x["node"]) for f in findings):
                raise EvalError(f"{wid}: extra finding not present: {x}")
        out[wid] = {k: v for k, v in entry.items() if k != "items"} | {"items": items}
    # every finding on a passed workflow must be reviewed
    reviews = ann.get("passed_findings") or []
    for r in records:
        if r["lean4agent_label"] != "passed":
            continue
        for f in r["findings"]:
            if not any(v["workflow"] == r["id"] and _match(f, v["rule"], v["node"], v.get("var"))
                       for v in reviews):
                raise EvalError(f"unreviewed finding on passed workflow {r['id']}: "
                                f"{f['rule_id']} {f['node_name']} {f['variable']}")
    for v in reviews:
        rec = by_id[v["workflow"]]
        if not any(_match(f, v["rule"], v["node"], v.get("var")) for f in rec["findings"]):
            raise EvalError(f"stale passed-finding review: {v}")
    totals = Counter(it["classification"] for e in out.values() for it in e["items"])
    return {"workflows": out, "totals": dict(totals), "passed_findings": reviews}


def crosscheck_summary() -> Dict[str, Any]:
    doc = yaml.safe_load(CROSSCHECK.read_text())
    computed = {m.key for m in compare_all(REF)}
    listed = {(e["workflow"], e["kind"], e["node"], e["detail"]) for e in doc["mismatches"]}
    if computed != listed:
        raise EvalError("cross-check mismatches differ from the reviewed list; "
                        "run pytest tests/test_crosscheck.py")
    per = Counter((e["workflow"], e["category"]) for e in doc["mismatches"])
    return {
        "total": len(doc["mismatches"]),
        "by_category": dict(Counter(e["category"] for e in doc["mismatches"])),
        "by_workflow": {w: {c: n for (w2, c), n in per.items() if w2 == w}
                        for w in sorted({e["workflow"] for e in doc["mismatches"]})},
        "categories": doc["categories"],
    }


# -- 4b: mutations ---------------------------------------------------------

def run_mutations(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_type = {k: {"mutants": 0, "detected": 0} for k in GENERATORS}
    misses, per_workflow = [], {}
    for label, yaml_path, _ in benchmark_pairs(REF):
        if not label.split("/")[1].startswith("passed"):
            continue
        wf = parse_file(yaml_path)
        original = {f.key for f in run_checks(wf)}
        counts = Counter()
        for m in generate(wf):
            mwf = parse_text(m.text(), str(yaml_path))
            ok = detected(m, original, run_checks(mwf))
            by_type[m.kind]["mutants"] += 1
            by_type[m.kind]["detected"] += int(ok)
            counts[m.kind] += 1
            if not ok:
                misses.append({"workflow": label, "kind": m.kind, "expected": m.expect_rule,
                               "description": m.description})
        per_workflow[label] = dict(counts)
    for v in by_type.values():
        v["recall"] = round(v["detected"] / v["mutants"], 3) if v["mutants"] else None
    originals = [r for r in records if r["lean4agent_label"] == "passed"]
    return {
        "by_type": by_type,
        "per_workflow": per_workflow,
        "misses": misses,
        "originals": {
            "workflows": len(originals),
            "with_any_finding": sum(1 for r in originals if r["findings"]),
            "with_errors": sum(1 for r in originals if r["verdict"] == "fail"),
        },
    }


# -- 4c: AgentSPEX example workflows -----------------------------------------

def run_agentspex() -> Dict[str, Any]:
    review = yaml.safe_load(AGENTSPEX_REVIEW.read_text())
    reviews = review["findings"]
    files, used = [], set()
    for path in sorted(AGENTSPEX_DIR.rglob("*.yaml")):
        res = check_file(str(path))
        if res.parse_error:
            raise EvalError(f"{rel(path)}: parse error: {res.parse_error}")
        name = str(path.relative_to(AGENTSPEX_DIR))
        out = []
        for f in res.findings:
            d = f.to_dict()
            match = [i for i, v in enumerate(reviews)
                     if v["file"] == name and _match(d, v["rule"], v["node"], v.get("var"))]
            if not match:
                raise EvalError(f"unreviewed AgentSPEX finding: {name} {f.rule_id} "
                                f"{f.node_name} {f.variable}")
            used.update(match)
            v = reviews[match[0]]
            if v["verdict"] not in ("real", "false-positive", "unsure"):
                raise EvalError(f"bad verdict {v['verdict']!r} for {name}")
            out.append(d | {"review": v["verdict"], "review_reasoning": v["reasoning"]})
        files.append({"file": rel(path), "findings": out})
    stale = [reviews[i] for i in range(len(reviews)) if i not in used]
    if stale:
        raise EvalError(f"stale AgentSPEX reviews: {stale}")
    by_rule = Counter((f["rule_id"], f["review"]) for x in files for f in x["findings"])
    return {
        "files": files,
        "totals": dict(Counter(f["review"] for x in files for f in x["findings"])),
        "by_rule": {f"{r} {v}": n for (r, v), n in sorted(by_rule.items())},
        "missed_issues": review.get("missed_issues") or [],
        "no_findings_review": review.get("no_findings_review", ""),
    }


# -- phase two: path analysis -------------------------------------------------

PATH_MODES = (("phase one (path-insensitive)", {"path_sensitive": False}),
              ("phase two (default)", {}),
              ("phase two, --assume-parameters", {"assume_parameters": True}))


def run_path_analysis(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """FC002 warnings under each mode, and the facts behind the difference."""
    files = [(r["id"], REF / r["file"], r["lean4agent_label"]) for r in records]
    files += [(str(p.relative_to(AGENTSPEX_DIR)), p, "agentspex")
              for p in sorted(AGENTSPEX_DIR.rglob("*.yaml"))]
    rows, totals = [], Counter()
    for label, path, group in files:
        counts = {}
        for mode, kw in PATH_MODES:
            res = check_file(str(path), **kw)
            counts[mode] = sum(1 for f in res.findings if f.rule_id == "FC002")
            totals[mode] += counts[mode]
        wf = parse_file(path)
        facts = {
            "default": sorted(path_facts(wf).reasons.values()),
            "assume_parameters": sorted(path_facts(wf, True).reasons.values()),
        }
        if any(counts.values()) or facts["default"] or facts["assume_parameters"]:
            rows.append({"workflow": label, "group": group, "fc002": counts, "facts": facts})
    return {"modes": [m for m, _ in PATH_MODES], "rows": rows, "totals": dict(totals)}


# -- demo -----------------------------------------------------------------

def make_demo() -> str:
    parts = []
    import os
    cwd = os.getcwd()
    os.chdir(REF)
    try:
        for f in DEMO_FILES:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main([f])
            parts.append(f"$ flowcheck {f}\n{buf.getvalue()}[exit code {code}]\n")
    finally:
        os.chdir(cwd)
    header = ("FlowCheck demo (run from reference/Lean4Agent, commit "
              f"{reference_commit()}; flowcheck {__version__})\n"
              "One workflow Lean4Agent rejects and one it accepts.\n\n")
    return header + "\n".join(parts)


# -- markdown -------------------------------------------------------------

def md_escape(s: Any) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def short_finding(f: Dict[str, Any]) -> str:
    var = f" `{f['variable']}`" if f.get("variable") else ""
    sev = "E" if f["severity"] == "error" else "W"
    return f"{f['rule_id']}({sev}){var} @ {md_escape(f['node_name'])}"


def render(data: Dict[str, Any]) -> str:
    L: List[str] = []
    a = L.append
    a("# FlowCheck phase two: results")
    a("")
    a("> Generated by `scripts/evaluate.py` from `results/phase1_eval.json`. Do not edit by hand.")
    a("")
    a(f"FlowCheck {data['flowcheck_version']}, Lean4Agent reference commit "
      f"`{data['reference_commit']}`. Rules: FC001-FC004 are the original spec; FC005 "
      "(runtime traps) and FC006 (discarded output, phase two) are additions and are "
      "reported separately where it matters. Phase one's results are kept in "
      "`docs/phase1-results.md`. "
      "**E** = error (certain from the YAML), **W** = warning (heuristic or path-insensitive).")
    a("")
    if not data.get("fc004_implemented"):
        a("**Status:** FC004 (isolated context) is not implemented yet in this run, so problems "
          "that only FC004 could catch are listed as gaps for now.")
        a("")

    # 4a
    a("## 4a. The 12 labelled benchmark workflows")
    a("")
    a("Verdict: `fail` = at least one error, `warn` = warnings only, `pass` = no findings. "
      "\"Spec rules\" ignores FC005 and FC006.")
    a("")
    a("| Workflow | Lean4Agent label | Verdict (all rules) | Verdict (spec rules FC001-FC004) | Findings |")
    a("|---|---|---|---|---|")
    for r in data["benchmarks"]:
        fs = "<br>".join(short_finding(f) for f in r["findings"]) or "none"
        a(f"| `{r['id']}` | {r['lean4agent_label']} | {r['verdict']} | {r['verdict_spec_rules']} | {fs} |")
    a("")
    a("### Agreement with Lean4Agent's labels")
    a("")
    a("Positive class = Lean4Agent rejects the workflow (`failed`). TP = failed and flagged, "
      "FN = failed and not flagged, FP = passed and flagged, TN = passed and not flagged.")
    a("")
    a("| Rules | Flagged means | TP | FN | FP | TN |")
    a("|---|---|---|---|---|---|")
    for row in data["agreement"]:
        c = row["counts"]
        a(f"| {row['rules']} | {row['flag']} | {c['TP']} | {c['FN']} | {c['FP']} | {c['TN']} |")
    a("")

    # documented problems
    pr = data["lean4agent_problems"]
    a("### Problems Lean4Agent documents for its failed workflows")
    a("")
    t = pr["totals"]
    a(f"Totals: **caught {t.get('caught', 0)}**, needs per-step annotations (future work) "
      f"{t.get('needs-annotations', 0)}, FlowCheck gap {t.get('flowcheck-gap', 0)}.")
    a("")
    for wid, e in pr["workflows"].items():
        a(f"#### `{wid}`")
        a("")
        a(f"Source: `{e['source']}`. Lean4Agent verdict: {e['lean_verdict']}.")
        if e.get("stale"):
            a("")
            a(f"**Note:** {md_escape(e['stale'])}")
        a("")
        a("| Documented problem | Classification | Reasoning |")
        a("|---|---|---|")
        for it in e["items"]:
            a(f"| {md_escape(it['text'])} | {it['classification']} | {md_escape(it['reasoning'])} |")
        if e.get("extra_findings"):
            a("")
            a("Problems FlowCheck reports that Lean4Agent doesn't list:")
            a("")
            for x in e["extra_findings"]:
                a(f"- **{x['rule']}** at `{md_escape(x['node'])}`: {md_escape(x['note'])}")
        a("")

    a("### Findings on passed workflows")
    a("")
    pf = pr["passed_findings"]
    if not pf:
        a("None.")
    else:
        a("| Workflow | Finding | Review | Reasoning |")
        a("|---|---|---|---|")
        for v in pf:
            var = f" `{v['var']}`" if v.get("var") else ""
            a(f"| `{v['workflow']}` | {v['rule']}{var} @ {md_escape(v['node'])} | "
              f"{v['verdict']} | {md_escape(v['reasoning'])} |")
    a("")

    a("### All findings in full")
    a("")
    for r in data["benchmarks"]:
        if not r["findings"]:
            continue
        a(f"**`{r['file']}`**")
        a("")
        for f in r["findings"]:
            a(f"- line {f['line']}: {f['severity']} **{f['rule_id']}** [{md_escape(f['node_name'])}] "
              f"{md_escape(f['message'])}  ")
            if f.get("hint"):
                a(f"  hint: {md_escape(f['hint'])}")
        a("")

    # 4b
    mu = data["mutations"]
    a("## 4b. Mutation testing")
    a("")
    a("Bugs were injected into the 6 passed workflows (`src/flowcheck/mutate.py`). A mutant is "
      "created only where its expected rule is known from the workflow's structure, and it "
      "counts as detected when a new finding with that rule (and variable, or node for FC004) "
      "appears. Structural recall is high by construction: the mutants are exactly the "
      "patterns the dataflow rules define. FC004's recall measures its phrase heuristic.")
    a("")
    a("| Mutation | Expected rule | Mutants | Detected | Recall |")
    a("|---|---|---|---|---|")
    rule_of = {"delete-producer": "FC001", "rename-read": "FC001",
               "remove-branch-write": "FC002", "move-reader-before-writer": "FC001",
               "parallel-no-export": "FC003", "step-to-task": "FC004",
               "drop-loop-save": "FC006"}
    for k, v in mu["by_type"].items():
        rec = "n/a (no applicable site)" if v["recall"] is None else f"{v['recall']:.0%}"
        a(f"| {k} | {rule_of[k]} | {v['mutants']} | {v['detected']} | {rec} |")
    o = mu["originals"]
    a("")
    a(f"Flag rate on the unmutated originals: {o['with_any_finding']} of {o['workflows']} "
      f"passed workflows have at least one finding, {o['with_errors']} of {o['workflows']} "
      "at least one error (reviewed in 4a).")
    a("")
    if mu["by_type"]["remove-branch-write"]["mutants"] == 0:
        a("`remove-branch-write` has no applicable site in the passed workflows: no variable "
          "is written on every arm of an `if`/`switch` and read afterwards without being "
          "defined before it (the switch arms all write `final_response`, which nothing "
          "reads). FC002 on this pattern is covered by the fixtures in `tests/fixtures/fc002/`.")
        a("")
    if mu["misses"]:
        a("Missed mutants:")
        a("")
        a("| Workflow | Mutation | Description |")
        a("|---|---|---|")
        for x in mu["misses"]:
            a(f"| `{x['workflow']}` | {x['kind']} | {md_escape(x['description'])} |")
        a("")
        if all(x["kind"] == "step-to-task" for x in mu["misses"]):
            a("Every miss is an FC004 miss: these steps refer to earlier work with wording outside "
              "the fixed phrase list (\"Now that you've explored the repository\", \"the code "
              "you've read\", \"Now that you've reproduced the issue\", \"Continue exploring\", "
              "\"Based on the reproduction and your codebase exploration\"). The list was fixed "
              "before evaluation and is deliberately not extended here; a broader pattern "
              "(\"you've <verb>\", \"your <noun>\") is a phase-two item.")
            a("")
    a("| Workflow | Mutants by type |")
    a("|---|---|")
    for w, c in mu["per_workflow"].items():
        a(f"| `{w}` | " + (", ".join(f"{k} {n}" for k, n in c.items()) or "none") + " |")
    a("")

    # 4c
    ax = data["agentspex"]
    a("## 4c. AgentSPEX example workflows")
    a("")
    n_files = len(ax["files"])
    n_find = sum(len(x["findings"]) for x in ax["files"])
    t = ax["totals"]
    a(f"{n_files} YAML files in `AgentSPEX/workflows/` (including `deep_research_with_module/` "
      f"and `slack_templates/default.yaml`, which is a workflow). {n_find} findings, each "
      f"reviewed by reading the YAML: **real {t.get('real', 0)}**, false positive "
      f"{t.get('false-positive', 0)}, unsure {t.get('unsure', 0)}.")
    a("")
    a("| Rule | Review | Count |")
    a("|---|---|---|")
    for k, n in ax["by_rule"].items():
        r, v = k.split(" ", 1)
        a(f"| {r} | {v} | {n} |")
    a("")
    a("| File | Line | Finding | Review | Reasoning |")
    a("|---|---|---|---|---|")
    for x in ax["files"]:
        name = x["file"].replace("AgentSPEX/workflows/", "")
        if not x["findings"]:
            a(f"| `{name}` | | none | | |")
        for f in x["findings"]:
            a(f"| `{name}` | {f['line']} | {short_finding(f)} | {f['review']} | "
              f"{md_escape(f['review_reasoning'])} |")
    a("")
    a(f"Files with no findings: {md_escape(ax['no_findings_review'])}")
    a("")
    if ax["missed_issues"]:
        a("Issues found while reviewing that FlowCheck does not report:")
        a("")
        for m in ax["missed_issues"]:
            a(f"- `{m['file']}:{m['line']}`: {md_escape(m['issue'])}")
        a("")

    # path analysis
    pa = data["path_analysis"]
    a("## Phase two: path analysis")
    a("")
    a("FC002 (maybe-undefined) warnings under each mode, on the 12 benchmark workflows and "
      "the AgentSPEX examples. Phase one assumed every loop can run zero times and every "
      "branch can be taken. Phase two (`src/flowcheck/paths.py`) evaluates conditions with "
      "AgentSPEX's own rules over the values `set_variable`/`increment` can produce, and "
      "drops a warning only when every possible value proves the skipping path is never "
      "taken. Parameters are unknown inputs by default, because runners overwrite them; "
      "`--assume-parameters` uses the YAML values. Only rows with a warning or a proven "
      "fact are shown.")
    a("")
    a("| Workflow | " + " | ".join(pa["modes"]) + " | Proven facts (default) | Extra facts with --assume-parameters |")
    a("|---|" + "---|" * len(pa["modes"]) + "---|---|")
    for r in pa["rows"]:
        extra = sorted(set(r["facts"]["assume_parameters"]) - set(r["facts"]["default"]))
        a(f"| `{r['workflow']}` | " + " | ".join(str(r["fc002"][m]) for m in pa["modes"]) +
          f" | {md_escape('; '.join(r['facts']['default']) or '-')} | "
          f"{md_escape('; '.join(extra) or '-')} |")
    a("| **Total** | " + " | ".join(f"**{pa['totals'].get(m, 0)}**" for m in pa["modes"]) +
      " | | |")
    a("")

    # cross-check
    cc = data["crosscheck"]
    a("## Graph cross-check against Lean4Agent's IR")
    a("")
    a(f"FlowCheck's parsed nodes, edges, reads and writes were compared with the 12 IR files "
      f"in `FormalAgentLib/VerificationExamples/`. **{cc['total']} differences**, every one "
      "reviewed in `tests/crosscheck/expected_mismatches.yaml`; `pytest` fails if that list "
      "and the computed differences ever disagree. None is a FlowCheck bug.")
    a("")
    a("| Category | Count | Explanation |")
    a("|---|---|---|")
    for cat, n in sorted(cc["by_category"].items(), key=lambda kv: -kv[1]):
        a(f"| {cat} | {n} | {md_escape(cc['categories'][cat])} |")
    a("")
    a("| Workflow | Differences by category |")
    a("|---|---|")
    for w, cats in cc["by_workflow"].items():
        a(f"| `{w}` | " + ", ".join(f"{c} {n}" for c, n in sorted(cats.items())) + " |")
    a("")
    return "\n".join(L) + "\n"


def main() -> int:
    try:
        records = run_benchmarks()
        data = {
            "flowcheck_version": __version__,
            "reference_commit": reference_commit(),
            "fc004_implemented": True,
            "benchmarks": records,
            "agreement": [
                {"rules": rules, "flag": flag,
                 "counts": agreement(records, key, flag)}
                for rules, key in (("all (FC001-FC006)", "verdict"),
                                   ("spec (FC001-FC004)", "verdict_spec_rules"))
                for flag in ("errors", "any")
            ],
            "lean4agent_problems": review_problems(records),
            "mutations": run_mutations(records),
            "agentspex": run_agentspex(),
            "path_analysis": run_path_analysis(records),
            "crosscheck": crosscheck_summary(),
        }
    except EvalError as e:
        print(f"evaluation failed: {e}", file=sys.stderr)
        return 1
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(data, indent=2) + "\n")
    OUT_MD.write_text(render(data))
    OUT_DEMO.write_text(make_demo())
    print(f"wrote {OUT_JSON.relative_to(ROOT)}, {OUT_MD.relative_to(ROOT)}, "
          f"{OUT_DEMO.relative_to(ROOT)}")
    for row in data["agreement"]:
        print(row["rules"], row["flag"], row["counts"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
