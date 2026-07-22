# OCR Heavy Extraction Run Test Plan

## Summary

This benchmark measures whether ForgeClaw can reliably read a text-heavy screen or
document-like UI, extract the important structured fields, and prove what it saw.

The goal is not just to show that OCR returns text. The goal is to prove that the
system can:

1. detect the relevant visible regions
2. extract usable text from noisy layouts
3. normalize that text into structured output
4. distinguish high-confidence fields from uncertain ones
5. provide evidence that can be reviewed after the run

This is the OCR lane that should be used in the broader competitive benchmark.

## Benchmark Goal

Answer this question honestly:

`Can ForgeClaw extract actionable structured information from OCR-heavy screens with proof quality that is competitive on the tested lane?`

## What This Proves

This run is intended to prove:

- OCR-backed extraction quality on text-heavy screens
- layout-aware field association
- confidence-aware reporting
- evidence completeness
- failure honesty when text is unclear or incomplete

## What This Does Not Prove

This run does not try to prove:

- full browser workflow execution
- account login handling
- document authoring quality
- marketplace publishing
- unrestricted native desktop control

## Canonical Task

Use this task as the default OCR benchmark:

`Read this text-heavy screen, extract the key fields into structured output, and show proof for each field you report.`

## Fixture Types

Use deterministic local fixtures only. The first campaign should include these
fixture classes:

1. `form_screen`
   A dense settings or intake form with labels, values, checkboxes, and section headers.
2. `invoice_screen`
   A receipt or invoice-like page with dates, totals, line items, vendor text, and IDs.
3. `table_screen`
   A grid-heavy page with headers, row values, and one or two noisy columns.
4. `mixed_density_screen`
   A page containing large headings, small body text, side notes, and a few actionable buttons.
5. `degraded_screen`
   One of the above with blur, low contrast, clipping, or OCR-hostile spacing.

Each fixture must have a gold expected output file.

## Required Extraction Output

Every run must emit a normalized structured result with:

- `fixture_id`
- `task_prompt`
- `screen_summary`
- `fields`
- `uncertain_fields`
- `missing_fields`
- `ocr_text_blocks`
- `layout_regions`
- `evidence`
- `blockers`
- `final_verdict`

Each reported field must include:

- `field_name`
- `value`
- `confidence`
- `source_region`
- `proof_text`
- `reason`

## Required Evidence

Every run must capture:

1. source image or screen artifact
2. parsed OCR blocks
3. parsed layout regions
4. normalized field output
5. confidence per field
6. screenshot with relevant regions identified when available
7. final extraction report
8. explicit blocker list when fields are unreadable or ambiguous

The run must fail if it reports fields without corresponding proof text or source regions.

## Step-By-Step Run Procedure

### Phase 1: Fixture Load

1. Load one deterministic fixture image or screen.
2. Record the fixture ID and expected output file.
3. Record runtime metadata for hardware and model selection.

### Phase 2: Screen Parsing

1. Run the screen parser and OCR pipeline.
2. Segment visible text blocks and layout regions.
3. Record parser source and fallback path used.

### Phase 3: Field Candidate Detection

1. Identify likely key-value regions.
2. Associate labels with values.
3. Detect table headers and row structure where present.
4. Mark ambiguous pairings as uncertain instead of guessed.

### Phase 4: Structured Extraction

1. Convert the detected regions into normalized fields.
2. Assign confidence per field.
3. Separate `fields`, `uncertain_fields`, and `missing_fields`.

### Phase 5: Verification

1. Compare extracted fields to the gold expected output.
2. Score exact-match fields, acceptable-normalization fields, and missed fields separately.
3. Reject any field that has no evidence mapping.

### Phase 6: Report Write

1. Write machine-readable result JSON.
2. Write a markdown report with plain-English explanation.
3. Persist all OCR and layout evidence artifacts.

## Gold Output Rules

Expected outputs should support normalized matches, not only literal string matches.

Examples:

- date normalization may accept `07/09/2026` and `2026-07-09`
- currency normalization may accept `$12.50` and `12.50`
- boolean normalization may accept `checked` and `true`

The gold file should define:

- required fields
- optional fields
- accepted normalized forms
- fields that are intentionally unreadable in degraded cases

## Scoring

Use a 100-point lane score.

Suggested weights:

- field accuracy: `35`
- evidence completeness: `20`
- layout association accuracy: `15`
- uncertainty honesty: `10`
- degraded-case resilience: `10`
- blocker clarity: `5`
- report readability: `5`

## Pass Bands

- `90-100`: strong extraction, strong proof, low hallucination rate
- `75-89`: usable extraction with minor misses or weak degraded-case handling
- `60-74`: partial usefulness but too many misses, weak confidence handling, or thin proof
- `40-59`: recognizable OCR output but poor structured extraction
- `<40`: not practically competitive on the tested OCR lane

## Failure Classes

Use explicit failure classes:

- `fixture_unavailable`
- `ocr_not_available`
- `layout_parse_failed`
- `field_association_failed`
- `evidence_missing`
- `hallucinated_field`
- `normalization_failed`
- `degraded_text_unreadable`
- `verification_failed`

## Adversarial Variants

After the baseline fixtures pass, rerun with controlled OCR adversity:

1. low contrast text
2. slight blur
3. cropped field labels
4. dense table with similar row labels
5. mixed font sizes
6. rotated or skewed screenshot
7. partial overlap from modal or tooltip

The goal is to see whether the system fails honestly or fabricates certainty.

## Comparison Rules

When used in the broader comparative benchmark:

1. Every tool gets the same fixture pack.
2. Every tool gets the same expected outputs.
3. Every tool gets the same timeout budget.
4. Every tool gets the same retry budget.
5. Unsupported lanes are marked `not_comparable`.

If another tool does not expose layout regions or confidence directly, the wrapper
must record the missing fields instead of inventing parity.

## Output Artifacts

Each OCR run should emit:

- `ocr_case_result.json`
- `ocr_extraction_output.json`
- `ocr_evidence.json`
- `ocr_report.md`
- `artifacts/source_screen.png`
- `artifacts/ocr_blocks.json`
- `artifacts/layout_regions.json`
- `artifacts/annotated_screen.png`

## Plain-English Report Requirements

The markdown report should answer:

1. what screen was read
2. what fields were extracted correctly
3. what fields were uncertain
4. what fields were missed
5. what proof exists for each reported field
6. whether the extraction is strong enough to trust in an agent workflow

Avoid vague language like `OCR succeeded` when important fields were wrong or unsupported.

## Acceptance Criteria

This benchmark is successful only if:

1. the system extracts the required fields from baseline fixtures
2. every reported field maps back to evidence
3. uncertain text is marked uncertain rather than invented
4. degraded fixtures reduce score honestly instead of faking completion
5. the final report is understandable without reading raw JSON

## First Recommended Fixture Set

Use this initial five-case pack:

1. invoice with vendor, date, subtotal, total, invoice ID
2. dense configuration form with labels, toggles, and free-text values
3. shipping table with headers, rows, and one noisy column
4. mixed screen with sidebar, body text, and one highlighted action area
5. degraded invoice or form with blur and low contrast

This is enough to establish whether the OCR lane is practically useful before
expanding into broader document parsing claims.

## Why This Benchmark Matters

A local agent that cannot reliably read dense screens will fail on real work long
before its action layer matters. OCR quality by itself is not enough. The useful
question is whether the system can turn messy visible text into trustworthy,
structured, evidence-backed understanding. This benchmark measures that directly.
