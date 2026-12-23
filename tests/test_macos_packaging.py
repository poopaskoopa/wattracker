"""Guards on the macOS packaging pipeline.

These mirror the Windows packaging guards in test_windows_secrets.py: none of
this can be exercised by CI here, so the invariants that would otherwise be
noticed only by shipping a broken artifact are asserted from the checkout.
"""
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib

import pytest

SPEC = Path("packaging/wattracker.spec")
WORKFLOW = Path(".github/workflows/macos-release.yml")
MACOS_BUILD = Path("packaging/build-macos.sh")


def test_pyinstaller_is_pinned_exactly_in_one_place():
    pyproject = Path("pyproject.toml").read_text()
    pins = re.findall(r'"pyinstaller==([^"]+)"', pyproject)
    assert pins == ["6.16.0"]


def test_macos_artifact_architecture_comes_from_build_interpreter():
    script = MACOS_BUILD.read_text()
    validation = script.index("sys.version_info >= (3, 12)")
    architecture = script.index('arch="$("$python_bin" -c')
    assert architecture > validation
    assert "import platform; print(platform.machine())" in script
    assert 'arch="$(uname -m)"' not in script


def test_spec_shares_analysis_between_platforms():
    spec = SPEC.read_text()
    # One Analysis, one datas block: the templates/static trees and the uvicorn
    # and keyring hidden imports must not be duplicated per platform, because
    # duplicates drift and a missing data tree is an invisible packaging bug.
    assert spec.count("a = Analysis(") == 1
    assert spec.count('collect_submodules("uvicorn")') == 1
    assert spec.count('collect_submodules("keyring.backends")') == 1
    assert spec.count('"wattracker" / "web" / "templates"') == 1
    assert spec.count('"wattracker" / "web" / "static"') == 1


def test_macos_bundle_uses_wattracker_icon():
    bundle = SPEC.read_text().split("app = BUNDLE(", 1)[1]
    assert 'icon=str(Path(SPECPATH) / "wattracker.icns")' in bundle
    icon = SPEC.with_name("wattracker.icns").read_bytes()
    assert icon[:4] == b"icns"
    assert int.from_bytes(icon[4:8], "big") == len(icon)


def test_desktop_extra_installs_cloud_signing_support():
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    assert "cryptography>=42.0" in project["optional-dependencies"]["desktop"]


def test_bleak_backends_are_collected_per_platform():
    spec = SPEC.read_text()
    # WinRT exists only on Windows; collecting it elsewhere pulls nothing and
    # masks the fact that macOS needs CoreBluetooth instead.
    assert '"bleak.backends.winrt" if IS_WINDOWS else "bleak.backends.corebluetooth"' in spec


def test_bundle_is_macos_only_and_declares_its_plist():
    spec = SPEC.read_text()
    bundle = spec.split("if IS_MACOS:", 1)[1]
    assert "BUNDLE(" in bundle
    assert 'bundle_identifier="com.wattracker.wattracker"' in bundle
    plist_builder = spec.split("def _macos_info_plist", 1)[1].split("hidden =", 1)[0]
    assert '"LSUIElement": False' in plist_builder
    assert 'console=False' in spec
    assert 'PySide6.QtWebEngineWidgets' in spec
    for source in (MACOS_BUILD, WORKFLOW, Path(".github/workflows/windows-release.yml")):
        assert "desktop,package" in source.read_text()
    # CoreBluetooth terminates a process that touches it without a purpose
    # string, which would kill the app from the ride page.
    assert '"NSBluetoothAlwaysUsageDescription"' in plist_builder
    # Apple's plist versions stay numeric while sharing the Git-derived source.
    assert '"CFBundleShortVersionString": version_helper.macos_short_version(project_version)' in plist_builder
    assert '"CFBundleVersion": version_helper.macos_build_version(project_version, root=root)' in plist_builder
    assert "info_plist=_macos_info_plist(project_version, version_helper)" in bundle
    assert 'version=version_helper.macos_short_version(project_version)' in bundle
    assert "0.1.0" not in bundle


def test_release_workflow_is_tag_only_and_environment_gated():
    workflow = WORKFLOW.read_text()
    # A signed build may only ever be produced from a version tag. No manual
    # dispatch and no caller-supplied ref, because either would let an
    # arbitrary commit be signed with the Developer ID and notarised.
    assert 'tags:\n      - "v*"' in workflow
    assert "workflow_dispatch" not in workflow
    assert "inputs.ref" not in workflow
    header = workflow.split("  build-test-sign:\n", 1)[1].split("\n    steps:", 1)[0]
    # This job used to be hard-disabled with `if: ${{ false }}` because Actions
    # was blocked at the account level and macOS minutes billed at 10x on a
    # private repo. The repository is public and neither holds, so the job runs
    # (see the comment in the workflow). What still has to hold is that the
    # signing secrets stay behind an environment: `macos-code-signing` is what
    # applies GitHub's protection rules to them, and it is the only remaining
    # gate now that the `if` is gone.
    assert "    environment: macos-code-signing\n" in header
    assert "    runs-on: macos-latest\n" in header


def _release_version_check(workflow: str) -> str:
    step = workflow.split("      - name: Verify release tag matches desktop version\n", 1)[1]
    step = step.split("\n      - ", 1)[0]
    return textwrap.dedent(step.split("        run: |\n", 1)[1])


def test_signed_release_tag_check_precedes_signing_on_both_platforms():
    macos = WORKFLOW.read_text()
    windows = Path(".github/workflows/windows-release.yml").read_text()
    for workflow, signing_step in (
        (macos, "Import Developer ID certificate into a temporary keychain"),
        (windows, "Sign and verify every frozen binary"),
    ):
        check = workflow.index("- name: Verify release tag matches desktop version")
        assert workflow.index("- name: Install pinned build tools and project") < check
        assert check < workflow.index(f"- name: {signing_step}")
        check_step = workflow.split(
            "      - name: Verify release tag matches desktop version\n", 1
        )[1].split("\n      - ", 1)[0]
        assert "shell: bash" in check_step
        assert '[[ ! "$GITHUB_REF_NAME" =~ ^v[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in check_step
        assert 'git cat-file -t "refs/tags/$GITHUB_REF_NAME"' in check_step
        assert "Signed stable tags must be annotated" in check_step
        assert 'actual="$(python packaging/_version.py)"' in check_step
        assert '"$actual" != "$expected"' in check_step


def test_signed_release_tag_check_accepts_only_matching_plain_release_tags(tmp_path):
    pytest.importorskip("setuptools_scm")
    root = tmp_path / "repo"
    (root / "packaging").mkdir(parents=True)
    shutil.copy2("pyproject.toml", root / "pyproject.toml")
    shutil.copy2("packaging/_version.py", root / "packaging/_version.py")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True
    )
    (root / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=root, check=True)
    subprocess.run(
        ["git", "tag", "-a", "v0.4.0", "-m", "stable release"], cwd=root, check=True
    )
    subprocess.run(
        ["git", "commit", "--allow-empty", "-qm", "next release"], cwd=root, check=True
    )
    subprocess.run(
        ["git", "tag", "-a", "v0.4.1", "-m", "stable release"], cwd=root, check=True
    )
    subprocess.run(["git", "checkout", "--quiet", "v0.4.0"], cwd=root, check=True)
    subprocess.run(["git", "tag", "v0.4.2"], cwd=root, check=True)

    minimal_bin = tmp_path / "bin"
    minimal_bin.mkdir()
    for executable in ("git",):
        source = shutil.which(executable)
        assert source is not None
        (minimal_bin / executable).symlink_to(source)
    python = minimal_bin / "python"
    python.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8"
    )
    python.chmod(0o755)
    def run(tag: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(minimal_bin),
            "HOME": str(tmp_path),
            "GITHUB_REF_NAME": tag,
        }
        return subprocess.run(
            ["/bin/bash", "-e", "-c", check],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    for path in (
        WORKFLOW,
        Path(".github/workflows/windows-release.yml"),
    ):
        check = _release_version_check(path.read_text())
        assert run("v0.4.0").returncode == 0
        mismatch = run("v0.4.1")
        assert mismatch.returncode != 0
        assert "resolves to 0.4.0, expected 0.4.1" in mismatch.stderr
        lightweight = run("v0.4.2")
        assert lightweight.returncode != 0
        assert "Signed stable tags must be annotated" in lightweight.stderr
        for invalid in ("v0.4.0-rc1", "v1.0"):
            result = run(invalid)
            assert result.returncode != 0
            assert "plain vX.Y.Z" in result.stderr


def test_release_workflow_scopes_signing_secrets_to_their_steps():
    workflow = WORKFLOW.read_text()
    job_env = workflow.split("    env:\n", 1)[1].split("\n\n    steps:", 1)[0]
    for secret in (
        "WATTRACKER_MACOS_SIGNING_P12_B64",
        "WATTRACKER_MACOS_SIGNING_P12_PASSWORD",
        "WATTRACKER_MACOS_NOTARY_PASSWORD",
    ):
        assert secret not in job_env
    import_step = workflow.split(
        "      - name: Import Developer ID certificate into a temporary keychain", 1
    )[1].split("\n      - name:", 1)[0]
    assert "secrets.WATTRACKER_MACOS_SIGNING_P12_B64" in import_step
    assert "secrets.WATTRACKER_MACOS_SIGNING_P12_PASSWORD" in import_step
    # The temporary keychain must be removed even when a later step fails.
    assert "security delete-keychain" in workflow
    assert "if: always()" in workflow


def test_signing_script_fails_closed_without_an_identity_env_var():
    script = Path("packaging/sign-macos.sh").read_text()
    assert "set -euo pipefail" in script
    # Ad-hoc must never be silently substituted for a requested Developer ID
    # signature, and the ad-hoc path must say out loud that it is not
    # distributable.
    assert 'if [ -n "$identity" ]; then' in script
    assert "do not pass Gatekeeper" in script
    assert "--options runtime --timestamp" in script


def test_developer_id_dmg_branch_signs_the_image_without_contents_traversal():
    script = Path("packaging/sign-macos.sh").read_text()
    dmg_branch = script.split('if [[ "$target" == *.dmg ]]; then', 1)[1].split(
        "        return\n", 1
    )[0]
    assert 'codesign --force --sign "$identity" --timestamp "$target"' in dmg_branch
    assert 'codesign --verify --verbose=2 "$target"' in dmg_branch
    assert "Contents" not in dmg_branch
    assert "find " not in dmg_branch


def test_no_notary_secret_is_ever_passed_on_argv():
    """argv is world-readable; secrets must reach notarytool another way.

    This is the same bar docs/windows-security.md holds sign-windows.ps1 to
    when it refuses to put the PFX password on a child process command line.
    """
    def code_only(text):
        # The comments explain *why* these forms are refused, so they name them.
        return "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )

    script = code_only(Path("packaging/sign-macos.sh").read_text())
    workflow = code_only(WORKFLOW.read_text())
    for forbidden in ("--password", "--apple-id", "NOTARY_PASSWORD"):
        assert forbidden not in script
        assert forbidden not in workflow
    # The two permitted forms both keep the secret out of argv: the keychain,
    # or a .p8 file whose path is not itself a secret.
    assert "--keychain-profile" in script
    assert "--key-id" in script


def test_frozen_smoke_test_cannot_touch_real_user_data():
    smoke = Path("packaging/smoke_frozen_macos.py").read_text()
    # HOME is the load-bearing override: config.app_data_dir() and paths.py both
    # fall back to expanduser("~").
    assert "HOME=str(home)" in smoke
    assert 'WATTRACKER_DATA_DIR=str(data)' in smoke
    assert 'WATTRACKER_DB=str(data / "wattracker.db")' in smoke
    # Inherited WATTRACKER_* variables are stripped, never merged.
    assert 'if not k.startswith("WATTRACKER_")' in smoke
    # A kernel-assigned port, so a wattracker already running on the default
    # port is never disturbed - WATTRACKER_PORT is never left to its default.
    assert "free_loopback_port()" in smoke
    assert "WATTRACKER_PORT=str(port)" in smoke
    assert "the smoke test modified the real wattracker database" in smoke


def test_webengine_helper_is_signed_before_its_framework():
    import plistlib

    script = Path("packaging/sign-macos.sh").read_text()
    assert "-depth -type d" in script
    assert "-name 'QtWebEngineProcess.app' -o -name '*.framework'" in script
    assert '--entitlements "$here/webengine-entitlements.plist" "$nested"' in script
    entitlements = plistlib.loads(Path("packaging/webengine-entitlements.plist").read_bytes())
    assert entitlements == {"com.apple.security.cs.allow-jit": True}


# --- sign-macos.sh run against fake codesign/security/xcrun --------------------
#
# Nothing here touches a real keychain or identity: the fakes shadow the real
# tools on PATH and only log their argv.

_DEV_ID_SHA = "A" * 40
_APPLE_DEV_SHA = "B" * 40
_DEV_ID_LINE = f'  1) {_DEV_ID_SHA} "Developer ID Application: Rider (TEAM000001)"'
_APPLE_DEV_LINE = f'  2) {_APPLE_DEV_SHA} "Apple Development: Rider (TEAM000002)"'


def _run_sign_script(tmp_path, identities, extra_env=None, target=None):
    if not Path("/bin/bash").exists():
        pytest.skip("needs /bin/bash")
    fakes = tmp_path / "fakebin"
    fakes.mkdir()
    log = tmp_path / "calls.log"
    (fakes / "codesign").write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            echo "codesign $*" >> "{log}"
            if [ "$1" = "--display" ]; then
                # The flags line comes first and a lot follows it: a reader that
                # stops at the first match (grep -q) makes this writer take
                # SIGPIPE, which is exactly the false failure being guarded.
                echo "CodeDirectory v=20500 size=1 flags=0x10000(runtime) hashes=1" >&2
                for i in $(seq 1 20000); do echo "Authority=filler line $i" >&2; done
            fi
            exit 0
            """
        )
    )
    (fakes / "security").write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            echo "security $*" >> "{log}"
            cat "{tmp_path / 'identities.txt'}"
            """
        )
    )
    (fakes / "xcrun").write_text(f'#!/bin/bash\necho "xcrun $*" >> "{log}"\n')
    (fakes / "spctl").write_text(f'#!/bin/bash\necho "spctl $*" >> "{log}"\n')
    for tool in fakes.iterdir():
        tool.chmod(0o755)
    (tmp_path / "identities.txt").write_text(
        "\n".join(identities + [f"     {len(identities)} valid identities found"]) + "\n"
    )
    app = tmp_path / "wattracker.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "lib.dylib").write_text("")
    if target is None:
        target = app
    else:
        target = tmp_path / target
        target.write_text("")
    env = {"PATH": f"{fakes}:/usr/bin:/bin", "HOME": str(tmp_path)}
    env.update(extra_env or {})
    result = subprocess.run(
        ["/bin/bash", "packaging/sign-macos.sh", str(target)],
        env=env, text=True, capture_output=True, check=False, timeout=120,
    )
    calls = log.read_text() if log.exists() else ""
    return result, calls


def test_local_build_prefers_developer_id_and_signs_by_hash(tmp_path):
    result, calls = _run_sign_script(tmp_path, [_APPLE_DEV_LINE, _DEV_ID_LINE])
    assert result.returncode == 0, result.stderr
    assert f"--sign {_DEV_ID_SHA}" in calls
    assert f"--sign {_APPLE_DEV_SHA}" not in calls
    assert "--sign -" not in calls
    # The runtime assertion survived a large --display output (no SIGPIPE).
    assert "hardened runtime was not applied" not in result.stderr


def test_local_apple_development_identity_is_used_and_never_notarized(tmp_path):
    result, calls = _run_sign_script(
        tmp_path,
        [_APPLE_DEV_LINE],
        {"WATTRACKER_MACOS_NOTARY_PROFILE": "would-be-rejected"},
    )
    assert result.returncode == 0, result.stderr
    assert f"--sign {_APPLE_DEV_SHA} --options runtime" in calls
    assert "xcrun" not in calls
    assert "not notarized" in result.stderr


@pytest.mark.parametrize(
    "env",
    [
        {"CI": "true"},
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": "-"},
    ],
    ids=["ci", "explicit-adhoc"],
)
def test_ci_and_explicit_dash_stay_ad_hoc_despite_local_identities(tmp_path, env):
    result, calls = _run_sign_script(tmp_path, [_DEV_ID_LINE, _APPLE_DEV_LINE], env)
    assert result.returncode == 0, result.stderr
    assert "--sign -" in calls
    assert _DEV_ID_SHA not in calls and _APPLE_DEV_SHA not in calls
    if "CI" in env:
        assert "security" not in calls


def test_empty_ci_variable_still_disables_local_identity_auto_pick(tmp_path):
    # CI set but empty is still CI. `${CI:-}` read it as unset and let a runner
    # sign with whatever identity its keychain held.
    result, calls = _run_sign_script(tmp_path, [_DEV_ID_LINE, _APPLE_DEV_LINE], {"CI": ""})
    assert result.returncode == 0, result.stderr
    assert "--sign -" in calls
    assert "security" not in calls
    assert _DEV_ID_SHA not in calls and _APPLE_DEV_SHA not in calls


def test_empty_signing_identity_is_ad_hoc_and_never_auto_picks(tmp_path):
    # Set but empty names no identity. `${VAR:-}` read it as unset and handed a
    # local build whichever personal certificate the keychain held (#530 review).
    result, calls = _run_sign_script(
        tmp_path,
        [_DEV_ID_LINE, _APPLE_DEV_LINE],
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": ""},
    )
    assert result.returncode == 0, result.stderr
    assert "security" not in calls
    assert "--sign -" in calls
    assert _DEV_ID_SHA not in calls and _APPLE_DEV_SHA not in calls
    assert "Using local signing identity" not in result.stdout
    assert "Ad-hoc signed and verified" in result.stdout


_NOTARY_PREFIX = "WATTRACKER_MACOS_NOTARY_"
# Written out by hand, independently of the scan below, so the two can disagree.
# KEY_B64 is here because a hand-kept list in sign-macos.sh once left it out
# (#530 review).
_KNOWN_NOTARY_VARS = frozenset({
    "WATTRACKER_MACOS_NOTARY_PROFILE",
    "WATTRACKER_MACOS_NOTARY_KEY_PATH",
    "WATTRACKER_MACOS_NOTARY_KEY_ID",
    "WATTRACKER_MACOS_NOTARY_ISSUER",
    "WATTRACKER_MACOS_NOTARY_KEY_B64",
})


def _notary_vars_in_sources() -> set[str]:
    # Every notary variable the signing scripts and workflows actually name.
    # Nothing is seeded or discarded: this is only what the files say.
    sources = [Path("packaging/sign-macos.sh"), Path("packaging/sign-macos-release.sh")]
    sources += sorted(Path(".github/workflows").glob("*.yml"))
    names = set()
    for source in sources:
        names.update(re.findall(rf"{_NOTARY_PREFIX}[A-Z0-9_]+", source.read_text(encoding="utf-8")))
    return names


def _notary_vars_to_refuse() -> list[str]:
    # The scanned names, plus one that does not exist yet: the guard is meant to
    # key on the prefix, so a variable added tomorrow is covered without anyone
    # editing a list in sign-macos.sh.
    return sorted(_notary_vars_in_sources() | {f"{_NOTARY_PREFIX}NOT_YET_INVENTED"})


def test_notary_variable_inventory_matches_the_scripts_and_workflows():
    # Equality, both ways. A credential the repo starts using without it being
    # listed here, one it stops naming, or a scan that silently finds nothing
    # all fail - and the refusal test below is parametrized from the scan, so
    # this is what proves it covers every real credential. The forbidden
    # NOTARY_PASSWORD form showing up in a script or workflow fails here too.
    assert _notary_vars_in_sources() == _KNOWN_NOTARY_VARS


@pytest.mark.parametrize("notary_var", _notary_vars_to_refuse())
@pytest.mark.parametrize(
    "identity_env",
    [
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": "-"},
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": ""},
        {"CI": "true"},
    ],
    ids=["explicit-adhoc", "explicit-empty", "ci-no-identity"],
)
def test_ad_hoc_is_refused_when_notary_credentials_are_set(tmp_path, notary_var, identity_env):
    # Notary credentials mean a release. `-` (or no identity at all) there
    # would emit an un-notarizable ad-hoc build under a signed artifact's name.
    result, calls = _run_sign_script(
        tmp_path, [_DEV_ID_LINE], {**identity_env, notary_var: "set"}
    )
    assert result.returncode != 0
    assert "refusing to sign ad-hoc while notary credentials are set" in result.stderr
    assert "codesign" not in calls
    assert "xcrun" not in calls


def test_empty_notary_variable_does_not_count_as_a_credential(tmp_path):
    result, calls = _run_sign_script(
        tmp_path,
        [],
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": "-", "WATTRACKER_MACOS_NOTARY_KEY_B64": ""},
    )
    assert result.returncode == 0, result.stderr
    assert "--sign -" in calls


@pytest.mark.parametrize(
    "partial",
    [
        {"WATTRACKER_MACOS_NOTARY_KEY_B64": "ZmFrZQ=="},
        {"WATTRACKER_MACOS_NOTARY_KEY_ID": "KEYID00001",
         "WATTRACKER_MACOS_NOTARY_ISSUER": "00000000-0000-0000-0000-000000000000"},
        {"WATTRACKER_MACOS_NOTARY_KEY_PATH": "/nonexistent/notary.p8"},
    ],
    ids=["key-b64-only", "no-key-path", "key-path-only"],
)
def test_developer_id_with_incomplete_notary_credentials_fails_closed(tmp_path, partial):
    # Asked to notarize, given no usable form: this used to print a NOTE and
    # exit 0 with an un-notarized artifact.
    result, calls = _run_sign_script(
        tmp_path,
        [],
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": "Developer ID Application: Rider (TEAM000001)",
         **partial},
    )
    assert result.returncode != 0
    assert "incomplete notary credentials" in result.stderr
    assert "notarytool" not in calls


def test_developer_id_dmg_is_notarized_stapled_and_assessed_as_a_disk_image(tmp_path):
    result, calls = _run_sign_script(
        tmp_path,
        [],
        {"WATTRACKER_MACOS_SIGNING_IDENTITY": "Developer ID Application: Rider (TEAM000001)",
         "WATTRACKER_MACOS_NOTARY_PROFILE": "release-profile"},
        target="wattracker.dmg",
    )
    assert result.returncode == 0, result.stderr
    dmg = tmp_path / "wattracker.dmg"
    assert "--options runtime" not in calls
    assert f"xcrun notarytool submit {dmg} --keychain-profile release-profile --wait" in calls
    assert f"xcrun stapler staple {dmg}" in calls
    assert f"xcrun stapler validate {dmg}" in calls
    # Without the primary-signature context spctl rejects every DMG.
    assert (
        f"spctl --assess --type open --context context:primary-signature --verbose=2 {dmg}"
        in calls
    )


# --- the release workflow's signing steps, run with stubbed tools -------------

_BUNDLE_SIGNING_STEP = "Sign, notarize and staple the bundle"
_DMG_SIGNING_STEP = "Sign, notarize and staple the DMG"
_RELEASE_SIGNING_STEPS = (_BUNDLE_SIGNING_STEP, _DMG_SIGNING_STEP)
# What a run of each signing step looks like in the job: the DMG is staged by
# a step before it and checksummed by one after it, neither of which may see a
# signing secret.
_RELEASE_STEP_SEQUENCES = {
    _BUNDLE_SIGNING_STEP: (_BUNDLE_SIGNING_STEP,),
    _DMG_SIGNING_STEP: (
        "Stage the DMG from the verified signed bundle",
        _DMG_SIGNING_STEP,
        "Checksum the signed DMG",
    ),
}
_FAKE_KEY = b"-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n"
_FAKE_IDENTITY = "Developer ID Application: Rider (TEAM000001)"


def _workflow_steps() -> list[dict]:
    import yaml

    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["build-test-sign"]["steps"]


def _workflow_step(name: str) -> dict:
    matches = [step for step in _workflow_steps() if step.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def test_signing_identity_and_notary_secrets_reach_only_the_signing_steps():
    # The notary key and the identity are in the env of exactly the two signing
    # steps, and each of those runs sign-macos-release.sh and nothing else: no
    # ditto, hdiutil or shasum shares an environment with the .p8 (#530 review).
    sensitive = re.compile(
        r"(secrets\.WATTRACKER_MACOS_NOTARY_|vars\.WATTRACKER_MACOS_SIGNING_IDENTITY)"
    )
    holders = [
        step["name"]
        for step in _workflow_steps()
        if any(sensitive.search(str(value)) for value in (step.get("env") or {}).values())
        or sensitive.search(str(step.get("run", "")))
        or sensitive.search(str(step.get("with", "")))
    ]
    assert holders == list(_RELEASE_SIGNING_STEPS)
    for name in _RELEASE_SIGNING_STEPS:
        commands = [
            line.strip()
            for line in _workflow_step(name)["run"].splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert commands[0] == "set -euo pipefail"
        assert len(commands) == 2, commands
        assert commands[1].startswith("packaging/sign-macos-release.sh ")


def _fake_actions_context() -> dict[str, str]:
    import base64

    return {
        "vars.WATTRACKER_MACOS_SIGNING_IDENTITY": _FAKE_IDENTITY,
        "secrets.WATTRACKER_MACOS_NOTARY_KEY_B64": base64.b64encode(_FAKE_KEY).decode(),
        "secrets.WATTRACKER_MACOS_NOTARY_KEY_ID": "KEYID00001",
        "secrets.WATTRACKER_MACOS_NOTARY_ISSUER": "00000000-0000-0000-0000-000000000000",
    }


def _resolve_step_env(step: dict, context: dict[str, str]) -> dict[str, str]:
    # Expand `${{ vars.X }}` / `${{ secrets.X }}` the way Actions would, from
    # fake values. An unknown expression resolves to "" - as an unset secret does.
    env = {}
    for key, value in (step.get("env") or {}).items():
        match = re.fullmatch(r"\$\{\{\s*([a-z]+\.[A-Z0-9_]+)\s*\}\}", str(value))
        env[key] = context.get(match.group(1), "") if match else str(value)
    return env


def test_both_release_signing_steps_get_the_same_identity_and_notary_environment():
    envs = [_workflow_step(name).get("env") for name in _RELEASE_SIGNING_STEPS]
    assert envs[0] == envs[1]
    assert envs[0] == {
        "WATTRACKER_MACOS_SIGNING_IDENTITY": "${{ vars.WATTRACKER_MACOS_SIGNING_IDENTITY }}",
        "WATTRACKER_MACOS_NOTARY_KEY_B64": "${{ secrets.WATTRACKER_MACOS_NOTARY_KEY_B64 }}",
        "WATTRACKER_MACOS_NOTARY_KEY_ID": "${{ secrets.WATTRACKER_MACOS_NOTARY_KEY_ID }}",
        "WATTRACKER_MACOS_NOTARY_ISSUER": "${{ secrets.WATTRACKER_MACOS_NOTARY_ISSUER }}",
    }
    for name in _RELEASE_SIGNING_STEPS:
        run = _workflow_step(name)["run"]
        assert "packaging/sign-macos-release.sh " in run
        assert "packaging/sign-macos.sh" not in run


def _run_release_step(tmp_path, step_name, *, codesign_display, staple_ok=True,
                      override_env=None):
    """Run a signing step, with the steps around it, against stubbed tools.

    Each step's own `run:` script runs with only its own `env:` block (plus
    what earlier steps wrote to $GITHUB_ENV), and the sequence stops at the
    first failing step, as Actions does. `override_env` applies to the signing
    step alone. The real sign-macos-release.sh runs; sign-macos.sh beneath it
    is a stub that records the environment it was given. codesign and xcrun
    are fakes whose output stands in for a Developer ID, ad-hoc or unsigned
    result. Nothing is signed and no keychain is touched.
    """
    if not Path("/bin/bash").exists():
        pytest.skip("needs /bin/bash")
    work = tmp_path / "work"
    (work / "packaging").mkdir(parents=True)
    (work / "dist" / "wattracker.app" / "Contents").mkdir(parents=True)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    shutil.copy2("packaging/sign-macos-release.sh", work / "packaging")
    seen = tmp_path / "sign-macos.seen"
    stub = work / "packaging" / "sign-macos.sh"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            set -eu
            {{
              echo "args=$*"
              echo "identity=${{WATTRACKER_MACOS_SIGNING_IDENTITY-<unset>}}"
              echo "key_path=${{WATTRACKER_MACOS_NOTARY_KEY_PATH-<unset>}}"
              echo "key_id=${{WATTRACKER_MACOS_NOTARY_KEY_ID-<unset>}}"
              echo "issuer=${{WATTRACKER_MACOS_NOTARY_ISSUER-<unset>}}"
              echo "key_b64=${{WATTRACKER_MACOS_NOTARY_KEY_B64-<unset>}}"
              if [ -n "${{WATTRACKER_MACOS_NOTARY_KEY_PATH:-}}" ]; then
                echo "key_mode=$(ls -l "$WATTRACKER_MACOS_NOTARY_KEY_PATH" | cut -c1-10)"
                echo "key_dir_mode=$(ls -ld "$(dirname "$WATTRACKER_MACOS_NOTARY_KEY_PATH")" | cut -c1-10)"
                echo "key_body=$(base64 < "$WATTRACKER_MACOS_NOTARY_KEY_PATH" | tr -d '\\n')"
              fi
            }} > "{seen}"
            """
        )
    )
    fakes = tmp_path / "fakebin"
    fakes.mkdir()
    display_file = tmp_path / "display.txt"
    display_file.write_text(codesign_display or "")
    (fakes / "codesign").write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            if [ ! -s "{display_file}" ]; then
                echo "$2: code object is not signed at all" >&2
                exit 1
            fi
            cat "{display_file}" >&2
            """
        )
    )
    (fakes / "xcrun").write_text(
        f"#!/bin/bash\n{'exit 0' if staple_ok else 'echo \"does not have a ticket stapled\" >&2; exit 65'}\n"
    )
    (fakes / "hdiutil").write_text('#!/bin/bash\nfor last; do :; done\ntouch "$last"\n')
    (fakes / "ditto").write_text('#!/bin/bash\nmkdir -p "$2"\n')
    for tool in (*fakes.iterdir(), stub):
        tool.chmod(0o755)
    github_env = tmp_path / "github_env"
    github_env.write_text("")
    exported: dict[str, str] = {}
    results = {}
    for name in _RELEASE_STEP_SEQUENCES[step_name]:
        step = _workflow_step(name)
        env = {
            "PATH": f"{fakes}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "CI": "true",
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_ENV": str(github_env),
            **exported,
        }
        env.update(_resolve_step_env(step, _fake_actions_context()))
        if name == step_name:
            for key, value in (override_env or {}).items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        result = results[name] = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=work, env=env, text=True, capture_output=True, check=False, timeout=120,
        )
        for line in github_env.read_text().splitlines():
            assert "<<" not in line  # no multiline values in this workflow
            key, _, value = line.partition("=")
            exported[key] = value
        if result.returncode != 0:
            break
    # The signing step's own output is what the tests read; a step before it
    # that failed is reported instead, so that failure is not hidden.
    result = results.get(step_name, result)
    recorded = {}
    if seen.exists():
        for line in seen.read_text().splitlines():
            key, _, value = line.partition("=")
            recorded[key] = value
    return result, recorded, work, runner_temp


_DEVELOPER_ID_DISPLAY = textwrap.dedent(
    f"""\
    Executable=/x
    Identifier=wattracker
    Format=disk image
    CodeDirectory v=20100 size=1 flags=0x0(none) hashes=1+1 location=embedded
    Signature size=9000
    Authority={_FAKE_IDENTITY}
    Authority=Developer ID Certification Authority
    Authority=Apple Root CA
    Timestamp=1 Jan 2027 at 00:00:00
    TeamIdentifier=TEAM000001
    """
)
_ADHOC_DISPLAY = textwrap.dedent(
    """\
    Executable=/x
    Identifier=wattracker
    Format=disk image
    CodeDirectory v=20100 size=1 flags=0x2(adhoc) hashes=1+1 location=embedded
    Signature=adhoc
    TeamIdentifier=not set
    """
)
_APPLE_DEVELOPMENT_DISPLAY = _DEVELOPER_ID_DISPLAY.replace(
    _FAKE_IDENTITY, "Apple Development: Rider (TEAM000002)"
)


@pytest.mark.parametrize("step_name", _RELEASE_SIGNING_STEPS)
def test_release_step_signs_with_developer_id_and_notary_key(tmp_path, step_name):
    import base64

    result, seen, work, runner_temp = _run_release_step(
        tmp_path, step_name, codesign_display=_DEVELOPER_ID_DISPLAY
    )
    assert result.returncode == 0, result.stderr
    # The step's own env block, as Actions would expand it, reached signing.
    assert seen["identity"] == _FAKE_IDENTITY
    assert seen["key_id"] == "KEYID00001"
    assert seen["issuer"] == "00000000-0000-0000-0000-000000000000"
    assert seen["key_body"] == base64.b64encode(_FAKE_KEY).decode()
    assert seen["key_mode"] == "-rw-------"
    assert seen["key_dir_mode"] == "drwx------"
    assert Path(seen["key_path"]).is_relative_to(runner_temp)
    # The encoded secret is not handed on, and the decoded key is gone.
    assert seen["key_b64"] == "<unset>"
    assert not Path(seen["key_path"]).exists()
    assert list(runner_temp.iterdir()) == []
    assert "Release check passed (Developer ID, notarized, stapled)" in result.stdout
    if step_name == _DMG_SIGNING_STEP:
        assert seen["args"].startswith("release/wattracker-macos-")
        assert seen["args"].endswith("-signed.dmg")
        dmg = work / seen["args"]
        checksums = list((work / "release").glob("*.dmg.sha256"))
        assert checksums == [dmg.with_name(dmg.name + ".sha256")]
        digest = hashlib.sha256(dmg.read_bytes()).hexdigest()
        assert checksums[0].read_text() == f"{digest}  {dmg.name}\n"
    else:
        assert seen["args"] == "dist/wattracker.app"


@pytest.mark.parametrize("step_name", _RELEASE_SIGNING_STEPS)
@pytest.mark.parametrize(
    ("display", "staple_ok", "message"),
    [
        (_ADHOC_DISPLAY, True, "is signed ad hoc"),
        (_APPLE_DEVELOPMENT_DISPLAY, True, "is not signed by a Developer ID Application identity"),
        ("", True, "is not signed"),
        (_DEVELOPER_ID_DISPLAY, False, "has no valid stapled notarization ticket"),
    ],
    ids=["adhoc", "apple-development", "unsigned", "not-stapled"],
)
def test_release_step_fails_closed_on_a_non_release_signature(
    tmp_path, step_name, display, staple_ok, message
):
    # Whatever sign-macos.sh did, an artifact that is not Developer ID signed
    # and stapled must stop the step before a checksum (and so an upload) exists.
    result, _, work, runner_temp = _run_release_step(
        tmp_path, step_name, codesign_display=display, staple_ok=staple_ok
    )
    assert result.returncode != 0
    assert message in result.stderr
    assert not list(work.glob("release/*.sha256"))
    assert list(runner_temp.iterdir()) == []


@pytest.mark.parametrize("step_name", _RELEASE_SIGNING_STEPS)
@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"WATTRACKER_MACOS_SIGNING_IDENTITY": "-"}, "a signed release needs a Developer ID identity"),
        ({"WATTRACKER_MACOS_SIGNING_IDENTITY": None}, "Protected signing identity is required"),
        ({"WATTRACKER_MACOS_NOTARY_KEY_B64": ""}, "an un-notarized release is not shippable"),
        ({"WATTRACKER_MACOS_NOTARY_KEY_ID": None}, "an un-notarized release is not shippable"),
        ({"WATTRACKER_MACOS_NOTARY_ISSUER": ""}, "an un-notarized release is not shippable"),
    ],
    ids=["adhoc-identity", "no-identity", "no-key", "no-key-id", "no-issuer"],
)
def test_release_step_refuses_before_signing(tmp_path, step_name, override, message):
    result, seen, _, runner_temp = _run_release_step(
        tmp_path, step_name, codesign_display=_DEVELOPER_ID_DISPLAY, override_env=override
    )
    assert result.returncode != 0
    assert message in result.stderr
    assert seen == {}  # sign-macos.sh never ran
    assert list(runner_temp.iterdir()) == []


def test_no_local_identity_falls_back_to_ad_hoc(tmp_path):
    result, calls = _run_sign_script(tmp_path, [])
    assert result.returncode == 0, result.stderr
    assert "--sign -" in calls
    assert "Ad-hoc signed and verified" in result.stdout


def test_hardened_runtime_check_is_not_a_pipe_into_grep_q():
    script = Path("packaging/sign-macos.sh").read_text()
    assert "| grep -q" not in script
    assert 'display="$(codesign --display --verbose=2 "$target" 2>&1)"' in script


def test_macos_preview_build_forces_ad_hoc():
    workflow = Path(".github/workflows/windows.yml").read_text()
    job = workflow.split("  macos-preview:", 1)[1].split("\n  publish-preview:", 1)[0]
    assert 'WATTRACKER_MACOS_SIGNING_IDENTITY: "-"' in job
