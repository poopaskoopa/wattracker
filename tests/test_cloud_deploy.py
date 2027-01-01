import importlib.util
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "deploy_cloud.py"
SHA = "a" * 40
PUBLISHED_SHA = "b" * 40
OLD_REF = "ghcr.io/poopaskoopa/wattracker-cloud@sha256:" + "1" * 64
NEW_REF = "ghcr.io/poopaskoopa/wattracker-cloud@sha256:" + "2" * 64


def _load_script():
    spec = importlib.util.spec_from_file_location("deploy_cloud_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def deploy_cloud():
    return _load_script()


def _initial_drift():
    return {
        "image_ref": OLD_REF,
        "run_id": 10,
        "published_sha": PUBLISHED_SHA,
        "main_sha": SHA,
        "main_ahead": 1,
        "main_behind": 0,
    }


def _param_file(tmp_path):
    path = tmp_path / "main.local.bicepparam"
    path.write_bytes(
        b"using './main.bicep'\n"
        b"param location = 'secret-location'\n"
        b"param readImage = '" + OLD_REF.encode() + b"'\n"
        b"param syncImage = '" + OLD_REF.encode() + b"'\n"
        b"param operatorToken = readEnvironmentVariable('WATTRACKER_OPERATOR_TOKEN')\n"
    )
    return path


def _patch_image_deploy(monkeypatch, module):
    monkeypatch.setattr(module, "_require_clean_main", lambda *_: SHA)
    monkeypatch.setattr(module, "_changed_paths", lambda *_: ["wattracker/cloud/api.py"])
    monkeypatch.setattr(module, "_resolve_published_image", lambda *_: (NEW_REF, 42))
    monkeypatch.setattr(module, "_running_commit", lambda _endpoint: SHA)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(module, "_check_drift", lambda parameter, deployment_commit=None: (
        {**_initial_drift(), "published_sha": deployment_commit, "main_ahead": 0, "main_behind": 0}
        if deployment_commit
        else _initial_drift()
    ))


def test_current_image_exits_without_deploy(monkeypatch, capsys, deploy_cloud, tmp_path):
    module = deploy_cloud
    monkeypatch.setattr(module, "_require_clean_main", lambda *_: SHA)
    monkeypatch.setattr(module, "_check_drift", lambda *_: {
        "main_sha": SHA,
        "main_ahead": 0,
        "main_behind": 0,
    })
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *_: pytest.fail("deployed"))

    assert module.deploy(_param_file(tmp_path), "rg", "deployment") == 0
    assert "no deployment needed" in capsys.readouterr().out


def test_docs_only_drift_exits_without_deploy(monkeypatch, capsys, deploy_cloud, tmp_path):
    module = deploy_cloud
    monkeypatch.setattr(module, "_require_clean_main", lambda *_: SHA)
    monkeypatch.setattr(module, "_check_drift", lambda *_: _initial_drift())
    monkeypatch.setattr(module, "_changed_paths", lambda *_: [
        "docs/cloud-sync.md", "tests/test_cloud_deployment.py", "AGENTS.md",
    ])
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *_: pytest.fail("deployed"))

    assert module.deploy(_param_file(tmp_path), "rg", "deployment") == 0
    output = capsys.readouterr().out
    assert "no image changes" in output
    assert "no deployment" in output
    assert "image changes: no" in output
    assert "docs/cloud-sync.md" in output


def test_image_drift_updates_both_pins_and_deploys(monkeypatch, deploy_cloud, tmp_path):
    module = deploy_cloud
    path = _param_file(tmp_path)
    _patch_image_deploy(monkeypatch, module)
    deployments = []
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *args: deployments.append(args[:3]))

    assert module.deploy(path, "rg", "deployment") == 0
    updated = path.read_text()
    assert updated.count(NEW_REF) == 2
    assert "param location = 'secret-location'" in updated
    assert "operatorToken = readEnvironmentVariable('WATTRACKER_OPERATOR_TOKEN')" in updated
    assert deployments == [(path, "rg", "deployment")]


def test_no_successful_publish_run_stops_before_parameter_write(
    monkeypatch, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    original = path.read_bytes()
    monkeypatch.setattr(module, "_require_clean_main", lambda *_: SHA)
    monkeypatch.setattr(module, "_check_drift", lambda *_: _initial_drift())
    monkeypatch.setattr(module, "_changed_paths", lambda *_: ["Dockerfile.cloud"])
    monkeypatch.setattr(module.drift_checker, "_run_records", lambda: [])

    with pytest.raises(module.DeployError, match="no successful cloud publishing run"):
        module.deploy(path, "rg", "deployment")
    assert path.read_bytes() == original


def test_resolves_digest_from_successful_run_for_current_main(monkeypatch, deploy_cloud):
    module = deploy_cloud
    monkeypatch.setattr(module.drift_checker, "_run_records", lambda: [{
        "databaseId": 42,
        "headSha": SHA,
    }])
    monkeypatch.setattr(
        module,
        "_checker_run_gh",
        lambda args: "Published " + NEW_REF if args[:3] == ["run", "view", "42"] else "",
    )

    assert module._resolve_published_image(SHA) == (NEW_REF, 42)


def test_validate_failure_restores_parameter_file_and_stops_before_create(
    monkeypatch, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    original = path.read_bytes()
    _patch_image_deploy(monkeypatch, module)
    calls = []

    def fail_validate(command, *, label, cwd=module.REPOSITORY_ROOT):
        calls.append((command, label))
        raise module.DeployError("Azure deployment validation failed; inspect its diagnostics and retry")

    monkeypatch.setattr(module, "_run_process", fail_validate)
    with pytest.raises(module.DeployError, match="validation failed"):
        module.deploy(path, "rg", "deployment")
    assert path.read_bytes() == original
    assert len(calls) == 1
    assert calls[0][1] == "Azure deployment validation"


@pytest.mark.parametrize("failure", ["DeployError", "KeyboardInterrupt"])
def test_failed_create_restores_the_old_pins_and_says_azure_is_unknown(
    failure, monkeypatch, capsys, deploy_cloud, tmp_path
):
    """The old pins make the next run see drift and deploy the new image again."""
    module = deploy_cloud
    path = _param_file(tmp_path)
    original = path.read_bytes()
    _patch_image_deploy(monkeypatch, module)
    monkeypatch.setattr(module, "_running_commit", lambda *_: pytest.fail("checked the version"))
    error = {"DeployError": module.DeployError, "KeyboardInterrupt": KeyboardInterrupt}[failure]
    pinned = []

    def run(command, *, label, cwd=module.REPOSITORY_ROOT):
        if command[3] == "create":
            pinned.append(path.read_text().count(NEW_REF))
            raise error("Azure deployment failed")
        return ""

    monkeypatch.setattr(module, "_run_process", run)
    with pytest.raises(error):
        module.deploy(path, "rg", "deployment")
    assert pinned == [2]
    assert path.read_bytes() == original
    err = capsys.readouterr().err
    assert "Azure may have applied part of this deployment" in err
    assert "az deployment group show --name deployment --resource-group rg" in err


@pytest.mark.parametrize("failure", ["DeployError", "KeyboardInterrupt"])
def test_failed_version_check_keeps_the_pins_azure_is_running(
    failure, monkeypatch, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    _patch_image_deploy(monkeypatch, module)
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: "")
    error = {"DeployError": module.DeployError, "KeyboardInterrupt": KeyboardInterrupt}[failure]

    def fail(_endpoint):
        raise error("cloud admin version command failed")

    monkeypatch.setattr(module, "_running_commit", fail)
    with pytest.raises(error):
        module.deploy(path, "rg", "deployment")
    assert path.read_text().count(NEW_REF) == 2


@pytest.mark.parametrize("image_change", [True, False])
@pytest.mark.parametrize("locked", [True, False])
def test_unconfirmed_deployment_exits_nonzero_and_says_it_succeeded(
    image_change, locked, monkeypatch, capsys, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    path.write_text(
        path.read_text()
        + "param readCustomDomain = 'cloud.example.com'\n"
        + f"param restrictIngressToCloudflare = {str(locked).lower()}\n"
    )
    _patch_image_deploy(monkeypatch, module)
    if not image_change:
        monkeypatch.setattr(module, "_changed_paths", lambda *_: ["infra/azure/main.bicep"])
    monkeypatch.setenv("WATTRACKER_CLOUD_READ_ENDPOINT", "https://down.example.net")
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: "")

    def fail(_endpoint):
        raise module.DeployError("cloud admin version command failed")

    monkeypatch.setattr(module, "_running_commit", fail)
    assert module.main([str(path), "--resource-group", "rg", "--always-deploy"]) == 1
    err = capsys.readouterr().err
    assert "SUCCEEDED, but the running version could not be confirmed" in err
    command = "  .venv/bin/python -m wattracker.cloud.admin version"
    if locked:
        command += " --endpoint https://cloud.example.com"
    assert command + "\n" in err
    # The admin command falls back from the first name to the second.
    assert (
        "\nIt asks the address in WATTRACKER_CLOUD_READ_ENDPOINT, or in "
        "WATTRACKER_CLOUD_ENDPOINT if that is not set.\n" in err
    ) == (not locked)
    assert "Azure may have applied part" not in err


def test_non_main_checkout_is_refused(monkeypatch, deploy_cloud):
    module = deploy_cloud
    monkeypatch.setattr(module, "_git_output", lambda args: "agent2/347-cloud-deploy\n")
    with pytest.raises(module.DeployError, match="not main"):
        module._require_clean_main(module.REPOSITORY_ROOT / "infra/azure/main.local.bicepparam")


def test_explicit_untracked_parameter_file_is_the_only_dirty_entry_allowed(
    monkeypatch, deploy_cloud
):
    module = deploy_cloud
    parameter_file = module.REPOSITORY_ROOT / "infra/azure/main.local.bicepparam"

    def fake_git(args):
        if args == ["branch", "--show-current"]:
            return "main\n"
        if args == ["status", "--porcelain=v1", "-z", "--untracked-files=all"]:
            return "?? infra/azure/main.local.bicepparam\0"
        if args == ["rev-parse", "HEAD"]:
            return SHA + "\n"
        raise AssertionError(args)

    monkeypatch.setattr(module, "_git_output", fake_git)
    assert module._require_clean_main(parameter_file) == SHA


def test_other_untracked_entry_still_blocks_deploy(monkeypatch, deploy_cloud):
    module = deploy_cloud
    parameter_file = module.REPOSITORY_ROOT / "infra/azure/main.local.bicepparam"
    monkeypatch.setattr(module, "_git_output", lambda args: {
        ("branch", "--show-current"): "main\n",
        ("status", "--porcelain=v1", "-z", "--untracked-files=all"): "?? notes.txt\0",
    }[tuple(args)])
    with pytest.raises(module.DeployError, match="working tree is dirty"):
        module._require_clean_main(parameter_file)


def test_alternate_untracked_parameter_path_is_rejected(monkeypatch, deploy_cloud):
    module = deploy_cloud
    alternate = module.REPOSITORY_ROOT / "infra/azure/other.bicepparam"
    monkeypatch.setattr(module, "_git_output", lambda args: {
        ("branch", "--show-current"): "main\n",
    }[tuple(args)])
    with pytest.raises(module.DeployError, match="main.local.bicepparam"):
        module._require_clean_main(alternate)


def test_credentials_parameter_contents_and_response_bodies_are_not_leaked(
    monkeypatch, capsys, deploy_cloud
):
    module = deploy_cloud
    secret = "operator-token-that-must-not-appear"
    parameter_contents = "param cloudServerSecret = 'parameter-value-that-must-not-appear'"

    class Result:
        returncode = 0
        stdout = json.dumps({"commit": secret})
        stderr = parameter_contents

    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: Result())
    with pytest.raises(module.DeployError):
        module._running_commit()
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert parameter_contents not in captured.out + captured.err


def test_gh_resolution_uses_arm64_homebrew_path(monkeypatch, deploy_cloud):
    module = deploy_cloud
    calls = []

    class Result:
        returncode = 0
        stdout = "Mach-O 64-bit executable arm64"

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "file":
            return Result()
        result = Result()
        result.stdout = "{}"
        return result

    expected = Path("/opt/homebrew/bin/gh")
    assert module.GH_PATH == expected
    real_is_file = Path.is_file
    real_access = module.os.access
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "_run_process", lambda command, **kwargs: calls.append(command) or "{}")
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: True if self == expected else real_is_file(self),
    )
    monkeypatch.setattr(
        module.os,
        "access",
        lambda path, mode: True if Path(path) == expected and mode == module.os.X_OK else real_access(path, mode),
    )
    module._run_gh(["run", "list"])
    assert calls[-1][0] == str(expected)
    assert Path(calls[-1][0]).as_posix() == "/opt/homebrew/bin/gh"
    assert "/usr/local/bin/gh" not in calls[-1]


def test_dry_run_preserves_parameter_file_and_never_runs_azure(
    monkeypatch, capsys, deploy_cloud, tmp_path
):
    module = deploy_cloud
    checkout = tmp_path / "checkout"
    parameter_file = checkout / "infra/azure/main.local.bicepparam"
    parameter_file.parent.mkdir(parents=True)
    parameter_file.write_bytes(b"param readImage = 'old'\nparam syncImage = 'old'\n")
    before = parameter_file.read_bytes()
    before_mtime = parameter_file.stat().st_mtime_ns
    monkeypatch.setattr(module, "REPOSITORY_ROOT", checkout)
    monkeypatch.setattr(module, "_require_clean_main", lambda *_args, **_kwargs: "c" * 40)
    monkeypatch.setattr(module, "_check_drift", lambda *_args, **_kwargs: _initial_drift())
    monkeypatch.setattr(module, "_changed_paths", lambda *_args: ["Dockerfile.cloud"])
    monkeypatch.setattr(module, "_resolve_published_image", lambda *_args: (NEW_REF, 42))
    commands = []
    monkeypatch.setattr(
        module,
        "_run_process",
        lambda command, **_kwargs: commands.append(list(command)) or "",
    )

    assert module.deploy(parameter_file, "resource-group", "deployment", dry_run=True) == 0

    assert parameter_file.read_bytes() == before
    assert parameter_file.stat().st_mtime_ns == before_mtime
    assert not any(command and command[0] == "az" for command in commands)
    output = capsys.readouterr().out
    assert "dry-run finding: local checkout commit differs" in output
    assert NEW_REF in output
    assert "real run would execute after pinning both image parameters" in output
    assert "scripts/deploy_cloud.py without --dry-run" in output
    validate_command, create_command = module._format_azure_commands(
        parameter_file, "resource-group", "deployment"
    )
    assert validate_command in output
    assert create_command in output


def test_dry_run_allows_dirty_topic_checkout_and_parameter_copy(
    monkeypatch, deploy_cloud, tmp_path
):
    module = deploy_cloud
    checkout = tmp_path / "checkout"
    parameter_file = checkout / "infra/azure/main.dry-run.bicepparam"
    parameter_file.parent.mkdir(parents=True)
    parameter_file.write_bytes(b"// copy\n")
    monkeypatch.setattr(module, "REPOSITORY_ROOT", checkout)

    def fake_git(args):
        assert args == ["rev-parse", "HEAD"]
        return SHA + "\n"

    monkeypatch.setattr(module, "_git_output", fake_git)
    monkeypatch.setattr(module, "_check_drift", lambda *_args, **_kwargs: {
        **_initial_drift(),
        "main_ahead": 0,
        "main_behind": 0,
    })
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *_args: pytest.fail("deployed"))

    assert module.deploy(parameter_file, "resource-group", "deployment", dry_run=True) == 0


def test_dry_run_still_rejects_parameter_outside_checkout(monkeypatch, deploy_cloud, tmp_path):
    module = deploy_cloud
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(module, "REPOSITORY_ROOT", checkout)
    outside = tmp_path / "outside.bicepparam"
    with pytest.raises(module.DeployError, match="alongside the template"):
        module._require_clean_main(outside, dry_run=True)


def test_real_azure_path_still_validates_then_creates(monkeypatch, deploy_cloud, tmp_path):
    module = deploy_cloud
    commands = []
    monkeypatch.setattr(
        module,
        "_run_process",
        lambda command, **_kwargs: commands.append(list(command)) or "",
    )

    path = _param_file(tmp_path)
    module._run_azure_deployment(path, "resource-group", "deployment", path.read_bytes(), ["again"])

    assert [command[:4] for command in commands] == [
        ["az", "deployment", "group", "validate"],
        ["az", "deployment", "group", "create"],
    ]


def test_always_deploy_with_a_current_image_deploys_the_existing_pins(
    monkeypatch, capsys, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    original = path.read_bytes()
    monkeypatch.setattr(module, "_require_clean_main", lambda *_: SHA)
    monkeypatch.setattr(module, "_check_drift", lambda *_: {
        "published_sha": SHA,
        "main_sha": SHA,
        "main_ahead": 0,
        "main_behind": 0,
    })
    monkeypatch.setattr(module, "_resolve_published_image", lambda *_: pytest.fail("re-pinned"))
    monkeypatch.setattr(module, "_running_commit", lambda _endpoint: SHA)
    deployments = []
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *args: deployments.append(args[:3]))

    assert module.deploy(path, "rg", "deployment", always_deploy=True) == 0
    assert deployments == [(path, "rg", "deployment")]
    assert path.read_bytes() == original
    assert "--always-deploy keeps the existing image pins" in capsys.readouterr().out


def test_always_deploy_with_docs_only_drift_deploys_without_repinning(
    monkeypatch, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    original = path.read_bytes()
    monkeypatch.setattr(module, "_require_clean_main", lambda *_: SHA)
    monkeypatch.setattr(module, "_check_drift", lambda *_: _initial_drift())
    monkeypatch.setattr(module, "_changed_paths", lambda *_: ["infra/azure/main.bicep"])
    monkeypatch.setattr(module, "_resolve_published_image", lambda *_: pytest.fail("re-pinned"))
    monkeypatch.setattr(module, "_running_commit", lambda _endpoint: PUBLISHED_SHA)
    deployments = []
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *args: deployments.append(args[:3]))

    assert module.deploy(path, "rg", "deployment", always_deploy=True) == 0
    assert deployments == [(path, "rg", "deployment")]
    assert path.read_bytes() == original


def test_always_deploy_dry_run_prints_commands_without_running_azure(
    monkeypatch, capsys, deploy_cloud, tmp_path
):
    module = deploy_cloud
    path = _param_file(tmp_path)
    monkeypatch.setattr(module, "_require_clean_main", lambda *_args, **_kwargs: SHA)
    monkeypatch.setattr(module, "_check_drift", lambda *_: {
        "main_sha": SHA,
        "main_ahead": 0,
        "main_behind": 0,
    })
    monkeypatch.setattr(module, "_run_azure_deployment", lambda *_: pytest.fail("deployed"))
    monkeypatch.setattr(module, "_running_commit", lambda *_: pytest.fail("ran admin"))

    assert module.deploy(path, "rg", "deployment", dry_run=True, always_deploy=True) == 0
    validate_command, create_command = module._format_azure_commands(path, "rg", "deployment")
    output = capsys.readouterr().out
    assert validate_command in output and create_command in output


def test_always_deploy_flag_reaches_deploy(monkeypatch, deploy_cloud, tmp_path):
    module = deploy_cloud
    seen = {}
    monkeypatch.setattr(module, "deploy", lambda *args, **kwargs: seen.update(kwargs) or 0)
    assert module.main([str(tmp_path / "p"), "--resource-group", "rg", "--always-deploy"]) == 0
    assert seen["always_deploy"] is True
    assert module.main([str(tmp_path / "p"), "--resource-group", "rg"]) == 0
    assert seen["always_deploy"] is False


# --- the whole script with fake children -----------------------------------
#
# Every child process (git, gh, az and `admin version`) is faked, so these tests
# check what the script does, not how it does it.

OPERATOR_TOKEN = "sentinel-operator-token-0123456789abcdef"
SERVER_SECRET = "sentinel-server-secret"
SHELL_ENDPOINT = "https://current-read.example.com"
CUSTOM_DOMAINS = (
    "param readCustomDomain = 'cloud.example.com'\n"
    "param syncCustomDomain = 'sync.example.com'\n"
    "param customDomainCertificateName = 'origin'\n"
)
FORMER_SETTINGS = (
    "param readCustomDomain = 'former-read.example.com'\n"
    "param syncCustomDomain = 'former-sync.example.com'\n"
    "param customDomainCertificateName = 'former'\n"
    "param restrictIngressToCloudflare = true\n"
)


class _World:
    """A checkout, a GitHub, an Azure and a running app, all fake."""

    def __init__(self, module, tmp_path, monkeypatch, settings=""):
        self.module = module
        self.root = tmp_path / "checkout"
        self.path = self.root / "infra/azure/main.local.bicepparam"
        self.path.parent.mkdir(parents=True)
        self.write(settings)
        gh = tmp_path / "gh"
        gh.write_text("fake")
        gh.chmod(0o755)
        self.main_sha = SHA
        self.published = {OLD_REF: PUBLISHED_SHA, NEW_REF: SHA}
        self.changed = ["wattracker/cloud/api.py"]
        self.versions = [SHA]  # the last one repeats
        self.children = []
        self.destinations = []
        self.version_timeouts = []
        self.sleeps = []
        self.pins_at_create = None
        self.create_error = None
        # What the owner does during "validate", "create", "version" or a GitHub
        # question ("runs", "main").  Runs once.
        self.during = {}
        monkeypatch.setattr(module, "REPOSITORY_ROOT", self.root)
        monkeypatch.setattr(module, "GH_PATH", gh)
        monkeypatch.setattr(module.subprocess, "run", self.run)
        monkeypatch.setattr(time, "sleep", self.sleeps.append)
        monkeypatch.setenv("WATTRACKER_CLOUD_OPERATOR_TOKEN", OPERATOR_TOKEN)
        monkeypatch.setenv("WATTRACKER_CLOUD_READ_ENDPOINT", SHELL_ENDPOINT)

    def write(self, settings, ref=OLD_REF):
        self.path.write_bytes((
            "using './main.bicep'\n\n"
            f"param readImage = '{ref}'\n"
            f"param syncImage = '{ref}'\n"
            "param cloudServerSecret = readEnvironmentVariable('WATTRACKER_CLOUD_SERVER_SECRET')\n"
            f"{settings}"
        ).encode())
        self.path.chmod(0o640)

    def pins(self):
        text = self.path.read_text()
        return [text.count(OLD_REF), text.count(NEW_REF)]

    def run(self, command, **kwargs):
        name = Path(command[0]).name
        args = [str(part) for part in command[1:]]
        if args[:2] == ["-m", "wattracker.cloud.admin"]:
            name = "admin"
        self.children.append(name)
        code, out = getattr(self, f"_{name}")(args, kwargs)
        return subprocess.CompletedProcess(command, code, out, f"stderr {SERVER_SECRET}")

    def _file(self, _args, _kwargs):
        return 0, "Mach-O 64-bit executable arm64"

    def _git(self, args, _kwargs):
        return 0, {
            "branch": "main\n", "status": "", "rev-parse": self.main_sha + "\n",
            "diff": "".join(path + "\n" for path in self.changed),
        }[args[0]]

    def _gh(self, args, _kwargs):
        self._meanwhile("runs" if args[:2] == ["run", "list"] else "main" if args[0] == "api" else "")
        refs = list(self.published)
        if args[:2] == ["run", "list"]:
            return 0, json.dumps([
                {"databaseId": index + 1, "headSha": self.published[ref]}
                for index, ref in enumerate(refs)
            ])
        if args[:2] == ["run", "view"]:
            return 0, f"Published {refs[int(args[2]) - 1]}\n"
        if args[1].endswith("/commits/main"):
            return 0, json.dumps({"sha": self.main_sha})
        behind = 0 if args[1].split("/compare/")[1].lower().startswith(self.main_sha) else 3
        return 0, json.dumps({"ahead_by": behind, "behind_by": 0})

    def _meanwhile(self, name):
        self.during.pop(name, lambda: None)()

    def _az(self, args, _kwargs):
        self._meanwhile(args[2])
        if args[2] == "create":
            self.pins_at_create = self.pins()
            if self.create_error is not None:
                raise self.create_error
        return 0, f"raw response {SERVER_SECRET}"

    def _admin(self, args, kwargs):
        self._meanwhile("version")
        environment = kwargs.get("env") or os.environ
        endpoint = (
            args[args.index("--endpoint") + 1] if "--endpoint" in args
            else environment["WATTRACKER_CLOUD_READ_ENDPOINT"]
        )
        assert environment["WATTRACKER_CLOUD_OPERATOR_TOKEN"] == OPERATOR_TOKEN
        assert OPERATOR_TOKEN not in args
        self.destinations.append(endpoint)
        self.version_timeouts.append(kwargs.get("timeout"))
        answer = self.versions.pop(0) if len(self.versions) > 1 else self.versions[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            return answer, ""
        if answer.startswith("{") or answer == "":
            return 0, answer
        return 0, json.dumps({"commit": answer})

    def deploy(self, *extra):
        return self.module.main([str(self.path), "--resource-group", "rg", *extra])


@pytest.fixture
def world(deploy_cloud, tmp_path, monkeypatch):
    return _World(deploy_cloud, tmp_path, monkeypatch)


def _no_secrets(captured):
    for secret in (OPERATOR_TOKEN, SERVER_SECRET, "former-read", "former-sync"):
        assert secret not in captured.out + captured.err


@pytest.mark.parametrize("extra", [[], ["--always-deploy"], ["--dry-run"]])
def test_commented_out_settings_never_receive_the_operator_token(extra, world, capsys):
    """Settings inside a block comment are not settings."""
    world.write("/*\n" + FORMER_SETTINGS + "*/\n")
    before = world.path.read_bytes()
    result = world.deploy(*extra)
    assert world.destinations == []
    assert result == 1
    assert set(world.children) <= {"git"}
    assert world.path.read_bytes() == before
    captured = capsys.readouterr()
    assert "block comment" in captured.err
    assert "cloud deployment completed" not in captured.out
    _no_secrets(captured)


@pytest.mark.parametrize("settings", [
    # Inactive text beside active settings.
    CUSTOM_DOMAINS + "param restrictIngressToCloudflare = true\n/* " + FORMER_SETTINGS + "*/\n",
    CUSTOM_DOMAINS + "param restrictIngressToCloudflare = /* true */ false\n",
    "param notes = '''\n" + FORMER_SETTINGS + "'''\n",
    # Set twice, or under a second spelling.
    CUSTOM_DOMAINS + FORMER_SETTINGS,
    "param restrictIngressToCloudflare = false\nparam restrictIngressToCloudflare = false\n",
    CUSTOM_DOMAINS + "param ReadCustomDomain = 'former-read.example.com'\n",
    f"param readImage = '{OLD_REF}'\n",
    # Values that come from somewhere else.
    "var host = 'former-read.example.com'\nparam readCustomDomain = host\n",
    "param readCustomDomain = readEnvironmentVariable('X', 'former-read.example.com')\n",
    "param readCustomDomain = '${'former-read.example.com'}'\n",
    "param customDomainCertificateName = former\n",
    "import { host } from 'former-read.bicep'\n",
    "extends 'former-read.bicepparam'\n",
    "using 'former-read.bicep'\n",
    # Malformed: never the same as leaving the setting out.
    CUSTOM_DOMAINS + "param restrictIngressToCloudflare\n",
    CUSTOM_DOMAINS + "param restrictIngressToCloudflare = 'true'\n",
    CUSTOM_DOMAINS + "param restrictIngressToCloudflare =\n  true\n",
    CUSTOM_DOMAINS + "param restrictIngressToCloudflare = True\n",
    CUSTOM_DOMAINS + "parm restrictIngressToCloudflare = true\n",
    "param readCustomDomain = 'former-read.example.com\n",
    'param readCustomDomain = "former-read.example.com"\n',
    "param readCustomDomain = 'https://former-read.example.com'\n",
    # A lock without the domain it depends on.
    "param restrictIngressToCloudflare = true\n",
    # A line break that only some readers see.
    CUSTOM_DOMAINS + "// note\u2028param restrictIngressToCloudflare = true\n",
    CUSTOM_DOMAINS + "// note\rparam restrictIngressToCloudflare = true\n",
], ids=lambda settings: f"{settings[-40:]!r}")
def test_an_unclear_parameter_file_stops_before_any_other_program_runs(settings, world, capsys):
    world.write(settings)
    before = world.path.read_bytes()
    result = world.deploy("--always-deploy")
    assert world.destinations == []
    assert set(world.children) <= {"git"}
    assert result == 1
    assert world.path.read_bytes() == before
    captured = capsys.readouterr()
    assert captured.err.startswith("error: ")
    assert "cloud deployment completed" not in captured.out
    _no_secrets(captured)


def test_line_comments_do_not_count_as_settings(world):
    world.write("".join(f"// {line}\n" for line in FORMER_SETTINGS.splitlines()))
    assert world.deploy() == 0
    assert world.destinations == [SHELL_ENDPOINT]


def test_a_locked_deployment_does_not_steer_a_later_unlocked_one(world, monkeypatch, capsys):
    """The locked one asks the custom domain; the next asks the shell's endpoint again."""
    world.write(CUSTOM_DOMAINS + "param restrictIngressToCloudflare = true // locked\n")
    assert world.deploy() == 0
    assert world.pins() == [0, 2]
    world.write(CUSTOM_DOMAINS + "param restrictIngressToCloudflare = false\n")
    assert world.deploy() == 0
    assert world.destinations == ["https://cloud.example.com", SHELL_ENDPOINT]
    assert os.environ["WATTRACKER_CLOUD_READ_ENDPOINT"] == SHELL_ENDPOINT
    _no_secrets(capsys.readouterr())


def test_repinning_changes_only_the_two_image_values(world):
    noise = (
        f"// param readImage = '{OLD_REF}'\n"
        "param allowedOrigin = 'https://app.example.com' // \u00e9\u2014 https://x/*y*/\n"
    )
    world.write(noise)
    before = world.path.read_bytes()
    assert world.deploy() == 0
    old = OLD_REF.encode()
    assert before.count(old) == 3
    head, tail = before.split(noise.encode())
    assert world.path.read_bytes() == head.replace(old, NEW_REF.encode()) + noise.encode() + tail
    assert world.path.stat().st_mode & 0o777 == 0o640


# --- the running build -----------------------------------------------------

DONE = "cloud deployment completed"
SUCCEEDED = "the Azure deployment SUCCEEDED, but the running version could not be confirmed"

PATHS = {
    # name: (published commit of the pinned image, changed paths, expected build, final pins)
    "new image": (PUBLISHED_SHA, ["wattracker/cloud/api.py"], SHA, [0, 2]),
    "same image, main unchanged": (SHA, [], SHA, [2, 0]),
    # A documentation change can leave the published commit behind main.
    "same image, main ahead": (PUBLISHED_SHA, ["docs/cloud-sync.md"], PUBLISHED_SHA, [2, 0]),
}


@pytest.fixture(params=PATHS)
def path_case(request, world):
    published, world.changed, expected, pins = PATHS[request.param]
    world.published = {OLD_REF: published, NEW_REF: SHA}
    return world, expected, pins


def test_the_expected_build_completes_the_deployment(path_case, capsys):
    world, expected, pins = path_case
    world.versions = [expected]
    assert world.deploy("--always-deploy") == 0
    assert world.pins() == pins
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == DONE
    assert expected in lines[-2]
    assert world.sleeps == []


@pytest.mark.parametrize("answer", [
    "c" * 40, "source", "", "{}", '{"commit": 7}', '{"commit": "abc"}', 2,
    subprocess.TimeoutExpired("admin", 1), OSError("no"),
], ids=repr)
def test_any_other_answer_is_not_a_completed_deployment(answer, path_case, capsys):
    world, expected, pins = path_case
    world.versions = [answer]
    assert world.deploy("--always-deploy") == 1
    assert world.pins() == pins  # Azure runs these now
    captured = capsys.readouterr()
    assert DONE not in captured.out + captured.err
    assert SUCCEEDED in captured.err
    assert f"\n  {expected}\n" in captured.err
    assert "\n  .venv/bin/python -m wattracker.cloud.admin version\n" in captured.err
    assert (
        "\n  .venv/bin/python scripts/deploy_cloud.py infra/azure/main.local.bicepparam "
        "--resource-group rg --always-deploy\n"
    ) in captured.err
    assert "Azure may have applied part" not in captured.err
    _no_secrets(captured)
    # Tried more than once, for a limited time, and every try can time out.
    assert 1 < len(world.destinations) <= 10
    assert len(world.sleeps) == len(world.destinations) - 1
    assert sum(world.sleeps) <= 120
    assert all(timeout and timeout <= 60 for timeout in world.version_timeouts)


def test_main_ahead_of_the_kept_image_is_not_the_expected_build(world, capsys):
    """The pins stay, so the build to expect is the published one, not main's."""
    world.changed = ["docs/cloud-sync.md"]
    world.versions = [SHA]
    assert world.deploy("--always-deploy") == 1
    assert DONE not in capsys.readouterr().out


def test_an_old_build_that_is_still_leaving_is_waited_for(path_case, capsys):
    world, expected, pins = path_case
    world.versions = ["c" * 40, 2, "source", expected]
    assert world.deploy("--always-deploy") == 0
    assert len(world.destinations) == 4
    assert world.pins() == pins
    assert capsys.readouterr().out.splitlines()[-1] == DONE


def test_waiting_stops_when_the_time_is_up(world, monkeypatch):
    clock = iter(range(0, 100_000, 45))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    world.versions = ["c" * 40]
    assert world.deploy() == 1
    assert len(world.destinations) <= 3


def test_commits_are_compared_without_regard_to_case(world):
    world.main_sha = "a" * 40
    world.published = {OLD_REF: PUBLISHED_SHA, NEW_REF: "A" * 40}
    world.versions = ["A" * 40]
    assert world.deploy() == 0


def test_interrupting_the_version_check_still_says_azure_succeeded(world, capsys):
    world.versions = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        world.deploy()
    assert world.pins() == [0, 2]
    assert SUCCEEDED in capsys.readouterr().err


def test_a_failed_create_can_be_repeated_with_the_same_command(world, capsys):
    before = world.path.read_bytes()
    world.create_error = OSError("lost")
    assert world.deploy("--always-deploy") == 1
    assert world.pins_at_create == [0, 2]
    assert world.path.read_bytes() == before
    err = capsys.readouterr().err
    assert SUCCEEDED not in err
    assert "az deployment group show --name wattracker-cloud --resource-group rg" in err
    assert world.destinations == []
    world.create_error = None
    assert world.deploy("--always-deploy") == 0
    assert world.pins() == [0, 2]


def test_a_repeat_after_an_unconfirmed_build_deploys_and_checks_again(world, capsys):
    world.versions = [2]
    assert world.deploy("--always-deploy") == 1
    world.versions = [SHA]
    world.children.clear()
    assert world.deploy("--always-deploy") == 0
    assert world.children.count("az") == 2
    assert world.pins() == [0, 2]
    assert capsys.readouterr().out.splitlines()[-1] == DONE


# --- the owner edits the file while the script runs ------------------------

LOCK_ON = CUSTOM_DOMAINS + "param restrictIngressToCloudflare = true\n"
COMMAND = (
    "\n  .venv/bin/python scripts/deploy_cloud.py infra/azure/main.local.bicepparam "
    "--resource-group rg --always-deploy\n"
)


def _edit(world):
    """Move the lock to another domain, as a text editor would."""
    world.path.write_bytes(world.path.read_bytes().replace(b"cloud.example.com", b"moved.example.com"))


def _names_the_pins(err):
    return f"This script had set both to:\n  {NEW_REF}\nBefore that they were:\n  {OLD_REF}\n" in err


def test_an_edit_during_validation_stops_before_create_and_is_kept(path_case, capsys):
    world, expected, pins = path_case
    world.write(LOCK_ON)
    world.during["validate"] = lambda: _edit(world)
    result = world.deploy("--always-deploy")
    assert world.pins_at_create is None  # create never ran
    assert world.destinations == []
    assert result == 1
    text = world.path.read_text()
    assert "moved.example.com" in text and "cloud.example.com" not in text
    assert world.pins() == pins
    captured = capsys.readouterr()
    assert "edited while this script was running" in captured.err
    assert "Nothing was deployed" in captured.err
    assert _names_the_pins(captured.err) == (pins == [0, 2])
    assert SUCCEEDED not in captured.err and DONE not in captured.out
    # Repeating it deploys the edited file and asks the edited address.
    world.versions = [expected]
    assert world.deploy("--always-deploy") == 0
    assert set(world.destinations) == {"https://moved.example.com"}


def test_an_edit_during_a_failed_validation_is_not_overwritten(world, capsys):
    def edit_and_fail():
        _edit(world)
        raise OSError("lost")

    world.write(LOCK_ON)
    world.during["validate"] = edit_and_fail
    assert world.deploy() == 1
    assert "moved.example.com" in world.path.read_text()
    assert world.pins() == [0, 2]
    err = capsys.readouterr().err
    assert _names_the_pins(err) and COMMAND in err


def test_an_edit_during_a_failed_create_is_not_overwritten(world, capsys):
    world.write(LOCK_ON)
    world.during["create"] = lambda: _edit(world)
    world.create_error = OSError("lost")
    assert world.deploy() == 1
    assert "moved.example.com" in world.path.read_text()
    assert world.pins() == [0, 2]
    assert world.destinations == []
    err = capsys.readouterr().err
    assert "az deployment group show" in err
    assert _names_the_pins(err) and COMMAND in err


def test_an_edit_during_create_means_no_address_is_asked(path_case, capsys):
    """Azure may have read either version, so neither domain gets the token."""
    world, _, pins = path_case
    world.write(LOCK_ON)
    world.during["create"] = lambda: _edit(world)
    result = world.deploy("--always-deploy")
    assert world.destinations == []
    assert result == 1
    assert "moved.example.com" in world.path.read_text()
    assert world.pins() == pins
    captured = capsys.readouterr()
    assert SUCCEEDED in captured.err
    assert "edited during the deployment" in captured.err
    assert COMMAND in captured.err
    assert DONE not in captured.out


@pytest.mark.parametrize("always", [[], ["--always-deploy"]])
def test_an_edit_during_the_github_checks_never_reaches_azure(always, world, monkeypatch):
    """The image that GitHub confirmed must be the one that is deployed."""
    world.write(LOCK_ON)
    other = "ghcr.io/poopaskoopa/wattracker-cloud@sha256:" + "3" * 64
    real = world._gh

    def gh(args, kwargs):
        # The last question of the last check: main compared with the pinned build.
        if args[0] == "api" and "/compare/" in args[1] and world.pins() == [0, 2]:
            world.path.write_text(world.path.read_text().replace(NEW_REF, other))
        return real(args, kwargs)

    monkeypatch.setattr(world, "_gh", gh)
    assert world.deploy(*always) == 1
    assert "az" not in world.children
    assert world.path.read_text().count(other) == 2


def test_a_deleted_file_is_not_brought_back(world):
    world.during["validate"] = world.path.unlink
    assert world.deploy() == 1
    assert world.pins_at_create is None
    assert not world.path.exists()


def _printed_deploy_command(err):
    """The one deployment command in the messages, as arguments for the script."""
    commands = set(re.findall(r"(?m)^  (\.venv/bin/python scripts/deploy_cloud\.py .*)$", err))
    assert len(commands) == 1, err
    assert "same deploy command" not in err
    return shlex.split(commands.pop())[2:]


def _edit_everything(world, ref):
    """Other images and another domain."""
    text = world.path.read_text().replace("cloud.example.com", "moved.example.com")
    world.path.write_text(re.sub(r"(?m)^(param (?:read|sync)Image = ).*$", rf"\g<1>'{ref}'", text))


@pytest.mark.parametrize("question", ["runs", "main"])
@pytest.mark.parametrize("extra", [[], ["--always-deploy"], ["--dry-run"]])
def test_an_edit_during_the_first_github_check_is_not_overwritten(question, extra, path_case, capsys):
    world, _, _pins = path_case
    world.write(LOCK_ON)
    edited = []

    def edit():
        _edit_everything(world, "ghcr.io/poopaskoopa/wattracker-cloud@sha256:" + "3" * 64)
        edited.append(world.path.read_bytes())

    world.during[question] = edit
    result = world.deploy(*extra)
    assert world.path.read_bytes() == edited[0]
    assert "az" not in world.children
    assert world.destinations == []
    assert result == 1
    captured = capsys.readouterr()
    assert "Nothing was deployed, and your edit was kept" in captured.err
    assert "no deployment needed" not in captured.out
    assert ("--dry-run" in _printed_deploy_command(captured.err)) == (extra == ["--dry-run"])


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_an_edit_while_the_image_is_looked_up_is_not_overwritten(extra, world):
    """The second list of publishing runs comes after the first check has ended."""
    world.write(LOCK_ON)
    real, lists = world._gh, []

    def gh(args, kwargs):
        if args[:2] == ["run", "list"]:
            lists.append(args)
            if len(lists) == 2:
                _edit(world)
        return real(args, kwargs)

    world._gh = gh
    before = world.path.read_bytes()
    assert world.deploy(*extra) == 1
    assert world.path.read_bytes() == before.replace(b"cloud.example.com", b"moved.example.com")
    assert "az" not in world.children


@pytest.mark.parametrize("moment", ["pin", "roll back"])
def test_an_edit_while_the_new_file_is_being_written_is_kept(moment, world, monkeypatch, capsys):
    """The last comparison comes after the slow part of writing."""
    world.write(LOCK_ON)
    real, writes = os.fsync, []

    def fsync(descriptor):
        real(descriptor)
        writes.append(descriptor)
        if len(writes) == (1 if moment == "pin" else 2):
            _edit(world)

    monkeypatch.setattr(os, "fsync", fsync)
    if moment == "roll back":
        world.create_error = OSError("lost")
    assert world.deploy() == 1
    assert "moved.example.com" in world.path.read_text()
    assert world.pins() == ([2, 0] if moment == "pin" else [0, 2])
    assert [path.name for path in world.path.parent.iterdir()] == [world.path.name]
    # It names the images it set only if it did set them.
    assert _names_the_pins(capsys.readouterr().err) == (moment == "roll back")


@pytest.mark.parametrize("moment", ["validate", "create"])
@pytest.mark.parametrize("edited", [True, False])
def test_the_printed_command_really_deploys(moment, edited, world, monkeypatch, capsys):
    """Without --always-deploy the pins that are already new would mean "no deployment"."""
    world.write(LOCK_ON)
    if edited:
        world.during[moment] = lambda: _edit(world)
    if moment == "create":
        world.create_error = OSError("lost")
    elif not edited:
        world.during[moment] = lambda: world.path.write_bytes(world.path.read_bytes() + b"\n")
    assert world.deploy() == 1
    arguments = _printed_deploy_command(capsys.readouterr().err)
    world.create_error = None
    world.children.clear()
    monkeypatch.chdir(world.root)
    assert world.module.main(arguments) == 0
    assert world.children.count("az") == 2
    assert world.pins() == [0, 2]
    domain = "moved" if edited else "cloud"
    assert world.destinations == [f"https://{domain}.example.com"]
    assert capsys.readouterr().out.splitlines()[-1] == DONE


@pytest.mark.parametrize("answer", ["c" * 40, 2, KeyboardInterrupt()], ids=repr)
def test_an_edit_during_a_failed_version_check_is_described(answer, path_case, capsys):
    world, expected, pins = path_case
    world.write(LOCK_ON)
    world.versions = [answer]
    world.during["version"] = lambda: _edit(world)
    if isinstance(answer, BaseException):
        with pytest.raises(KeyboardInterrupt):
            world.deploy("--always-deploy")
    else:
        assert world.deploy("--always-deploy") == 1
    assert "moved.example.com" in world.path.read_text()
    assert world.pins() == pins
    # Azure has the file from before the edit, so its address is the right one.
    assert set(world.destinations) == {"https://cloud.example.com"}
    err = capsys.readouterr().err
    assert SUCCEEDED in err
    assert "matches what was deployed" not in err
    assert "edited after the deployment, so it no longer matches what Azure has" in err
    assert "admin version --endpoint https://cloud.example.com\n" in err
    assert f"\n  {expected}\n" in err
    assert COMMAND.strip() in err


def test_an_edit_during_a_successful_version_check_is_not_called_deployed(path_case, capsys):
    world, expected, pins = path_case
    world.write(LOCK_ON)
    world.versions = [expected]
    world.during["version"] = lambda: _edit(world)
    assert world.deploy("--always-deploy") == 0
    assert "moved.example.com" in world.path.read_text()
    assert world.pins() == pins
    out = capsys.readouterr().out
    assert "The edit is not deployed" in out
    assert COMMAND in out
    assert out.splitlines()[-1] == DONE


def test_no_address_is_announced_before_it_is_asked(world, capsys):
    world.write(LOCK_ON)
    world.during["create"] = lambda: _edit(world)
    assert world.deploy() == 1
    captured = capsys.readouterr()
    assert "https://" not in captured.out + captured.err
