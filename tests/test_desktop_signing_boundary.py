"""The desktop release workflows keep signing apart from building (#575).

A `v*` tag builds the app and signs it. Building runs a great deal of code this
repository does not own - pip, pytest's plugins, PyInstaller, the frozen app -
and signing holds the Developer ID (or Authenticode) key. These tests hold the
line between the two: which job may see the protected environment, what that job
may run, and what has to be true before it touches a secret.

They read the checkout. The other half of the boundary is GitHub settings,
which no test here can see: the environments' required reviewer and `v*` tag
policy, and the ruleset that makes `v*` tags admin-only. docs/macos-packaging.md
records those.

Nothing here signs anything or reaches a keychain: `security` is always a fake.
"""

import base64
import os
from pathlib import Path
import re
import subprocess
import textwrap

import pytest
import yaml


ROOT = Path(__file__).parents[1]
BASH = "/bin/bash"
ENVIRONMENTS = {
    "macos-release.yml": "macos-code-signing",
    "windows-release.yml": "windows-code-signing",
}
WORKFLOWS = sorted(ENVIRONMENTS)
SHIPPING_ARTIFACT = {
    "macos-release.yml": "wattracker-macos-signed",
    "windows-release.yml": "wattracker-windows-x64-signed",
}
GATE = "Require the tagged commit to be on main"
IMPORT = "Import Developer ID certificate into a temporary keychain"
CLEANUP = "Remove the signing keychain"
UNPACK = "Unpack the unsigned bundle"
TAG_CHECK = "Verify release tag matches desktop version"
PACK = "Pack the unsigned bundle for the signing job"

# Anything a workflow expression can name that an environment protects, plus
# the job token. `secrets` alone, not `secrets.`, so that toJSON(secrets) and
# secrets['X'] count as well, and in any case because Actions ignores it.
_PROTECTED = re.compile(
    r"\$\{\{.*(\bsecrets\b|\bvars\b|\bgithub\s*(\.\s*token\b|\[|\)))",
    re.IGNORECASE | re.DOTALL,
)
# The only actions these workflows use, at the only commits they may use them.
# checkout must be v6.0.2 or newer: before that it replaces an annotated tag
# with a lightweight one, and the release tag check then refuses every release.
ACTIONS = {
    "actions/checkout": "de0fac2e4500dabe0009e67214ff5f5447ce83dd",  # v6.0.2
    "actions/setup-python": "a26af69be951a213d495a4c3e4e4022e16d87065",  # v5.6.0
    "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",  # v4.6.2
    "actions/download-artifact": "d3f86a106a0bac45b974a628896c90dbdf5c8093",  # v4.3.0
}
# What the sign job (and the macOS verify job) may contain, in full.
ALLOWED_JOBS = ROOT / "tests" / "desktop_signing_jobs.yml"
# Whatever installs or executes project or third-party code.
_BUILD_TOOLS = re.compile(
    r"\b(pip3?|pipx|pytest|pyinstaller|python3?|uv|npm|npx|brew|choco|winget|smoke_\w+)\b",
    re.IGNORECASE,
)


def _workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def _jobs(name):
    return _workflow(name)["jobs"]


def _step(job, name):
    matches = [step for step in job["steps"] if step.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def _strings(node):
    """Every key and scalar in a parsed YAML node, as text."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)
    else:
        yield str(node)


def _names_protected_value(node):
    return any(_PROTECTED.search(text) for text in _strings(node))


def _code(script):
    return "\n".join(
        line for line in script.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def _without_comments(job):
    """The job as parsed, with comments and blank lines dropped from scripts."""
    return {
        **job,
        "steps": [
            {**step, "run": _code(step["run"])} if "run" in step else step
            for step in job["steps"]
        ],
    }


# ------------------------------------------------------------ who holds what
@pytest.mark.parametrize("name", WORKFLOWS)
def test_only_the_sign_job_has_the_environment(name):
    holders = {job: spec["environment"] for job, spec in _jobs(name).items() if "environment" in spec}
    assert holders == {"sign": ENVIRONMENTS[name]}


@pytest.mark.parametrize("name", WORKFLOWS)
def test_no_secret_reaches_anything_but_the_sign_jobs_steps(name):
    workflow = _workflow(name)
    jobs = workflow.pop("jobs")
    # Workflow-level env or defaults would reach every job.
    assert not _names_protected_value(workflow)
    for job, spec in jobs.items():
        if job == "sign":
            # Job-level env would reach every step, the checkout included.
            spec = {key: value for key, value in spec.items() if key != "steps"}
        assert "secrets" not in spec, job
        assert not _names_protected_value(spec), job


@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_job_token_is_read_only_and_not_left_in_the_checkout(name):
    workflow = _workflow(name)
    assert workflow["permissions"] == {"contents": "read"}
    for job, spec in workflow["jobs"].items():
        assert "permissions" not in spec, job
        for step in spec["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False, job


# ------------------------------------------------------ what the sign job runs
@pytest.mark.parametrize(
    ("name", "job"),
    [("macos-release.yml", "sign"), ("macos-release.yml", "verify"), ("windows-release.yml", "sign")],
)
def test_the_job_is_exactly_what_was_reviewed(name, job):
    """An allowlist of whole steps: a denylist cannot name every way to run code.

    A new step, command, condition, action input or environment entry in the
    job that holds the key, or in the job that decides what ships, fails here
    until tests/desktop_signing_jobs.yml is changed to match. Comments do not
    count.
    """
    allowed = yaml.safe_load(ALLOWED_JOBS.read_text(encoding="utf-8"))[name][job]
    actual = _without_comments(_jobs(name)[job])
    assert [step["name"] for step in actual["steps"]] == [step["name"] for step in allowed["steps"]]
    for got, want in zip(actual["steps"], _without_comments(allowed)["steps"]):
        assert got == want
    assert {k: v for k, v in actual.items() if k != "steps"} == {
        k: v for k, v in allowed.items() if k != "steps"
    }


@pytest.mark.parametrize("name", WORKFLOWS)
def test_nothing_outside_the_jobs_can_change_them(name):
    workflow = _workflow(name)
    # No workflow-level env or defaults. YAML 1.1 reads the `on` key as True.
    assert set(workflow) == {"name", True, "permissions", "jobs"}
    assert workflow[True] == {"push": {"tags": ["v*"]}}
    assert list(workflow["jobs"]) == (
        ["build", "sign", "verify"] if name == "macos-release.yml" else ["build", "sign"]
    )


@pytest.mark.parametrize("name", WORKFLOWS)
def test_no_failure_is_ignored(name):
    for job, spec in _jobs(name).items():
        assert "continue-on-error" not in spec, job
        for step in spec["steps"]:
            assert "continue-on-error" not in step, (job, step["name"])
            if step["name"] != CLEANUP:
                assert "if" not in step, (job, step["name"])
            # The tag check tolerates a missing tag on purpose and refuses it a
            # line later; its own test below runs it.
            if step["name"] not in (CLEANUP, TAG_CHECK):
                assert not re.search(r"\|\|\s*(true|:|echo|exit 0)|set \+", _code(step.get("run", ""))), (
                    job, step["name"],
                )


@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_sign_job_installs_and_builds_nothing(name):
    job = _jobs(name)["sign"]
    for step in job["steps"]:
        found = _BUILD_TOOLS.search(_code(step.get("run", "")))
        assert not found, (step["name"], found)
    # setup-python, or any other action, would be more code beside the key.
    actions = {step["uses"].split("@")[0] for step in job["steps"] if "uses" in step}
    assert actions == {
        "actions/checkout",
        "actions/download-artifact",
        "actions/upload-artifact",
    }


@pytest.mark.parametrize("script", ["sign-macos.sh", "sign-macos-release.sh", "sign-windows.ps1"])
def test_the_signing_scripts_need_no_python(script):
    # They run inside the sign job, so the rule above covers them too.
    assert not _BUILD_TOOLS.search(_code((ROOT / "packaging" / script).read_text(encoding="utf-8")))


@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_build_job_does_the_building(name):
    # The complement of the test above: the split moved these, it did not lose
    # them.
    build = "\n".join(_code(step.get("run", "")) for step in _jobs(name)["build"]["steps"])
    for needed in ("pip install", "-m pytest -q", "smoke_installed.py", "-m PyInstaller"):
        assert needed in build, needed
    assert "smoke_frozen" in build


@pytest.mark.parametrize("name", WORKFLOWS)
def test_signing_waits_for_a_successful_build(name):
    job = _jobs(name)["sign"]
    assert job["needs"] == "build"
    # `if: always()` here would sign after a failed build or test run.
    assert job.get("if") in (None, "${{ false }}")


def test_both_windows_jobs_stay_disabled():
    # Until there is a certificate and #578 is fixed.
    assert {job: spec.get("if") for job, spec in _jobs("windows-release.yml").items()} == {
        "build": "${{ false }}",
        "sign": "${{ false }}",
    }


@pytest.mark.parametrize("name", WORKFLOWS)
def test_actions_are_the_known_ones_at_the_known_commits(name):
    for job, spec in _jobs(name).items():
        for step in spec["steps"]:
            if "uses" in step:
                action, _, commit = step["uses"].partition("@")
                assert ACTIONS.get(action) == commit, (job, step["uses"])


def test_the_build_job_tests_and_smokes_what_it_hands_over():
    job = _jobs("macos-release.yml")["build"]
    assert set(job) == {"runs-on", "timeout-minutes", "env", "steps"}
    assert job["env"] == {"WATTRACKER_AUTO_SCAN": "0", "WATTRACKER_OPEN_BROWSER": "0"}
    handoff = "handoff/wattracker-macos-unsigned.tar.gz"
    # The tests, unsoftened, before anything is frozen; then the archive; then a
    # smoke of the copy that came out of it; then that archive and nothing else.
    expected = [
        {"name": "Run full test suite", "run": "python -m pytest -q"},
        {
            "name": "Smoke-test the unsigned frozen application",
            "run": "python packaging/smoke_frozen_macos.py roundtrip/wattracker.app",
        },
        {
            "name": "Hand the unsigned bundle to the signing job",
            "uses": f"actions/upload-artifact@{ACTIONS['actions/upload-artifact']}",
            "with": {
                "name": "internal-macos-unsigned-handoff",
                "path": handoff,
                "if-no-files-found": "error",
                "retention-days": 7,
            },
        },
    ]
    for step in expected:
        assert _step(job, step["name"]) == step
    names = [step["name"] for step in job["steps"]]
    order = [
        names.index(n) for n in (
            "Run full test suite", "Build frozen application bundle", PACK,
            "Smoke-test the unsigned frozen application",
            "Hand the unsigned bundle to the signing job",
        )
    ]
    assert order == sorted(order)
    assert order[-1] == len(names) - 1


def test_the_windows_build_job_tests_and_smokes_what_it_hands_over():
    job = _jobs("windows-release.yml")["build"]
    assert set(job) == {"if", "runs-on", "timeout-minutes", "env", "steps"}
    assert _step(job, "Run full test suite") == {
        "name": "Run full test suite", "shell": "pwsh", "run": "python -m pytest -q",
    }
    names = [step["name"] for step in job["steps"]]
    pack = names.index("Pack the unsigned binaries for the signing job")
    for smoke in (
        "Smoke-test frozen application",
        "Assert frozen application can still see Bluetooth",
        "Smoke-test frozen connector",
    ):
        assert names.index(smoke) < pack
    assert job["steps"][-1]["with"]["path"] == "handoff/wattracker-windows-unsigned.tar.gz"
    assert pack == len(names) - 2


# ---------------------------------------------------------- the ancestry gate
@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_ancestry_gate_precedes_every_secret(name):
    steps = _jobs(name)["sign"]["steps"]
    names = [step["name"] for step in steps]
    gate = names.index(GATE)
    protected = [i for i, step in enumerate(steps) if _names_protected_value(step)]
    assert protected, "the scan found no secret at all, so it proves nothing"
    assert gate < min(protected)
    # Only the checkout it needs comes first, with the history it reads.
    assert [step["uses"].split("@")[0] for step in steps[:gate]] == ["actions/checkout"]
    assert steps[0]["with"]["fetch-depth"] == 0


@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_gate_cannot_be_skipped_or_ignored(name):
    jobs = _jobs(name)
    for job in ("build", "sign"):
        gate = _step(jobs[job], GATE)
        assert set(gate) == {"name", "shell", "run"}, job  # no if, no continue-on-error
        assert "continue-on-error" not in jobs[job]
    # In the build job it comes before anything is installed or built.
    names = [step["name"] for step in jobs["build"]["steps"]]
    assert names.index(GATE) == 1


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=cwd, check=True, text=True, capture_output=True,
    ).stdout.strip()


def _bash(script, cwd, env):
    if not Path(BASH).exists():
        pytest.skip("needs /bin/bash")
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=cwd, env=env, text=True, capture_output=True, check=False, timeout=60,
    )


@pytest.mark.parametrize("job", ["build", "sign"])
@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_gate_accepts_main_and_refuses_everything_else(tmp_path, name, job):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "older main")
    older = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "main")
    main = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", main)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "never merged")
    ahead = _git(repo, "rev-parse", "HEAD")

    script = _step(_jobs(name)[job], GATE)["run"]

    def run(sha):
        return _bash(script, repo, {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GITHUB_SHA": sha})

    assert run(main).returncode == 0
    assert run(older).returncode == 0
    refused = run(ahead)
    assert refused.returncode != 0
    assert "not an ancestor of origin/main" in refused.stderr
    # git prefers a tag over a remote branch of the same short name, and the
    # checkout fetches every tag, so a decoy must not stand in for main.
    _git(repo, "tag", "origin/main", ahead)
    decoyed = run(ahead)
    assert decoyed.returncode != 0
    assert "not an ancestor of origin/main" in decoyed.stderr
    assert run(main).returncode == 0
    # A checkout that did not bring origin/main along must not pass either.
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert run(main).returncode != 0


@pytest.mark.parametrize("name", WORKFLOWS)
def test_the_tag_check_refuses_a_lightweight_or_mismatched_tag(tmp_path, name):
    repo, fakes = tmp_path / "repo", tmp_path / "bin"
    repo.mkdir()
    fakes.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "release")
    _git(repo, "tag", "-a", "v1.2.3", "-m", "release")
    _git(repo, "tag", "v1.2.4")
    _git(repo, "tag", "-a", "v1.2.3-rc1", "-m", "candidate")
    step = _step(_jobs(name)["build"], TAG_CHECK)
    assert set(step) == {"name", "shell", "run"}

    def run(tag, version):
        # Stands in for packaging/_version.py, which has its own tests.
        (fakes / "python").write_text(f"#!/bin/sh\necho {version}\n")
        (fakes / "python").chmod(0o755)
        return _bash(step["run"], repo, {
            "PATH": f"{fakes}:{os.environ['PATH']}", "HOME": str(tmp_path), "GITHUB_REF_NAME": tag,
        })

    assert run("v1.2.3", "1.2.3").returncode == 0
    lightweight = run("v1.2.4", "1.2.4")
    assert lightweight.returncode != 0
    assert "must be annotated" in lightweight.stderr
    assert run("v1.2.3", "1.2.2").returncode != 0
    assert run("v1.2.3-rc1", "1.2.3-rc1").returncode != 0
    # Before the build, so nothing is made from a tag that will be refused.
    names = [s["name"] for s in _jobs(name)["build"]["steps"]]
    assert names.index(TAG_CHECK) < names.index("Run full test suite")


# ---------------------------------------------------------------- the hand-off
def _fake_bundle(dist):
    framework = dist / "wattracker.app" / "Contents" / "Frameworks" / "Qt.framework"
    (framework / "Versions" / "A").mkdir(parents=True)
    (framework / "Versions" / "A" / "Qt").write_text("lib")
    (framework / "Versions" / "Current").symlink_to("A")
    (framework / "Qt").symlink_to("Versions/Current/Qt")
    executable = dist / "wattracker.app" / "Contents" / "MacOS" / "wattracker"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    (dist / "wattracker.app" / "Contents" / "Info.plist").write_text("plist")


def _tree(root):
    return {
        path.relative_to(root).as_posix(): (
            f"-> {os.readlink(path)}" if path.is_symlink()
            else "dir" if path.is_dir()
            else (oct(path.stat().st_mode & 0o777), path.read_text())
        )
        for path in root.rglob("*")
    }


def test_the_hand_off_keeps_modes_and_symlinks(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    build, sign = tmp_path / "build", tmp_path / "sign"
    (build / "dist").mkdir(parents=True)
    sign.mkdir()
    _fake_bundle(build / "dist")
    before = _tree(build / "dist")
    assert before["wattracker.app/Contents/Frameworks/Qt.framework/Qt"] == "-> Versions/Current/Qt"
    assert before["wattracker.app/Contents/MacOS/wattracker"][0] == "0o755"

    jobs = _jobs("macos-release.yml")
    packed = _bash(_step(jobs["build"], PACK)["run"], build, env)
    assert packed.returncode == 0, packed.stderr
    # The copy the build job smoke-tests is the archive's, not PyInstaller's.
    assert _tree(build / "roundtrip") == before
    # upload-artifact and download-artifact carry the one file across.
    (build / "handoff").rename(sign / "handoff")
    unpacked = _bash(_step(jobs["sign"], UNPACK)["run"], sign, env)
    assert unpacked.returncode == 0, unpacked.stderr
    assert _tree(sign / "dist") == before


@pytest.mark.parametrize("hostile", ["extra-entry", "bundle-is-a-symlink"])
def test_the_sign_job_refuses_an_unexpected_hand_off(tmp_path, hostile):
    payload = tmp_path / "payload"
    payload.mkdir()
    if hostile == "extra-entry":
        _fake_bundle(payload)
        (payload / "packaging").mkdir()
    else:
        (payload / "wattracker.app").symlink_to("/usr")
    (tmp_path / "handoff").mkdir()
    subprocess.run(
        ["tar", "-czf", "handoff/wattracker-macos-unsigned.tar.gz", "-C", "payload",
         *sorted(p.name for p in payload.iterdir())],
        cwd=tmp_path, check=True,
    )
    result = _bash(
        _step(_jobs("macos-release.yml")["sign"], UNPACK)["run"], tmp_path,
        {"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )
    assert result.returncode != 0
    assert "exactly one wattracker.app" in result.stderr


@pytest.mark.parametrize("name", WORKFLOWS)
def test_each_download_names_an_artifact_the_job_it_needs_uploaded(name):
    jobs = _jobs(name)
    downloads = 0
    for spec in jobs.values():
        for step in spec["steps"]:
            if step.get("uses", "").startswith("actions/download-artifact@"):
                downloads += 1
                uploaded = [
                    s["with"]["name"] for s in jobs[spec["needs"]]["steps"]
                    if s.get("uses", "").startswith("actions/upload-artifact@")
                ]
                assert uploaded == [step["with"]["name"]]
    assert downloads == len(jobs) - 1


# ------------------------------------------------------- what ships, and when
@pytest.mark.parametrize("name", WORKFLOWS)
def test_only_the_last_job_publishes_under_the_shipping_name(name):
    jobs = _jobs(name)
    uploads = [
        (job, step["with"]["name"])
        for job, spec in jobs.items()
        for step in spec["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    last = list(jobs)[-1]
    assert [u for u in uploads if u[1] == SHIPPING_ARTIFACT[name]] == [(last, SHIPPING_ARTIFACT[name])]
    # Everything else is visibly not a release.
    assert all(a.startswith("internal-") for _, a in uploads if a != SHIPPING_ARTIFACT[name])


def test_the_signed_app_is_smoke_tested_before_it_ships():
    verify = _jobs("macos-release.yml")["verify"]
    assert verify["needs"] == "sign"
    assert "if" not in verify
    names = [step["name"] for step in verify["steps"]]
    unpack = names.index("Unpack the app from the signed DMG")
    smoke = names.index("Smoke-test the signed application")
    ship = names.index("Upload signed artifact only")
    assert unpack < smoke < ship
    assert verify["steps"][smoke]["run"] == (
        "python3 packaging/smoke_frozen_macos.py dist/wattracker.app"
    )
    assert "continue-on-error" not in verify["steps"][smoke]
    script = verify["steps"][unpack]["run"]
    # The app comes from the image that ships, checked against its checksum.
    assert script.index("shasum -a 256 -c") < script.index("hdiutil attach -readonly")
    assert "codesign --verify --deep --strict" in script


# ------------------------------------------- the signing key on disk (M14)
_P12 = b"not a real certificate"


def _run_import(tmp_path, fail_at=None):
    """Run the import step with a fake `security` that logs what it could see."""
    fakes, runner_temp = tmp_path / "bin", tmp_path / "runner-temp"
    fakes.mkdir()
    runner_temp.mkdir()
    log, github_env = tmp_path / "security.log", tmp_path / "github_env"
    github_env.write_text("")
    p12 = runner_temp / "wattracker-signing.p12"
    fake = fakes / "security"
    fake.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            exported=no
            grep -q '^WATTRACKER_SIGNING_KEYCHAIN=' "{github_env}" && exported=yes
            mode="$(ls -l "{p12}" 2>/dev/null | cut -c1-10)"
            echo "$1 exported=$exported mode=$mode" >> "{log}"
            [ "$1" != "{fail_at or ''}" ]
            """
        )
    )
    fake.chmod(0o755)
    result = _bash(
        _step(_jobs("macos-release.yml")["sign"], IMPORT)["run"],
        tmp_path,
        {
            "PATH": f"{fakes}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_ENV": str(github_env),
            "WATTRACKER_MACOS_SIGNING_P12_B64": base64.b64encode(_P12).decode(),
            "WATTRACKER_MACOS_SIGNING_P12_PASSWORD": "fake",
        },
    )
    return result, log.read_text().splitlines(), github_env, p12, fakes


def test_the_p12_is_private_and_gone_after_the_import(tmp_path):
    # The umask is what makes it private: start from a permissive one.
    previous = os.umask(0o022)
    try:
        result, calls, github_env, p12, _ = _run_import(tmp_path)
    finally:
        os.umask(previous)
    assert result.returncode == 0, result.stderr
    assert calls and all("mode=-rw-------" in call for call in calls), calls
    assert not p12.exists()
    assert github_env.read_text() == (
        f"WATTRACKER_SIGNING_KEYCHAIN={p12.with_name('wattracker-signing.keychain-db')}\n"
    )


@pytest.mark.parametrize("fail_at", ["create-keychain", "import", "set-key-partition-list"])
def test_a_failed_import_leaves_no_p12_and_a_keychain_that_gets_deleted(tmp_path, fail_at):
    result, calls, github_env, p12, fakes = _run_import(tmp_path, fail_at)
    assert result.returncode != 0
    assert calls[-1].startswith(fail_at)
    assert not p12.exists()
    # Known to the cleanup step from before the keychain could exist.
    assert calls[0].startswith("create-keychain exported=yes")

    cleanup = _step(_jobs("macos-release.yml")["sign"], CLEANUP)
    assert cleanup["if"] == "always()"
    key, _, value = github_env.read_text().strip().partition("=")
    (fakes / "security").write_text(f'#!/bin/bash\necho "$*" >> "{tmp_path / "cleanup.log"}"\n')
    done = _bash(cleanup["run"], tmp_path, {"PATH": f"{fakes}:/usr/bin:/bin", key: value})
    assert done.returncode == 0, done.stderr
    assert f"delete-keychain {value}" in (tmp_path / "cleanup.log").read_text().splitlines()
