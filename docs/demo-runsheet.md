# Demo run sheet

About 5 minutes. Everything runs locally: no internet, LLM or Docker.

## Before you start (5 minutes ahead)

1. Open the repo in VS Code. Open `examples/research_agent_demo.yaml` on the left and the
   integrated terminal on the right. Zoom in (Cmd +) until the back row can read it.
2. Warm up. The first run after the laptop has been idle can be slow (once it took 36 s
   instead of 0.5 s), so run this once and ignore the output:

   ```bash
   cd ~/Documents/GitHub/flowcheck
   scripts/demo.sh --no-pause > /dev/null
   ```

3. Open `results/demo.txt` in a background tab. It is the captured output of every
   section, your fallback if anything breaks.
4. Turn on Do Not Disturb.

Tip: in the VS Code terminal, Cmd+click any `file.yaml:41` in the output to jump to that line.

## The story (say this before typing)

> "Lean4Agent published 12 agent workflows. A workflow is a YAML spec that tells an LLM agent
> how to approach a whole class of problems, for example fixing any GitHub bug:
> explore the repo, reproduce the bug, fix it, verify, submit a patch. The AgentSPEX engine
> runs it once per problem. Lean4Agent labels each workflow as passing or failing using an
> LLM and the Lean theorem prover.
>
> FlowCheck does compiler-style checking on the same YAML: it builds the control flow
> graph and tracks which variables and references exist on which paths, with no LLM.
> Let me show you."

## Part 1: a small example (about 3 min)

**Show the file first (30 s).** Scroll through `examples/research_agent_demo.yaml`:

> "A small research agent: plan, read each paper, write an answer, dig deeper if it's
> unsure, write the final answer. It looks fine, and it runs without crashing."

**Run it.** In the terminal, run `scripts/demo.sh` and press Enter once (section 1).
It prints 3 errors and 3 warnings and exits with code 1.

**Walk through three findings on the file. Don't explain all six.**

| Line | Rule | Say |
|---|---|---|
| 41 | FC001 | "`{{ draft_answer }}` has spaces inside the braces. AgentSPEX doesn't substitute it, so the model literally receives the text `{{ draft_answer }}`. No error, just a worse answer." |
| 27 | FC004 | "'Using the notes above', but this is a `task`, which starts with no memory. There are no notes above." |
| 22 | FC006 | "It reads every paper and throws the notes away, because there's no `save_as`." |

If there's time: line 33 (FC005), "`contains` isn't in AgentSPEX's condition language, so
this is always false and the agent never digs deeper."

**Section 2 (press Enter): the fixed version exits 0.**

> "Fix them and it exits 0: now it's worth spending LLM calls on."

## Part 2: the real Lean4Agent workflows (about 1.5 min)

**Section 3: SWE-bench `failed_workflow_3`, which Lean4Agent rejects.**

> "This is a real bug-fixing workflow Lean4Agent rejected. FlowCheck finds problems in
> under a second, including two runtime traps."

Point at:

- line 264: the same `contains` mistake, so its "retry if the fix failed" branch never runs.
- line 184: `switch` uses `on:` instead of `variable:`, so no fix-strategy case ever matches.

Avoid line 38 (FC004 on "your fix"): it refers to future work, which is FC004's known
weakness, and it would open a side discussion.

**Section 4: ELAIP `passed_workflow_3`, which Lean4Agent accepts. This is the highlight.**

> "Lean4Agent *accepted* this one. Line 104: `in: question_keywords.keywords`. The engine
> looks that up as one flat name, not as a field of a variable, so the loop runs once
> over the literal string instead of over the keywords. The cheap check caught something
> the expensive one missed."

**Sections 5 and 6: press Enter through them** unless someone asks about false alarms
(the path analysis slide covers this).

## Part 3: the punchline (30 s)

**Section 7: all 28 workflows in about half a second.**

> "Every workflow in the evaluation, in half a second, with no LLM calls. So it runs first:
> errors exit with code 1 and stop the pipeline before you pay for Lean or a benchmark run."

Section 8 (JSON for CI) is optional: mention it in one sentence and stop.

## If something goes wrong

- Command not found / venv missing: switch to the `results/demo.txt` tab and narrate from it.
- Section 7 is slow: say "the first run is cold, it's normally half a second" and show the
  `real 0m0.48s` line in `results/demo.txt`.
- You lose your place: every section prints its number and title before it runs.

## Likely questions, short answers

- **Where do the workflows come from?** Lean4Agent publishes them with pass/fail labels.
  The repo doesn't say who wrote them. One file's header reads "SWE-agent plan sample,
  seed=4", which suggests at least that one was sampled from a model.
- **Is it a module of Lean4Agent?** No. It's a separate tool that runs before it.
  It checks wiring; Lean4Agent checks meaning.
- **Does fixing these findings raise benchmark scores?** Not measured: that needs paid
  benchmark runs. Lean4Agent's paper reports that passing workflows score 11.94% higher.
- **False positives?** The phase-one false alarms on FC002 dropped from 3 to 1 with path
  analysis. FC004 is a phrase heuristic, so it is only a warning.
