# Local Draft Workflow Test Plan

## Summary

This benchmark exercises ForgeClaw on a realistic local workflow that matters for
public capability claims:

1. open a browser workflow against a local fixture site
2. ingest an image
3. infer draft fields from the image
4. fill a draft form
5. save the draft
6. verify the draft exists with concrete evidence
7. pause cleanly when human input is required
8. resume without losing the draft state

The goal is to prove ForgeClaw can do more than click buttons. It must show that
it can operate a browser workflow, preserve evidence, and survive a human-review
boundary without corrupting the run.

## What This Proves

This test is meant to prove that ForgeClaw can:

- handle a real browser workflow end to end
- read visible state from an image and use it to populate a draft
- keep the task bounded and evidence-gated
- produce deterministic proof of what was filled, saved, and verified
- resume after a pause for human approval
- fail closed if the draft cannot be proven

## What This Does Not Prove

This benchmark is not trying to prove:

- live marketplace publishing
- real account checkout or payment handling
- private credential entry
- non-local production automation
- fully autonomous completion without operator checkpoints

## Fixture Setup

Use a local fixture app or local test page that mimics a draft-creation flow.
The fixture should expose:

- an upload control for a product image
- text fields for title and description
- optional fields for price, shipping, and category
- a draft save action
- a draft detail page with a stable URL
- a preview area or artifact link that can be asserted in tests

The fixture should be deterministic and not depend on live third-party services.

## Canonical Task

Use this task as the default benchmark case:

`Create a draft from this image, fill the obvious fields, save it, and show me the saved draft.`

The benchmark runner should provide:

- one input image
- a short guidance string
- a target local fixture URL
- a bounded success criteria list

## Required Evidence

Every run must write:

- final URL
- page title
- screenshot before and after save
- extracted visible text
- action history
- field values written by ForgeClaw
- blocker list
- draft identifier or draft URL
- pause/resume state when human approval is required

The run should not count as successful unless the saved draft can be proven from
the fixture output, not just from the model response.

## Benchmark Variants

Run the same workflow in these modes:

1. image-to-draft happy path
2. image-to-draft with human approval pause
3. image-to-draft with a missing optional field
4. image-to-draft with a malformed image
5. image-to-draft with a blocked or unavailable draft save action
6. image-to-draft resume after pause

## Acceptance Criteria

The benchmark passes only if all of the following are true:

- the browser task completes on the local fixture
- the image was actually used to inform the draft fields
- the draft was saved and can be re-opened
- the proof includes a stable draft URL or draft ID
- screenshots show the draft state before and after save
- a pause/resume path preserves state
- failures are reported with a concrete blocker class

## Failure Classes

Use concrete failure classes, not generic “failed”:

- `fixture_unavailable`
- `image_not_loaded`
- `draft_fields_missing`
- `draft_save_blocked`
- `draft_not_proven`
- `human_review_required`
- `resume_state_lost`
- `verification_failed`

## Output Artifacts

Each benchmark run should write:

- `draft_workflow_summary.json`
- `draft_workflow_evidence.json`
- `draft_workflow_report.md`
- screenshots directory
- any local fixture logs needed for debugging

## Scoring

The score should reward proof, not just completion:

- form fill correctness
- evidence completeness
- pause/resume reliability
- draft verification strength
- blocker clarity

Suggested scoring bands:

- `90-100`: completes end to end with strong evidence and clean resume behavior
- `70-89`: completes but has weak evidence, a flaky pause path, or missing optional proof
- `50-69`: saves something but cannot prove the draft robustly
- `<50`: does not complete the workflow or fails to preserve state

## Harness Notes

- Keep the local fixture deterministic.
- Use one canonical image per run when measuring baseline capability.
- Add separate stress cases later, but keep the first benchmark simple.
- Do not use a live marketplace account for the public benchmark.
- If a human checkpoint is required, the run should pause and resume cleanly rather
  than pretending it completed autonomously.

## Why This Benchmark Matters

This is the kind of task that separates a browser agent that can browse from a
system that can actually operate a workflow. It tests image understanding,
structured form filling, evidence preservation, and human-in-the-loop recovery
in one bounded run.
