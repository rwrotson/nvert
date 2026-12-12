# Implementation plans

| Plan | Applies to |
| --- | --- |
| [PDF V2](pdf-v2-plan.md) | PDF engine design, preservation contract, and staged release qualification |
| [Developer workflow and typing](developer-workflow-typing.md) | Local checks, explicit overrides, constants, and leaf classes |
| [Project review](project-review.md) | Publication, Windows, CLI correctness, memory, coverage, and documentation |
| [Project review follow-up](project-review-follow-up.md) | Linux audit, publication diagnostics, CLI I/O, corpus locking, and planner performance |
| [Publication and QA review](publication-qa-review.md) | Concurrent publication, failure handling, worker limits, and Windows qualification |
| [Reliability review follow-up](review-reliability-follow-up.md) | Publication reports, renderer cleanup, corpus recovery, and encrypted input |
| [Transfer functions, XFA, and QA review](review-transfer-xfa-qa.md) | Transfer functions, XFA selection and background, read allocation, and QA replay |
| [Push readiness](push-readiness.md) | Dependency audit, pinned native builds, and CI verification |

For work with multiple independently verifiable stages, save the agreed plan in this directory before implementation and link it here. Reuse an existing plan when it covers the work. Include the goal, accepted decisions, stage boundaries, and acceptance checks.

Read the applicable guides linked from [AGENTS.md](../../AGENTS.md) and the relevant plan sections before each stage. After verifying a stage, record its outcome, checks, evidence, and next stage in the same plan. Send the one-line English Conventional Commit message and wait for the user to continue.
