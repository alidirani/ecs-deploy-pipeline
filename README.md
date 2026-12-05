# ecs-deploy-pipeline

[![ci](https://github.com/alidirani/ecs-deploy-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/alidirani/ecs-deploy-pipeline/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

GitHub Actions that take a commit to a running ECS service safely: build on a native arm64 runner, scan before anything is pushed, deploy by image digest, **prove** the new version is what's running, and roll back on their own when it isn't. No AWS keys are stored anywhere; every job gets short-lived credentials through OIDC.

It deploys onto **[terraform-aws-ecs-platform](https://github.com/alidirani/terraform-aws-ecs-platform)**, which creates the cluster, services, ECR repositories and the OIDC deploy role this pipeline assumes.

## How a deploy runs

```mermaid
flowchart LR
    push[push / tag] --> guard{ref allowed<br/>for this env?}
    guard -- no --> stop[fail]
    guard -- yes --> build[build arm64]
    build --> scan{fixable CRITICAL<br/>or HIGH?}
    scan -- yes --> stop
    scan -- no --> ecr[push to ECR<br/>by digest]
    ecr --> td[copy live task definition,<br/>swap the image]
    td --> rollout{rollout completed<br/>AND every task runs<br/>the new digest?}
    rollout -- yes --> done[deployed]
    rollout -- no --> rollback[restore previous<br/>task definition, fail]
```

1. **Guard.** A job refuses any ref not allowed for the target environment: only `main` deploys staging, only `vX.Y.Z` tags deploy prod, only `devN` branches deploy dev.
2. **Build** on `ubuntu-24.04-arm`, so Graviton images build natively, without emulation.
3. **Scan before push.** Trivy fails the run on a fixable CRITICAL or HIGH vulnerability. Nothing vulnerable reaches the registry.
4. **Push by digest** to an ECR repository with immutable tags. A re-run of the same commit reuses its image, scanned again.
5. **Copy the live task definition** and change only the image. Secrets, environment, roles, sizes and sidecars stay exactly as they are running today.
6. **Wait for the rollout** with a hard deadline.
7. **Verify.** Every running task must use the new task definition *and* report the new image digest.
8. **Roll back** to the previous task definition if any step fails, and fail the run loudly.

## Why step 7 exists

A deploy pipeline usually waits for `aws ecs wait services-stable` and calls it a success. But when ECS's deployment circuit breaker gives up on a broken release, it rolls the service back to the old task definition, and the service becomes **stable again, on the old version**. The wait succeeds, the pipeline goes green, and nobody notices the release never went out.

This pipeline checks which task definition the primary deployment runs and which image digest each task reports. A rollback by ECS shows up as a failed deploy, as it should.

## Layout

```
.github/workflows/
  _build-scan-push.yml   reusable: build, scan, push; outputs the image digest
  _deploy.yml            reusable: ref guard, then deploy in a GitHub environment
  deploy-staging.yml     push to main          -> staging
  deploy-dev.yml         push to devN          -> devN
  release.yml            tag vX.Y.Z            -> prod (environment approval)
  ci.yml                 pull requests: lint, tests, image build + scan
actions/ecs-deploy/      composite action: deploy.sh does steps 5-8
app/                     tiny Go service with /health; distroless, non-root
tests/                   deploy.sh against a fake AWS CLI, and workflow contract tests
.trivyignore.yaml        accepted vulnerabilities, each with a reason and an expiry date
```

## Set it up

1. Create the platform with [terraform-aws-ecs-platform](https://github.com/alidirani/terraform-aws-ecs-platform), with `github_repository` set to this repository. It outputs the deploy role ARN, the cluster and service names, and the ECR repository.
2. In GitHub, create the environments `staging` and `prod`. Give `prod` a required reviewer and limit it to tags `v*`; limit `staging` to `main`.
3. Add repository variables:

   | Variable | Example |
   | --- | --- |
   | `AWS_REGION` | `eu-west-1` |
   | `STAGING_AWS_ROLE_ARN` | `arn:aws:iam::111111111111:role/acme-staging-github-deploy` |
   | `STAGING_ECR_REPOSITORY` | `acme-staging-api` |
   | `STAGING_CLUSTER` / `STAGING_SERVICE` | `acme-staging` / `acme-staging-api` |
   | `PROD_*` | the same four for prod |
   | `DEV_*` | the same four for dev, if you use dev branches |

   No secrets are needed: the role ARN is not a secret, and OIDC replaces access keys.
4. Merge to `main` to deploy staging. Tag `v1.0.0` to deploy prod after approval.

   Until an environment's `*_AWS_ROLE_ARN` variable is set, its deploy workflow is skipped rather than failed, so a fresh copy or a fork stays green.

To use only the deploy step from another repository:

```yaml
- uses: alidirani/ecs-deploy-pipeline/actions/ecs-deploy@v0.1.0
  with:
    cluster: acme-staging
    service: acme-staging-api
    image: 111111111111.dkr.ecr.eu-west-1.amazonaws.com/acme-staging-api@sha256:...
```

## See a rollback happen

Run **deploy staging** by hand with *break-health-check* ticked. It builds an image whose `/health` returns 503. The load balancer marks the new tasks unhealthy, ECS's circuit breaker stops the rollout, the pipeline sees it, puts the previous task definition back and fails the run. Users keep getting the old version the whole time.

## Defence in depth

Three separate checks decide who can deploy where, so one mistake doesn't open prod:

| Layer | Enforced by |
| --- | --- |
| The ref guard in `_deploy.yml` | this repository |
| Deployment branch and tag rules, required reviewers | GitHub environments |
| The OIDC subjects the deploy role trusts | the AWS IAM role (Terraform) |

## Tests

CI runs on every pull request:

- **actionlint** on every workflow, which also shellchecks every `run:` step, plus **shellcheck** on `deploy.sh`.
- **9 tests of `deploy.sh`** against a fake AWS CLI: success, failed rollout, circuit-breaker rollback, a completed rollout running the wrong digest, timeout, an image without a digest, a missing container, an unknown service, and a check that only the image changes in the new task definition.
- **7 workflow contract tests** that fail if someone removes a safety rule: every deploy uses the image its build scanned, the guard runs first, the scan runs before the push and fails on findings, each environment accepts only its refs, deploys skip until configured, every workflow declares its permissions, and every action is pinned to a commit SHA or image digest.
- **Go** vet and race-enabled tests for the demo app, then an image build and Trivy scan.

Run them locally:

```bash
uv run --no-project --with 'pyyaml>=6,<7' python -m unittest discover -s tests -v
(cd app && go test ./...)
```

## License

MIT. Built by [Ali Dirani](https://github.com/alidirani), DevOps / Platform Engineer. I build delivery pipelines like this one for teams that want releases to be boring.
