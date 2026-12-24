"""Fork pull requests must never reach a self-hosted runner.

This repository is public, and its self-hosted jobs run on a physical machine
that is not torn down between jobs. They execute code from the branch under
test before any human reads it: the macOS job runs the branch's build backend
via `uv pip install -e` and its conftest.py via pytest. Without a gate, opening
a pull request is remote code execution on someone's desk.

GitHub's first-time-contributor approval prompt does not cover this: approving
a contributor once exempts every later pull request from that account. The
repository is therefore set to require approval for *all* external
contributors, and that setting is the actual control.

The gate asserted below is defence in depth, not a boundary. For
`pull_request` events GitHub runs the workflow file from the pull request's
own head ref, not from the base branch, so a fork PR can edit or delete the
very `if:` condition these tests check. The gate stops an unmodified workflow
from reaching a runner; it cannot stop one that rewrites it. These tests exist
to catch the gate being dropped by accident - a refactor, a merge, a careless
edit - not by an attacker. Do not treat a passing run here as evidence that
fork PRs cannot reach the runners.
"""

from pathlib import Path
import re


WORKFLOW_DIR = Path(__file__).parents[1] / ".github" / "workflows"

# Kept byte-identical to the copy in tests/test_windows_installer.py.
FORK_GATE = (
    "github.event_name == 'push' "
    "|| github.event.pull_request.head.repo.full_name == github.repository"
)
IOS_TESTS_GATE = (
    f"${{{{ !cancelled() && ({FORK_GATE}) "
    "&& needs.changes.outputs.ios != 'false' }}"
)


def _jobs(text):
    """Split a workflow into (name, body) pairs at two-space job indentation.

    Scoped to the `jobs:` section first. Keys under `on:` sit at the same
    indentation as job names - `  pull_request:` is indistinguishable from a
    job called `pull_request` by indentation alone.
    """
    section = re.search(r"(?ms)^jobs:\n(.*)\Z", text)
    if not section:
        return
    body_text = section.group(1)
    starts = [m for m in re.finditer(r"(?m)^  ([a-zA-Z0-9_-]+):$", body_text)]
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(body_text)
        yield m.group(1), body_text[m.start():end]


def test_every_self_hosted_job_excludes_fork_pull_requests():
    checked = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        # Only workflows a fork can trigger are at risk. A tag- or
        # dispatch-triggered workflow is not reachable from a pull request.
        if not re.search(r"(?m)^  pull_request:", text):
            continue
        for name, body in _jobs(text):
            cloud_gated_job = path.name == "cloud.yml" and name in {
                "changes",
                "tests",
                "ios-tests",
            }
            if not cloud_gated_job and not re.search(r"(?m)^\s*runs-on:.*self-hosted", body):
                continue
            gates = re.findall(r"(?m)^    if: (.+)$", body)
            expected_gates = {
                FORK_GATE,
                IOS_TESTS_GATE,
            }
            assert any(g in expected_gates for g in gates) or "${{ false }}" in " ".join(gates), (
                f"{path.name}:{name} is reachable from a fork pull request. "
                "Add the fork gate."
            )
            checked.append(f"{path.name}:{name}")

    # A refactor that renames the jobs or restructures the workflows must not
    # quietly reduce this to asserting nothing at all.
    assert sorted(checked) == [
        "cloud.yml:changes",
        "cloud.yml:ios-tests",
        "cloud.yml:tests",
    ]


def test_cloud_runner_allocation_avoids_unnecessary_macos_load():
    cloud_text = (WORKFLOW_DIR / "cloud.yml").read_text(encoding="utf-8")
    assert re.search(
        r"(?m)^concurrency:\n"
        r"  group: \$\{\{ github\.workflow \}\}-\$\{\{ github\.event\.pull_request\.number \|\| github\.run_id \}\}\n"
        r"  cancel-in-progress: \$\{\{ github\.event_name == 'pull_request' \}\}$",
        cloud_text,
    )

    jobs = dict(_jobs(cloud_text))
    changes_job = jobs["changes"]
    assert re.search(r"(?m)^    runs-on: ubuntu-latest$", changes_job)
    assert "run_ios=true" in changes_job
    assert "--no-renames" in changes_job
    for pattern in (
        "ios/*",
        "wattracker/cloud/*",
        "tests/vectors/*",
        ".github/workflows/cloud.yml",
        ".github/workflows/ios-release.yml",
    ):
        assert pattern in changes_job

    tests_job = jobs["tests"]
    assert re.search(r"(?m)^    runs-on: ubuntu-24\.04$", tests_job)
    assert 'QTWEBENGINE_DISABLE_SANDBOX: "1"' in tests_job
    assert "playwright install --with-deps chromium" in tests_job
    assert "caffeinate" not in tests_job
    assert "pgrep -x Runner.Worker" not in tests_job

    ios_job = jobs["ios-tests"]
    assert re.search(r"(?m)^    runs-on: macos-26-intel$", ios_job)
    assert re.search(r"(?m)^    needs: changes$", ios_job)
    assert "caffeinate" not in ios_job
    assert "pgrep -x Runner.Worker" not in ios_job

    windows_jobs = dict(_jobs((WORKFLOW_DIR / "windows.yml").read_text(encoding="utf-8")))
    assert re.search(r"(?m)^    runs-on: macos-latest$", windows_jobs["macos-preview"])


def test_windows_coverage_jobs_use_hosted_python_312_without_fork_gates():
    text = (WORKFLOW_DIR / "windows.yml").read_text(encoding="utf-8")
    jobs = dict(_jobs(text))
    for name in ("windows-real", "package-unsigned"):
        job = jobs[name]
        assert re.search(r"(?m)^    runs-on: windows-latest$", job)
        assert FORK_GATE not in job
        assert "uses: actions/setup-python@v5" in job
        assert 'python-version: "3.12"' in job


def test_cloud_ios_tests_job_has_required_security_and_test_configuration():
    text = (WORKFLOW_DIR / "cloud.yml").read_text(encoding="utf-8")
    jobs = dict(_jobs(text))
    assert "ios-tests" in jobs
    ios_job = jobs["ios-tests"]

    assert re.search(r"(?m)^  pull_request:$", text)
    assert re.search(r"(?m)^    needs: changes$", ios_job)
    assert f"if: {IOS_TESTS_GATE}" in ios_job
    assert re.search(r"(?m)^    runs-on: macos-26-intel$", ios_job)
    assert not re.search(r"(?m)^\s*continue-on-error:\s*true\s*$", ios_job)
    assert not re.search(r"\|\|\s*true\b", ios_job)
    assert "caffeinate" not in ios_job
    assert "pgrep -x Runner.Worker" not in ios_job
    assert "xcodebuild test" in ios_job
    assert "-project ios/WatTracker/WatTracker.xcodeproj" in ios_job
    assert "-scheme wattracker" in ios_job
    assert "-destination 'platform=iOS Simulator,name=iPhone 17 Pro'" in ios_job
    assert '-derivedDataPath "$RUNNER_TEMP/ios-test-dd"' in ios_job


def test_no_workflow_uses_pull_request_target():
    """`pull_request_target` runs the base branch's workflow with write-scoped
    secrets while checking out attacker-controlled code - the classic path to
    exfiltrating repository secrets from a fork. It has never been used here.
    """
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        assert "pull_request_target" not in text, path.name


def test_no_workflow_interpolates_event_data_into_a_run_block():
    """`${{ github.event.* }}` inside `run:` is shell injection: a pull request
    title or branch name containing backticks executes on the runner. Values
    that need to reach a script must go through `env:` instead.
    """
    pattern = re.compile(r"\$\{\{\s*github\.(event\.|head_ref)")
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        for name, body in _jobs(path.read_text(encoding="utf-8")):
            for block in re.findall(r"(?ms)^\s*run: \|?\s*\n(.*?)(?=^\s*- |^\s{0,4}\w|\Z)", body):
                assert not pattern.search(block), f"{path.name}:{name}"
