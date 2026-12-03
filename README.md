# FlowCheck

**A static checker for AI agent workflows.** FlowCheck finds the steps in a workflow that
depend on information they were never given, before you spend a single LLM call running it.

## The problem
An agent workflow is a sequence of LLM steps: each step reads variables that earlier steps
wrote. When a step reads something no earlier step produced, nothing crashes. AgentSPEX
sends the unresolved `{{variable}}` placeholder to the model as literal text, and the model
guesses. You pay for the whole run and get a worse answer without knowing why.

FlowCheck is pure Python, deterministic, and makes no LLM calls. It checks all 28 workflows
used in its evaluation in well under a second.

## Install
Python 3.10 or newer.

```bash
git clone https://github.com/sharvani0102/flowcheck
cd flowcheck
python -m venv venv
venv/bin/pip install -e '.[dev]'
```

The only runtime dependency is PyYAML; pytest is for development.

On macOS, name the virtual environment `venv/` rather than `.venv/`. macOS can set the
"hidden" flag on files inside dot-directories, and Python 3.12 skips hidden `.pth` files,
which breaks an editable install.

## Usage
```bash
flowcheck path/to/workflow.yaml [more files or directories] [--format text|json] [--rules FC001,FC004]
          [--assume-parameters] [--path-insensitive]
```

- `--assume-parameters`: treat the YAML's `parameters:` values as the values the workflow
  runs with. By default they are unknown inputs, because runners and calling workflows
  overwrite them. This only affects which loops and branches FlowCheck can prove are taken.
- `--path-insensitive`: phase-one behaviour. Assume every branch can be taken and every loop
  can run zero times.

Directories are searched for `*.yaml` / `*.yml`. Exit code 0 means no errors, 1 means errors
were found, and 2 means at least one file could not be parsed. Warnings don't change the
exit code.

Excerpt of the output for one of Lean4Agent's rejected workflows:

```
$ flowcheck experiments/SWE_bench_verified/failed_workflow_3.yaml
...
experiments/SWE_bench_verified/failed_workflow_3.yaml:109: warning FC004 [candidate_file_list (task)] var 'candidate_files_report': its instruction names 'candidate_files_report' in plain text, referring to earlier work, but this is a task, which has no conversation history ...
    hint: pass the earlier result explicitly, e.g. {{candidate_files_report}}
experiments/SWE_bench_verified/failed_workflow_3.yaml:184: error FC005 [switch (no variable) (switch)] this switch has no string 'variable' key, so AgentSPEX looks up None, no case ever matches, and it always runs 'default' ...
    hint: use 'variable: <name>' (quote YAML keys like 'on')
...
```

`--format json` prints every finding with its rule, severity, node, line, variable,
message and hint. Full sample output is in [results/demo.txt](results/demo.txt).

## What FlowCheck checks
**Error** means the problem is certain from the YAML. **Warning** means it is heuristic, or
depends on a path FlowCheck can't prove is taken.

| Rule | Severity | Catches |
|---|---|---|
| FC001 undefined-read | error | A step reads a variable that no reachable earlier step writes and that isn't a parameter or built-in. This includes `{{ x }}` with spaces, which AgentSPEX never substitutes, and a dotted `for_each: in: a.b`, which it looks up as one flat key. |
| FC002 maybe-undefined | warning | A variable is written on some paths to the reader but not all, e.g. only in one branch, or only inside a loop that may run zero times. Paths FlowCheck can prove are never taken are ignored (see [Path analysis](#path-analysis)). |
| FC003 scope-leak | error | A value written inside a list-form `parallel` block, a sibling parallel branch, or a called module is read outside it without being exported (`save_as` / `save_results_as`). |
| FC004 isolated-context | warning | A node that can't see earlier work refers to it: a `task`, or a `step` with no earlier `step` in its conversation history, that receives no earlier output through `{{...}}`. |
| FC005 runtime-trap | error | A construct AgentSPEX silently mis-executes: an unsupported step type (skipped), a `switch` without a `variable` (always `default`), a condition outside the supported grammar such as `contains` (always false), a module-form `parallel` with no `max_workers` (crashes), a non-integer `for_each` `limit` (crashes), a `while` `max_iterations` that isn't a number (crashes) or is below 1 (never runs). |
| FC006 discarded-output | warning | A `task` inside a loop has no `save_as`, and nothing reads `prev_output` after it, so its answer is lost on every iteration. A warning, because a task may do its work through tools. |

FC001–FC004 are the original phase-one spec. FC005 was added after reading the AgentSPEX
source turned up these traps. FC006 and the loop-limit checks in FC005 were added in phase
two, to close gaps found in the phase-one evaluation.

Loops and `if`/`switch` branches are not scopes in AgentSPEX: they share one context, so a
value written inside them is still visible afterwards. FlowCheck reports those cases only
when some path skips the write (FC002). Every rule follows the runtime semantics written
up, with source citations, in [docs/agentspex-semantics.md](docs/agentspex-semantics.md).

### Path analysis
Phase one assumed every `while` loop might run zero times. That caused all three FC002
false positives on the benchmarks, in loops like this one:

```yaml
- set_variable: {name: recheck_count, value: 0}
- while:
    condition: "recheck_count < 3"
    steps: [ ... save_as: option_judgment ... ]
- task: { instruction: "... {{option_judgment}} ..." }   # phase one: "may be undefined"
```

Phase two ([paths.py](src/flowcheck/paths.py)) tracks the values that `set_variable` and
`increment` give the variables used in conditions. It then evaluates each `if`, `switch` and
`while` condition with AgentSPEX's own rules (numeric-or-string comparison, `and`/`or`,
undefined names as string literals) over every combination of possible values. A loop
counts as always running only if its condition is true on every first arrival. A branch
counts as dead only if no possible value takes it. The definite-assignment analysis then
ignores those paths.

It is sound by construction. Anything it can't follow counts as unknown and keeps the
warning, as in phase one: LLM output, dotted paths, `eval` that computes, or more than 8
possible values. The path facts only feed FC002, so they can remove warnings but never add
findings.

**Parameters are unknown by default.** Lean4Agent's benchmark runner overwrites
`parameters:` before every run (`experiments/elaipbench/instance.py:137-142`), and a calling
workflow passes its own. So `while fix_attempt < max_fix_attempts` with `max_fix_attempts: 3`
is only proven to run under `--assume-parameters`. `${VAR:-default}` values stay unknown even
then.

No SMT solver is needed. The condition grammar has no arithmetic, only comparisons joined by
`and`/`or`, and each variable has a small finite set of possible values, so enumerating them
decides every condition exactly. The `FeasibilityOracle` hook is still there for richer
reasoning later.

### FC004 is a heuristic
FC004 looks for a small, fixed list of phrases that refer to earlier work ("your fix", "the
previous", "you found", "above", ...; the full list is in
[`checks/fc004_isolated_context.py`](src/flowcheck/checks/fc004_isolated_context.py)). It
also looks for an upstream variable named in plain text, such as `Source: question_analysis`,
without being templated. The list was committed before FC004 was run on any benchmark.

Expect both kinds of mistake:
- **Missed references.** Wording outside the list ("Now that you've explored the
  repository") is not recognised. In mutation testing FC004 found 7 of 12 injected cases.
- **False alarms.** It can't tell a backward reference from a forward one ("verify your fix
  works", in a step's own to-do list).
- **Tools as a side channel.** A task can read files earlier steps wrote (`fs_read`, shell,
  `git diff`), which a static check can't see.

## Results
Full tables, generated from `results/phase2_eval.json`:
[docs/phase2-results.md](docs/phase2-results.md). Phase one's results are kept in
[docs/phase1-results.md](docs/phase1-results.md).

**What phase two changed:**

| | Phase one | Phase two |
|---|---|---|
| FC002 false positives on the benchmarks | 3 | 1 (0 with `--assume-parameters`) |
| Lean4Agent's documented problems caught | 6 of 17 | 8 of 17 |
| Problems visible in the YAML that no rule covers | 3 | 1 |
| AgentSPEX example issues missed in review | 1 | 0 |

**Lean4Agent's 12 labelled workflows** (6 rejected by Lean4Agent, 6 accepted):

| Rules counted | Rejected workflows flagged | Accepted workflows flagged |
|---|---|---|
| Errors only (certain), FC001–FC006 | 3 of 6 | 1 of 6 |
| Errors or warnings, FC001–FC006 | 5 of 6 | 4 of 6 |
| Errors only, FC001–FC004 | 1 of 6 | 1 of 6 |

- **ELAIP `failed_workflow_3` now passes, correctly.** Its only phase-one finding was the FC002
  false positive the path analysis removes. The one problem Lean4Agent documents for it is
  about the meaning of an output (and refers to steps its YAML no longer has), which needs
  annotations.
- **Two of the four flagged "accepted" workflows contain real bugs Lean4Agent misses.**
  - ELAIP-Bench `passed_workflow_3` loops over `in: question_keywords.keywords`. AgentSPEX looks
    that up as one flat key, so the loop runs once over the literal string (FC001).
  - ELAIP-Bench `passed_workflow_1` has a task that says "Source: question_analysis" but never
    receives it (FC004).
- **The other two are false positives (all warnings).**
  - SWE-Bench `passed_workflow_3`: the fix loop's bound is the parameter `max_fix_attempts`,
    which a runner could set to 0. The FC002 warning goes away with `--assume-parameters`. Its
    `revert_changes` task has no `save_as` because it works through tools (FC006).
  - SWE-Bench `passed_workflow_2`: "your fix" in a first step's to-do list (FC004).
- **Bugs Lean4Agent doesn't report.** Two rejected SWE-Bench workflows contain `contains`
  conditions that are always false and a `switch: on:` that YAML reads as a boolean, so whole
  branches can never run (FC005).
- **Lean4Agent's documented problems.** Of the 17 problems Lean4Agent lists for its rejected
  workflows, FlowCheck catches 8. FC006 adds the two looped tasks whose results "evaporate"
  (`probe_edge_case`, `inspect_candidate`). 8 need per-step annotations, and 1 is a FlowCheck
  gap: a step that needs earlier exploration without saying so.

**Mutation testing** (bugs injected into the 6 accepted workflows):

| Mutation | Recall |
|---|---|
| delete the producer of a later-read variable (FC001) | 18 of 18 |
| rename a read to an unwritten name (FC001) | 101 of 101 |
| move a reader before its writer (FC001) | 13 of 13 |
| wrap a producer in `parallel` with no export (FC003) | 18 of 18 |
| turn a history-dependent `step` into a `task` (FC004) | 7 of 12 |
| remove `save_as` from a task in a loop (FC006) | 10 of 10 |
| remove a write from one branch (FC002) | no applicable site in these workflows |

Structural recall is high by construction; the FC004 row measures its phrase heuristic.

**AgentSPEX's own example workflows** (16 files): 26 findings, all reviewed as real issues.
Most of them are steps of types the current interpreter has dropped (`save`, `synthesize`,
`discover`, `evaluate`), which it silently skips. The non-integer `for_each` `limit` that
phase one missed is now reported (FC005).

**Graph cross-check.** FlowCheck's parsed graph was compared with Lean4Agent's IR for all
12 workflows. All 103 differences are reviewed in
[tests/crosscheck/expected_mismatches.yaml](tests/crosscheck/expected_mismatches.yaml), and
none is a FlowCheck error. They come from Lean4Agent's IR being linearised or hand-abstracted,
and from two IR files that are stale relative to their YAML.

## Limitations
- **Path analysis follows values, not meaning.** It proves a loop runs or a branch is dead
  only from `set_variable`/`increment` values (and parameters, with `--assume-parameters`).
  A condition on an LLM's answer is unknown, so both outcomes are assumed. It also doesn't
  correlate branches: two `if`s on the same unknown flag are treated as independent.
- **Variables, not fields.** `{{a.b.c}}` is checked as a read of `a`. Whether the value has a
  field `b`, or matches a JSON schema, is out of scope for phase one.
- **No per-step pre/postconditions.** Problems about what a step's output means ("the
  evidence isn't grounded", "the verification is stale") need annotations like Lean4Agent's.
- **Modules are checked one file at a time.** A module's declared `parameters` are treated
  as defined. Module internals are read only to explain FC003 findings in the caller.
- **Not modelled:** checkpoint resume, `max_workflow_steps` truncation, the runtime's
  continue-after-error behaviour, and work passed between steps through files.
- **FC006 covers looped tasks only.** A task outside a loop with no `save_as` often acts
  through tools, and its answer is still in `prev_output` for the next step, so it isn't
  flagged.

## Reproducing the evaluation
The evaluation and the cross-check test read Lean4Agent as reference material:

```bash
GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 https://github.com/RickySkywalker/Lean4Agent reference/Lean4Agent
venv/bin/pytest                      # unit tests, rule fixtures, graph cross-check
venv/bin/python scripts/evaluate.py  # writes results/phase2_eval.json, docs/phase2-results.md, results/demo.txt
```

The results in this repository were produced against Lean4Agent commit `e6a78cb`.
`results/annotations/` holds the hand-written reviews (why each Lean4Agent problem is or
isn't caught, and a verdict on each finding). `evaluate.py` fails if a review is missing,
or if it claims a finding that FlowCheck doesn't actually report.

## Gaps and next steps
Phase two removed the path-insensitivity false positives where values are known, and added
FC006 and the loop-limit traps. What's left, roughly in order of impact:

1. **Problems about what an output means need annotations.** Ungrounded evidence, a stale
   verification and a missing retry can't be seen from the YAML alone. These are the 8
   annotation-dependent problems in the Lean4Agent comparison. Next step: read Lean4Agent's
   per-step precondition/postcondition annotations.
2. **FC004's phrase list misses wording outside it.** It caught 7 of 12 injected cases, and
   it raises false alarms on forward references. A broader pattern ("you've <verb>",
   "your <noun>"), checked against the mutation set, is the cheap next step.
3. **Conditions on LLM output stay unknown.** A JSON-schema annotation on a step's
   `save_as` would let the path analysis reason about fields like `verdict == "pass"`.
4. **A LeanEvolve hook.** Running FlowCheck on every rewritten workflow before its re-run
   (see below).

## Relationship to Lean4Agent
[Lean4Agent](https://github.com/RickySkywalker/Lean4Agent) (MIT) formally verifies agent
workflows in Lean 4, which requires an LLM-written specification and a Lean build for each
workflow. FlowCheck is a lightweight first pass: it catches the information-flow bugs that
are visible from the YAML alone, in under a second, so a broken workflow can be fixed before
full verification. It is evaluated against Lean4Agent's published verdicts.

| | FlowCheck | Lean4Agent (FormalAgentLib Layer 2) |
|---|---|---|
| Input | the AgentSPEX YAML | the YAML plus a Lean spec with per-step pre/postconditions, written by an LLM agent |
| Needs | Python and PyYAML | Docker, an LLM, the Lean 4 toolchain and a Mathlib build |
| Time per workflow | milliseconds | minutes or more (spec authoring and `lake build`) |
| Checks | which variables exist on which paths; runtime traps | the meaning of each step's inputs and outputs; goal coverage |
| Guarantee | the variable-level checks are certain; FC002 and FC004 are warnings | a machine-checked proof under the stated annotations |

They are complementary. FlowCheck catches the cheap, certain mistakes first. Lean4Agent then
proves the properties that need annotations.

## Using FlowCheck with Lean4Agent
These are ways to put FlowCheck in front of Lean4Agent's existing steps. None of them
changes Lean4Agent; a proper integration (a PR to Lean4Agent) is planned for a later phase.

**1. As a gate before formal verification.** A workflow that fails FlowCheck has a defect
that no annotation can fix, so there's no point paying for a Lean spec or a build:

```bash
flowcheck experiments/elaipbench/passed_workflow_1.yaml \
  && (cd FormalAgentLib && lake build StaticSemanticWorkflowExamples.«ELAIP-Bench».passed_workflow_1)
```

Exit code 1 (errors) stops the chain. Warnings (exit code 0) let it continue, so FC002, FC004 and
FC006 stay advisory.

**2. Before a benchmark run.** The same gate works in front of Lean4Agent's experiment
runners, so a broken workflow isn't run over a whole dataset:

```bash
flowcheck "$WORKFLOW" && python experiments/elaipbench/run.py --workflow-file "$WORKFLOW" ...
```

**3. Inside LeanEvolve.** LeanEvolve rewrites a failing workflow and re-runs it. Running
FlowCheck on each rewritten YAML before the re-run (CLI, or `check_file` below) would catch
rewrites that broke the information flow, without another Lean build or LLM run. This hook
isn't built yet.

**4. To check Lean4Agent's own artefacts.** `flowcheck.crosscheck.compare` compares a YAML
with its Layer-2 IR JSON and lists every structural difference. In phase one it showed that
two shipped IR files no longer match their YAML. The ELAIP `failed_workflow_3` YAML was
rewritten after its IR and Lean proof were made.

## Using FlowCheck as a library
The pieces are separate modules, so each can be used or replaced on its own:

```
yamlload.py    YAML loading with line numbers and ${VAR:-default} handling
parser.py      AgentSPEX YAML  ->  ir.Workflow (control-flow graph, reads, writes, scopes)
dataflow.py    may/must analyses, witness paths, the FeasibilityOracle hook
paths.py       value analysis and condition evaluation: loops that always run, dead branches
checks/        one module per rule (fc001 ... fc006) plus a registry
report.py      text and JSON output;  cli.py: the flowcheck command
crosscheck.py  compare FlowCheck's IR with a Lean4Agent Layer-2 IR JSON
mutate.py      generate buggy variants of a workflow for testing
```

```python
from flowcheck import check_file, parse_file
from flowcheck.checks import run_checks
from flowcheck.crosscheck import compare

# One call: parse and run every rule.
res = check_file("experiments/elaipbench/failed_workflow_2.yaml")
print(res.verdict)                                  # "fail" | "warn" | "pass" | "parse-error"
for f in res.findings:
    print(f.rule_id, f.severity, f.line, f.node_name, f.variable, f.message)

# Or step by step: work with the graph, choose rules, plug in an oracle.
wf = parse_file("experiments/elaipbench/failed_workflow_2.yaml")
findings = run_checks(wf, rules=["FC001", "FC004"])

# What the path analysis proved (loops that always run, dead branches).
from flowcheck.paths import path_facts
print(path_facts(wf, assume_parameter_values=True).reasons)

# Compare a workflow with its Lean4Agent IR.
mismatches = compare("elaip/failed_workflow_3",
                     "experiments/elaipbench/failed_workflow_3.yaml",
                     "FormalAgentLib/VerificationExamples/elaipbench_layer2/failed_workflow_3_layer2.ir.json")
```

Ways to extend it:
- **Add a rule.** Write `checks/fcNNN_name.py` with a `check(analysis) -> list[Finding]`
  function and add it to `CHECKS` in `checks/__init__.py`. The shared `Analysis` object gives
  every rule the dataflow states, the writers of each variable, and reachability.
- **Add path reasoning.** Pass any object with
  `check(workflow, path) -> True | False | None` as `oracle=` to `run_checks`. FC002 asks it
  about each witness path, and drops the finding when the answer is `False` (infeasible).
  The built-in path analysis already handles value-decidable conditions; an oracle can add
  reasoning it lacks, such as annotations on LLM outputs.
- **Use the JSON output in CI.** `flowcheck --format json` reports every finding with its
  rule, severity, line, node, variable, message and hint; the exit code works as a pass/fail
  gate.

FlowCheck doesn't include Lean4Agent code. It mirrors two of AgentSPEX's regular expressions
so it parses templates and conditions exactly as the runtime does; see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License
MIT, see [LICENSE](LICENSE). Lean4Agent is MIT-licensed, © 2026 Ruida Wang.
