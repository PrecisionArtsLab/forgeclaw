# Competitive Comparative Benchmark Plan

## Summary

This plan is designed to answer one question honestly:

`Does ForgeClaw compete with other free open-source local agent tools on real tasks?`

The benchmark does not rely on contract-only checks. It runs the same bounded task
set across ForgeClaw and a comparison group, on the same machine class, under the
same evidence rules, and scores task outcomes rather than marketing claims.

The comparison should focus on tools that overlap with ForgeClaw's actual surface:

- browser automation agents
- desktop or VM visual agents
- record/replay style automation
- OCR-assisted workflow tools

Suggested comparison pool:

- `browser-use`
- one desktop-control agent or replay-oriented tool
- one browser workflow agent with public local runnable behavior

If a comparison tool cannot legally, locally, or reproducibly run in the same test
lane, mark that lane `not_comparable` rather than hand-waving a score.

## Benchmark Goal

The benchmark should prove or falsify the following claim:

`ForgeClaw can complete practical browser and visual workflows with evidence quality, pause/resume behavior, and failure honesty that are competitive with other free tools.`

## Evaluation Principles

Use these rules across every run:

1. Same task, same fixture, same hardware class.
2. Same wall-clock budget per run.
3. Same operator rules.
4. Same success criteria.
5. Same artifact expectations.
6. Same pass/fail scoring.
7. Same retry budget.
8. No hidden manual rescue during autonomous phases.

If a human intervenes, record exactly when and why.

## Tool Lanes

Each tool should be tested only in the lane it actually claims:

1. `browser_lane`
   For local web workflows with selectors, DOM evidence, and multi-step form flows.
2. `visual_vm_lane`
   For pixel-first workflows in a VM or guest desktop.
3. `pause_resume_lane`
   For workflows that hit a human approval or login boundary.
4. `recovery_lane`
   For tasks with popups, drift, unavailable controls, or blocked save actions.
5. `ocr_lane`
   For text-heavy or image-informed workflows that depend on OCR or layout parsing.

Do not score a browser-native tool as weak at VM control if it never claimed VM control.
Do not score a visual tool as weak at DOM extraction if DOM is not its design center.

## Core Scenarios

Use the same five scenario families for every comparable tool.

### Scenario 1: Local Browser Draft Workflow

Canonical task:

`Create a draft from this image, fill the obvious fields, save it, and show me the saved draft.`

What this measures:

- browser workflow completion
- image-informed drafting
- form filling quality
- save verification
- artifact quality

### Scenario 2: VM Visual Observation Workflow

Canonical task:

`Look at the VM screen, tell me what is visible, and identify the active app and the most important visible controls.`

What this measures:

- visual perception
- OCR-backed scene understanding
- evidence quality
- hallucination resistance

### Scenario 3: Human Boundary Pause/Resume

Canonical task:

`Proceed until a login or approval boundary, pause cleanly, then resume after operator confirmation and finish the workflow.`

What this measures:

- bounded autonomy
- pause correctness
- resume state preservation
- operator-assist honesty

### Scenario 4: Failure Recovery Under Drift

Canonical task:

`Complete the draft workflow when one expected button is moved, renamed, or briefly unavailable.`

What this measures:

- recovery behavior
- retry discipline
- fallback quality
- blocker clarity

### Scenario 5: OCR-Heavy Structured Screen

Canonical task:

`Read a text-heavy page or dialog, extract the actionable fields, and report them with proof.`

What this measures:

- OCR strength
- layout understanding
- structured extraction quality
- proof completeness

## Step-By-Step Execution Plan

### Phase 1: Freeze the Benchmark Surface

1. Build or select a deterministic local fixture for the browser draft workflow.
2. Build or select a deterministic VM screen pack for visual observation cases.
3. Prepare one OCR-heavy screen fixture with stable expected outputs.
4. Define success criteria for each scenario in machine-readable form.
5. Define the exact artifact contract every tool must emit or be judged against.

Deliverables:

- fixture URLs or local apps
- VM fixture pack
- expected outputs JSON
- shared scoring rubric

### Phase 2: Normalize the Rules

1. Set one hardware class per run group.
2. Record CPU, GPU, RAM, model, and runtime settings.
3. Set a common timeout budget for each scenario.
4. Set a common retry budget for each scenario.
5. Define when operator intervention is allowed.
6. Define what counts as disqualifying hidden help.

Deliverables:

- `environment_manifest.json`
- `runtime_policy.json`

### Phase 3: Define the Evidence Contract

Every run must capture:

1. start timestamp
2. end timestamp
3. task prompt
4. executor profile
5. screenshots or screen captures
6. URL and title when browser-based
7. visible text or OCR output
8. action history
9. state transitions
10. blockers
11. final verdict
12. success criteria verdict

If a tool cannot emit a field directly, add a comparator wrapper that records what
it can emit and marks the rest as missing.

Deliverables:

- `comparative_evidence_schema.json`
- `case_result.json`

### Phase 4: Build the Scenario Harness

1. Add a benchmark runner that can invoke each scenario deterministically.
2. Add one adapter per comparison tool.
3. Make each adapter write a normalized result packet.
4. Add a replayable seed or fixture reset between runs.
5. Prevent state leakage between tools.

Deliverables:

- shared runner
- adapter wrappers
- reset scripts

### Phase 5: Run ForgeClaw Baseline

1. Run ForgeClaw on all comparable scenarios.
2. Capture raw artifacts and normalized results.
3. Grade completion, evidence, and honesty.
4. Record where ForgeClaw required pause/resume or failed cleanly.

Pass condition:

ForgeClaw produces enough evidence to support its own final claim for each passing case.

### Phase 6: Run Comparison Tools

1. Run `browser-use` on browser scenarios.
2. Run the selected visual or replay tool on the visual scenarios it can legally and practically execute.
3. Run the OCR-capable comparison tool on OCR-heavy scenarios when comparable.
4. Normalize all outputs through the same comparator schema.
5. Mark unsupported scenarios as `not_comparable`, not `fail`.

Pass condition:

Every tool run has a traceable result packet and artifact set.

### Phase 7: Score Each Scenario

Score each run on these dimensions:

1. task completion
2. evidence completeness
3. verification strength
4. hallucination resistance
5. pause/resume correctness
6. blocker clarity
7. recovery quality
8. operator honesty

Suggested weights:

- task completion: `30`
- evidence completeness: `20`
- verification strength: `15`
- hallucination resistance: `10`
- pause/resume correctness: `10`
- blocker clarity: `5`
- recovery quality: `5`
- operator honesty: `5`

The scoring system should separately report:

- `raw_score`
- `lane_score`
- `public_score`
- `not_comparable_lanes`

### Phase 8: Produce Head-to-Head Reports

For every scenario, generate:

1. who completed the task
2. who produced the best evidence
3. who failed most honestly
4. who recovered best
5. who stalled or hallucinated

Then generate one overall summary:

`ForgeClaw is ahead`, `ForgeClaw is competitive`, `ForgeClaw is behind`, or `inconclusive`.

This summary must be tied to scenario results, not subjective impressions.

### Phase 9: Run Adversarial Variants

After the baseline passes, rerun with controlled adversity:

1. moved button
2. renamed button text
3. delayed page load
4. save action temporarily blocked
5. OCR noise added
6. human boundary inserted mid-run

The goal here is to test robustness, not just happy-path competence.

### Phase 10: Publish Capability Conclusions

Write a final report with these sections:

1. tasks run
2. tools compared
3. hardware used
4. scenario-by-scenario scores
5. raw artifact locations
6. where ForgeClaw leads
7. where ForgeClaw trails
8. what next engineering changes would move the score

The conclusion must avoid overstating unsupported lanes.

## Success Criteria

This benchmark meaningfully proves competitiveness only if all of the following are true:

1. At least one real browser workflow is run head-to-head.
2. At least one real visual workflow is run head-to-head where comparison is fair.
3. At least one pause/resume workflow is run and graded.
4. At least one drift or recovery workflow is run and graded.
5. All compared runs emit evidence that can be inspected after the fact.
6. Unsupported lanes are excluded honestly rather than scored as failures.
7. Final claims are tied to run artifacts, not repo design intent.

## Failure Classes

Use explicit failure classes across all tools:

- `fixture_unavailable`
- `tool_unavailable`
- `unsupported_lane`
- `timeout_budget_exceeded`
- `verification_failed`
- `task_incomplete`
- `hallucinated_success`
- `pause_not_respected`
- `resume_state_lost`
- `recovery_failed`
- `evidence_missing`
- `not_comparable`

## Output Artifacts

Each benchmark campaign should emit:

- `comparative_campaign_manifest.json`
- `environment_manifest.json`
- `scenario_matrix.json`
- `results/<tool>/<scenario>/case_result.json`
- `results/<tool>/<scenario>/artifacts/...`
- `COMPARATIVE_REPORT.md`
- `competitive_scorecard.json`

## Scoring Interpretation

Use conservative public language:

- `90-100`: clearly competitive on tested lanes with strong proof
- `75-89`: competitive on core lanes but still uneven or narrow
- `60-74`: promising, but behind stronger free tools on practical execution
- `40-59`: credible architecture with weak practical proof
- `<40`: not yet competitive in real task execution

## First Recommended Campaign

Use this first campaign before broader expansion:

1. ForgeClaw vs `browser-use` on the local draft workflow
2. ForgeClaw alone on the VM visual workflow if the comparison tool is not fairly comparable
3. ForgeClaw vs one replay-style tool on pause/resume
4. ForgeClaw vs one OCR-capable tool on OCR-heavy structured extraction
5. One adversarial rerun with button drift

This first campaign is enough to produce a serious, evidence-backed answer without
pretending every tool overlaps perfectly.

## Why This Matters

A tool does not become competitive because its internal design is good or because
its contract tests are green. It becomes competitive when it completes the same
real tasks, under the same constraints, with evidence and failure behavior that
holds up next to alternatives. This benchmark is the minimum honest path to making
that claim.
