#!/usr/bin/env bash
# Live demo walkthrough for FlowCheck. Run from the repository root:
#
#   scripts/demo.sh            # pauses before each section (press Enter)
#   scripts/demo.sh --no-pause # runs straight through (for a dry run)
#
# Needs venv/ (see README "Install") and reference/Lean4Agent (see
# "Reproducing the evaluation"). Sections 1 and 5 work without the reference.

set -u
cd "$(dirname "$0")/.."
FC="venv/bin/flowcheck"
REF="reference/Lean4Agent"
PAUSE=1
[ "${1:-}" = "--no-pause" ] && PAUSE=0

bold=$(tput bold 2>/dev/null || true); dim=$(tput dim 2>/dev/null || true)
reset=$(tput sgr0 2>/dev/null || true)

section() {
  echo
  echo "${bold}== $1 ==${reset}"
  [ -n "${2:-}" ] && echo "${dim}$2${reset}"
  if [ "$PAUSE" = 1 ]; then read -r -p "${dim}[Enter]${reset} " _; fi
}

run() {
  echo "${bold}\$ flowcheck $*${reset}"
  $FC "$@"
  echo "${dim}[exit code $?]${reset}"
}

if [ ! -x "$FC" ]; then
  echo "venv/bin/flowcheck not found: run 'python -m venv venv && venv/bin/pip install -e .[dev]'" >&2
  exit 1
fi
HAVE_REF=1
[ -d "$REF/experiments" ] || HAVE_REF=0

section "1. Six bugs in a small agent workflow" \
  "Every one of these runs without crashing in AgentSPEX and quietly gives a worse answer."
run examples/research_agent_buggy.yaml

section "2. The fixed workflow" "Exit code 0: safe to spend LLM calls on."
run examples/research_agent_fixed.yaml

if [ "$HAVE_REF" = 1 ]; then
  section "3. A workflow Lean4Agent rejects" \
    "FlowCheck finds its problems in milliseconds, plus two runtime traps Lean4Agent doesn't report."
  run "$REF/experiments/SWE_bench_verified/failed_workflow_3.yaml"

  section "4. A workflow Lean4Agent accepts, with a real bug" \
    "'in: question_keywords.keywords' is looked up as one flat key, so the loop runs once over a literal string."
  run "$REF/experiments/elaipbench/passed_workflow_3.yaml"

  section "5. Phase two: path analysis removes false alarms" \
    "Phase one assumed this loop might run zero times. 'recheck_count = 0; while recheck_count < 3' always runs."
  echo "${dim}-- phase one behaviour --${reset}"
  run "$REF/experiments/elaipbench/failed_workflow_1.yaml" --rules FC002 --path-insensitive
  echo "${dim}-- phase two (default) --${reset}"
  run "$REF/experiments/elaipbench/failed_workflow_1.yaml" --rules FC002

  section "6. Parameters are inputs, unless you say otherwise" \
    "This loop's bound is a parameter a runner could set to 0, so the warning stays by default."
  run "$REF/experiments/SWE_bench_verified/passed_workflow_3.yaml" --rules FC002
  run "$REF/experiments/SWE_bench_verified/passed_workflow_3.yaml" --rules FC002 --assume-parameters

  section "7. Speed: every workflow in the evaluation" "28 files, no LLM calls."
  echo "${bold}\$ time flowcheck <28 workflows>${reset}"
  time ( $FC "$REF/experiments/SWE_bench_verified" "$REF/experiments/elaipbench" \
            "$REF/AgentSPEX/workflows" | tail -1 )
else
  echo
  echo "${dim}(reference/Lean4Agent not cloned: skipping the benchmark sections 3-7)${reset}"
fi

section "8. In CI: JSON output and exit codes" "Errors exit 1 and stop the pipeline; warnings are advisory."
echo "${bold}\$ flowcheck examples/research_agent_buggy.yaml --format json | head -20${reset}"
$FC examples/research_agent_buggy.yaml --format json | head -20
echo
echo "${bold}Done.${reset}"
