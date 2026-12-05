#!/usr/bin/env bash
# Deploy one image to one ECS service, prove the new version is what's running,
# and roll back to the previous task definition if it isn't.
#
# Required environment:
#   CLUSTER          ECS cluster name or ARN
#   SERVICE          ECS service name
#   CONTAINER_NAME   container in the task definition that gets the new image
#   IMAGE            image pinned by digest: <repository>@sha256:<64 hex>
# Optional:
#   TIMEOUT_SECONDS  how long to wait for the rollout (default 840)
#   POLL_SECONDS     seconds between status checks (default 15)
set -euo pipefail

log() { printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die() {
  log "ERROR: $*"
  exit 1
}

: "${CLUSTER:?CLUSTER is required}"
: "${SERVICE:?SERVICE is required}"
: "${CONTAINER_NAME:?CONTAINER_NAME is required}"
: "${IMAGE:?IMAGE is required}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-840}"
POLL_SECONDS="${POLL_SECONDS:-15}"
OUTPUT_FILE="${GITHUB_OUTPUT:-/dev/null}"

# A tag can be moved or overwritten; a digest names exactly one image.
[[ "$IMAGE" =~ @sha256:[0-9a-f]{64}$ ]] || die "IMAGE must be pinned by digest (<repo>@sha256:...), got: $IMAGE"
digest="${IMAGE##*@}"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# 1. The task definition running now. This is what a rollback returns to.
previous_td="$(aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].taskDefinition' --output text)"
[[ -n "$previous_td" && "$previous_td" != "None" ]] || die "service $SERVICE not found in cluster $CLUSTER"
log "Running now: $previous_td"

# 2. Copy it and change only the image. Secrets, environment, roles, sizes and
#    log settings stay exactly as they are in production today.
aws ecs describe-task-definition --task-definition "$previous_td" \
  --query taskDefinition --output json >"$workdir/live.json"

jq -e --arg c "$CONTAINER_NAME" 'any(.containerDefinitions[]; .name == $c)' "$workdir/live.json" >/dev/null ||
  die "container $CONTAINER_NAME is not in $previous_td"

jq --arg c "$CONTAINER_NAME" --arg img "$IMAGE" '
  .containerDefinitions |= map(if .name == $c then .image = $img else . end)
  | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities,
        .registeredAt, .registeredBy, .deregisteredAt)
' "$workdir/live.json" >"$workdir/new.json"

new_td="$(aws ecs register-task-definition --cli-input-json "file://$workdir/new.json" \
  --query 'taskDefinition.taskDefinitionArn' --output text)"
log "Registered: $new_td"
echo "task-definition-arn=$new_td" >>"$OUTPUT_FILE"

# 3. Deploy.
aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" --task-definition "$new_td" >/dev/null
log "Deploying $IMAGE to $SERVICE"

# Wait until the PRIMARY deployment of the service runs $1 and has finished
# rolling out. Fails if ECS gives up (FAILED), if ECS's circuit breaker already
# swapped the old version back in, or if the deadline passes.
wait_for_rollout() {
  local expected="$1" deadline primary rollout running desired
  deadline=$(($(date +%s) + TIMEOUT_SECONDS))
  while :; do
    read -r primary rollout running desired < <(
      # shellcheck disable=SC2016 # the backticks are a JMESPath literal, not a command
      aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
        --query 'services[0].deployments[?status==`PRIMARY`] | [0].[taskDefinition, rolloutState, runningCount, desiredCount]' \
        --output text
    ) || true

    if [[ "${primary:-}" != "$expected" ]]; then
      log "The primary deployment runs ${primary:-nothing}, not $expected: ECS rolled it back."
      return 1
    fi
    case "${rollout:-}" in
      COMPLETED)
        log "Rollout completed: $running/$desired tasks running."
        return 0
        ;;
      FAILED)
        log "Rollout failed: $running/$desired tasks running."
        return 1
        ;;
    esac
    if (($(date +%s) >= deadline)); then
      log "Timed out after ${TIMEOUT_SECONDS}s: rollout ${rollout:-unknown}, $running/$desired tasks running."
      return 1
    fi
    log "Waiting: rollout ${rollout:-unknown}, $running/$desired tasks running."
    sleep "$POLL_SECONDS"
  done
}

# A "completed" rollout is not proof. Check that every running task uses the new
# task definition and that its container really runs the digest we built.
verify_running_digest() {
  local task_arns wrong total
  task_arns="$(aws ecs list-tasks --cluster "$CLUSTER" --service-name "$SERVICE" \
    --desired-status RUNNING --query 'taskArns' --output text)"
  if [[ -z "$task_arns" || "$task_arns" == "None" ]]; then
    log "No running tasks found."
    return 1
  fi

  # shellcheck disable=SC2086 # one argument per task ARN is intended
  aws ecs describe-tasks --cluster "$CLUSTER" --tasks $task_arns --output json >"$workdir/tasks.json"

  total="$(jq '.tasks | length' "$workdir/tasks.json")"
  wrong="$(jq --arg c "$CONTAINER_NAME" --arg td "$new_td" --arg d "$digest" '
    [ .tasks[]
      | { td: .taskDefinitionArn,
          digest: ([.containers[] | select(.name == $c) | .imageDigest][0] // "none") }
      | select(.td != $td or .digest != $d) ]
    | length' "$workdir/tasks.json")"

  if ((wrong > 0)); then
    log "$wrong of $total running tasks do not run $digest."
    return 1
  fi
  log "All $total running tasks run $digest."
}

rollback() {
  log "Rolling back to $previous_td"
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" --task-definition "$previous_td" >/dev/null
  echo "rolled-back=true" >>"$OUTPUT_FILE"
  if wait_for_rollout "$previous_td"; then
    log "Rollback complete: the previous version is serving."
  else
    log "Rollback has not settled yet. Check the service now."
  fi
  die "deploy of $IMAGE to $SERVICE failed and was rolled back"
}

if wait_for_rollout "$new_td" && verify_running_digest; then
  echo "rolled-back=false" >>"$OUTPUT_FILE"
  log "Deployed: $SERVICE runs $IMAGE"
else
  rollback
fi
