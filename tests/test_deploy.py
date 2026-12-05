"""Tests for actions/ecs-deploy/deploy.sh, run against a fake `aws` CLI."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "actions" / "ecs-deploy" / "deploy.sh"
FAKE_AWS = ROOT / "tests" / "fake_aws.py"

sys.path.insert(0, str(ROOT / "tests"))
from fake_aws import NEW, PREV  # noqa: E402

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
REPOSITORY = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/demo-api"
IMAGE = f"{REPOSITORY}@{DIGEST}"

LIVE_TASK_DEFINITION = {
    "taskDefinitionArn": PREV,
    "family": "demo-api",
    "revision": 7,
    "status": "ACTIVE",
    "networkMode": "awsvpc",
    "cpu": "256",
    "memory": "512",
    "executionRoleArn": "arn:aws:iam::123456789012:role/demo-api-execution",
    "taskRoleArn": "arn:aws:iam::123456789012:role/demo-api-task",
    "requiresCompatibilities": ["FARGATE"],
    "compatibilities": ["EC2", "FARGATE"],
    "requiresAttributes": [{"name": "com.amazonaws.ecs.capability.logging-driver.awslogs"}],
    "registeredAt": "2026-12-01T10:00:00Z",
    "registeredBy": "arn:aws:sts::123456789012:assumed-role/deploy/gha",
    "containerDefinitions": [
        {
            "name": "app",
            "image": f"{REPOSITORY}@{OTHER_DIGEST}",
            "environment": [{"name": "LOG_LEVEL", "value": "info"}],
            "secrets": [
                {
                    "name": "DATABASE_URL",
                    "valueFrom": "arn:aws:secretsmanager:eu-west-1:123456789012:secret:demo-api/DATABASE_URL",
                }
            ],
        },
        {"name": "log-router", "image": "public.ecr.aws/aws-observability/aws-for-fluent-bit:stable"},
    ],
}

NEW_TASKS = [
    {"arn": "arn:aws:ecs:eu-west-1:123456789012:task/demo/1", "td": "NEW", "digest": DIGEST},
    {"arn": "arn:aws:ecs:eu-west-1:123456789012:task/demo/2", "td": "NEW", "digest": DIGEST},
]


class DeployScriptTest(unittest.TestCase):
    def run_deploy(self, scenario, image=IMAGE, timeout_seconds=30):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])

        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        aws = bin_dir / "aws"
        aws.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{FAKE_AWS}" "$@"\n')
        aws.chmod(0o755)

        scenario.setdefault("task_definition", LIVE_TASK_DEFINITION)
        (tmp / "scenario.json").write_text(json.dumps(scenario))
        github_output = tmp / "github_output"
        github_output.touch()

        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CLUSTER": "demo",
            "SERVICE": "demo-api",
            "CONTAINER_NAME": "app",
            "IMAGE": image,
            "TIMEOUT_SECONDS": str(timeout_seconds),
            "POLL_SECONDS": "0",
            "GITHUB_OUTPUT": str(github_output),
            "FAKE_AWS_SCENARIO": str(tmp / "scenario.json"),
            "FAKE_AWS_STATE": str(tmp / "state.json"),
            "FAKE_AWS_LOG": str(tmp / "calls.log"),
        }
        proc = subprocess.run(
            ["bash", str(DEPLOY)], env=env, capture_output=True, text=True, timeout=60
        )

        state_file = tmp / "state.json"
        state = json.loads(state_file.read_text()) if state_file.exists() else {"updates": []}
        calls_file = tmp / "calls.log"
        calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
        outputs = dict(
            line.split("=", 1) for line in github_output.read_text().splitlines() if "=" in line
        )
        return proc, state, calls, outputs

    def test_successful_deploy(self):
        proc, state, _, outputs = self.run_deploy(
            {
                "deploy_states": [["NEW", "IN_PROGRESS", 1, 2], ["NEW", "COMPLETED", 2, 2]],
                "tasks": NEW_TASKS,
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(state["updates"], [NEW])
        self.assertEqual(outputs["task-definition-arn"], NEW)
        self.assertEqual(outputs["rolled-back"], "false")
        self.assertIn("All 2 running tasks run", proc.stdout)

    def test_new_task_definition_changes_only_the_image(self):
        proc, state, _, _ = self.run_deploy(
            {"deploy_states": [["NEW", "COMPLETED", 2, 2]], "tasks": NEW_TASKS}
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        registered = state["registered"]
        app, sidecar = registered["containerDefinitions"]
        self.assertEqual(app["image"], IMAGE)
        self.assertEqual(app["secrets"], LIVE_TASK_DEFINITION["containerDefinitions"][0]["secrets"])
        self.assertEqual(sidecar, LIVE_TASK_DEFINITION["containerDefinitions"][1])
        self.assertEqual(registered["taskRoleArn"], LIVE_TASK_DEFINITION["taskRoleArn"])
        for field in ("taskDefinitionArn", "revision", "status", "requiresAttributes",
                      "compatibilities", "registeredAt", "registeredBy"):
            self.assertNotIn(field, registered, f"{field} must be stripped before registering")

    def test_failed_rollout_rolls_back(self):
        proc, state, _, outputs = self.run_deploy(
            {
                "deploy_states": [["NEW", "IN_PROGRESS", 0, 2], ["NEW", "FAILED", 0, 2]],
                "rollback_states": [["PREV", "COMPLETED", 2, 2]],
            }
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(state["updates"], [NEW, PREV])
        self.assertEqual(outputs["rolled-back"], "true")
        self.assertIn("Rollback complete", proc.stdout)

    def test_ecs_circuit_breaker_rollback_is_a_failure(self):
        # ECS already put the old version back. "Stable" here means stable on the OLD image.
        proc, state, _, _ = self.run_deploy(
            {
                "deploy_states": [["PREV", "COMPLETED", 2, 2]],
                "rollback_states": [["PREV", "COMPLETED", 2, 2]],
            }
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ECS rolled it back", proc.stdout)
        self.assertEqual(state["updates"], [NEW, PREV])

    def test_completed_rollout_running_another_digest_rolls_back(self):
        proc, state, _, _ = self.run_deploy(
            {
                "deploy_states": [["NEW", "COMPLETED", 2, 2]],
                "rollback_states": [["PREV", "COMPLETED", 2, 2]],
                "tasks": [NEW_TASKS[0], {**NEW_TASKS[1], "digest": OTHER_DIGEST}],
            }
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("1 of 2 running tasks do not run", proc.stdout)
        self.assertEqual(state["updates"], [NEW, PREV])

    def test_timeout_rolls_back(self):
        proc, state, _, _ = self.run_deploy(
            {
                "deploy_states": [["NEW", "IN_PROGRESS", 1, 2]],
                "rollback_states": [["PREV", "COMPLETED", 2, 2]],
            },
            timeout_seconds=0,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Timed out", proc.stdout)
        self.assertEqual(state["updates"], [NEW, PREV])

    def test_image_without_digest_is_refused_before_any_call(self):
        proc, _, calls, _ = self.run_deploy({}, image=f"{REPOSITORY}:latest")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("must be pinned by digest", proc.stdout)
        self.assertEqual(calls, [])

    def test_missing_container_is_refused_before_registering(self):
        task_definition = {
            **LIVE_TASK_DEFINITION,
            "containerDefinitions": [{"name": "web", "image": "nginx"}],
        }
        proc, state, _, _ = self.run_deploy(
            {"task_definition": task_definition, "deploy_states": [["NEW", "COMPLETED", 1, 1]]}
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("container app is not in", proc.stdout)
        self.assertNotIn("registered", state)
        self.assertEqual(state["updates"], [])

    def test_unknown_service_is_refused(self):
        proc, state, _, _ = self.run_deploy({"live": "None", "deploy_states": [["NEW", "COMPLETED", 1, 1]]})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not found in cluster", proc.stdout)
        self.assertEqual(state["updates"], [])


if __name__ == "__main__":
    unittest.main()
