import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
OLD = "a" * 40
NEW = "b" * 40
BASE = "repos/poopaskoopa/wattracker"


def _load(name):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


drift = _load("check_cloud_deploy_drift")


@pytest.fixture(autouse=True)
def no_real_gh(monkeypatch):
    monkeypatch.setattr(drift, "run_gh", lambda *_a, **_k: pytest.fail("reached gh"))


# --- A small repository shaped like this one -------------------------------


def _git(root, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


FILES = {
    "Dockerfile.cloud": (
        "FROM python AS builder\n"
        "COPY pyproject.toml README.md ./\n"
        "COPY app ./app\n"
        "HEALTHCHECK CMD python -c 'import app.run' || exit 1\n"
        'CMD ["python", "-m", "app.cloud.run"]\n'
    ),
    "pyproject.toml": (
        '[project]\ndependencies = ["fastapi"]\n'
        '[project.optional-dependencies]\ncloud = ["azure"]\ndesktop = ["qt"]\n'
    ),
    "README.md": "readme\n",
    "app/__init__.py": "",
    "app/cloud/__init__.py": (
        "from importlib import import_module\n"
        '_EXPORTS = {"Thing": (".lazy", "Thing"), "Desktop": ("..desktop", "Desktop")}\n'
        "def __getattr__(name):\n    return import_module(_EXPORTS[name][0], __name__)\n"
    ),
    "app/cloud/run.py": (
        "from typing import TYPE_CHECKING\n"
        "from . import Thing\n"
        "from .api import serve\n"
        "if TYPE_CHECKING:\n    from ..typing_only import Hint\n"
    ),
    "app/cloud/api.py": "def serve():\n    from ..util import late\n",
    "app/cloud/lazy.py": "Thing = 1\n",
    "app/cloud/schema.json": "{}\n",
    "app/util.py": "late = 1\n",
    "app/typing_only.py": "Hint = 1\n",
    "app/desktop.py": "Desktop = 1\n",
    "app/web/page.html": "page\n",
    "infra/azure/main.bicep": "param a string\n",
    "infra/azure/README.md": "docs\n",
    "infra/azure/budget-hook/host.json": "{}\n",
}


def _write(root, files):
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _commit(root, message, files):
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    return root, _commit(root, "base", FILES)


def _compare(repo, template=True):
    root, base = repo
    return drift.compare(root, drift.Record(base, base if template else None))


def test_closure_follows_lazy_and_reexported_imports_only(repo):
    root, base = repo
    assert drift.image_files(drift.Tree(root, base)) == {
        "Dockerfile.cloud", "pyproject.toml", "app/__init__.py", "app/cloud/__init__.py",
        "app/cloud/run.py", "app/cloud/api.py", "app/cloud/lazy.py",
        "app/cloud/schema.json", "app/util.py",
    }


@pytest.mark.parametrize("files", [
    {"app/desktop.py": "Desktop = 2\n"},
    {"app/web/page.html": "new\n"},
    {"app/typing_only.py": "Hint = 2\n"},
    {"README.md": "new\n", "docs/x.md": "x\n"},
    {"infra/azure/README.md": "new\n"},
    {"infra/azure/budget-hook/host.json": '{"a": 1}\n'},
    {"pyproject.toml": FILES["pyproject.toml"].replace("qt", "qt6")},
])
def test_changes_that_do_not_reach_the_cloud_are_current(repo, files):
    _commit(repo[0], "unrelated", files)
    assert _compare(repo).current


@pytest.mark.parametrize("path, text", [
    ("Dockerfile.cloud", FILES["Dockerfile.cloud"] + "# x\n"),
    ("pyproject.toml", FILES["pyproject.toml"].replace("azure", "azure2")),
    ("pyproject.toml", FILES["pyproject.toml"].replace("fastapi", "fastapi2")),
    ("app/__init__.py", "x = 1\n"),
    ("app/cloud/lazy.py", "Thing = 2\n"),
    ("app/cloud/schema.json", "[]\n"),
    ("app/util.py", "late = 2\n"),
])
def test_cloud_changes_are_image_drift(repo, path, text):
    sha = _commit(repo[0], "cloud change", {path: text})
    result = _compare(repo)
    assert not result.current
    assert result.image == drift.Drift([path], [(sha, "cloud change")])
    assert not result.template.paths


def test_a_removed_module_and_its_import_are_not_missed(repo):
    root, _ = repo
    _commit(root, "drop the import", {"app/cloud/api.py": "def serve(): pass\n"})
    _commit(root, "drop the module", {"app/util.py": None})
    result = _compare(repo)
    assert result.image.paths == ["app/cloud/api.py", "app/util.py"]
    assert [subject for _, subject in result.image.commits] == [
        "drop the module", "drop the import",
    ]


def test_a_file_moved_out_of_the_image_is_not_missed(repo):
    root, _ = repo
    # With rename detection git would name only the destination.
    _commit(root, "move", {"app/cloud/schema.json": None, "docs/schema.json": "{}\n"})
    assert _git(root, "diff", "--name-only", "HEAD~1", "HEAD") == "docs/schema.json"
    assert _compare(repo).image.paths == ["app/cloud/schema.json"]


@pytest.mark.parametrize("code", [
    "import importlib\nimportlib.import_module(name)\n",
    "import importlib as il\nil.import_module(name)\n",
    "from importlib import import_module\nimport_module(f'app.{name}')\n",
    "from importlib import import_module as im\ndef f():\n    im(name)\n",
    "from importlib import import_module as im\nload = im\nload('app.desktop')\n",
    "__import__(name)\n",
])
def test_an_import_that_cannot_be_followed_is_an_error(repo, code):
    _commit(repo[0], "computed import", {"app/util.py": code})
    with pytest.raises(drift.DriftError, match=r"computed module name at app/util\.py:\d"):
        _compare(repo)


@pytest.mark.parametrize("code", [
    "from importlib import import_module as im\nim('app.desktop')\n",
    "import importlib\nimportlib.import_module('.desktop', 'app')\n",
    "__import__('app.desktop')\n",
])
def test_a_literal_dynamic_import_is_followed(repo, code):
    root, _ = repo
    sha = _commit(root, "literal import", {"app/util.py": code})
    assert "app/desktop.py" in drift.image_files(drift.Tree(root, sha))


def test_a_newly_imported_module_is_included(repo):
    root, _ = repo
    _commit(root, "use it", {
        "app/cloud/api.py": "from ..extra import x\n", "app/extra.py": "x = 1\n",
    })
    assert _compare(repo).image.paths == ["app/cloud/api.py", "app/extra.py"]


def test_a_new_dockerfile_input_is_included(repo):
    root, base = repo
    dockerfile = FILES["Dockerfile.cloud"].replace("README.md ./", "README.md uv.lock ./")
    base = _commit(root, "lock", {"Dockerfile.cloud": dockerfile, "uv.lock": "1\n"})
    _commit(root, "bump", {"uv.lock": "2\n"})
    assert _compare((root, base)).image.paths == ["uv.lock"]


def test_a_reverted_change_is_current(repo):
    root, _ = repo
    _commit(root, "change", {"app/util.py": "late = 2\n"})
    _commit(root, "revert", {"app/util.py": "late = 1\n"})
    assert _compare(repo).current


def test_template_drift_needs_a_known_template_commit(repo):
    sha = _commit(repo[0], "template", {"infra/azure/main.bicep": "param b string\n"})
    result = _compare(repo)
    assert result.template == drift.Drift(["infra/azure/main.bicep"], [(sha, "template")])
    assert not result.image.paths
    assert _compare(repo, template=False).current


def _commands(body):
    """Each shell command in an issue body, with its continuation lines joined."""
    blocks = re.findall(r"```sh\n(.*?)```", body, flags=re.S)
    return [line for block in blocks for line in block.replace("\\\n", "").splitlines()]


@pytest.mark.parametrize("changes", [
    {"app/util.py": "late = 2\n"},
    {"infra/azure/main.bicep": "param b string\n"},
    {"app/util.py": "late = 2\n", "infra/azure/main.bicep": "param b string\n"},
], ids=["image", "template", "both"])
def test_the_deploy_command_never_depends_on_the_kind_of_drift(repo, changes):
    _commit(repo[0], "change", changes)
    result = _compare(repo)
    assert sorted([*result.image.paths, *result.template.paths]) == sorted(changes)
    body = drift.render(result)
    (command,) = _commands(body)
    assert shlex.split(command) == [
        ".venv/bin/python", "scripts/deploy_cloud.py", "infra/azure/main.local.bicepparam",
        "--resource-group", "$RESOURCE_GROUP", "--always-deploy",
    ]
    assert body.count("--always-deploy") == 1
    assert "already deployed by hand" in body and "--record-only" in body


def test_no_drift_raises_no_alert(monkeypatch, repo):
    root, base = repo
    _commit(root, "docs only", {"docs/x.md": "x\n"})
    github = _github(monkeypatch, deployments=[_deployment(1, sha=base, template=base)],
                     statuses={1: [_status(1, "success")]})
    assert drift.main(["--repo-root", str(root), "--update-issue"]) == 0
    assert github.writes == []


def test_a_recorded_commit_outside_main_is_an_error(repo):
    root, base = repo
    _git(root, "switch", "-q", "-c", "side")
    side = _commit(root, "side", {"app/util.py": "late = 3\n"})
    _git(root, "switch", "-q", "main")
    for record in (
        drift.Record(side, None), drift.Record(base, side), drift.Record("0" * 40, None),
    ):
        with pytest.raises(drift.DriftError, match="not in the history of main"):
            drift.compare(root, record)


# --- This repository -------------------------------------------------------


class WorkingTree(drift.Tree):
    """This checkout as it is on disk, so uncommitted edits are tested too."""

    def __init__(self):
        super().__init__(ROOT, "")

    files = frozenset(
        path for path in _git(
            ROOT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
        ).split("\0") if path and (ROOT / path).is_file()
    )

    def read(self, path):
        return (ROOT / path).read_text(encoding="utf-8")


def test_every_module_the_cloud_runtime_loads_is_in_the_closure():
    output = subprocess.run(
        [sys.executable, "-c",
         "import json, sys, wattracker.cloud.runtime\n"
         "print(json.dumps([n for n in sys.modules if n.split('.')[0].startswith('wattracker')]))"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout
    # _scm_version is generated at build time and never committed.
    loaded = {name.replace(".", "/") for name in json.loads(output)} - {"wattracker/_scm_version"}
    files, unresolved = drift.import_closure(WorkingTree(), "wattracker.cloud.runtime")
    assert "wattracker/cloud/api" in loaded
    assert loaded <= {path.removesuffix(".py").removesuffix("/__init__") for path in files}
    # A computed import_module() name cannot be followed; make it literal, or
    # teach import_closure about it, or drift in its target goes unnoticed.
    assert unresolved == []


def test_desktop_code_is_outside_the_image_and_a_deploy_can_clear_every_path():
    files = drift.image_files(WorkingTree())
    assert {"Dockerfile.cloud", "pyproject.toml", "wattracker/cloud/api.py"} <= files
    for path in ("server.py", "desktop.py", "cloud/desktop_sync.py", "web/static/app.js"):
        assert (ROOT / "wattracker" / path).is_file()
        assert f"wattracker/{path}" not in files
    # deploy_cloud.py re-pins only for these; any other path would keep the
    # tracking issue open forever.
    deploy = _load("deploy_cloud")
    assert [path for path in files if not deploy._is_image_path(path)] == []


def test_reader_and_writer_agree_on_the_record():
    deploy = _load("deploy_cloud")
    assert deploy.DEPLOYMENT_ENVIRONMENT == drift.ENVIRONMENT
    assert deploy.RECORD_SCHEMA == drift.RECORD_SCHEMA
    assert deploy.drift_checker.REPOSITORY == drift.REPOSITORY


# --- Reading the deployment record -----------------------------------------


def _deployment(number, sha=OLD, template=NEW, **overrides):
    return {
        "id": number, "created_at": f"2026-01-{number:02d}T00:00:00Z", "sha": sha,
        "environment": drift.ENVIRONMENT,
        "payload": {"schema": 1, "image_commit": sha, "template_commit": template},
        **overrides,
    }


def _status(number, state):
    return {"id": number, "created_at": f"2026-02-{number:02d}T00:00:00Z", "state": state}


class FakeGitHub:
    def __init__(self, deployments=(), statuses=None, issues=()):
        self.deployments, self.statuses = list(deployments), statuses or {}
        self.issues, self.writes = list(issues), []

    def __call__(self, args, input_text=None):
        if args[1] == "--method":
            assert args[4:] == ["--input", "-"]
            self.writes.append((args[2], args[3], json.loads(input_text)))
            return "{}"
        path, _, query = args[1].partition("?")
        page = int(re.search(r"\bpage=(\d+)$", query).group(1))
        if path.endswith("/statuses"):
            records = self.statuses.get(int(path.split("/")[-2]), [])
        elif path.endswith("/deployments"):
            assert "environment=cloud-production" in query
            records = self.deployments
        else:
            assert path == f"{BASE}/issues" and "state=all" in query
            records = self.issues
        return json.dumps(records[(page - 1) * 100: page * 100])


def _github(monkeypatch, **kwargs):
    github = FakeGitHub(**kwargs)
    monkeypatch.setattr(drift, "run_gh", github)
    return github


def test_newest_deployment_whose_latest_status_is_success_wins(monkeypatch):
    third = "c" * 40
    _github(
        monkeypatch,
        deployments=[_deployment(1), _deployment(3, sha=third), _deployment(2, sha=NEW),
                     _deployment(4), _deployment(5)],
        statuses={
            1: [_status(1, "success")],
            2: [_status(2, "success"), _status(1, "in_progress")],
            3: [_status(1, "success"), _status(2, "failure")],
            4: [_status(1, "pending")],
        },
    )
    assert drift.latest_record() == drift.Record(NEW, NEW)


def test_every_page_of_deployments_is_read(monkeypatch):
    skipped = [_deployment(1, id=n) for n in range(2, 102)]
    _github(monkeypatch, deployments=[*skipped, _deployment(1)],
            statuses={1: [_status(1, "success")]})
    assert drift.latest_record() == drift.Record(OLD, NEW)


def test_no_successful_deployment_is_not_a_record(monkeypatch):
    _github(monkeypatch, deployments=[_deployment(1)])
    assert drift.latest_record() is None
    _github(monkeypatch, deployments=[_deployment(1, environment="ios-code-signing")],
            statuses={1: [_status(1, "success")]})
    assert drift.latest_record() is None


@pytest.mark.parametrize("change", [
    {"payload": {}},
    {"payload": "not json"},
    {"payload": {"schema": 2, "image_commit": OLD, "template_commit": None}},
    {"payload": {"schema": 1, "image_commit": "--output=x", "template_commit": None}},
    {"payload": {"schema": 1, "image_commit": NEW, "template_commit": None}},
    {"payload": {"schema": 1, "image_commit": OLD, "template_commit": "main"}},
])
def test_an_invalid_newest_record_is_an_error(monkeypatch, change):
    _github(monkeypatch, deployments=[_deployment(1), _deployment(2, **change)],
            statuses={1: [_status(1, "success")], 2: [_status(1, "success")]})
    with pytest.raises(drift.DriftError, match="newest deployment record"):
        drift.latest_record()


# --- The tracking issue ----------------------------------------------------


def _result(subject="change", path="wattracker/cloud/api.py", template=OLD):
    return drift.Result(
        NEW, drift.Record(OLD, template), drift.Drift([path], [(NEW, subject)])
    )


CURRENT = drift.Result(NEW, drift.Record(OLD, None))
UNRECORDED = drift.Result(NEW, None)


def _issue(number, body=drift.MARKER, state="open", login="github-actions[bot]", kind="Bot",
           **extra):
    return {"number": number, "body": body, "state": state,
            "user": {"login": login, "type": kind}, **extra}


def test_behind_creates_then_leaves_then_updates_one_issue(monkeypatch):
    github = _github(monkeypatch)
    assert drift.sync_issue(_result()) == "created"
    ((method, path, issue),) = github.writes
    assert (method, path) == ("POST", f"{BASE}/issues")
    assert set(issue) == {"title", "body"}  # no assignee, label or milestone
    assert issue["body"].startswith(drift.MARKER)

    github = _github(monkeypatch, issues=[_issue(5, issue["body"].replace("\n", "\r\n"))])
    assert drift.sync_issue(_result()) == "unchanged"
    assert github.writes == []

    assert drift.sync_issue(_result("another")) == "updated"
    assert github.writes == [
        ("PATCH", f"{BASE}/issues/5", {"body": drift.render(_result("another"))})
    ]


def test_behind_reopens_the_newest_closed_issue(monkeypatch):
    github = _github(monkeypatch, issues=[_issue(5, state="closed"), _issue(9, state="closed")])
    assert drift.sync_issue(_result()) == "reopened"
    assert github.writes == [
        ("PATCH", f"{BASE}/issues/9", {"state": "open", "body": drift.render(_result())})
    ]


def test_current_comments_and_closes_only_open_issues(monkeypatch):
    github = _github(monkeypatch, issues=[_issue(5), _issue(9, state="closed")])
    assert drift.sync_issue(CURRENT) == "closed"
    # Closing first means a failed close cannot repeat the comment every day.
    close, comment = github.writes
    assert comment[:2] == ("POST", f"{BASE}/issues/5/comments")
    assert "template drift is not checked" in comment[2]["body"]
    assert close == (
        "PATCH", f"{BASE}/issues/5", {"state": "closed", "state_reason": "completed"}
    )
    github = _github(monkeypatch, issues=[_issue(9, state="closed")])
    assert drift.sync_issue(CURRENT) == "nothing to close"
    assert github.writes == []


@pytest.mark.parametrize("foreign", [
    _issue(5, login="mallory", kind="User"),
    _issue(5, login="other-app[bot]"),
    _issue(5, login="github-actions[bot]", kind="User"),
    _issue(5, body="quoting " + drift.MARKER),
    _issue(5, body=None),
    _issue(5, pull_request={}),
])
def test_an_issue_the_workflow_did_not_file_is_never_touched(monkeypatch, foreign):
    github = _github(monkeypatch, issues=[foreign])
    assert drift.sync_issue(CURRENT) == "nothing to close"
    assert github.writes == []
    assert drift.sync_issue(_result()) == "created"


def test_no_record_opens_the_issue_with_the_bootstrap_command(monkeypatch):
    assert not UNRECORDED.current
    github = _github(monkeypatch)
    assert drift.sync_issue(UNRECORDED) == "created"
    body = github.writes[0][2]["body"]
    assert ".venv/bin/python scripts/deploy_cloud.py --record-only\n" in body
    assert "**unknown**" in body


def test_untrusted_text_is_inert():
    hostile = "fixes #12 @octocat `x` GH-3 o/r#4 https://e.invalid <!-- \r\n::error::x\u202e ##[add]"
    body = drift.render(_result(hostile, path="a`@octocat\n## b"))
    # Everything outside code spans is ours alone.
    outside = re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S)
    for token in ("octocat", "#12", "GH-3", "e.invalid", "error", "## b"):
        assert token not in outside
    quoted = drift.quote(hostile)
    for token in ("#1", "@o", "GH-3", "r#4", "://", "\n", "\r", "::", "\u202e", "##["):
        assert token not in quoted
    assert quoted.count("`") == 2 and drift.quote("``") == "`''`"
    assert drift.quote("\x00") == "`(empty)`"
    assert len(drift.quote("x" * 500)) < 130


def test_long_lists_are_capped():
    many = drift.Drift([f"p{n}" for n in range(500)], [(NEW, "s" * 500)] * 5000)
    body = drift.render(drift.Result(NEW, drift.Record(OLD, OLD), many, many))
    assert "- and 4950 more" in body
    assert len(body) < 65536


@pytest.mark.parametrize("failing", ["deployments", "statuses", "issues", "git"])
def test_errors_fail_the_job_before_any_issue_is_changed(monkeypatch, repo, capsys, failing):
    root, base = repo
    github = _github(
        monkeypatch,
        deployments=[_deployment(1, sha="0" * 40 if failing == "git" else base, template=None)],
        statuses={1: [_status(1, "success")]}, issues=[_issue(5)],
    )

    def flaky(args, input_text=None):
        if f"/{failing}?" in args[1]:
            raise drift.DriftError("gh failed while running api")
        return github(args, input_text)

    monkeypatch.setattr(drift, "run_gh", flaky)
    assert drift.main(["--repo-root", str(root), "--update-issue"]) == 1
    assert github.writes == []
    assert "error:" in capsys.readouterr().err


def test_main_only_writes_with_update_issue(monkeypatch, repo):
    root, base = repo
    github = _github(monkeypatch, deployments=[_deployment(1, sha=base, template=None)],
                     statuses={1: [_status(1, "success")]}, issues=[_issue(5)])
    assert drift.main(["--repo-root", str(root)]) == 0
    assert github.writes == []
    assert drift.main(["--repo-root", str(root), "--update-issue"]) == 0
    assert [write[0] for write in github.writes] == ["PATCH", "POST"]


def test_workflow_is_main_only_with_minimal_permissions():
    text = (ROOT / ".github/workflows/cloud-deploy-drift.yml").read_text(encoding="utf-8")
    permissions = re.search(r"(?m)^permissions:\n((?:  .*\n)+)", text).group(1)
    assert permissions.split("\n")[:-1] == [
        "  contents: read", "  deployments: read", "  issues: write",
    ]
    assert text.count("permissions:") == 1
    triggers = re.search(r"(?ms)^on:\n(.*?)^\S", text).group(1)
    assert re.findall(r"(?m)^  (\w+):", triggers) == ["schedule", "workflow_dispatch"]
    assert "if: github.ref == 'refs/heads/main'" in text
    assert "group: cloud-deploy-drift" in text and "cancel-in-progress: false" in text
    assert "fetch-depth: 0" in text
    assert "secrets." not in text
