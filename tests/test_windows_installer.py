from pathlib import Path
import re
import subprocess

import yaml


ROOT = Path(__file__).parents[1]
ISS = (ROOT / "packaging" / "wattracker.iss").read_text(encoding="utf-8")
LAUNCHER = (ROOT / "scripts" / "wattracker.ps1").read_text(encoding="utf-8")
SMOKE = (ROOT / "packaging" / "smoke_installer.ps1").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "windows.yml").read_text(encoding="utf-8")


def _workflow_job(name: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(name)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        WORKFLOW,
    )
    assert match, f"missing workflow job: {name}"
    return match.group("body")

def test_installer_is_stable_per_user_and_ships_the_full_payload():
    assert re.search(r"(?m)^AppId=\{\{[0-9A-F-]{36}\}$", ISS)
    assert "PrivilegesRequired=lowest" in ISS
    assert r"DefaultDirName={localappdata}\Programs\wattracker" in ISS
    assert r'Source: "..\dist\wattracker\*"' in ISS
    assert "recursesubdirs" in ISS
    assert "createallsubdirs" in ISS
    assert r'Source: "..\scripts\wattracker.ps1"' in ISS
    assert "firewall" not in ISS.lower()
    assert "run at startup" not in ISS.lower()


def test_version_comes_from_git_derived_compile_define():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "#ifndef AppVersion" in ISS
    assert "AppVersion={#AppVersion}" in ISS
    assert "OutputBaseFilename=wattracker-{#AppVersion}-windows-x64-unsigned-setup" in ISS
    assert 'dynamic = ["version"]' in pyproject
    assert "setuptools-scm" in pyproject
    assert "python packaging\\_version.py" in WORKFLOW
    assert "/DAppVersion=$version" in WORKFLOW
    assert "pyproject.toml" not in ISS


def test_installer_lifecycle_uses_only_identity_safe_launcher():
    assert "PrepareToInstall" in ISS
    assert "InitializeUninstall" in ISS
    assert "[UninstallRun]" not in ISS
    assert "Result := False" in ISS
    assert "Uninstall did not remove any application files." in ISS
    assert ISS.count(r"{app}\scripts\wattracker.ps1") >= 2
    combined = "\n".join((ISS, SMOKE, WORKFLOW))
    assert not re.search(r"\btaskkill\b", combined, re.IGNORECASE)
    assert not re.search(r"Get-NetTCPConnection|Win32_Process.*Terminate", combined, re.IGNORECASE)
    assert "Stop-Process -Name" not in combined
    assert "Stop-Process -Id" not in LAUNCHER
    assert ".process.Kill()" in LAUNCHER
    assert "Confirm-Managed" in LAUNCHER
    assert r"--wattracker-managed=[0-9a-f]{32}" in LAUNCHER


def test_uninstall_preserves_profile_data_and_removes_installed_metadata():
    assert r"{userprofile}\.wattracker" not in ISS.lower()
    assert "Remove-Item" not in ISS
    assert "keep-after-uninstall.txt" in SMOKE
    assert "uninstall removed user data" in SMOKE
    assert "tampered state did not block uninstall" in SMOKE
    assert "blocked uninstall removed application files" in SMOKE
    assert "Start Menu shortcut survived uninstall" in SMOKE
    assert "uninstall metadata survived uninstall" in SMOKE


def test_browser_open_is_opt_in_and_happens_after_health():
    assert "[switch]$OpenBrowser" in LAUNCHER
    assert LAUNCHER.index("if (Test-Health)") < LAUNCHER.index("Open-ReadyBrowser", LAUNCHER.index("if (Test-Health)"))
    assert '$env:WATTRACKER_OPEN_BROWSER = "0"' in LAUNCHER
    icons = ISS.split("[Icons]", 1)[1].split("[Code]", 1)[0]
    assert r'Name: "{group}\wattracker"; Filename: "{app}\wattracker.exe"' in icons
    assert "powershell" not in icons.lower()
    assert "$link.TargetPath -ne $Executable" in SMOKE


def test_launcher_prefers_override_then_frozen_then_source_virtualenv():
    override = LAUNCHER.index("if ($env:WATTRACKER_EXECUTABLE)")
    frozen = LAUNCHER.index('Join-Path $Root "wattracker.exe"', override)
    virtualenv = LAUNCHER.index('Join-Path $Root ".venv\\Scripts\\python.exe"', frozen)
    assert override < frozen < virtualenv
    assert "Test-Path -LiteralPath" in LAUNCHER[override:virtualenv]
    assert "$env:WATTRACKER_EXECUTABLE = $Executable" not in SMOKE


def test_workflow_runs_the_installer_job_on_a_hosted_runner():
    """The installer job runs; the suite job does not. Both halves matter.

    `package-unsigned` reverting to a gate would take the only execution of
    the setup compiler with it. Enabling the `test` job would duplicate the
    platform-neutral suite that already runs in the Cloud workflow.
    """
    test_job = _workflow_job("test")
    package_job = _workflow_job("package-unsigned")
    assert "if: ${{ false }}" in test_job
    # Main-only conditions belong to individual handoff steps and later jobs;
    # the Windows packaging job itself stays enabled on PRs.
    job_gates = re.findall(r"(?m)^    if: (.+)$", package_job)
    assert job_gates == []
    assert "runs-on: windows-latest" in package_job


def test_a_failing_command_stops_every_multi_line_windows_step():
    # Otherwise only the last command's exit code counts: smoke_frozen.ps1
    # threw and the step carried on to a green result (#577).
    guard = "$PSNativeCommandUseErrorActionPreference = $true"
    guarded = []
    for job in yaml.safe_load(WORKFLOW)["jobs"].values():
        if job["runs-on"] != "windows-latest":
            continue
        for step in job["steps"]:
            lines = step.get("run", "").strip().splitlines()
            if len(lines) < 2:
                continue
            # pwsh is the default shell on a Windows runner.
            if step.get("shell", "pwsh") == "pwsh":
                assert lines[0] == guard, step["name"]
                assert not any(
                    re.search(r"ActionPreference\s*=", line) for line in lines[1:]
                ), step["name"]
                guarded.append(step["name"])
            else:
                # Windows PowerShell 5.1 ignores the setting, so a step there
                # may not rely on it. This one runs a script in process, whose
                # `throw` stops the step.
                assert step["name"] == "PowerShell lifecycle safety"
                assert step["shell"] == "powershell"
                assert lines[1:] == [r"tests\windows\lifecycle.ps1"]
    assert "Build onedir and smoke" in guarded
    assert not re.search(r"(?m)^\s+continue-on-error:", WORKFLOW)


def test_installer_job_uses_setup_python_312():
    package_job = _workflow_job("package-unsigned")
    assert re.search(
        r'(?m)^\s*- uses: actions/setup-python@v5\n\s+with:\n\s+python-version: "3\.12"$',
        package_job,
    )
    assert "Assert the runner's machine-wide Python" not in package_job
    assert r".venv\Scripts\python" not in package_job


def test_lifecycle_uses_the_installed_console_launcher():
    package_job = _workflow_job("package-unsigned")
    assert "$env:WATTRACKER_EXECUTABLE = (Get-Command wattracker).Source" in package_job


def test_workflow_builds_and_smokes_the_wheel_then_hands_off_release_payloads():
    assert "innosetup-6.7.3.exe" in WORKFLOW
    assert "9c73c3bae7ed48d44112a0f48e66742c00090bdb5bef71d9d3c056c66e97b732" in WORKFLOW
    assert "Get-FileHash -LiteralPath $innoInstaller -Algorithm SHA256" in WORKFLOW
    assert '$publisher -cne "Pyrsys B.V."' in WORKFLOW
    assert "packaging\\smoke_frozen.ps1" in WORKFLOW
    assert "packaging\\wattracker.iss" in WORKFLOW
    assert "packaging\\smoke_installer.ps1" in WORKFLOW
    assert "python -m build --wheel" in WORKFLOW
    assert "dist/*-unsigned-setup.exe" in WORKFLOW
    assert "dist/WattrackerConnector.exe" in WORKFLOW
    assert "desktop-preview-windows" in WORKFLOW


def test_release_handoff_fails_visibly_when_artifact_upload_fails():
    """Required publisher inputs must not be hidden by the artifact quota wall."""
    package_job = _workflow_job("package-unsigned")
    windows_handoff = package_job.split("name: desktop-preview-windows", 1)[1]
    assert not re.search(r"(?m)^\s+continue-on-error: true$", windows_handoff)
    assert re.search(r"(?m)^\s+if-no-files-found: error$", windows_handoff)
    assert re.search(r"(?m)^\s+retention-days: 1$", windows_handoff)
    assert "quota failure must fail the" in WORKFLOW
    assert re.search(r'(?m)^\s+if \(\$exe\.Count -eq 0\) \{ throw ', WORKFLOW)
    assert re.search(r'(?m)^\s+if \(\$connector\.Count -eq 0\) \{ throw ', WORKFLOW)


def test_preview_jobs_are_gated_to_pushes_on_main():
    expected = (
        "if: ${{ github.event_name == 'push' && "
        "github.ref == 'refs/heads/main' }}"
    )
    for name in ("macos-preview", "publish-preview"):
        job = _workflow_job(name)
        assert re.search(rf"(?m)^    {re.escape(expected)}$", job), name


def test_preview_publisher_serializes_releases_without_cancelling_active_run():
    publisher = _workflow_job("publish-preview")
    assert re.search(
        r"(?m)^    concurrency:\n"
        r"      group: desktop-preview-publish\n"
        r"      cancel-in-progress: false$",
        publisher,
    )


def test_preview_publisher_skips_runs_older_than_main_or_preview_latest():
    publisher = _workflow_job("publish-preview")
    assert publisher.index("name: Skip stale preview publishes") < publisher.index(
        "name: Download platform payloads"
    )
    assert 'git ls-remote --heads origin refs/heads/main' in publisher
    assert '[[ "$GITHUB_SHA" != "$main_sha" ]]' in publisher
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" "$preview_sha"' in publisher
    assert '! git merge-base --is-ancestor "$preview_sha" "$GITHUB_SHA"' in publisher
    assert 'git push "--force-with-lease=refs/tags/preview-latest:${expected_preview_ref}"' in publisher
    assert not re.search(r"(?m)^\s*git push --force(?:\s|$)", publisher)
    assert "gh release delete preview-latest" not in publisher


def test_preview_replacement_rechecks_freshness_and_leases_the_observed_tag():
    publisher = _workflow_job("publish-preview")
    replacement = publisher.split("name: Replace rolling preview release", 1)[1]
    main_check = replacement.index(
        'main_sha_now="$(git ls-remote --heads origin refs/heads/main'
    )
    preview_check = replacement.index(
        'observed_preview_ref="$(git ls-remote --refs origin refs/tags/preview-latest | awk'
    )
    assert (
        'if git merge-base --is-ancestor "$GITHUB_SHA" "$observed_preview_sha" || \\'
        in replacement
    )
    assert (
        '! git merge-base --is-ancestor "$observed_preview_sha" "$GITHUB_SHA"; then'
        in replacement
    )
    existing_release_upload = replacement.index("gh release upload preview-latest")
    first_release_create = replacement.index("gh release create preview-latest")
    lease_push = replacement.index(
        'git push "--force-with-lease=refs/tags/preview-latest:${expected_preview_ref}"'
    )
    release_edit = replacement.index("gh release edit preview-latest")
    cleanup = replacement.index("gh api \"repos/$GITHUB_REPOSITORY/releases/tags/preview-latest\"")
    assert main_check < preview_check < existing_release_upload < lease_push < release_edit < cleanup
    assert first_release_create < lease_push
    assert "--clobber" not in replacement
    assert "--draft --prerelease" in replacement
    assert "--draft=false --prerelease" in replacement
    assert 'observed_preview_ref="$(git ls-remote' in replacement
    assert "--verify-tag" in replacement


def test_main_head_query_ignores_sorted_agent2_main_branch(tmp_path):
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "workflow test"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "workflow@example.invalid"], cwd=repo, check=True
    )
    (repo / "README.md").write_text("main\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "main"], cwd=repo, check=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    subprocess.run(["git", "push", "--quiet", "origin", "main"], cwd=repo, check=True)

    (repo / "README.md").write_text("agent2 main\n", encoding="utf-8")
    subprocess.run(["git", "commit", "--quiet", "-am", "agent2 main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "push", "--quiet", "origin", "HEAD:refs/heads/agent2/main"],
        cwd=repo,
        check=True,
    )

    broad = subprocess.run(
        ["git", "ls-remote", "--heads", str(remote), "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    exact = subprocess.run(
        ["git", "ls-remote", "--heads", str(remote), "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert [line.split()[1] for line in broad] == [
        "refs/heads/agent2/main",
        "refs/heads/main",
    ]
    assert [line.split()[1] for line in exact] == ["refs/heads/main"]

    assert WORKFLOW.count("git ls-remote --heads origin refs/heads/main") == 2
    assert "git ls-remote --heads origin main" not in WORKFLOW


def test_preview_assets_are_commit_run_suffixed_and_checksums_cover_uploaded_names():
    publisher = _workflow_job("publish-preview")
    assert 'asset_suffix="${GITHUB_SHA:0:12}-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in publisher
    assert 'dmg_asset="desktop-preview-${asset_suffix}-macos.dmg"' in publisher
    assert 'setup_asset="desktop-preview-${asset_suffix}-windows-setup.exe"' in publisher
    assert 'connector_asset="desktop-preview-${asset_suffix}-connector.exe"' in publisher
    assert 'checksums_asset="desktop-preview-${asset_suffix}-SHA256SUMS.txt"' in publisher
    assert 'sha256sum -- "$dmg_asset" "$setup_asset" "$connector_asset"' in publisher
    assert 'assets=(release/desktop-preview-"$asset_suffix"-*)' in publisher


def test_push_is_filtered_to_main_so_a_commit_runs_once():
    """Review each PR commit and upload from the post-merge main run."""
    on = WORKFLOW.split("permissions:", 1)[0]
    assert re.search(r"(?m)^  push:$", on)
    assert re.search(r"(?m)^    branches: \[main\]$", on)
    assert re.search(r"(?m)^  pull_request:$", on)


def test_preview_handoff_is_small_and_expires_after_one_day():
    assert "Compress-Archive" not in WORKFLOW
    assert "wattracker-windows-x64-unsigned.zip" not in WORKFLOW
    windows_handoff = WORKFLOW.split("name: desktop-preview-windows", 1)[1].split(
        "  macos-preview:", 1
    )[0]
    assert "dist/*-unsigned-setup.exe" in windows_handoff
    assert "dist/WattrackerConnector.exe" in windows_handoff
    assert "dist/*.whl" not in windows_handoff
    assert "if-no-files-found: error" in windows_handoff
    assert "retention-days: 1" in windows_handoff


def test_frozen_restore_dispatch_uses_console_executable():
    entry = (ROOT / "packaging" / "wattracker_entry.py").read_text(encoding="utf-8")
    assert '"wattracker-restore"' in entry
    assert "raise SystemExit(main(sys.argv[1:]))" in entry
    assert "raise SystemExit(main(sys.argv[2:]))" in entry


def test_frozen_windows_restore_executable_dispatches_before_desktop(monkeypatch):
    import runpy
    import sys

    import pytest
    from wattracker import __main__, restore_backup

    monkeypatch.setenv("WATTRACKER_OPEN_BROWSER", "0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        sys, "executable", r"C:\Program Files\wattracker\wattracker-restore.exe"
    )
    monkeypatch.setattr(sys, "argv", ["wattracker-restore.exe", "--restore", "3"])
    calls = []
    monkeypatch.setattr(restore_backup, "main", lambda args: calls.append(args) or 0)
    monkeypatch.setattr(__main__, "main", lambda: pytest.fail("desktop launched"))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "packaging" / "wattracker_entry.py"))
    assert exc.value.code == 0
    assert calls == [["--restore", "3"]]


def test_legacy_frozen_windows_restore_argument_still_dispatches(monkeypatch):
    import runpy
    import sys

    import pytest
    from wattracker import __main__, restore_backup

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\wattracker\wattracker.exe")
    monkeypatch.setattr(sys, "argv", ["wattracker.exe", "restore", "--restore", "2"])
    calls = []
    monkeypatch.setattr(restore_backup, "main", lambda args: calls.append(args) or 0)
    monkeypatch.setattr(__main__, "main", lambda: pytest.fail("desktop launched"))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "packaging" / "wattracker_entry.py"))
    assert exc.value.code == 0
    assert calls == [["--restore", "2"]]


def test_app_mutex_covers_only_the_frozen_windows_desktop(monkeypatch):
    import ctypes
    import ctypes.wintypes
    import runpy
    import sys
    from unittest.mock import Mock

    import pytest
    from wattracker import __main__, restore_backup

    mutex = re.search(r"(?m)^AppMutex=(.+)$", ISS).group(1)
    kernel = Mock()
    handle = 2**36
    kernel.CreateMutexW.return_value = handle
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")

    def launch(*args, desktop=True):
        monkeypatch.setattr(sys, "argv", ["wattracker.exe", *args])
        monkeypatch.setenv("WATTRACKER_OPEN_BROWSER", "1" if desktop else "0")
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(ROOT / "packaging" / "wattracker_entry.py"))
        assert exc.value.code == 0

    monkeypatch.setattr(restore_backup, "main", lambda args: 0)
    monkeypatch.setattr(__main__, "main", lambda: 0)
    launch("restore")
    launch("--headless")
    launch("--wattracker-managed=abc", desktop=False)
    kernel.CreateMutexW.assert_not_called()

    def run_desktop():
        kernel.CreateMutexW.assert_called_once_with(None, False, mutex)
        kernel.CloseHandle.assert_not_called()
        return 0

    monkeypatch.setattr(__main__, "main", run_desktop)
    launch()
    kernel.CloseHandle.assert_called_once_with(handle)
