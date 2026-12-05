"""Contract tests for the workflows: the safety rules can't be removed by accident.

- every deploy runs after the build that scanned its image, and uses that image;
- the deploy job runs only after the ref guard;
- the image is scanned before it is pushed, and a finding fails the run;
- prod deploys only from version tags, staging only from main;
- every workflow sets its own permissions;
- deploy workflows skip, rather than fail, until their AWS role is configured;
- third-party actions and images are pinned to an exact commit or digest.
"""

import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
BUILD = "./.github/workflows/_build-scan-push.yml"
DEPLOY = "./.github/workflows/_deploy.yml"


def load(path):
    with open(path) as f:
        workflow = yaml.safe_load(f)
    # YAML 1.1 reads the bare key `on` as the boolean True.
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def workflows():
    return {p.name: load(p) for p in sorted(WORKFLOWS.glob("*.yml"))}


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def deploy_jobs(workflow):
    return {name: job for name, job in workflow["jobs"].items() if job.get("uses") == DEPLOY}


class WorkflowContractTest(unittest.TestCase):
    def test_every_workflow_sets_permissions(self):
        for name, workflow in workflows().items():
            with self.subTest(workflow=name):
                self.assertIn("permissions", workflow, f"{name} must declare its token permissions")

    def test_actions_and_images_are_pinned(self):
        sha = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
        for name, workflow in workflows().items():
            for job_name, job in workflow["jobs"].items():
                for step in job.get("steps", []):
                    uses = step.get("uses")
                    if uses is None or uses.startswith("./"):
                        continue
                    with self.subTest(workflow=name, job=job_name, uses=uses):
                        if uses.startswith("docker://"):
                            self.assertIn("@sha256:", uses, "pin container actions by digest")
                        else:
                            self.assertRegex(uses, sha, "pin actions to a full commit SHA")

    def test_every_deploy_uses_the_image_its_build_scanned(self):
        found = 0
        for name, workflow in workflows().items():
            jobs = workflow["jobs"]
            for job_name, job in deploy_jobs(workflow).items():
                found += 1
                with self.subTest(workflow=name, job=job_name):
                    builds = [n for n in as_list(job.get("needs")) if jobs[n].get("uses") == BUILD]
                    self.assertEqual(len(builds), 1, "a deploy must need exactly one build-scan-push job")
                    self.assertEqual(
                        job["with"]["image"].replace(" ", ""),
                        "${{needs.%s.outputs.image}}" % builds[0],
                        "deploy the image that build produced, nothing else",
                    )
        self.assertGreater(found, 0, "no deploy jobs found")

    def test_deploys_skip_until_their_aws_role_is_configured(self):
        for name, workflow in workflows().items():
            for job_name, job in workflow["jobs"].items():
                if job.get("uses") != BUILD:
                    continue
                with self.subTest(workflow=name, job=job_name):
                    role = job["with"]["aws-role-arn"]
                    var = re.fullmatch(r"\$\{\{\s*(vars\.\w+)\s*\}\}", role).group(1)
                    self.assertEqual(job.get("if", "").replace(" ", ""), f"{var}!=''".replace(" ", ""))

    def test_deploy_job_runs_after_the_guard(self):
        jobs = load(WORKFLOWS / "_deploy.yml")["jobs"]
        self.assertIn("guard", jobs)
        self.assertIn("guard", as_list(jobs["deploy"].get("needs")))
        self.assertIn("environment", jobs["deploy"], "deploy must run in a GitHub environment")
        guard_script = " ".join(step.get("run", "") for step in jobs["guard"]["steps"])
        self.assertIn("exit 1", guard_script)

    def test_image_is_scanned_before_it_is_pushed(self):
        steps = load(WORKFLOWS / "_build-scan-push.yml")["jobs"]["build"]["steps"]
        scan = next(i for i, s in enumerate(steps) if "trivy-action" in s.get("uses", ""))
        push = next(i for i, s in enumerate(steps) if s.get("id") == "push")
        self.assertLess(scan, push, "scan must come before push")
        settings = steps[scan]["with"]
        self.assertEqual(str(settings["exit-code"]), "1", "a finding must fail the run")
        self.assertTrue({"CRITICAL", "HIGH"} <= set(settings["severity"].split(",")))

    def test_environments_accept_only_their_refs(self):
        cases = {
            "release.yml": ("prod", ["refs/tags/v1.2.3"], ["refs/heads/main", "refs/tags/v1.2", "refs/heads/v1.2.3"]),
            "deploy-staging.yml": ("staging", ["refs/heads/main"], ["refs/heads/main-old", "refs/tags/v1.2.3"]),
            "deploy-dev.yml": (None, ["refs/heads/dev1", "refs/heads/dev12"], ["refs/heads/main", "refs/heads/devil"]),
        }
        for name, (environment, allowed, refused) in cases.items():
            job = next(iter(deploy_jobs(load(WORKFLOWS / name)).values()))
            pattern = re.compile(job["with"]["allowed-ref"])
            with self.subTest(workflow=name):
                if environment:
                    self.assertEqual(job["with"]["environment"], environment)
                for ref in allowed:
                    self.assertTrue(pattern.search(ref), f"{ref} should deploy")
                for ref in refused:
                    self.assertFalse(pattern.search(ref), f"{ref} must not deploy")


if __name__ == "__main__":
    unittest.main()
