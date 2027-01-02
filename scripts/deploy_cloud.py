#!/usr/bin/env python3
"""Reconcile the published cloud image and explicitly deploy the cloud."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence


SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
GH_PATH = Path("/opt/homebrew/bin/gh")
_DEPLOYMENT_PARAMETER = Path("infra/azure/main.local.bicepparam")
_DEPLOYMENT_NAME = "wattracker-cloud"
# pyproject.toml carries the image's dependencies. check_cloud_deploy_drift.py
# reports drift in it, so a deploy must be able to re-pin for it.
_IMAGE_PATHS = ("Dockerfile.cloud", "pyproject.toml")
_IMAGE_PACKAGE = "wattracker/"
# The GitHub Deployments environment read by scripts/check_cloud_deploy_drift.py.
DEPLOYMENT_ENVIRONMENT = "cloud-production"
RECORD_SCHEMA = 1
_COMMIT_RE = re.compile(r"\A[0-9a-f]{40}\Z")
# After `create`, the old build keeps answering until the new one has started, and
# an app that was scaled to zero needs about 20 seconds more.
_CONFIRM_ATTEMPTS = 10
_CONFIRM_SECONDS = 90.0
_CONFIRM_PAUSE_SECONDS = 10.0
_VERSION_TIMEOUT_SECONDS = 45.0  # the admin command itself gives up after 30


class DeployError(RuntimeError):
    """A safe, user-facing deployment failure."""


def _load_drift_checker():
    try:
        import check_cloud_image_drift as checker
    except ModuleNotFoundError:
        path = SCRIPT_DIR / "check_cloud_image_drift.py"
        spec = importlib.util.spec_from_file_location("cloud_image_drift", path)
        if spec is None or spec.loader is None:
            raise DeployError("could not load the cloud image drift checker")
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
    return checker


drift_checker = _load_drift_checker()
cloud_parameters = drift_checker.cloud_parameters
_IMAGE_REF_IN_LOG_RE = re.compile(
    (
        re.escape(drift_checker.IMAGE)
        + r"@sha256:[0-9a-fA-F]{64}"
    ).encode("ascii")
)


def _run_process(
    command: Sequence[str],
    *,
    label: str,
    cwd: Path = REPOSITORY_ROOT,
    input_text: str | None = None,
) -> str:
    try:
        result = subprocess.run(
            list(command),
            cwd=cwd,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DeployError(f"{label} is unavailable") from exc
    except OSError as exc:
        raise DeployError(f"could not run {label}") from exc
    if result.returncode:
        raise DeployError(f"{label} failed; inspect its diagnostics and retry")
    return result.stdout


def _run_gh(args: Sequence[str], input_text: str | None = None) -> str:
    if not GH_PATH.is_file() or not os.access(GH_PATH, os.X_OK):
        raise DeployError(
            "GitHub CLI is unavailable at /opt/homebrew/bin/gh; "
            "install the arm64 Homebrew build"
        )
    try:
        architecture = subprocess.run(
            ["file", "-b", str(GH_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise DeployError("could not verify the architecture of /opt/homebrew/bin/gh") from exc
    if architecture.returncode or "arm64" not in architecture.stdout.lower():
        raise DeployError(
            "/opt/homebrew/bin/gh is not an arm64 executable; refusing to use another gh"
        )
    return _run_process([str(GH_PATH), *args], label="GitHub CLI", input_text=input_text)


def _checker_run_gh(args: Sequence[str]) -> str:
    """Give the existing checker the explicitly selected, verified gh binary."""

    return _run_gh(args)


drift_checker.run_gh = _checker_run_gh


def _git_output(args: Sequence[str]) -> str:
    return _run_process(["git", *args], label="git")


def _require_clean_main(parameter_file: Path, *, dry_run: bool = False) -> str:
    try:
        allowed_parameter = parameter_file.resolve().relative_to(REPOSITORY_ROOT)
    except ValueError as exc:
        raise DeployError(
            "refusing to deploy: the parameter file must be inside the checkout "
            "alongside the template it deploys"
        ) from exc
    if not dry_run and allowed_parameter != _DEPLOYMENT_PARAMETER:
        raise DeployError(
            "refusing to deploy: use infra/azure/main.local.bicepparam as the parameter file"
        )
    if not dry_run:
        branch = _git_output(["branch", "--show-current"]).strip()
        if branch != "main":
            raise DeployError("refusing to deploy: the current checkout is not main")
        status = _git_output(["status", "--porcelain=v1", "-z", "--untracked-files=all"])
        for entry in status.split("\0"):
            if not entry:
                continue
            code = entry[:2]
            changed_path = entry[3:] if len(entry) > 3 else ""
            if code == "??" and Path(changed_path) == allowed_parameter:
                continue
            raise DeployError("refusing to deploy: the working tree is dirty")
    head = _git_output(["rev-parse", "HEAD"]).strip().lower()
    if not _COMMIT_RE.fullmatch(head):
        raise DeployError("refusing to deploy: the checkout commit is invalid")
    return head


def _check_drift(parameter_file: Path, deployment_commit: str | None = None) -> dict[str, Any]:
    try:
        return drift_checker.check(parameter_file, deployment_commit)
    except drift_checker.DriftError as exc:
        raise DeployError(f"cloud image drift check failed: {exc}") from exc


def _changed_paths(published_sha: str, main_sha: str) -> list[str]:
    output = _git_output(
        ["diff", "--name-only", "--no-renames", f"{published_sha}..{main_sha}"]
    )
    return [line for line in output.splitlines() if line]


def _is_image_path(path: str) -> bool:
    return path in _IMAGE_PATHS or path.startswith(_IMAGE_PACKAGE)


def _resolve_published_image(main_sha: str) -> tuple[str, int]:
    """Resolve, never synthesize, the image from a successful run for main.

    This one reads the run's log on purpose. It chooses what to deploy, and only
    the log ties a digest to the run without trusting the registry: anyone able
    to push a package could move a tag or forge provenance. An expired log is
    replaced by publishing main again.
    """

    try:
        records = drift_checker._run_records()
    except drift_checker.DriftError as exc:
        raise DeployError(f"could not inspect successful cloud publishing runs: {exc}") from exc

    for record in records:
        run_id = record.get("databaseId")
        head_sha = record.get("headSha")
        if (
            not isinstance(run_id, int)
            or run_id <= 0
            or not isinstance(head_sha, str)
            or not drift_checker._SHA_RE.fullmatch(head_sha)
            or head_sha.lower() != main_sha.lower()
        ):
            continue
        try:
            log = _checker_run_gh(["run", "view", str(run_id), "--log"])
        except DeployError as exc:
            raise DeployError(
                f"could not read the log of cloud publishing run {run_id}; GitHub deletes "
                "logs after 90 days. If it has expired, publish main again with "
                "`/opt/homebrew/bin/gh workflow run cloud-publish.yml --ref main`, wait "
                "for that run to succeed, and retry"
            ) from exc
        refs = list(dict.fromkeys(_IMAGE_REF_IN_LOG_RE.findall(log.encode("utf-8"))))
        if len(refs) != 1:
            raise DeployError(
                "the successful cloud publishing run did not expose exactly one image digest"
            )
        image_ref = refs[0].decode("ascii")
        if drift_checker._IMAGE_RE.fullmatch(image_ref) is None:
            raise DeployError("the publishing run exposed an invalid image reference")
        return image_ref, run_id

    raise DeployError("no successful cloud publishing run exists for the current main commit")


def _write_if_unchanged(path: Path, expected: bytes, contents: bytes, mode: int) -> bool:
    """Replace the file, but only while it still holds ``expected``.

    The comparison comes last, after the slow part, so that an edit is lost only
    if it lands between two consecutive system calls.
    """

    temporary_name: str | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary_name, mode)
        if not _is_unchanged(path, expected):
            return False
        os.replace(temporary_name, path)
        temporary_name = None
        return True
    except OSError as exc:
        raise DeployError("could not update the deployment parameter file") from exc
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass


def _replace_image_pins(
    path: Path, contents: bytes, image_ref: str, deploy_command: Sequence[str]
) -> tuple[bytes, int]:
    """Set both pins in a file that holds ``contents``.  Returns the new bytes and the mode."""

    _require_unchanged(path, contents, deploy_command)
    try:
        if path.is_symlink() or not path.is_file():
            raise DeployError("deployment parameter file must be a regular file")
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        raise DeployError("could not read the deployment parameter file") from exc

    try:
        updated = cloud_parameters.replace_images(contents, image_ref)
    except cloud_parameters.ParameterError as exc:
        raise DeployError(f"cannot use the parameter file: {exc}") from None
    if not _write_if_unchanged(path, contents, updated, mode):
        raise _edited_before_create(deploy_command)
    return updated, mode


def _read_parameter_file(parameter_file: Path) -> bytes:
    """The bytes of a file that can be used.  Nothing else interprets them."""

    try:
        contents = cloud_parameters.read(parameter_file)
        cloud_parameters.parse(contents)
    except cloud_parameters.ParameterError as exc:
        raise DeployError(f"cannot use the parameter file: {exc}") from None
    return contents


def _is_unchanged(parameter_file: Path, contents: bytes) -> bool:
    """Whether the file still holds exactly the bytes that were checked."""

    try:
        return cloud_parameters.read(parameter_file) == contents
    except cloud_parameters.ParameterError:
        return False


def _edited_before_create(deploy_command: Sequence[str]) -> DeployError:
    # The command includes --always-deploy: the file may name the new image already,
    # and without the option the script would then find nothing to do.
    return DeployError(
        "the parameter file was edited while this script was running, so it "
        "stopped. Nothing was deployed, and your edit was kept.\n"
        f"Check the file, then run:\n  {shlex.join(deploy_command)}"
    )


def _require_unchanged(
    parameter_file: Path, contents: bytes, deploy_command: Sequence[str]
) -> None:
    if not _is_unchanged(parameter_file, contents):
        raise _edited_before_create(deploy_command)


def _restore_pins(
    parameter_file: Path,
    contents: bytes,
    original: bytes,
    mode: int,
    deploy_command: Sequence[str],
) -> None:
    """Put the old pins back, unless the owner has edited the file meanwhile."""

    if _write_if_unchanged(parameter_file, contents, original, mode):
        return
    print(
        "warning: the parameter file was edited while this script was running, so it "
        "was left as it is.\n"
        "Check readImage and syncImage. This script had set both to:\n"
        f"  {cloud_parameters.parse(contents).read_image}\n"
        "Before that they were:\n"
        f"  {cloud_parameters.parse(original).read_image}\n"
        "Both lines must name the same one of these two images. Then run:\n"
        f"  {shlex.join(deploy_command)}",
        file=sys.stderr,
    )


def _run_azure_deployment(
    parameter_file: Path,
    resource_group: str,
    deployment_name: str,
    contents: bytes,
    deploy_command: Sequence[str],
) -> str | None:
    """Validate and create, while the file still holds the checked ``contents``.

    Returns the endpoint for the version check when they restrict ingress,
    and ``None`` when the operator's own configured endpoint is the right one.
    """

    _require_unchanged(parameter_file, contents, deploy_command)
    endpoint = cloud_parameters.parse(contents).locked_read_endpoint
    common = [
        "--resource-group",
        resource_group,
        "--parameters",
        str(parameter_file),
    ]
    _run_process(
        ["az", "deployment", "group", "validate", *common],
        label="Azure deployment validation",
    )
    _require_unchanged(parameter_file, contents, deploy_command)
    try:
        _run_process(
            [
                "az",
                "deployment",
                "group",
                "create",
                "--name",
                deployment_name,
                *common,
            ],
            label="Azure deployment",
        )
    except BaseException:
        # Azure's state is unknown here: ARM applies resources one by one, and a
        # deployment outlives an interrupted CLI. The caller puts the old image
        # pins back on purpose, unless the owner has edited the file. They make the
        # next run see drift and deploy the new image again; the new pins would make
        # it report "current" and stop.
        state = shlex.join([
            "az", "deployment", "group", "show", "--name", deployment_name,
            "--resource-group", resource_group,
            "--query", "properties.provisioningState", "--output", "tsv",
        ])
        print(
            "warning: Azure may have applied part of this deployment, or may still be "
            f"running it. Check with:\n  {state}\n"
            f"Once that no longer says Running, run:\n  {shlex.join(deploy_command)}",
            file=sys.stderr,
        )
        raise
    return endpoint


def _format_azure_commands(
    parameter_file: Path, resource_group: str, deployment_name: str
) -> tuple[str, str]:
    common = [
        "--resource-group",
        resource_group,
        "--parameters",
        str(parameter_file.resolve()),
    ]
    return (
        shlex.join(["az", "deployment", "group", "validate", *common]),
        shlex.join([
            "az",
            "deployment",
            "group",
            "create",
            "--name",
            deployment_name,
            *common,
        ]),
    )


def _expected_commit(drift: dict[str, Any]) -> str:
    """The commit that the pinned image was published from, checked before use."""

    commit = drift.get("published_sha")
    if not isinstance(commit, str) or _COMMIT_RE.fullmatch(commit.lower()) is None:
        raise DeployError("the commit of the pinned image is unknown; nothing was deployed")
    return commit.lower()


def _confirm_running(
    expected: str,
    endpoint: str | None,
    deploy_command: Sequence[str],
    parameter_file: Path,
    contents: bytes,
) -> None:
    """Wait for the expected build, or say that the deployment itself worked.

    Azure has ``contents`` by now.  An edit of the file no longer matters for the
    question, only for what the messages may say about the file.
    """

    version_command = [".venv/bin/python", "-m", "wattracker.cloud.admin", "version"]
    address = (
        "It asks the address in WATTRACKER_CLOUD_READ_ENDPOINT, or in "
        "WATTRACKER_CLOUD_ENDPOINT if that is not set.\n"
    )
    if endpoint is not None:
        version_command += ["--endpoint", endpoint]
        address = ""

    def unconfirmed(reason: str) -> str:
        if _is_unchanged(parameter_file, contents):
            file_state = "The parameter file matches what was deployed; do not change it back."
            again = "To deploy and check again, which is safe, run:"
        else:
            file_state = (
                "The parameter file was edited after the deployment, so it no longer "
                "matches what Azure has. Your edit was kept."
            )
            again = "To deploy the edited file, check readImage and syncImage in it, then run:"
        return (
            "the Azure deployment SUCCEEDED, but the running version could not be "
            f"confirmed ({reason}).\n"
            f"{file_state}\n"
            f"Wait a few minutes, then run:\n  {shlex.join(version_command)}\n"
            f"{address}It must show this commit:\n  {expected}\n"
            f"{again}\n"
            f"  {shlex.join(deploy_command)}"
        )

    deadline = time.monotonic() + _CONFIRM_SECONDS
    try:
        for attempt in range(1, _CONFIRM_ATTEMPTS + 1):
            try:
                running = _running_commit(endpoint)
            except DeployError as exc:
                reason = str(exc)
            else:
                if running.lower() == expected:
                    return
                reason = (
                    "the app does not know its own build"
                    if running == "source"
                    else "the app still runs another build"
                )
            if (
                attempt == _CONFIRM_ATTEMPTS
                or time.monotonic() + _CONFIRM_PAUSE_SECONDS >= deadline
            ):
                break
            if attempt == 1:
                print("Azure deployment done; waiting for the new build to answer")
            time.sleep(_CONFIRM_PAUSE_SECONDS)
    except BaseException:
        print(f"warning: {unconfirmed('the check was interrupted')}", file=sys.stderr)
        raise
    raise DeployError(unconfirmed(reason))


def _running_commit(endpoint: str | None = None) -> str:
    """Ask the read app for its commit, at ``endpoint`` or the configured one."""

    command = [sys.executable, "-m", "wattracker.cloud.admin", "version"]
    if endpoint is not None:
        # An argument, not the environment: a later deployment in this process
        # must not inherit it.
        command += ["--endpoint", endpoint]
    try:
        result = subprocess.run(
            command,
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=_VERSION_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise DeployError("the version check took too long") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise DeployError("could not run the version check") from exc
    if result.returncode:
        raise DeployError("the version check failed")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise DeployError("the version check returned invalid data") from exc
    commit = payload.get("commit") if isinstance(payload, dict) else None
    if not isinstance(commit, str) or (
        commit != "source" and _COMMIT_RE.fullmatch(commit.lower()) is None
    ):
        raise DeployError("the version check returned invalid data")
    return commit


def _create_deployment_record(image_commit: str, template_commit: str | None) -> None:
    """Record a deployment on GitHub. The repository is public: commits only."""

    if not _COMMIT_RE.fullmatch(image_commit) or (
        template_commit is not None and not _COMMIT_RE.fullmatch(template_commit)
    ):
        raise DeployError("refusing to record an invalid commit")
    base = f"repos/{drift_checker.REPOSITORY}/deployments"

    def post(path: str, body: dict[str, Any]) -> Any:
        return json.loads(
            _run_gh(["api", "--method", "POST", path, "--input", "-"], json.dumps(body))
        )

    try:
        created = post(base, {
            "ref": image_commit,
            "environment": DEPLOYMENT_ENVIRONMENT,
            "description": "Cloud deployment recorded by scripts/deploy_cloud.py",
            "payload": {
                "schema": RECORD_SCHEMA,
                "image_commit": image_commit,
                "template_commit": template_commit,
            },
            # GitHub defaults to merging the default branch into the ref and to
            # requiring every commit status; this only records what happened.
            "auto_merge": False,
            "required_contexts": [],
            "transient_environment": False,
            "production_environment": True,
        })
        deployment_id = created.get("id") if isinstance(created, dict) else None
        if type(deployment_id) is not int or created.get("sha") != image_commit:
            raise DeployError("GitHub returned an unexpected deployment record")
        # Without a success status the record is ignored by the drift check.
        status = post(f"{base}/{deployment_id}/statuses", {
            "state": "success",
            "description": "Running commit confirmed",
            # Keep older records as they are; the newest success is the live one.
            "auto_inactive": False,
        })
        if not isinstance(status, dict) or status.get("state") != "success":
            raise DeployError("GitHub did not accept the deployment status")
    except json.JSONDecodeError as exc:
        raise DeployError("GitHub returned invalid deployment data") from exc


def _warn_not_recorded(reason: str, template_commit: str, endpoint: str | None) -> None:
    # --record-only reads no parameter file, so a restricted deployment has to
    # name the address that answers.
    address = (
        "" if endpoint is None
        else f"WATTRACKER_CLOUD_READ_ENDPOINT={shlex.quote(endpoint)} "
    )
    print(
        "warning: the cloud deployment succeeded but was NOT recorded on GitHub: "
        f"{reason}\n"
        "Until it is recorded, the daily drift check keeps reporting the previous "
        "deployment. Once the expected commit is running, record it with:\n"
        f"  {address}.venv/bin/python scripts/deploy_cloud.py --record-only "
        f"--template-commit {template_commit}",
        file=sys.stderr,
    )


def _record_after_deploy(running: str, template_commit: str, endpoint: str | None) -> None:
    """Record a confirmed deployment, or warn. Never fails the deployment."""

    try:
        _create_deployment_record(running, template_commit)
    except Exception as exc:  # Azure already succeeded; nothing here may undo that.
        reason = str(exc) if isinstance(exc, DeployError) else type(exc).__name__
        _warn_not_recorded(reason, template_commit, endpoint)
        return
    print(f"recorded the deployment on GitHub ({DEPLOYMENT_ENVIRONMENT})")


def _require_on_main(commit: str, label: str) -> None:
    """Refuse a commit the drift check could not compare with main."""

    try:
        _main_sha, _ahead, behind = drift_checker.compare_to_main(commit)
    except drift_checker.DriftError as exc:
        raise DeployError(f"could not compare the {label} commit with main") from exc
    if behind:
        raise DeployError(f"refusing to record: the {label} commit is not on main")


def record_only(template_commit: str | None = None) -> int:
    """Record what is already running, without touching Azure or the pins."""

    if template_commit is not None:
        template_commit = template_commit.lower()
        if not _COMMIT_RE.fullmatch(template_commit):
            raise DeployError("--template-commit must be a full 40-character commit SHA")
        _require_on_main(template_commit, "template")
    running = _running_commit().lower()
    if running == "source":
        raise DeployError(
            "refusing to record: the running service reports a source build, not a commit"
        )
    _require_on_main(running, "running")
    _create_deployment_record(running, template_commit)
    print(
        f"recorded on GitHub ({DEPLOYMENT_ENVIRONMENT}): running commit {running}; "
        f"template commit {template_commit or 'unknown'}"
    )
    return 0


def _validate_cli_value(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or any(ord(char) < 0x21 for char in value)
    ):
        raise DeployError(f"invalid {label}")
    return value


def _deploy_command(
    parameter_file: Path, resource_group: str, deployment_name: str
) -> list[str]:
    """This deployment again.  ``--always-deploy`` makes it check the build too."""

    try:
        shown = parameter_file.relative_to(REPOSITORY_ROOT)
    except ValueError:
        shown = parameter_file
    command = [
        ".venv/bin/python", "scripts/deploy_cloud.py", str(shown),
        "--resource-group", resource_group,
    ]
    if deployment_name != _DEPLOYMENT_NAME:
        command += ["--deployment-name", deployment_name]
    return [*command, "--always-deploy"]


def _report_completed(
    expected: str,
    endpoint: str | None,
    parameter_file: Path,
    contents: bytes,
    deploy_command: Sequence[str],
    template_commit: str,
) -> int:
    """The only place that records and reports a completed deployment."""

    if not _is_unchanged(parameter_file, contents):
        # `az` reads the file itself, so Azure may have received either version.
        # Then neither the build nor the address to ask is known.
        raise DeployError(
            "the Azure deployment SUCCEEDED, but the running version could not be "
            "confirmed (the parameter file was edited during the deployment).\n"
            "Azure may have received the file from before or after the edit, so no "
            "address was asked. Your edit was kept.\n"
            "Check the file, including readImage and syncImage. Then deploy it again, "
            f"which is safe:\n  {shlex.join(deploy_command)}"
        )
    if endpoint is not None:
        print(f"ingress is restricted to Cloudflare; asking {endpoint} for the running version")
    try:
        _confirm_running(expected, endpoint, deploy_command, parameter_file, contents)
    except BaseException:
        _warn_not_recorded(
            "the running commit could not be confirmed", template_commit, endpoint
        )
        raise
    _record_after_deploy(expected, template_commit, endpoint)
    if not _is_unchanged(parameter_file, contents):
        print(
            "note: the parameter file was edited after this deployment. The edit is not "
            "deployed. To deploy it, check readImage and syncImage in the file, then run:\n"
            f"  {shlex.join(deploy_command)}"
        )
    print(f"running commit: {expected}")
    print("cloud deployment completed")
    return 0


def _deploy_existing_pins(
    parameter_file: Path,
    resource_group: str,
    deployment_name: str,
    contents: bytes,
    drift: dict[str, Any],
    deploy_command: Sequence[str],
    template_commit: str,
    *,
    dry_run: bool,
) -> int:
    """Validate and create with the image pins already in the file.

    Used only by ``--always-deploy``: a template or parameter change (for
    example a new ``budgetHookPrincipalId`` after the #339 Function recreation)
    must reach Azure even when no image re-pin is needed.  The parameter file
    is not modified on this path, so there is nothing to restore.  The build to
    expect is the one the pins name: after documentation changes, ``main`` is ahead
    of it.
    """

    if dry_run:
        validate_command, create_command = _format_azure_commands(
            parameter_file, resource_group, deployment_name
        )
        print("dry-run: Azure commands not run")
        print(validate_command)
        print(create_command)
        return 0
    expected = _expected_commit(drift)
    endpoint = _run_azure_deployment(
        parameter_file, resource_group, deployment_name, contents, deploy_command
    )
    return _report_completed(
        expected, endpoint, parameter_file, contents, deploy_command, template_commit
    )


def deploy(
    parameter_file: Path,
    resource_group: str,
    deployment_name: str,
    *,
    dry_run: bool = False,
    always_deploy: bool = False,
) -> int:
    parameter_file = parameter_file.resolve()
    resource_group = _validate_cli_value(resource_group, "resource group")
    deployment_name = _validate_cli_value(deployment_name, "deployment name")
    if dry_run:
        print(
            "dry-run: relaxing branch-is-main, dirty-working-tree, and "
            "exact-parameter-path guards"
        )
    local_head = (
        _require_clean_main(parameter_file, dry_run=True)
        if dry_run
        else _require_clean_main(parameter_file)
    )
    # Before GitHub, Azure or the running app is asked anything.
    # From here on, `contents` is the only version of the file that is acted on.
    # Everything that reads the file again is followed by a comparison with it.
    contents = _read_parameter_file(parameter_file)
    deploy_command = _deploy_command(parameter_file, resource_group, deployment_name)
    if dry_run:
        deploy_command.append("--dry-run")
    initial = _check_drift(parameter_file)
    _require_unchanged(parameter_file, contents, deploy_command)
    main_sha = str(initial["main_sha"]).lower()
    if local_head != main_sha:
        if not dry_run:
            raise DeployError(
                "refusing to deploy: local main is not at the current remote main commit"
            )
        print(
            "dry-run finding: local checkout commit differs from remote main "
            f"({local_head} != {main_sha}); continuing"
        )
    if not initial["main_ahead"] and not initial["main_behind"]:
        if always_deploy:
            print("cloud image is current; --always-deploy keeps the existing image pins")
            return _deploy_existing_pins(
                parameter_file, resource_group, deployment_name, contents, initial,
                deploy_command, local_head, dry_run=dry_run,
            )
        print("cloud image is current; no deployment needed")
        print("this compares the parameter file only; --always-deploy also checks the running app")
        return 0

    changed = _changed_paths(initial["published_sha"], main_sha)
    image_paths = [path for path in changed if _is_image_path(path)]
    print(
        f"drift: {len(changed)} changed path(s) between the published image commit "
        f"and current main; image changes: {'yes' if image_paths else 'no'}"
    )
    for path in changed:
        print(f"  {path}")
    if not image_paths:
        if always_deploy:
            print(
                "drift contains no image changes; --always-deploy keeps the "
                "existing image pins"
            )
            return _deploy_existing_pins(
                parameter_file, resource_group, deployment_name, contents, initial,
                deploy_command, local_head, dry_run=dry_run,
            )
        print("drift contains no image changes; docs/tests/infra-only drift needs no deployment")
        return 0

    image_ref, run_id = _resolve_published_image(main_sha)
    print(
        f"image drift detected; using the successful cloud publish run {run_id}: {image_ref}"
    )
    _require_unchanged(parameter_file, contents, deploy_command)
    if dry_run:
        validate_command, create_command = _format_azure_commands(
            parameter_file, resource_group, deployment_name
        )
        print("dry-run: Azure commands not run")
        print(
            "dry-run: the commands below are what the real run would execute after "
            "pinning both image parameters; run scripts/deploy_cloud.py without "
            "--dry-run to execute the deployment"
        )
        print(validate_command)
        print(create_command)
        return 0
    print("updating both image pins, then running Azure validate and create")
    original = contents
    restore_mode: int | None = None
    try:
        contents, restore_mode = _replace_image_pins(
            parameter_file, original, image_ref, deploy_command
        )
        confirmed = _check_drift(parameter_file, deployment_commit=main_sha)
        if confirmed["main_ahead"] or confirmed["main_behind"]:
            raise DeployError("updated image did not reconcile the cloud image drift")
        expected = _expected_commit(confirmed)
        endpoint = _run_azure_deployment(
            parameter_file, resource_group, deployment_name, contents, deploy_command
        )
        # Azure has the new pins now, so nothing below may put the old ones back:
        # not an unconfirmed build, a recording problem or Ctrl-C.
        restore_mode = None
        return _report_completed(
            expected, endpoint, parameter_file, contents, deploy_command, local_head
        )
    except BaseException:
        if restore_mode is not None:
            _restore_pins(parameter_file, contents, original, restore_mode, deploy_command)
        raise


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise DeployError("invalid command-line arguments")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument("parameter_file", type=Path, nargs="?")
    parser.add_argument("--resource-group", default=os.environ.get("RESOURCE_GROUP", ""))
    parser.add_argument("--deployment-name", default=_DEPLOYMENT_NAME)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--always-deploy",
        action="store_true",
        help=(
            "run validate and create even when no image re-pin is needed, "
            "keeping the existing pins (used by scripts/migrate_budget_hook.py)"
        ),
    )
    parser.add_argument(
        "--record-only",
        action="store_true",
        help=(
            "record the commit that is running now as a GitHub deployment, without "
            "touching Azure (first-time setup, or after deploying by hand)"
        ),
    )
    parser.add_argument(
        "--template-commit",
        metavar="SHA",
        help=(
            "with --record-only: the commit whose infra/azure template was last "
            "deployed; omit it when that is not known"
        ),
    )
    try:
        args = parser.parse_args(argv)
        if args.record_only:
            if args.parameter_file or args.dry_run or args.always_deploy:
                raise DeployError("--record-only accepts only --template-commit")
            return record_only(args.template_commit)
        if args.template_commit is not None:
            raise DeployError("--template-commit is only for --record-only")
        if args.parameter_file is None:
            raise DeployError("the deployment parameter file is required")
        if not args.resource_group:
            raise DeployError("resource group is required via --resource-group or RESOURCE_GROUP")
        return deploy(
            args.parameter_file.resolve(),
            args.resource_group,
            args.deployment_name,
            dry_run=args.dry_run,
            always_deploy=args.always_deploy,
        )
    except DeployError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
