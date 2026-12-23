"""The four-component pull request check, and the workflow filters it relies on.

See docs/mobile-parity.md. The check itself is scripts/check_android_parity.py;
these tests pin which paths oblige the `Desktop:`/`Cloud:`/`iOS:`/`Android:`
lines, which values satisfy them, and that the workflows carrying it stay wired
the way the doc says. Issue lookups are faked: nothing here uses the network.
"""

import importlib.util
import io
import re
import subprocess
import urllib.error
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
SPEC = importlib.util.spec_from_file_location(
    "check_android_parity", ROOT / "scripts" / "check_android_parity.py"
)
parity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parity)


DESKTOP, CLOUD, IOS, ANDROID = parity.COMPONENTS
SERVER = "wattracker/server.py"


def block(**overrides):
    """A complete, valid description for a desktop change, with overrides."""
    values = {"Desktop": "this PR", "Cloud": "n/a - local only",
              "iOS": "#502", "Android": "posted on #198", **overrides}
    return "".join(f"{name}: {value}\n" for name, value in values.items() if value is not None)


def known(*numbers):
    """A fake lookup; records what it was asked."""
    def exists(number):
        exists.asked.append(number)
        return int(number) in numbers
    exists.asked = []
    return exists


def problems(body, paths=(SERVER,), exists=None, own=None):
    return parity.find_problems(list(paths), body, exists or known(198, 502), own)


@pytest.mark.parametrize("path, expected", [
    ("wattracker/server.py", {DESKTOP}),
    ("wattracker/web/static/app.js", {DESKTOP}),
    ("wattracker/cloudy.py", {DESKTOP}),
    ("wattracker_connector/client.py", {DESKTOP}),
    ("packaging/wattracker.spec", {DESKTOP}),
    ("wattracker/cloud/desktop_sync.py", {DESKTOP}),
    ("wattracker/cloud/snapshot.py", {DESKTOP}),
    ("wattracker/cloud/client.py", {DESKTOP, CLOUD}),
    ("wattracker/cloud/credentials.py", {DESKTOP, CLOUD}),
    ("wattracker/cloud/models.py", {DESKTOP, CLOUD}),
    ("wattracker/cloud/security.py", {DESKTOP, CLOUD}),
    ("wattracker/cloud/api.py", {CLOUD}),
    ("wattracker/cloud/some_new_module.py", {CLOUD}),
    ("infra/azure/main.bicep", {CLOUD}),
    ("Dockerfile.cloud", {CLOUD}),
    ("ios/WatTracker/WatTracker/Screens/CalendarScreen.swift", {IOS}),
    ("ios/WatTracker/WatTracker.xcodeproj/project.pbxproj", {IOS}),
    ("android/app/build.gradle.kts", {ANDROID}),
    ("android/app/src/main/java/com/wattracker/android/X.kt", {ANDROID}),
])
def test_product_paths_map_to_components_and_require_the_block(path, expected):
    assert parity.components_of(path) == expected
    assert parity.product_files(["README.md", path]) == [path]


def test_shared_vectors_require_the_block_but_belong_to_no_component():
    path = "tests/vectors/calendar_grid_v1.json"
    assert parity.product_files([path]) == [path]
    assert parity.components_of(path) == frozenset()


@pytest.mark.parametrize("path", [
    "README.md",
    "AGENTS.md",
    "docs/mobile-parity.md",
    "ios/README.md",
    "android/plan.md",
    "infra/azure/DEPLOY.md",
    "android/.gitignore",
    "tests/test_cloud_api.py",
    "ios/WatTracker/WatTrackerTests/CloudModelsTests.swift",
    "android/app/src/test/java/com/wattracker/android/XTest.kt",
    "android/app/src/androidTest/java/com/wattracker/android/XTest.kt",
    "scripts/ios_release_secrets.py",
    ".github/workflows/ios-release.yml",
])
def test_docs_tests_and_ci_do_not(path):
    assert parity.product_files([path]) == []
    assert parity.check([path], "", known()) is None


def test_every_named_cloud_module_exists():
    # A rename would silently move the file to the Cloud side of the map.
    for path in parity._DESKTOP_CLOUD_MODULES | parity._SHARED_CLOUD_MODULES:
        assert (ROOT / path).is_file(), path


@pytest.mark.parametrize("line", [
    "Android: n/a - server-only refactor",
    "Android: n/a — process/docs only; notes already on #195–#199",
    "android: posted on #198",
    "ANDROID: #196",
    "Android:#419",
    "Summary\n\n- Android: note on #197\n\nMore text",
    "* Android: n/a, Swift test-only change",
    "Intro\r\nAndroid: posted on #198\r\n",
    "Android: n/a ok",
    "```\ncode\n```\nAndroid: posted on #198",
    "<!-- note -->\nAndroid: n/a - docs only",
    "Android: N/A: 変更なし",
    # Prose that looks like an impact line does not spoil the real one.
    "- Android: now shows the prompt\nAndroid: #198",
    "Android: #198\n\n- Android: now shows the prompt",
])
def test_lines_that_pass(line):
    exists = known(195, 196, 197, 198, 199, 419, 502)
    assert problems(block(Android=None) + line, exists=exists) == []


@pytest.mark.parametrize("line", [
    "",
    "Android:",
    "Android: n/a",
    "Android: n/a   ",
    "Android: TODO",
    "Android: see the epic",
    "The Android: n/a line goes here",
    "Android note posted on #198",
    "<!-- Android: n/a <reason>  or  Android: posted on #N -->\nAndroid: ",
    "`Android: posted on #198`",
    "Android: n/a.",
    "Android: n/abc",
    "Android: n/a <reason>",
    "Android: n/a <reason>  ",
    "Android: n/a - <reason>",
    "Android: n/a TODO",
    "Android: n/a -",
    "Android: n/a ---",
    "Android: posted on #<N>",
    "Android: posted on #N",
    "Android: other/repo#198",
    "Text\n```\nAndroid: posted on #198\n```\nAndroid:",
    "Text\n```\nAndroid: posted on #198",
    "Text\n<!-- unclosed\nAndroid: posted on #198",
])
def test_lines_that_fail(line):
    found = problems(block(Android=None) + line)
    assert len(found) == 1 and found[0].startswith("Android: "), found


@pytest.mark.parametrize("component", parity.COMPONENTS)
def test_each_of_the_four_lines_is_required(component):
    assert problems(block()) == []
    found = problems(block(**{component: None}))
    assert found == [f"{component}: no `{component}:` line, or nothing after it"]


def test_all_problems_are_reported_together():
    found = problems("Desktop: TODO\nCloud: this PR\niOS: #999\n")
    assert [p.split(":")[0] for p in found] == list(parity.COMPONENTS)
    assert "must be `this PR`" in found[0]
    assert "changes no Cloud product files" in found[1]
    assert "#999 is not an issue or pull request" in found[2]
    assert "no `Android:` line" in found[3]


@pytest.mark.parametrize("path, component, valid", [
    ("wattracker/cloud/desktop_sync.py", DESKTOP, True),
    ("wattracker/cloud/desktop_sync.py", CLOUD, False),
    ("wattracker/cloud/client.py", DESKTOP, True),
    ("wattracker/cloud/client.py", CLOUD, True),
    ("wattracker/cloud/api.py", CLOUD, True),
    ("wattracker/cloud/api.py", DESKTOP, False),
    ("ios/WatTracker/WatTracker/A.swift", IOS, True),
    ("ios/WatTracker/WatTracker/A.swift", ANDROID, False),
    ("ios/README.md", IOS, False),
    ("tests/vectors/pairing_code_v1.json", IOS, False),
])
def test_this_pr_must_match_the_diff(path, component, valid):
    values = {name: "n/a - not affected" for name in parity.COMPONENTS}
    for spelling in ("this PR", "This pr.", "this PR (the client half)"):
        found = problems(block(**{**values, component: spelling}), paths=[path])
        assert (found == []) is valid, (spelling, found)


def test_own_number_counts_as_this_pr():
    assert problems(block(Desktop="#538"), exists=known(198, 502, 538), own="538") == []
    found = problems(block(Android="#538"), exists=known(198, 502, 538), own="538")
    assert len(found) == 1 and "changes no Android product files" in found[0]
    # Beside a real follow-up it is only context.
    assert problems(block(Android="#538, port in #198"), own="538") == []


def test_every_reference_in_a_line_must_exist():
    found = problems(block(iOS="#502 and #503", Android="n/a - covered by #504"))
    assert len(found) == 2
    assert "#503 is not" in found[0]
    assert "#504 is not" in found[1]


def test_lookups_are_deduplicated_and_capped():
    exists = known(198, 502)
    assert problems(block(Cloud="#502", iOS="#502 #0502", Android="#198 #502"), exists=exists) == []
    assert sorted(exists.asked) == ["198", "502"]

    many = " ".join(f"#{n}" for n in range(1, 500))
    exists = known(*range(1, 500))
    found = problems(block(iOS=many, Android=many), exists=exists)
    assert len(exists.asked) == parity.MAX_LOOKUPS
    assert len(found) == 2 and all("more than 20 numbers" in p for p in found)


def test_absurd_number_fails_without_a_lookup():
    exists = known(502)
    found = problems(block(Android="#" + "9" * 5000), exists=exists)
    assert exists.asked == ["502"]
    assert len(found) == 1 and "#999999999... is not an issue" in found[0]


def test_unverifiable_reference_is_not_reported_as_missing():
    def exists(number):
        raise parity.LookupFailed("the GitHub API answered HTTP 503")
    found = problems(block(iOS="n/a - none needed"), exists=exists)
    assert found == ["Android: could not verify #198: the GitHub API answered HTTP 503"]


class FakeOpener:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def open(self, request, timeout):
        assert timeout
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if answer != 200:
            raise urllib.error.HTTPError(request.full_url, answer, "", {}, io.BytesIO())
        return io.BytesIO(b"{}")


def lookup(*answers, env=None):
    opener = FakeOpener(*answers)
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t"} if env is None else env
    return parity.github_lookup(env, opener=opener, sleep=lambda _: None), opener


def test_lookup_asks_the_issues_endpoint_of_this_repository():
    exists, opener = lookup(200)
    assert exists("198") is True
    request, = opener.requests
    assert request.full_url == "https://api.github.com/repos/o/r/issues/198"
    assert request.get_header("Authorization") == "Bearer t"


@pytest.mark.parametrize("status", [404, 410, 301])
def test_lookup_missing_deleted_or_transferred(status):
    exists, opener = lookup(status)
    assert exists("9") is False
    assert len(opener.requests) == 1


def test_lookup_does_not_follow_redirects():
    # Following one would accept an issue that moved to another repository.
    assert parity._NoRedirect().redirect_request(None, None, 301, "", {}, "https://x") is None


@pytest.mark.parametrize("answers, asked", [
    ((503, 503, 503), 3),
    ((429, 500, urllib.error.URLError("down")), 3),
    ((TimeoutError(), TimeoutError(), TimeoutError()), 3),
    ((403,), 1),
    ((401,), 1),
])
def test_lookup_api_errors_fail_closed_with_a_distinct_message(answers, asked):
    exists, opener = lookup(*answers)
    # The second call answers from the recorded outage, without a request.
    for _ in range(2):
        with pytest.raises(parity.LookupFailed, match="re-run the job"):
            exists("198")
    assert len(opener.requests) == asked


def test_lookup_recovers_from_a_transient_error():
    exists, _ = lookup(502, 200)
    assert exists("198") is True


def test_lookup_without_credentials_says_so():
    exists, opener = lookup(env={})
    with pytest.raises(parity.LookupFailed, match="GITHUB_TOKEN"):
        exists("198")
    assert opener.requests == []


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def test_moving_a_file_out_of_a_shared_tree_still_counts(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "ios").mkdir()
    (tmp_path / "ios" / "Foo.swift").write_text("let shared = 1\n" * 20)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "other").mkdir()
    _git(tmp_path, "mv", "ios/Foo.swift", "other/Foo.swift")
    _git(tmp_path, "commit", "-q", "-m", "move")
    monkeypatch.chdir(tmp_path)
    changed = parity.changed_files("HEAD~1", "HEAD")
    assert sorted(changed) == ["ios/Foo.swift", "other/Foo.swift"]
    assert parity.check(changed, "", known()) is not None


def test_changed_files_reports_non_ascii_paths_unquoted(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    (tmp_path / "ios").mkdir()
    (tmp_path / "ios" / "Vélo.swift").write_text("let a = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "add")
    monkeypatch.chdir(tmp_path)
    changed = parity.changed_files("HEAD~1", "HEAD")
    assert len(parity.product_files(changed)) == 1


def test_check_passes_untouched_prs_without_a_body_or_lookup():
    exists = known()
    assert parity.check(["docs/x.md"], "Android: #198", exists) is None
    assert exists.asked == []


def test_check_failure_names_files_format_and_doc():
    paths = ["ios/a.swift", "ios/b\n::error::x.swift"] + [
        f"tests/vectors/v{i}.json" for i in range(11)]
    message = parity.check(paths, "Cloud: ::error::secret", known())
    assert message is not None
    assert "ios/a.swift" in message
    assert "... and 3 more" in message
    for example in ("  Desktop: this PR\n", "  Cloud: #<N>\n", "  iOS: #<N>\n",
                    "  Android: n/a - <reason>\n"):
        assert example in message
    assert "docs/mobile-parity.md" in message
    # Neither a file name nor the body can start a line with a workflow command.
    assert not re.search(r"(?m)^\s*::", message)
    assert "secret" not in message


def test_guidance_pasted_unedited_does_not_pass():
    message = parity.check([SERVER], "", known())
    assert [p.split(":")[0] for p in problems(message)] == [CLOUD, IOS, ANDROID]


def test_main_exit_codes_and_annotation(capsys):
    exists = known(198, 502)
    assert parity.main(env={"PR_BODY": block()}, paths=[SERVER], exists=exists) == 0
    assert parity.main(env={}, paths=["tests/test_x.py"], exists=exists) == 0
    assert "::error " not in capsys.readouterr().out
    assert parity.main(env={}, paths=[SERVER], exists=exists) == 1
    assert "::error " in capsys.readouterr().out
    own = {"PR_BODY": block(Android="#502"), "PR_NUMBER": "502"}
    assert parity.main(env=own, paths=[SERVER], exists=exists) == 1


def test_parity_workflow_passes_body_through_env_only():
    text = (WORKFLOW_DIR / "mobile-parity.yml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^  pull_request:\n    types: \[opened, edited, synchronize, reopened\]$", text)
    # Read-only, and nothing beyond the checkout and the issue lookup.
    permissions = text.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]
    granted = [line.strip() for line in permissions.splitlines() if "#" not in line]
    assert sorted(granted) == ["contents: read", "issues: read", "pull-requests: read"]
    assert text.count("permissions:") == 1
    assert "pull_request_target" not in text
    assert "runs-on: ubuntu-latest" in text
    assert "self-hosted" not in text
    assert "fetch-depth: 0" in text
    assert "PR_BODY: ${{ github.event.pull_request.body }}" in text
    assert "run: python3 scripts/check_android_parity.py" in text
    assert "PR_NUMBER: ${{ github.event.pull_request.number }}" in text
    assert "GITHUB_TOKEN: ${{ github.token }}" in text
    assert "secrets." not in text
    # Only first-party actions: no third-party code sees the PR.
    for action in re.findall(r"uses: (\S+)", text):
        assert action.startswith("actions/"), action
    # Rapid description edits cancel the run they supersede.
    assert "group: mobile-parity-${{ github.event.pull_request.number }}" in text
    assert "cancel-in-progress: true" in text
    # The body is referenced exactly once, and that is the env entry above.
    assert text.count("pull_request.body") == 1


def test_required_status_check_keeps_its_name():
    # Branch protection on `main` requires a check called `android-line`.
    text = (WORKFLOW_DIR / "mobile-parity.yml").read_text(encoding="utf-8")
    jobs = text.split("\njobs:\n", 1)[1]
    assert re.findall(r"(?m)^  ([\w-]+):$", jobs) == ["android-line"]
    assert not re.search(r"(?m)^    name:", jobs)


def test_android_workflow_runs_when_a_shared_vector_changes():
    text = (WORKFLOW_DIR / "android.yml").read_text(encoding="utf-8")
    on = text.split("\npermissions:", 1)[0]
    for event in ("push", "pull_request"):
        block = re.search(rf"(?ms)^  {event}:\n(.*?)(?=^  \S|\Z)", on).group(1)
        paths = re.findall(r"^      - '([^']+)'$", block, re.MULTILINE)
        assert {"android/**", "tests/vectors/**", ".github/workflows/android.yml"} <= set(paths), event


def test_kotlin_vector_loader_still_reads_from_tests_vectors():
    # The android.yml filter above is only correct while this is where the
    # Kotlin tests find the vectors.
    loader = next((ROOT / "android").rglob("TestVectors.kt")).read_text(encoding="utf-8")
    assert '"tests"' in loader and '"vectors"' in loader


def test_unfilled_pr_template_does_not_pass_but_a_filled_one_does():
    template = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    assert len(problems(template)) == 4
    empty = "Desktop:\nCloud:\niOS:\nAndroid:\n"
    assert empty in template
    assert problems(template.replace(empty, block())) == []
