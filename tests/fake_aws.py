"""A fake `aws` CLI for testing deploy.sh without an AWS account.

It answers only the calls deploy.sh makes:
- FAKE_AWS_SCENARIO: JSON file saying what ECS reports.
- FAKE_AWS_STATE: JSON file that remembers what happened between calls.
- FAKE_AWS_LOG: every call is appended here as one JSON line.
"""

import json
import os
import sys

PREV = "arn:aws:ecs:eu-west-1:123456789012:task-definition/demo-api:7"
NEW = "arn:aws:ecs:eu-west-1:123456789012:task-definition/demo-api:8"
ALIASES = {"PREV": PREV, "NEW": NEW}


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def option(argv, name):
    return argv[argv.index(name) + 1]


def main(argv):
    scenario = load(os.environ["FAKE_AWS_SCENARIO"], {})
    state_path = os.environ["FAKE_AWS_STATE"]
    state = load(state_path, {"updates": []})

    def save():
        with open(state_path, "w") as f:
            json.dump(state, f)

    with open(os.environ["FAKE_AWS_LOG"], "a") as log:
        log.write(json.dumps(argv) + "\n")

    command = argv[:2]

    if command == ["ecs", "describe-services"]:
        if option(argv, "--query") == "services[0].taskDefinition":
            print(scenario.get("live", PREV))
            return 0
        # The PRIMARY deployment: one list of states for the deploy, another for
        # the rollback. Each poll takes the next state; the last one repeats.
        phase = "rollback_states" if len(state["updates"]) > 1 else "deploy_states"
        states = scenario[phase]
        i = state.get(phase + "_polls", 0)
        state[phase + "_polls"] = i + 1
        save()
        td, rollout, running, desired = states[min(i, len(states) - 1)]
        print(f"{ALIASES.get(td, td)}\t{rollout}\t{running}\t{desired}")
        return 0

    if command == ["ecs", "describe-task-definition"]:
        print(json.dumps(scenario["task_definition"]))
        return 0

    if command == ["ecs", "register-task-definition"]:
        path = option(argv, "--cli-input-json").removeprefix("file://")
        with open(path) as f:
            state["registered"] = json.load(f)
        save()
        print(NEW)
        return 0

    if command == ["ecs", "update-service"]:
        state["updates"].append(option(argv, "--task-definition"))
        save()
        print("{}")
        return 0

    if command == ["ecs", "list-tasks"]:
        tasks = scenario.get("tasks", [])
        print("\t".join(t["arn"] for t in tasks))
        return 0

    if command == ["ecs", "describe-tasks"]:
        tasks = [
            {
                "taskArn": t["arn"],
                "taskDefinitionArn": ALIASES.get(t["td"], t["td"]),
                "containers": [{"name": "app", "imageDigest": t["digest"]}],
            }
            for t in scenario.get("tasks", [])
        ]
        print(json.dumps({"tasks": tasks}))
        return 0

    sys.stderr.write(f"fake aws: unexpected call {argv}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
