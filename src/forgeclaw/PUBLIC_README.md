# ForgeClaw

ForgeClaw is a supervised visual automation runtime for bounded browser and
desktop workflows. It gives an agent a bounded way to observe a screen, plan a
single action, act, verify the result, and write evidence for human review.

ForgeClaw can also operate on a native desktop when explicitly enabled, but
native mode is elevated risk and is disabled by default.

Current public label: `v0.1.0-alpha.4`.

Latest `alpha.4` OCR97 lane changes when ForgeClaw is paired with the current OCR97 runtime:

- OCR97 latency attribution is carried through the ForgeClaw OCR-heavy lane.
- Expensive semantic cleanup is evidence-gated instead of running by habit.
- The local image router can fast-accept strong first-pass OCR results and skip duplicate local OCR work.
- These gains are hardware-agnostic because they come from waste removal, not assuming a GB10 or large GPU.

Current measured OCR97 smoke evidence:

- The earlier cleanup-gating pass cut `invoice_basic` from `158815 ms` cold / `61756 ms` warm to `5360 ms` cold / `3980 ms` warm.
- The same pass cut `digital_balance_sheet` from `57636 ms` cold / `97403 ms` warm to `8601 ms` cold / `4435 ms` warm.
- The `alpha.4` fast-accept gate is now instrumented and enforced, but the two reference smoke cases stayed below the fixed first-pass score threshold, so they did not early-stop.

## What It Does

ForgeClaw helps agents work inside controlled visual environments:

- observe a VM desktop or approved native desktop window
- capture screenshots and OCR-visible text
- run one bounded browser, IDE, keyboard, mouse, or command action
- verify the result against expected state
- classify failures with concrete failure classes
- write artifacts that a human can inspect later

ForgeClaw is not a fully autonomous production-control system. It is designed
for supervised automation, smoke tests, visual workflows, and agent research.

## Competitive Capability Lanes

ForgeClaw uses stronger executors and parsers as optional lanes while keeping
ForgeClaw in charge of policy, artifacts, and verification:

- deterministic Playwright for simple browser evidence and local page checks
- optional exploratory web execution for ambiguous multi-step browser workflows
- normalized screen parsing that merges OCR, layout, and semantic signals into one element map
- bounded record/replay workflows that validate anchors before every action
- public capability benchmarks that produce `capability_score.json` and `CAPABILITY.md`

These lanes are optional. The base package remains lightweight and must still
degrade to CPU/OCR-only behavior when GPU, browser, or model dependencies are
not installed.

## Safety Model

ForgeClaw uses explicit execution surfaces and fails closed when it cannot prove
where it is operating.

Default behavior:

- `surface=vm_guest`
- `guest_only=true`
- `host_input=false`
- native desktop control blocked
- unknown surface blocked

ForgeClaw fails closed when it cannot prove the execution surface.

## Execution Surfaces

ForgeClaw uses explicit execution surfaces:

| Surface | Meaning | Default Risk |
| --- | --- | --- |
| `vm_guest` | controlled VM guest input path | controlled |
| `native` | host desktop input path | elevated |
| `contract_only` | no-mutating dry run/test mode | none |
| `unknown` | untrusted or unrecognized surface | blocked |

Every run should write the active surface into its metadata and report.

## Native Desktop Mode

Native desktop mode exists for workflows that cannot practically run in a VM:

- testing installed desktop applications
- validating OS-specific workflows
- interacting with local IDEs or developer tools
- inspecting unexpected local popups
- diagnosing native automation failures while the operator is present

Native mode must be explicitly enabled:

```powershell
$env:FORGECLAW_SURFACE = "native"
$env:FORGECLAW_ALLOW_NATIVE = "1"
```

Equivalent CLI-style intent:

```text
forgeclaw run --surface native --allow-native
```

Native mode should never be used for unsupervised live-account automation,
credential entry, financial actions, private messaging, destructive operations
without confirmation, or any workflow where an accidental click can cause real
harm.

Native mode runtime proof:

```json
{
  "surface": "native",
  "native_mode_enabled": true,
  "vm_mode_enabled": false,
  "operator_approved_native": true,
  "host_name": "redacted-or-configured",
  "display_target": "primary_desktop",
  "risk_level": "elevated"
}
```

## Quick Start

Install test dependencies in your environment, then run the focused safety
contract tests:

```powershell
py -3 -m pytest tests\test_forgeclaw_vm_guest_act.py tests\test_forgeclaw_controller.py
```

Run the no-mutation lifecycle demo:

```powershell
py -3 examples\forgeclaw\contract_only_lifecycle_demo.py
```

Run the VM browser plan demo:

```powershell
py -3 examples\forgeclaw\vm_guest_browser_plan_demo.py
```

Run the public-release audit:

```powershell
py -3 tools\forgeclaw_public_release_audit.py
```

Run the public capability benchmark:

```powershell
py -3 tools\forgeclaw_capability_benchmark.py --output-dir reports\capability
```

Run the nightly edge-case harness and refresh the latest status block:

```powershell
py -3 tools\forgeclaw_nightly_runner.py --update-readme
```

Install the nightly scheduled task:

```powershell
powershell -ExecutionPolicy Bypass -File tools\install_forgeclaw_nightly_task.ps1
```

## Nightly VM Acceptance Contract

The nightly harness treats the VM lane as a real evidence gate, not a soft
smoke check.

Current VM acceptance rules:

- browser navigation is not enough by itself
- CDP proof must come back from the page ForgeClaw actually opened
- the proved page host must match the requested target host
- a VM observation run cannot claim success if the vision stack returns `ok=true`
  but no visible-state summary, labels, or elements
- if the primary local multimodal lane returns an empty success, the nightly
  harness retries through fallback vision and then a last-resort OCR lane

This was tightened after a real failure where:

- the VM browser opened the correct page
- the CDP action returned `ok=true`
- but the result payload was not preserved into the action record
- and the old CDP proof path could accidentally inspect the wrong browser tab

The nightly runner now hardens that path in three ways:

- VM transport payloads are preserved in `ActRecord.raw_result`
- `/forgeclaw/vm/cdp/eval` is asked to target the exact requested URL or host,
  not the first page target returned by CDP
- observation falls back to OCR when the teen multimodal lane returns an empty
  success on a valid screenshot

This means a nightly `passed` VM result now specifically means:

- ForgeClaw connected to the VM
- captured a real frame
- observed visible state through at least one non-empty vision/OCR lane
- opened the requested browser target
- proved browser state from the matching page through CDP

<!-- FORGECLAW_NIGHTLY_STATUS:START -->
## Latest Nightly Status

- Last run: `2026-07-09 02:41 AM Central Daylight Time`
- Overall: `failed`
- Hardware profile: `local_gpu_large`
- Strongest local-model lane: `passed` via `qwen3-vl:32b`
- Fallback vision lane: `failed` via `ocr97`
- VM real-world lane: `failed`
- Capability benchmark: `100.0/100`
- Contract and edge-case suite: `39 passed`, `1 failed`, `0 skipped`
- Local report id: `forgeclaw-nightly-20260709T073631Z`

Nightly artifacts are written outside the repo to the configured `FORGECLAW_NIGHTLY_ROOT`.
<!-- FORGECLAW_NIGHTLY_STATUS:END -->

## Example Workflows

Good public examples:

- open a VM browser to a test URL
- capture a VM screenshot
- OCR visible text from a screenshot
- click a visible VM UI element
- open VS Code inside a VM
- verify that a page or prompt changed
- classify a target-not-ready failure

Examples that should stay private:

- real account logins
- private staff portals
- live marketplace or messaging automation
- private dashboards
- local auth tokens
- personal browser profiles
- customer data

## Failure Classes

ForgeClaw should return concrete failure classes:

| Failure class | Meaning |
| --- | --- |
| `vm_unavailable` | VM transport or display is unavailable |
| `display_unavailable` | screenshot/display source could not be captured |
| `target_not_visible` | requested UI target was not visible |
| `ocr_no_text_found` | OCR ran but found no useful text |
| `browser_not_ready` | browser surface was unavailable |
| `vscode_not_ready` | VS Code surface was unavailable |
| `native_desktop_blocked` | native mode was requested without explicit approval |
| `surface_unknown` | ForgeClaw could not prove VM vs native execution |
| `operator_approval_missing` | high-risk action lacks human approval |
| `target_window_not_allowed` | target window is not allowlisted |
| `sensitive_window_detected` | blocked or sensitive window detected |
| `credential_prompt_detected` | credential entry is visible and must pause |
| `risky_action_requires_review` | submit/post/pay/send/delete requires review |
| `click_target_unverified` | click target could not be proven |
| `route_not_found` | expected control route is missing |
| `timeout_waiting_for_state` | expected state did not appear in time |
| `human_review_required` | automation paused for operator decision |
| `abort_requested` | operator or stop file requested abort |
| `native_action_timeout` | native desktop action exceeded its timeout |

## Public Repo Boundary

Keep in a public ForgeClaw repo:

- `src/forgeclaw`
- ForgeClaw tests
- generic examples
- safety docs
- failure-class docs
- smoke-check scripts
- release audit tooling

Keep out of the public repo:

- credentials or tokens
- `.env` files
- private agent identities
- customer or employee data
- local workstation paths
- generated screenshots and logs
- browser profiles
- live account automation payloads
- Precision Arts Lab private dashboards and workflows

## Security Notes

- Use a VM or disposable environment by default.
- Do not store credentials in the repo.
- Do not enter credentials through automation.
- Capture evidence before acting.
- Require confirmation for destructive or irreversible actions.
- Treat OCR and visual model output as fallible.
- Keep native desktop automation supervised.

## Known Limitations

- This is an alpha/developer-preview package.
- Native desktop mode is intentionally conservative.
- Some VM transports require a compatible control service.
- Visual targeting can be wrong and must be verified.
- OCR can miss or misread text.
- Optional browser and vision dependencies are not required for the base package.

## Relationship To Precision Arts Lab

ForgeClaw is a reusable subproduct that can be open-sourced as infrastructure.
Precision Arts Lab-specific integrations, private workflows, live credentials,
business dashboards, customer data, and agent identities should remain private.
