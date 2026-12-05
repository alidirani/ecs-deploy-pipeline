# Changelog

## v0.1.0 — 2026-12-05

First release.

- Reusable workflows: build on arm64, scan with Trivy before pushing, push by digest to immutable ECR tags; ref guard, then deploy inside a GitHub environment.
- Callers for staging (main), dev (devN branches) and prod (vX.Y.Z tags, approval required).
- `actions/ecs-deploy`: copies the live task definition with only the image changed, waits for the rollout with a deadline, checks every running task's digest, rolls back on any failure.
- Rollback demo: a manual staging run can ship an image whose health check fails.
- Deploy workflows skip until their AWS role variable is set.
- Tests: 9 for the deploy script against a fake AWS CLI, 7 workflow contract tests; Go tests for the demo app.
