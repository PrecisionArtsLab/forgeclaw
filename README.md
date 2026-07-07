# ForgeClaw

ForgeClaw is a bounded visual automation bridge for supervised agent workflows.
It gives an agent a controlled way to observe a screen, plan a single action,
act, verify the result, and write evidence for human review.

ForgeClaw supports native desktop, VM guest, and contract-only execution
surfaces. The package is designed for supervised automation rather than blind
background control.

Suggested first release: `v0.1.0-alpha`.

## What It Does

ForgeClaw helps agents work inside controlled visual environments:

- observe native desktop or VM guest state
- capture screenshots and OCR-visible text
- run one bounded browser, IDE, keyboard, mouse, or command action
- verify the result against expected state
- classify failures with concrete failure classes
- write artifacts that a human can inspect later

ForgeClaw is not a fully autonomous production-control system. It is designed
for supervised automation, smoke tests, visual workflows, and agent research.

## Safety Model

ForgeClaw uses explicit execution surfaces and fails closed when it cannot
prove the target surface.

Safety boundaries:

- unknown surfaces are blocked
- native desktop control is elevated risk and requires explicit approval
- contract-only mode is available for no-mutation tests and demos
- every run should produce enough evidence for review

ForgeClaw does not assume that visual inference is perfect.

## Execution Surfaces

ForgeClaw uses explicit execution surfaces:

| Surface | Meaning | Default Risk |
| --- | --- | --- |
| `native` | host desktop input path | elevated |
| `vm_guest` | controlled VM guest input path | controlled |
| `contract_only` | no-mutating dry run/test mode | none |
| `unknown` | untrusted or unrecognized surface | blocked |

Every run should write the active surface into its metadata and report.

## Native Desktop Mode

Native desktop mode exists for workflows that need the real host environment:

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

## VM Guest Mode

VM guest mode is useful when you want isolation between the automation target
and the host machine:

- browser automation inside a controlled guest
- app walkthroughs that should not touch the host desktop
- visual testing against a disposable environment
- recovery flows where guest transport can be reset independently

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

## Example Workflows

Good public examples:

- inspect a native desktop application with explicit approval
- click a visible desktop UI element and verify the result
- open a VM browser to a test URL
- capture a VM screenshot
- OCR visible text from a screenshot
- open VS Code or another desktop tool under supervision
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

- Use the surface that matches the job and risk level.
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
- Some modules still carry compatibility paths for older internal integrations.

## Relationship To Precision Arts Lab

ForgeClaw is a reusable subproduct that can be open-sourced as infrastructure.
Precision Arts Lab-specific integrations, private workflows, live credentials,
business dashboards, customer data, and agent identities should remain private.
