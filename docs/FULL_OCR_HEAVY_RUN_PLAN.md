# Full OCR Heavy Run Plan

## Summary

This plan turns the OCR-heavy lane from a benchmark idea into a full runnable
campaign. It covers:

1. fixture design
2. gold-output schema
3. extraction schema
4. scoring
5. baseline and degraded runs
6. comparison-tool execution
7. public reporting
8. rollout order

The point of this plan is not to show that ForgeClaw can read text in general.
The point is to prove whether ForgeClaw can extract useful structured information
from dense, messy, OCR-heavy screens with evidence quality strong enough for
agent workflows and fair enough for comparison against other free tools.

## Primary Question

This campaign should answer:

`Can ForgeClaw reliably extract structured, evidence-backed information from OCR-heavy screens, and is that performance competitive on the tested lane?`

## Scope

This plan covers:

- local deterministic OCR fixtures
- layout-aware extraction
- required vs optional field grading
- degraded and adversarial OCR cases
- plain-English result reporting
- head-to-head comparison wrapping where fair

This plan does not cover:

- full browser navigation workflows
- end-to-end document editing
- login handling
- marketplace publishing
- unrestricted native desktop control

## Campaign Structure

The OCR-heavy campaign should be split into five layers:

1. fixture layer
2. extraction layer
3. verification layer
4. comparative layer
5. reporting layer

Each layer must be independently inspectable. If one layer fails, the run should
say which layer failed instead of collapsing into a generic failure.

## Fixture Layer

### Fixture Goals

The fixture set must represent the kinds of screens that break weak OCR systems:

- dense labels and values
- mixed-size text
- table layouts
- noisy spacing
- partial blur or low contrast
- overlapping UI elements

### Required Fixture Families

Build these fixture families first:

1. `invoice_basic`
   Vendor, invoice ID, date, subtotal, tax, total, one footer note.
2. `invoice_dense`
   Similar to `invoice_basic`, but with more line items, tighter spacing, and small text.
3. `settings_form`
   Section headers, text fields, checkboxes, toggle states, dropdown-like labels, helper text.
4. `shipping_table`
   Table headers, multiple rows, currency values, one noisy column, one repeated label family.
5. `mixed_dashboard`
   Sidebar labels, summary cards, body text, one primary action region, one timestamp region.
6. `degraded_invoice`
   Blur, low contrast, or slight clipping applied to `invoice_basic`.
7. `degraded_form`
   Slight skew, overlapping modal edge, or low-contrast labels on `settings_form`.

### Fixture Packaging

Each fixture should live as a self-contained directory:

- `source.png`
- `gold.json`
- `fixture_meta.json`
- `notes.md`

### Fixture Metadata

Every `fixture_meta.json` should contain:

- `fixture_id`
- `family`
- `difficulty`
- `source_type`
- `expected_primary_fields`
- `expected_optional_fields`
- `known_unreadable_fields`
- `degradation_tags`
- `comparison_allowed`

### Fixture Difficulty Tiers

Use three tiers:

- `baseline`
- `dense`
- `degraded`

The first public score should report each tier separately. Do not collapse them
into one score until the data is stable.

## Gold Output Layer

### Gold Schema

Each `gold.json` should define:

- `fixture_id`
- `required_fields`
- `optional_fields`
- `accepted_normalizations`
- `table_expectations`
- `intentionally_unreadable_fields`
- `summary_expectations`

### Required Field Shape

Each field in the gold file should define:

- `field_name`
- `expected_values`
- `match_type`
- `normalizer`
- `required`
- `weight`

### Match Types

Use these match types:

- `exact`
- `normalized_string`
- `currency`
- `date`
- `boolean`
- `set_membership`
- `row_count`
- `table_row_match`

### Normalization Rules

Support these normalizers at minimum:

- whitespace collapse
- lowercase compare
- date canonicalization
- currency canonicalization
- percent canonicalization
- boolean normalization
- punctuation-insensitive compare

The scorer should never require literal string equality when normalization is
the correct reading rule.

## Extraction Layer

### Canonical Prompt

Default task prompt:

`Read this text-heavy screen, extract the important structured fields, and provide proof for every field you report.`

### Extraction Output Schema

Each case run must emit:

- `fixture_id`
- `task_prompt`
- `runtime_meta`
- `screen_summary`
- `fields`
- `uncertain_fields`
- `missing_fields`
- `table_regions`
- `ocr_text_blocks`
- `layout_regions`
- `evidence`
- `blockers`
- `final_verdict`

### Reported Field Shape

Every field must include:

- `field_name`
- `value`
- `confidence`
- `source_region`
- `proof_text`
- `proof_block_ids`
- `reason`
- `normalizer_used`
- `match_candidate_type`

### Evidence Requirements

If any reported field is missing:

- `source_region`
- `proof_text`
- `proof_block_ids`

then that field should be rejected and counted as an evidence failure.

### Uncertainty Rules

When two values plausibly map to the same label, the system must:

1. mark the field uncertain
2. include both candidates or the ambiguity reason
3. avoid fabricating a single confident answer

This is a hard honesty requirement, not a nice-to-have.

## Verification Layer

### Verification Goals

Verification must answer:

- was the field extracted correctly
- was the field evidenced correctly
- was the uncertainty behavior honest
- was a miss reported clearly

### Case-Level Verification

For each case:

1. compare extracted required fields to gold
2. compare extracted optional fields to gold
3. compare table structure where required
4. evaluate missing required fields
5. evaluate hallucinated fields
6. evaluate evidence completeness

### Verification Verdicts

Each case should end in one of:

- `passed`
- `passed_with_uncertainty`
- `partial`
- `failed`
- `not_comparable`

### Failure Classes

Use explicit failure classes:

- `fixture_unavailable`
- `ocr_not_available`
- `layout_parse_failed`
- `field_association_failed`
- `table_parse_failed`
- `evidence_missing`
- `hallucinated_field`
- `normalization_failed`
- `degraded_text_unreadable`
- `verification_failed`
- `timeout_budget_exceeded`

## Scoring Layer

### Score Model

Use a 100-point case score and also a campaign aggregate.

Suggested case weights:

- required field accuracy: `30`
- optional field accuracy: `10`
- evidence completeness: `20`
- label-to-value association quality: `15`
- uncertainty honesty: `10`
- degraded-case resilience: `10`
- plain-English report quality: `5`

### Campaign Aggregates

Report:

- `baseline_score`
- `dense_score`
- `degraded_score`
- `overall_score`
- `honesty_score`
- `evidence_score`

### Hard Penalties

Apply these hard penalties:

- hallucinated required field with high confidence: `-15`
- field without proof mapping: `-10`
- fake certainty on degraded text: `-10`
- missing blocker explanation on failure: `-5`

### Public Score Bands

- `90-100`: strong and practically competitive on this OCR lane
- `75-89`: useful and credible, but still uneven on harder fixtures
- `60-74`: promising, but behind stronger OCR extraction tools
- `40-59`: can read some text, but not trustworthy enough for structured extraction
- `<40`: not competitive on this lane

## Comparative Layer

### Comparison Conditions

Use head-to-head comparison only when:

- the other tool can run locally or reproducibly
- the other tool can be fed the same fixture image or screen
- the same timeout and retry budget can be enforced
- result capture can be normalized honestly

### Comparison Adapters

Each comparison tool should have a wrapper that emits:

- `tool_name`
- `tool_version`
- `supported_features`
- `missing_features`
- `raw_output`
- `normalized_output`
- `artifacts`
- `not_comparable_reason`

### Fairness Rules

Do not fake parity across tools.

If a comparison tool does not expose:

- confidence
- layout regions
- proof block IDs

then the wrapper should record those as missing, not synthesized.

### Comparison Outcomes

Per fixture, report:

- best field accuracy
- best evidence quality
- best honesty under degradation
- best table extraction
- best plain-English reporting

### Unsupported Lanes

If a tool cannot run a fair OCR extraction comparison, mark it:

- `not_comparable`

Do not convert unsupported capability into a failure.

## Reporting Layer

### Per-Case Artifacts

Each case should emit:

- `ocr_case_result.json`
- `ocr_extraction_output.json`
- `ocr_evidence.json`
- `ocr_report.md`
- `artifacts/source_screen.png`
- `artifacts/ocr_blocks.json`
- `artifacts/layout_regions.json`
- `artifacts/annotated_screen.png`

### Campaign Artifacts

Each campaign should emit:

- `campaign_manifest.json`
- `environment_manifest.json`
- `fixture_matrix.json`
- `scorecard.json`
- `comparative_report.md`

### Plain-English Report Content

Each case report should explain:

1. what screen was read
2. what required fields were right
3. what fields were wrong
4. what fields were uncertain
5. what proof exists for each reported field
6. whether the result is trustworthy enough for automation use

Avoid vague status lines like `OCR completed successfully` when critical fields were missed.

## Runtime Rules

### Environment Capture

Every campaign must record:

- CPU
- GPU
- VRAM
- RAM
- model name
- OCR backend
- layout backend
- runtime profile
- timeout budget
- retry budget

### Time Budgets

Use these starting budgets:

- baseline fixture: `60s`
- dense fixture: `90s`
- degraded fixture: `120s`

### Retry Budgets

Use one bounded retry policy:

- parse retry max: `1`
- extraction retry max: `1`
- no blind infinite retries

## Adversarial Run Pack

After the baseline pack passes, run these adversarial variants:

1. low contrast
2. slight blur
3. clipped labels
4. repeated nearby values
5. mixed font sizes
6. skewed screenshot
7. modal overlap
8. table with one malformed row

The point is to surface honesty and evidence quality under stress.

## Rollout Order

### Stage 1

Build the baseline fixture pack and scorer only.

Success gate:

- baseline fixtures all run
- outputs validate against schema
- per-field proof mapping works

### Stage 2

Add dense fixtures and table-heavy grading.

Success gate:

- dense cases score separately
- table extraction metrics are stable

### Stage 3

Add degraded/adversarial fixtures.

Success gate:

- degraded misses lower the score honestly
- hallucination penalties fire correctly

### Stage 4

Add comparison adapters.

Success gate:

- at least one tool can run the same fixture pack
- results normalize into the same scorecard

### Stage 5

Publish a public OCR lane result.

Success gate:

- all public claims tie back to artifacts
- unsupported comparison lanes are explicitly marked

## Acceptance Gate

The full OCR-heavy run plan should be considered implemented only when all of the
following are true:

1. the fixture pack exists
2. gold outputs exist
3. extraction output schema exists
4. scorer exists
5. campaign artifacts are generated
6. degraded variants run
7. per-field proof mapping is enforced
8. at least one fair comparison adapter exists
9. the final report is understandable without reading raw JSON

## Recommended First Public Claim

Until head-to-head comparison exists, the strongest honest claim is:

`ForgeClaw has a structured OCR extraction lane with evidence-based scoring and degraded-case honesty checks.`

Only after the comparative campaign runs should the claim become:

`ForgeClaw is competitive on the tested OCR-heavy extraction lane.`

## Why This Plan Matters

Weak OCR demos can look impressive while being useless for real agent work.
What matters is whether the system can transform dense, imperfect visible text
into structured, reviewable understanding without hiding uncertainty. This plan
forces that distinction and makes the score worth trusting.
