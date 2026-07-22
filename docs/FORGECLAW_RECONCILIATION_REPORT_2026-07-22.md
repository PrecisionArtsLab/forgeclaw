# ForgeClaw reconciliation report — 2026-07-22

This report compares:

- local dev tree: `ForgeClaw` working tree
- public GitHub snapshot: current public `forgeclaw` repository snapshot
- GitHub main commit inspected: `94471f2bf9a8e6aad078977c4be05427b818e92a`
- GitHub commit date: `2026-07-09 13:21:03 -0500`

This report is source-relevant only. It intentionally excludes generated artifacts such as `__pycache__/`, `*.pyc`, and `*.egg-info/`.

## Executive summary

- The local tree is the active development copy.
- The GitHub repo is a narrower public snapshot.
- The two trees are divergent, not a normal ahead/behind branch pair.
- The local tree now contains the `vm_capability` subsystem that had existed only in the GitHub `alpha.5` snapshot.

## Version labels

| Surface | Version label |
|---|---|
| Local before this rev | `0.1.0a4` |
| GitHub snapshot | `0.1.0a5` |
| Local after this rev | `0.1.0a6` |

## Local-only files

These files exist in the local tree and do not exist in the GitHub snapshot.

- `benchmarks/local_draft_fixture.html`
- `docs/COMPETITIVE_COMPARATIVE_BENCHMARK_PLAN.md`
- `docs/FULL_OCR_HEAVY_RUN_PLAN.md`
- `docs/LOCAL_DRAFT_WORKFLOW_TEST_PLAN.md`
- `docs/OCR_HEAVY_EXTRACTION_RUN_TEST_PLAN.md`
- `tests/test_forgeclaw_loop_characterization.py`
- `tests/test_forgeclaw_nightly_runner.py`
- `tests/test_forgeclaw_policy_fuzz.py`
- `tools/forgeclaw_nightly_runner.py`
- `tools/install_forgeclaw_nightly_task.ps1`
- `tools/run_competitive_campaign.py`
- `tools/run_forgeclaw_nightly.ps1`
- `tools/run_forgeclaw_nightly_notify.ps1`
- `tools/run_local_draft_workflow_benchmark.py`

Interpretation: the local tree has broader nightly, characterization, comparative, and policy-fuzz surfaces than the public snapshot.

## GitHub-only files

These files exist in the GitHub snapshot and do not exist in the local tree.

- `src/forgeclaw/captcha_solver.py`
- `src/forgeclaw/claude_continue_watch.py`
- `src/forgeclaw/combustion_grade.py`
- `src/forgeclaw/scheduler.py`

Interpretation: these are not currently part of the local active dev copy and should not be reintroduced into the public update rev without a separate owner decision.

## Files identical in both trees

- `LICENSE`
- `benchmarks/vm_capability_cases.json`
- `src/forgeclaw/vm_capability.py`
- `tests/test_forgeclaw_vm_capability.py`
- `tools/forgeclaw_vm_capability_campaign.py`

Interpretation: the `vm_capability` subsystem is now reconciled into local exactly as inspected from the GitHub `alpha.5` snapshot.

## Same path, different content

These files exist in both trees but differ in content.

| Path | Local lines | GitHub lines | Local sha256 | GitHub sha256 |
|---|---:|---:|---|---|
| `.gitignore` | 13 | 13 | `c8c5c9741dde2e08` | `0033c95bc2f6eee8` |
| `MANIFEST.in` | 4 | 5 | `3158244d36b33270` | `c2e70a8f32853599` |
| `README.md` | 320 | 293 | `d8e83bad3e1e3ab0` | `b97b1298ffa2d948` |
| `benchmarks/capability_cases.json` | 39 | 39 | `3fef1c484718c563` | `da75118db2f46800` |
| `docs/RELEASE_CHECKLIST.md` | 11 | 13 | `82fd2de02cea5ba7` | `8956f098f2223135` |
| `examples/forgeclaw/contract_only_lifecycle_demo.py` | 76 | 76 | `56c1bd9a927411f6` | `9d9f3e93036326ea` |
| `examples/forgeclaw/vm_guest_browser_plan_demo.py` | 59 | 59 | `e955e4bd101cd83f` | `c5b77da3686ec2c8` |
| `examples/forgeclaw/web_agent_contract_examples.py` | 77 | 77 | `f114bde6a0041457` | `1bc2a1a4ef12e6ce` |
| `pyproject.toml` | 29 | 29 | `1119c1c0c168f13c` | `5d08f5be4758f8cd` |
| `src/forgeclaw/PUBLIC_README.md` | 320 | 293 | `d8e83bad3e1e3ab0` | `b97b1298ffa2d948` |
| `src/forgeclaw/__init__.py` | 32 | 32 | `2d729fcd035a55b6` | `4988fa6b3d69e4d5` |
| `src/forgeclaw/act.py` | 1047 | 1004 | `8b37662eaa600385` | `1f7c61ae639ea479` |
| `src/forgeclaw/auth.py` | 27 | 27 | `55e1fd803b0a2ce0` | `8be72cd857c484c9` |
| `src/forgeclaw/browser_session.py` | 183 | 183 | `c70e50934d9a1c2f` | `fc0de71103de2cca` |
| `src/forgeclaw/contracts.py` | 535 | 507 | `40a87ef6288606b2` | `e0592526f150dc5c` |
| `src/forgeclaw/controller.py` | 679 | 679 | `4f896550c020e2f4` | `13ac80a43e7ed36c` |
| `src/forgeclaw/hardware.py` | 240 | 240 | `98c62ef63f535a20` | `da8189b91d1c5587` |
| `src/forgeclaw/mcp_bridge.py` | 114 | 114 | `48171f949736fbae` | `4e179eb7b818d46f` |
| `src/forgeclaw/paths.py` | 100 | 100 | `3a7438dcdd2d1030` | `f9c3494f5651d5f8` |
| `src/forgeclaw/perceive.py` | 502 | 502 | `dbf4819117749a68` | `a0fb36d84c27807a` |
| `src/forgeclaw/plan.py` | 241 | 241 | `5f28a6c38a75ffde` | `c9a8bff2e746bdb9` |
| `src/forgeclaw/policy.py` | 388 | 391 | `a3a141aefd27a3a0` | `654e83592c5fb818` |
| `src/forgeclaw/replay.py` | 162 | 162 | `e334133ad49edca6` | `435b9c95818d775b` |
| `src/forgeclaw/runner.py` | 2219 | 2183 | `5f377b027d839611` | `edd8d769ad837e41` |
| `src/forgeclaw/screen_parser.py` | 223 | 223 | `0da1436318bb1f1e` | `7a541dc1a47545bc` |
| `src/forgeclaw/site_memory.py` | 153 | 153 | `a01f79e88dcfc4c0` | `1170616b84104e8a` |
| `src/forgeclaw/state.py` | 291 | 291 | `a89c65542dafe009` | `80cbbc8005c98f85` |
| `src/forgeclaw/stuck_detection.py` | 99 | 99 | `33c128d8c145697d` | `0c6b14721cadf96f` |
| `src/forgeclaw/surface.py` | 136 | 136 | `2b586b776d41cfd8` | `75af5decdead3bdf` |
| `src/forgeclaw/targeting.py` | 178 | 178 | `76a9e598087990bc` | `cc401beae495eace` |
| `src/forgeclaw/verification.py` | 144 | 144 | `b8747b44159d0948` | `1dd54825e493e9b9` |
| `src/forgeclaw/vision/__init__.py` | 19 | 19 | `037fbb355017adb5` | `e1eac928014af752` |
| `src/forgeclaw/vision/_vision_config.json` | 39 | 36 | `33ffd7b4b3175f4c` | `286cc8de49864ba2` |
| `src/forgeclaw/vision/config.py` | 279 | 279 | `8dd3602a84646669` | `90a2230d0579cf48` |
| `src/forgeclaw/vision/ocr97_pipeline.py` | 156 | 156 | `5eabc9cff83fcc36` | `35030b45e5a25f7e` |
| `src/forgeclaw/vision/paddle_minicpm_pipeline.py` | 342 | 342 | `67b605bfdc838146` | `2f6fe5594ab74adc` |
| `src/forgeclaw/vision/qwen_pipeline.py` | 341 | 341 | `fc03a63d4fcd2d9c` | `10f7e8281a29aa46` |
| `src/forgeclaw/vision/router.py` | 565 | 565 | `3f94fb848aea5b41` | `a71de220216ac0ee` |
| `src/forgeclaw/vision/schema.py` | 110 | 110 | `c1a911c78de2351f` | `a42f0eea0dbcfee2` |
| `src/forgeclaw/vm_strategy.py` | 554 | 554 | `4fdedac3796ae0cd` | `e40c36366a38224b` |
| `src/forgeclaw/web_agent.py` | 924 | 872 | `cf01f10f2e37d868` | `76cda7899bf7e1db` |
| `src/forgeclaw/web_agent_browser_use_worker.py` | 131 | 130 | `f39454663c0abbf2` | `f529b478e0fc876a` |
| `src/forgeclaw/workflow.py` | 263 | 263 | `1071e40683993ad6` | `799adced01a122e0` |
| `tests/test_forgeclaw_browser_workflow.py` | 216 | 216 | `86f43e35e3e248dc` | `721a891b700dc2de` |
| `tests/test_forgeclaw_competitive_capability.py` | 110 | 110 | `0c2af61e2497dde6` | `be73a57b81ac6eb1` |
| `tests/test_forgeclaw_controller.py` | 239 | 239 | `4ca9d53a4114f67f` | `49041de6bb2dde7c` |
| `tests/test_forgeclaw_hardware.py` | 135 | 76 | `c65f763c999f3588` | `10cf99fcda962244` |
| `tests/test_forgeclaw_public_release_audit.py` | 37 | 37 | `262880fbac6e6307` | `a990146948f56b8a` |
| `tests/test_forgeclaw_vm_guest_act.py` | 260 | 241 | `c872a86646ce5288` | `4ef0d298de945440` |
| `tools/forgeclaw_capability_benchmark.py` | 216 | 214 | `2ad3938ed48009a4` | `8a91df6acdba469b` |
| `tools/forgeclaw_public_release_audit.py` | 143 | 143 | `27876a90e521237c` | `14ceef4d30c93ffc` |
| `tools/run_ocr97_latency_profile.py` | 539 | 552 | `0a40f31cd0242a2c` | `437352409b619207` |
| `tools/run_ocr_heavy_campaign.py` | 1099 | 1098 | `3b5512d7d66a3413` | `afd4f1b8a4672fe2` |

## High-signal content differences

These files changed in ways that materially affect runtime behavior or public surface:

- `src/forgeclaw/runner.py`
  - local adds `StepTrace` support and `step_traces` manifest output
  - local extracts a captcha gate that blocks for human review instead of attempting solver behavior
- `src/forgeclaw/contracts.py`
  - local adds `StepTrace`
- `src/forgeclaw/act.py`
  - local adds VM browser container/CDP resolution logic and Docker container fallback behavior
- `src/forgeclaw/web_agent.py`
  - local is materially larger than GitHub and should be treated as local dev truth
- `tests/test_forgeclaw_hardware.py`
  - local broadens hardware verification coverage
- `tests/test_forgeclaw_vm_guest_act.py`
  - local broadens VM guest action verification coverage

## Push recommendation

For the next public update:

- publish from the local tree, not by trying to fast-forward from GitHub
- keep the local-only nightly and policy coverage files
- keep the reconciled `vm_capability` subsystem
- do not reintroduce `captcha_solver.py`, `claude_continue_watch.py`, `combustion_grade.py`, or `scheduler.py` in the same push without a separate review
