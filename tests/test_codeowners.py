"""The release-sensitive paths stay owned by the repository owner.

`.github/CODEOWNERS` is one half of the merge-time gate that replaced the
manual approval on the `ios-code-signing` environment; the other half is a
branch ruleset requiring code-owner review on `main`. If a path drops out of
CODEOWNERS - a typo, a reordering, a broader ownerless pattern added below it
- GitHub silently stops asking for owner review and the gate is open.

This test is a tripwire for that kind of accident, not the control. The
control is the ruleset plus the file as it stands on `main`. The matcher below
implements only the subset of CODEOWNERS syntax the file uses (a leading `/`
anchor, a trailing `/` for a directory, `*` within the final path segment, and
`**` as a whole segment before the final one, matching zero or more
directories) and rejects anything else, so a new kind of pattern forces this
test to be extended rather than misread.

Within that subset it follows GitHub's gitignore-style semantics: a pattern
without a trailing `/` matches a file *or a directory* at that path, and a
matched directory covers everything beneath it. So `/ios` owns (or, with no
owner, disowns) the whole `ios/` tree, exactly like `/ios/`; the trailing `/`
only stops the pattern from matching a plain file named `ios`.
"""

from fnmatch import fnmatchcase
from pathlib import Path
import re

import pytest


ROOT = Path(__file__).parents[1]
CODEOWNERS = ROOT / ".github" / "CODEOWNERS"
OWNER = "@poopaskoopa"

OWNED = [
    ".github/CODEOWNERS",
    ".github/workflows/ios-release.yml",
    ".github/workflows/cloud.yml",
    ".github/workflows/new-workflow.yml",
    ".github/certs/AppleWWDRCAG3.cer",
    ".github/pull_request_template.md",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    "ios/WatTracker/WatTracker.xcodeproj/project.pbxproj",
    "ios/WatTracker/Config/Release.xcconfig",
    "ios/README.md",
    "scripts/ios_release_secrets.py",
    "scripts/ios_distribution_cert.py",
    "scripts/deploy_cloud.py",
    "scripts/hooks/pre-push",
    "Dockerfile",
    "Dockerfile.cloud",
    "AGENTS.md",
    # The desktop release path (#575): the signing scripts run beside the
    # certificate, the rest decides what is built and handed to them.
    "packaging/sign-macos-release.sh",
    "packaging/sign-macos.sh",
    "packaging/sign-windows.ps1",
    "packaging/macos-entitlements.plist",
    "packaging/wattracker.spec",
    "packaging/smoke_frozen_macos.py",
    "packaging/new/helper.sh",
    "pyproject.toml",
    # The Android build graph, run by the android-code-signing release job
    # (#507) with the upload keystore and the Play service account in reach.
    "android/build.gradle.kts",
    "android/settings.gradle.kts",
    "android/app/build.gradle.kts",
    # Groovy scripts win over Kotlin ones in the same directory, so adding one
    # beside an owned .kts file must not slip past.
    "android/build.gradle",
    "android/settings.gradle",
    "android/app/build.gradle",
    "android/gradle.properties",
    "android/app/gradle.properties",
    "android/gradle/libs.versions.toml",
    "android/gradle/gradle-daemon-jvm.properties",
    "android/gradle/wrapper/gradle-wrapper.jar",
    "android/gradle/wrapper/gradle-wrapper.properties",
    "android/gradlew",
    "android/gradlew.bat",
    # Built and run implicitly, with no reference from an owned file.
    "android/buildSrc/build.gradle.kts",
    "android/buildSrc/src/main/kotlin/ReleaseSigning.kt",
    "android/.gradle/configuration-cache/entry.bin",
    # A module or included build added later.
    "android/feature/sync/build.gradle.kts",
    "android/build-logic/convention/build.gradle.kts",
    "android/build-logic/convention/src/main/kotlin/android.gradle.kts",
    # The conventional included build: its plugin source runs in the build.
    "android/build-logic/src/main/kotlin/Conv.kt",
    "android/build-logic/convention/src/main/kotlin/AndroidConventionPlugin.kt",
]

# Ordinary contributions must not be routed through owner review.
UNOWNED = [
    # Android app source and docs stay free of owner review (#478): the
    # release job compiles source but never executes it.
    "android/app/src/main/java/com/wattracker/android/WatTrackerApplication.kt",
    "android/app/src/main/AndroidManifest.xml",
    "android/app/src/test/java/com/wattracker/android/SomeTest.kt",
    "android/app/schemas/com.wattracker.android.cache.WatTrackerDatabase/1.json",
    "android/plan.md",
    "android/README.md",
    "android/AGENTS.md",
    "android/.gitignore",
    "wattracker/server.py",
    "tests/test_codeowners.py",
    "tests/vectors/pairing_code_v1.json",
    "docs/mobile-parity.md",
    "README.md",
    "docker-compose.yml",
]


def _rules(text=None):
    if text is None:
        text = CODEOWNERS.read_text(encoding="utf-8")
    rules = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern, *owners = line.split()
        assert re.fullmatch(r"/[A-Za-z0-9._*/-]+", pattern), (
            f"line {lineno}: {pattern!r} uses syntax this test does not model"
        )
        assert "//" not in pattern and pattern.strip("/"), (
            f"line {lineno}: {pattern!r} has an empty path segment"
        )
        *dirs, last = pattern.strip("/").split("/")
        assert "**" not in last and all(d == "**" or "*" not in d for d in dirs), (
            f"line {lineno}: {pattern!r} - only a final-segment `*` and a"
            " whole non-final `**` segment are modelled"
        )
        for owner in owners:
            assert re.fullmatch(r"@[A-Za-z0-9-]+(/[A-Za-z0-9._-]+)?", owner), (
                f"line {lineno}: {owner!r} is not a user or team handle"
            )
        rules.append((pattern, owners))
    return rules


def _matches(pattern, path):
    """Whether an anchored CODEOWNERS pattern covers the file at `path`.

    gitignore semantics: the pattern's segments must match a leading run of the
    path's segments, with a `**` segment standing for zero or more of them. If
    they match the whole path, the pattern names the file itself; if they match
    a proper prefix, the pattern names a directory the file sits in, which
    covers it. A trailing `/` restricts the pattern to directories, so it never
    names the file itself.
    """
    lengths = _prefix_lengths(pattern.strip("/").split("/"), path.split("/"))
    if pattern.endswith("/"):
        return any(n < len(path.split("/")) for n in lengths)
    return bool(lengths)


def _prefix_lengths(segments, parts):
    """The lengths of the leading runs of `parts` that `segments` match."""
    if not segments:
        return {0}
    head, rest = segments[0], segments[1:]
    if head == "**":
        return {
            skipped + n
            for skipped in range(len(parts) + 1)
            for n in _prefix_lengths(rest, parts[skipped:])
        }
    if parts and fnmatchcase(parts[0], head):
        return {1 + n for n in _prefix_lengths(rest, parts[1:])}
    return set()


def _owners(path, rules=None):
    owners = []
    for pattern, rule_owners in _rules() if rules is None else rules:
        if _matches(pattern, path):
            owners = rule_owners  # last match wins
    return owners


def test_codeowners_lives_where_github_looks_first():
    assert CODEOWNERS.is_file()
    assert not (ROOT / "CODEOWNERS").exists()
    assert not (ROOT / "docs" / "CODEOWNERS").exists()


@pytest.mark.parametrize("path", OWNED)
def test_release_sensitive_path_is_owned(path):
    assert _owners(path) == [OWNER]


@pytest.mark.parametrize("path", UNOWNED)
def test_ordinary_path_needs_no_owner_review(path):
    assert _owners(path) == []


def test_every_android_build_file_is_owned():
    android = ROOT / "android"
    build_files = [
        path
        for path in android.rglob("*")
        if path.is_file()
        and (
            path.name.endswith((".gradle", ".gradle.kts"))
            or path.name in {"gradle.properties", "gradlew", "gradlew.bat"}
            or path.relative_to(android).parts[0] == "gradle"
        )
    ]
    assert any(path.name == "settings.gradle.kts" for path in build_files)
    for path in build_files:
        assert _owners(path.relative_to(ROOT).as_posix()) == [OWNER], path


@pytest.mark.parametrize(
    "path",
    [
        "android/build.gradle.kts",
        "android/settings.gradle.kts",
        "android/build.gradle",
        "android/settings.gradle",
        "android/gradle.properties",
        "android/.gradle/configuration-cache/entry.bin",
    ],
)
def test_root_android_build_file_is_owned_without_double_star(path):
    # Ownership of the root build files must not rest on `**/` matching zero
    # directories in GitHub's matcher, so it holds with every `**` line removed.
    rules = [rule for rule in _rules() if "**" not in rule[0]]
    assert _owners(path, rules) == [OWNER]


def test_android_app_source_stays_unowned():
    # #478: an Android change that touches only app source is not held up.
    sources = [p for p in (ROOT / "android" / "app" / "src").rglob("*") if p.is_file()]
    assert sources
    for path in sources:
        assert _owners(path.relative_to(ROOT).as_posix()) == [], path


def test_every_workflow_is_owned():
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows
    for path in workflows:
        assert _owners(path.relative_to(ROOT).as_posix()) == [OWNER], path


@pytest.mark.parametrize(
    "pattern, path, expected",
    [
        # No trailing slash: the path itself, and everything beneath it when
        # it is a directory.
        ("/ios", "ios", True),
        ("/ios", "ios/README.md", True),
        ("/ios", "ios/WatTracker/Config/Release.xcconfig", True),
        ("/.github", ".github/CODEOWNERS", True),
        ("/.github", ".github/workflows/ios-release.yml", True),
        ("/ios", "iosapp/README.md", False),
        ("/ios", "ios.md", False),
        ("/ios", "android/ios/README.md", False),
        ("/ios", "README.md", False),
        # Trailing slash: descendants only, never a file of that name.
        ("/ios/", "ios/README.md", True),
        ("/ios/", "ios/WatTracker/Config/Release.xcconfig", True),
        ("/ios/", "ios", False),
        ("/ios/", "iosapp/README.md", False),
        # A file-shaped pattern is still exact for files, and anchored.
        ("/AGENTS.md", "AGENTS.md", True),
        ("/AGENTS.md", "android/AGENTS.md", False),
        ("/AGENTS.md", "AGENTS.md.bak", False),
        ("/docs/CODEOWNERS", "docs/CODEOWNERS", True),
        ("/docs/CODEOWNERS", "docs/mobile-parity.md", False),
        # `*` stays within one segment.
        ("/Dockerfile*", "Dockerfile", True),
        ("/Dockerfile*", "Dockerfile.cloud", True),
        ("/Dockerfile*", "docker-compose.yml", False),
        ("/Dockerfile*", "scripts/Dockerfile", False),
        # A deeper directory pattern covers its own subtree only.
        ("/.github/workflows", ".github/workflows/cloud.yml", True),
        ("/.github/workflows", ".github/CODEOWNERS", False),
        # `**` stands for zero or more whole directories, still anchored.
        ("/android/**/*.gradle.kts", "android/build.gradle.kts", True),
        ("/android/**/*.gradle.kts", "android/app/build.gradle.kts", True),
        ("/android/**/*.gradle.kts", "android/feature/sync/build.gradle.kts", True),
        ("/android/**/*.gradle.kts", "android/app/src/main/java/Main.kt", False),
        ("/android/**/*.gradle.kts", "build.gradle.kts", False),
        ("/android/**/*.gradle.kts", "ios/android/build.gradle.kts", False),
        ("/android/**/*.gradle", "android/app/build.gradle.kts", False),
        ("/android/**/*.gradle", "android/app/build.gradle", True),
        ("/android/**/gradle.properties", "android/gradle.properties", True),
        ("/android/**/gradle.properties", "android/app/gradle.properties", True),
        ("/android/**/gradle/", "android/gradle/libs.versions.toml", True),
        ("/android/**/gradle/", "android/gradle", False),
    ],
)
def test_matcher_follows_gitignore_directory_semantics(pattern, path, expected):
    assert _matches(pattern, path) is expected


@pytest.mark.parametrize("pattern", ["/ios", "/ios/", "/.github", "/.github/", "/android", "/android/", "/packaging", "/packaging/"])
def test_appended_ownerless_directory_rule_is_caught(pattern):
    # GitHub resolves the last match, so an ownerless directory rule at the end
    # strips ownership from the whole tree whether or not it ends in `/`.
    text = CODEOWNERS.read_text(encoding="utf-8") + f"\n{pattern}\n"
    rules = _rules(text)
    disowned = [path for path in OWNED if _owners(path, rules) != [OWNER]]
    tree = pattern.strip("/") + "/"
    assert disowned and all(path.startswith(tree) for path in disowned), disowned
    assert all(_owners(path, rules) == [OWNER] for path in OWNED if not path.startswith(tree))


def test_last_match_wins_in_both_directions():
    rules = _rules("/ios @a\n/ios/WatTracker\n")
    assert _owners("ios/README.md", rules) == ["@a"]
    assert _owners("ios/WatTracker/Config/Release.xcconfig", rules) == []
    rules = _rules("/ios\n/ios/WatTracker/ @a\n")
    assert _owners("ios/README.md", rules) == []
    assert _owners("ios/WatTracker/Config/Release.xcconfig", rules) == ["@a"]


@pytest.mark.parametrize(
    "pattern", ["//", "/ios//WatTracker", "ios/", "/*/ios", "/ios/**", "/ios/a**/x", "/ios/**.kts"]
)
def test_unmodelled_pattern_is_rejected(pattern):
    with pytest.raises(AssertionError):
        _rules(f"{pattern} @a\n")
