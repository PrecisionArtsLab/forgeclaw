# ForgeClaw Public Release Checklist

- [ ] Confirm MIT is the desired first public license.
- [ ] Promote staged `README.md` as the GitHub root README.
- [ ] Run `py -3 tools\forgeclaw_public_release_audit.py`.
- [ ] Run `py -3 -m pytest tests\test_forgeclaw_vm_guest_act.py tests\test_forgeclaw_controller.py tests\test_forgeclaw_public_release_audit.py`.
- [ ] Run `py -3 examples\forgeclaw\contract_only_lifecycle_demo.py`.
- [ ] Run `py -3 examples\forgeclaw\vm_guest_browser_plan_demo.py`.
- [ ] Confirm no credentials, private data, browser profiles, generated screenshots, or machine-local paths are committed.
- [ ] Read `docs/FORGECLAW_RECONCILIATION_REPORT_2026-07-22.md` and confirm the intended push scope.
- [ ] Read `docs/FORGECLAW_PUBLIC_UPDATE_REV_2026-07-22.md` and confirm that the excluded GitHub-only modules should stay out of this push.
- [ ] Tag the current public release as `v0.1.0-alpha.6`.
