"""The four-component pull request check, and the workflow filters it relies on.

See docs/mobile-parity.md. The check itself is scripts/check_android_parity.py;
these tests pin which paths oblige the `Desktop:`/`Cloud:`/`iOS:`/`Android:`
lines, which values satisfy them, and that the workflows carrying it stay wired
the way the doc says. Issue lookups are faked: nothing here leaves
this machine.
"""

import http.server
import importlib.util
import io
import re
import subprocess
import threading
import time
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
    ("wattracker/cloud/snapshot.py", {DESKTOP, CLOUD}),
    ("pyproject.toml", {DESKTOP, CLOUD}),
    ("Dockerfile", {DESKTOP}),
    ("docker-compose.yml", {DESKTOP}),
    ("start.sh", {DESKTOP}),
    ("stop.sh", {DESKTOP}),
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
    "scripts/deploy_cloud.py",
    ".github/workflows/ios-release.yml",
])
def test_docs_tests_and_ci_do_not(path):
    assert parity.product_files([path]) == []
    assert parity.check([path], "", known()) is None


def test_every_file_named_in_the_map_exists():
    # A rename would silently move the file to its directory's component.
    for path in parity._FILES:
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
    # The last line decides, so prose above the block does not spoil it.
    "- Android: now shows the prompt\nAndroid: #198",
    "**Android:** #198",
    "**Android**: posted on #198",
    "- **Android:** n/a - docs only",
    "Android: `#198`",
    "Android: `n/a` - docs only",
    "**Android:** `n/a`: docs only",
    "Android: n/a—docs only",
    "Android: n/a–docs only",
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
    "Android: n/a—",
    "Android: n/a—<reason>",
    "Android: `n/a`",
    "**Android:**",
    "**Android**:",
    # The last line decides, so prose cannot stand in for the block.
    "- Android: fixes the crash from #198\nAndroid: TODO",
    "- Android: fixes the crash from #198\nAndroid:",
    "Android: #198\n**Android:**",
    "Android: #198\n\n- Android: now shows the prompt",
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
    assert found == [f"{component}: the last `{component}:` line is blank, or there is none"]


def test_summary_bullets_do_not_answer_for_an_unedited_template():
    summary = (
        "- Desktop: this PR adds the prompt\n"
        "- Cloud: builds on #500\n"
        "- iOS: same behaviour as #502\n"
        "- Android: regression came from #198\n"
    )
    template = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    found = problems(summary + template, exists=known(198, 500, 502))
    assert len(found) == 4 and all("is blank" in p for p in found)


EMPTY = "Desktop:\nCloud:\niOS:\nAndroid:\n"
SUMMARY = "- Desktop: this PR\n- Cloud: like #502\n- iOS: like #502\n- Android: like #198\n"


def answered(body):
    return [name for name, value in parity.impact_lines(body).items() if value]


# `{}` is a complete block shown as an example, or hidden, below an empty one.
@pytest.mark.parametrize("example", [
    "~~~\n{}~~~",
    "~~~text\n{}~~~",
    "~~~ a`b ~~~\n{}~~~",
    "   ~~~\n{}   ~~~",
    "~~~~~\n{}~~~~~~~  ",
    "~~~\r\n{}~~~\r\n",
    # Only a run of the same character, as long, alone on its line, closes one.
    "````\n```\n{}```\n````",
    "~~~~\n~~~\n{}~~~~",
    "```\n~~~\n{}```",
    "~~~\n```\n{}~~~",
    "```\n``` text\n{}```",
    "~~~\n~~~ text\n{}~~~",
    "~~~\n    ~~~\n{}~~~",
    # Never closed.
    "~~~\n{}",
    "```\n{}",
    "~~~\n{}```\n",
    "~~~~\n{}~~~\n",
    # Comments and fences, whichever opens first.
    "~~~\n<!--\n~~~\n~~~\n-->\n{}~~~",
    "```\n-->\n<!-- x -->\n{}```",
    "<!--\n~~~\n-->\n~~~\n{}~~~",
    "<!-- a --> <!-- b\n{}-->",
    "text <!-- a\n{}-->",
    "text <!-- a\n~~~\n-->\n{}~~~",  # the fence ends the paragraph, so `<!--` is text
    "text <!-- never closed\n{}",
    "text <!-- never closed\n\n{}",
    "`` ` `` <!--\n{}-->",
    # In a list item, a quote, or shown as code by other means.
    "- ~~~\n  code\n~~~\n{}~~~",
    "-\n\n  ~~~\n{}~~~",
    "text\n2. x\n   ~~~\n{}~~~",
    "> Example:\n{}",
    "<pre>\n{}</pre>",
    "<PRE lang=text>\n\n{}</PRE>",
])
def test_an_example_does_not_answer_for_an_empty_block(example):
    body = EMPTY + "\n" + example.replace("{}", block())
    assert answered(body) == []
    assert len(problems(body)) == 4


@pytest.mark.parametrize("indent", ["    ", "\t", "  \t", "      "])
@pytest.mark.parametrize("lead", ["", "Example:\n\n", "- x\n\ntext\n\n"])
def test_an_indented_example_does_not_answer_for_an_empty_block(lead, indent):
    example = "".join(indent + line for line in block().splitlines(True))
    assert answered(EMPTY + "\n" + lead + example) == []
    # With no blank line between, Markdown makes it text; it still reads as code.
    assert answered(EMPTY + example) == []


def test_an_example_inside_a_list_item_does_not_answer():
    for opening in ("- ~~~", "-   ~~~", "1. ~~~", "2) - ~~~", "- x\n\n  ~~~", "- x\n  - ~~~"):
        column = len(opening.rsplit("\n", 1)[-1]) - 3
        example = "".join(" " * column + line for line in block().splitlines(True))
        assert answered(f"{EMPTY}\n{opening}\n{example}") == [], opening


# Hiding too much is a bypass too: with the empty block swallowed, the summary
# would answer for it. A filled block in the same place must still count.
@pytest.mark.parametrize("before", [
    "~~~\ncode\n~~~\n",
    "```\ncode\n```\n",
    "~~~\ncode\n~~~~~ \t\n",
    "````\n```\n````\n",
    "```\n~~~\n```\n",
    "~~~\n~~~\n~~~\n~~~\n",
    "```inline```\n",
    "``` a`b\n",
    "~~ two ~~\n",
    "    ~~~\n",
    "\t```\n",
    "- x\n\n      ~~~\n",
    "~~~\n<!--\n~~~\n",
    "<!--\n~~~\n-->\n",
    "<!-- ~~~ -->\n",
    "<!-->\n",
    "text <!-- a --> text <!-- b\nc -->\n",
    "Strip `<!--` and ``` `<!-- ``` first\n",
    "Strip \\<!-- first\n",
    "Strip <!-- first\n\n<!-- a -->\n",
    # A list item takes its unclosed fence with it.
    "- ~~~\n  code\n",
    "1. x\n\n   ```\n   code\n",
    "- x\ntext\n  ~~~\n",
    "> ~~~\n",
    "> ~~~\n> code\n\n",
    "> quoted\n\n",
    "<pre>code</pre>\n",
    "<pre>\n\ncode\n</pre>\n",
])
def test_the_block_below_code_or_a_comment_still_decides(before):
    assert answered(SUMMARY + "\n" + before + EMPTY) == []
    assert problems(SUMMARY + "\n" + before + block()) == []


@pytest.mark.parametrize("before", [
    "Strip <!-- first\n",
    "Strip <!-- first\n\n",
    "> quoted\n",
    "> ~~~\n> code\n",
])
def test_a_summary_does_not_answer_for_a_block_in_a_doubtful_place(before):
    assert answered(SUMMARY + "\n" + before + EMPTY) == []


TEMPLATE = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")


def exit_code(body):
    return parity.main(env={"PR_BODY": body}, paths=[SERVER], exists=known(198, 502))


# As above, but behind something indented too far to open a block, or in raw HTML.
@pytest.mark.parametrize("example", [
    "Example:\n    <!--\n{}-->\n",
    "- Example:\n      <!--\n{}-->\n",
    "Example:\n\t<!--\n{}-->\n",
    "<details>\n    <!--\n{}-->\n</details>\n",
    "Example:\n    <!-- never closed\n{}",
    # A list ends the paragraph, or is only text to an HTML block.
    "Example:\n    <!--\n- x\n{}-->\n",
    "<details>\n    <!--\n- x\n{}-->\n</details>\n",
    "<details>\n`<!--`\n{}-->\n</details>\n",
    # Runs of backticks that are no fence can still make a code span.
    "Example:\n    ```\n{}    ```\n",
    "Example:\n\n    ```\n{}    ```\n",
    "``` a`b\n{}```\n",
    "    ```\nx <!--\n- ``` a`b\n{}-->\n",
])
def test_an_example_behind_a_misplaced_opener_does_not_answer(example):
    assert exit_code(f"{TEMPLATE}\n{example.replace('{}', block())}") == 1


@pytest.mark.parametrize("before", [
    "Example:\n    <!--\niOS: #502\n-->\n",
    "- Example:\n      <!--\n  iOS: #502\n  -->\n",
    "Example:\n    <!-- a -->\n",
    # After a blank line it is indented code, and `<!--` is only text.
    "Example:\n\n    <!--\n\n",
    "Example:\n\n\t<!--\n",
    "Example:\n    ```\n    code\n    ```\n",
    "Example:\n    ```\n\n",
    "Example:\n    ```x```\n\n```\ncode\n```\n",
    "<br>\n\nStrip `<!--` first\n\n",
    "Strip <!-- first\n<!-- a -->\n",
])
def test_the_block_below_a_misplaced_opener_still_decides(before):
    assert exit_code(before + block()) == 0
    assert exit_code(SUMMARY + "\n" + before + EMPTY) == 1


def test_a_block_between_inline_code_and_a_fence_counts():
    assert exit_code("```x```\n" + block() + "\n```\ncode\n```\n") == 0


@pytest.mark.parametrize("opening", ["~~~", "```", "<pre>", "<!--", "Example:\n    <!--"])
def test_an_empty_block_swallowed_by_an_unclosed_opener_is_still_empty(opening):
    assert exit_code(f"{SUMMARY}\n{opening}\ncode\n{EMPTY}") == 1
    # A block above it stands.
    assert exit_code(f"{block()}\n{opening}\ncode\n") == 0


@pytest.mark.parametrize("hidden", [
    "~~~\ncode\n~~~\n", "```\ncode\n```\n", "<!--\n-->", "<!-- a\nb\n-->", "<pre>\n</pre>\n",
])
def test_text_around_a_hidden_region_does_not_join_up(hidden):
    assert answered(f"iOS:\n{hidden} #502\n") == []
    assert answered(f"iOS\n{hidden}: #502\n") == []
    assert answered(f"text\n{hidden}\niOS: #502\n") == ["iOS"]
    # One line out for each line in, whatever is hidden.
    body = f"a\n{hidden}\nb"
    assert parity.visible_text(body).count("\n") == body.count("\n")


def test_a_lone_carriage_return_ends_a_line():
    # Otherwise the example is the rest of the empty line's value.
    assert answered(f"{EMPTY}\n~~~\n{block()}~~~\n".replace("\n", "\r")) == []
    assert problems(block().replace("\n", "\r")) == []


def test_a_comment_across_lines_does_not_join_them():
    assert answered("iOS: <!-- a\nb --> #502\n") == []
    assert parity.impact_lines("iOS: #502 <!-- a\nb -->\nAndroid: #198\n") == {
        "Desktop": "", "Cloud": "", "iOS": "#502", "Android": "#198"}


def test_block_in_a_nested_list_counts():
    nested = "- Impact\n" + "".join(f"    - {line}" for line in block().splitlines(True))
    assert problems(nested) == []


HOSTILE = 262_144  # four times GitHub's cap on a description


@pytest.mark.parametrize("body", [
    "`" * HOSTILE + " `",
    "- " * (HOSTILE // 2) + "x",
    "- " * (HOSTILE // 4) + "x\n" + "x\n" * (HOSTILE // 4),
    "t <!--\n\n" * (HOSTILE // 4) + "-->",
], ids=["backticks", "list markers", "nested list", "open comments"])
def test_scanning_a_hostile_body_takes_linear_time(body):
    # Well under a second; anything quadratic takes minutes.
    started = time.perf_counter()
    assert answered(body) == []
    assert time.perf_counter() - started < 10


@pytest.mark.parametrize("path, component", [
    ("wattracker/server.py", DESKTOP),
    ("wattracker/cloud/api.py", CLOUD),
    ("ios/WatTracker/WatTracker/A.swift", IOS),
    ("android/app/src/main/java/A.kt", ANDROID),
])
def test_na_is_refused_for_a_component_the_diff_changes(path, component):
    values = {name: "n/a - not affected" for name in parity.COMPONENTS}
    found = problems(block(**values), paths=[path])
    assert len(found) == 1
    assert found[0].startswith(f"{component}: it says `n/a`") and path in found[0]
    for answer in ("this PR", "#502"):
        assert problems(block(**{**values, component: answer}), paths=[path]) == []


def test_na_refusal_lists_a_few_files():
    paths = [f"ios/WatTracker/WatTracker/{n}.swift" for n in "ABCDE"]
    found = problems(block(Desktop="n/a - none", iOS="n/a - none"), paths=paths)
    assert len(found) == 1
    assert "A.swift" in found[0] and "D.swift" not in found[0] and "... and 2 more" in found[0]


def test_files_used_on_both_sides_need_one_of_the_two():
    paths = ["wattracker/cloud/models.py"]
    na = "n/a - not affected"
    found = problems(block(Desktop=na, Cloud=na), paths=paths)
    assert len(found) == 1 and found[0].startswith("Desktop, Cloud: both say `n/a`")
    assert "wattracker/cloud/models.py" in found[0]
    assert problems(block(Desktop="this PR", Cloud=na), paths=paths) == []
    assert problems(block(Desktop=na, Cloud="this PR"), paths=paths) == []
    assert problems(block(Desktop=na, Cloud="#502"), paths=paths) == []


@pytest.mark.parametrize("path", ["pyproject.toml", "tests/vectors/pairing_code_v1.json"])
def test_some_files_require_the_block_but_force_no_answer(path):
    na = "n/a - tooling only"
    assert len(problems("", paths=[path])) == 4
    assert problems(block(Desktop=na, Cloud=na, iOS=na, Android=na), paths=[path]) == []


def test_all_problems_are_reported_together():
    found = problems("Desktop: TODO\nCloud: this PR\niOS: #999\n")
    assert [p.split(":")[0] for p in found] == list(parity.COMPONENTS)
    assert "must be `this PR`" in found[0]
    assert "changes no Cloud product files" in found[1]
    assert "#999 is not an issue or pull request" in found[2]
    assert "last `Android:` line is blank" in found[3]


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
    values = {name: "#502" for name in parity.COMPONENTS}
    for spelling in ("this PR", "This pr.", "`this PR`", "this PR (the client half)"):
        found = problems(block(**{**values, component: spelling}), paths=[path])
        assert (found == []) is valid, (spelling, found)
        assert valid or f"changes no {component} product files" in found[0]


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


class FakeResponse(io.BytesIO):
    def __init__(self, status):
        super().__init__(b"{}")
        self.status = status


class FakeOpener:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def open(self, request, timeout):
        assert timeout
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        # urllib returns every 2xx and raises the rest.
        if not 200 <= answer < 300:
            raise urllib.error.HTTPError(request.full_url, answer, "", {}, io.BytesIO())
        return FakeResponse(answer)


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


def test_default_opener_does_not_follow_redirects():
    # Following one would accept an issue that moved to another repository, so
    # this goes through the opener the check really uses, over loopback.
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            moved = self.path.endswith("/7")
            self.send_response(301 if moved else 202 if self.path.endswith("/9") else 200)
            if moved:
                self.send_header("Location", "/repositories/2/issues/1")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            exists = parity.github_lookup({
                "GITHUB_API_URL": f"http://127.0.0.1:{server.server_port}",
                "GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t",
            })
            assert exists("8") is True
            assert exists("7") is False
            with pytest.raises(parity.LookupFailed, match="HTTP 202"):
                exists("9")
        finally:
            server.shutdown()
            thread.join()
    assert asked == [f"/repos/o/r/issues/{n}" for n in (8, 7, 9)]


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


@pytest.mark.parametrize("status", [201, 202, 204, 206])
def test_only_a_200_means_the_issue_exists(status):
    exists, opener = lookup(status, 200)
    # Not retried, and latched like any other answer that is not about the issue.
    for _ in range(2):
        with pytest.raises(parity.LookupFailed, match=f"answered HTTP {status}"):
            exists("198")
    assert len(opener.requests) == 1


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
    assert "last line for each component counts" in message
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
    assert len(problems(TEMPLATE)) == 4
    assert EMPTY in TEMPLATE
    assert problems(TEMPLATE.replace(EMPTY, block())) == []
