#!/usr/bin/env python3
"""Compare the recorded cloud deployment with main and maintain a tracking issue.

``scripts/deploy_cloud.py`` records each deployment as a GitHub Deployment. This
reads the newest successful one and compares it with the checked-out commit:

* image drift: a net change to a file the cloud image actually runs. That set is
  the static import closure of the module Dockerfile.cloud starts, not the whole
  package, computed at both commits so removed files and imports still count.
* template drift: a net change to a deployable file under infra/azure.

Without ``--update-issue`` it only prints the result. An API or git failure exits
nonzero before any issue is touched.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
import unicodedata
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

REPOSITORY = "poopaskoopa/wattracker"
# Keep in step with scripts/deploy_cloud.py, which writes the records.
ENVIRONMENT = "cloud-production"
RECORD_SCHEMA = 1
BOT_LOGIN = "github-actions[bot]"
MARKER = "<!-- wattracker:cloud-deploy-drift -->"
TITLE = "Cloud deployment needs attention"
DOCKERFILE = "Dockerfile.cloud"
PYPROJECT = "pyproject.toml"
TEMPLATE_ROOT = "infra/azure/"
# The Function is published by its own tooling, so a deploy_cloud.py record says
# nothing about it; counting it here would let that record clear its drift.
FUNCTION_ROOT = "infra/azure/budget-hook/"
MAX_LISTED = 50
_SHA_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_PAGE_SIZE = 100


class DriftError(Exception):
    """A safe, user-facing checker failure."""


def run_gh(args: list[str], input_text: str | None = None) -> str:
    try:
        result = subprocess.run(
            ["gh", *args], input=input_text, capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise DriftError("could not run gh; install and authenticate GitHub CLI") from exc
    if result.returncode:
        raise DriftError(f"gh failed while running {args[0]}")
    return result.stdout


def api_get(path: str) -> Any:
    try:
        return json.loads(run_gh(["api", path]))
    except json.JSONDecodeError as exc:
        raise DriftError("gh returned invalid JSON") from exc


def api_list(path: str) -> list[dict[str, Any]]:
    """Return every page of a list endpoint; `path` already has a query string."""
    records: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = api_get(f"{path}&per_page={_PAGE_SIZE}&page={page}")
        if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
            raise DriftError("gh returned an invalid list")
        records.extend(batch)
        if len(batch) < _PAGE_SIZE:
            return records
        page += 1


def api_write(method: str, path: str, body: dict[str, Any]) -> None:
    run_gh(["api", "--method", method, path, "--input", "-"], json.dumps(body))


def run_git(args: list[str], root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, encoding="utf-8",
            errors="replace", check=False,
        )
    except OSError as exc:
        raise DriftError("could not run git") from exc
    if result.returncode:
        raise DriftError(f"git failed while running {args[0]}")
    return result.stdout


# --- The deployment record -------------------------------------------------


@dataclass(frozen=True)
class Record:
    image_commit: str
    template_commit: str | None


def _newest_first(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        return sorted(records, key=lambda r: (r["created_at"], r["id"]), reverse=True)
    except (KeyError, TypeError) as exc:
        raise DriftError("gh returned an invalid deployment record") from exc


def _parse_record(deployment: dict[str, Any]) -> Record:
    payload = deployment.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = None
    if not isinstance(payload, dict) or payload.get("schema") != RECORD_SCHEMA:
        raise DriftError("the newest deployment record has an unsupported payload")
    image, template = payload.get("image_commit"), payload.get("template_commit")
    if (
        not isinstance(image, str)
        or not _SHA_RE.fullmatch(image)
        or deployment.get("sha") != image
    ):
        raise DriftError("the newest deployment record has an invalid image commit")
    if template is not None and (
        not isinstance(template, str) or not _SHA_RE.fullmatch(template)
    ):
        raise DriftError("the newest deployment record has an invalid template commit")
    return Record(image, template)


def latest_record() -> Record | None:
    """Return the newest deployment whose latest status is success, if any."""
    base = f"repos/{REPOSITORY}/deployments"
    for deployment in _newest_first(api_list(f"{base}?environment={ENVIRONMENT}")):
        if deployment.get("environment") != ENVIRONMENT:
            continue
        statuses = _newest_first(api_list(f"{base}/{int(deployment['id'])}/statuses?"))
        if statuses and statuses[0].get("state") == "success":
            return _parse_record(deployment)
    return None


# --- What the cloud image runs ---------------------------------------------


class Tree:
    """The files of one commit, read from git rather than the working tree."""

    def __init__(self, root: Path, commit: str) -> None:
        self.root, self.commit = root, commit

    @cached_property
    def files(self) -> frozenset[str]:
        output = run_git(["ls-tree", "-r", "-z", "--name-only", self.commit], self.root)
        return frozenset(filter(None, output.split("\0")))

    def read(self, path: str) -> str:
        return run_git(["show", f"{self.commit}:{path}"], self.root)

    def module_path(self, module: str) -> str | None:
        stem = module.replace(".", "/")
        for path in (f"{stem}/__init__.py", f"{stem}.py"):
            if path in self.files:
                return path
        return None


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _runtime_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Walk everything that can execute, function bodies included."""
    yield node
    if isinstance(node, ast.If) and _is_type_checking(node.test):
        children: Any = node.orelse
    else:
        children = ast.iter_child_nodes(node)
    for child in children:
        yield from _runtime_nodes(child)


def _lazy_exports(tree: ast.Module) -> dict[str, str] | None:
    """Read a package's literal ``_EXPORTS`` map of name to (module, attribute)."""
    for node in tree.body:
        targets = (
            node.targets if isinstance(node, ast.Assign)
            else [node.target] if isinstance(node, ast.AnnAssign) else []
        )
        if any(isinstance(t, ast.Name) and t.id == "_EXPORTS" for t in targets):
            try:
                return {name: spec[0] for name, spec in ast.literal_eval(node.value).items()}
            except (ValueError, TypeError, AttributeError, IndexError) as exc:
                raise DriftError("a package's _EXPORTS map is not a literal") from exc
    return None


def import_closure(tree: Tree, entry: str) -> tuple[frozenset[str], list[str]]:
    """Return the repository files `entry` can import, and unresolved imports.

    Unresolved means ``import_module`` or ``__import__``, under any alias, used
    other than in a call with a literal name. The one accepted form is a
    package's ``_EXPORTS`` map, which is followed only for the names something
    actually imports.
    """
    if tree.module_path(entry) is None:
        raise DriftError("the cloud image entry point is not in the repository")
    parsed: dict[str, ast.Module] = {}
    unresolved: list[str] = []
    queue: list[str] = []

    def parse(path: str) -> ast.Module:
        if path not in parsed:
            try:
                parsed[path] = ast.parse(tree.read(path))
            except (SyntaxError, ValueError) as exc:
                raise DriftError("a cloud image module could not be parsed") from exc
        return parsed[path]

    def add(module: str) -> None:
        parts = module.split(".")
        queue.extend(".".join(parts[: n + 1]) for n in range(len(parts)))

    def absolute(name: str, level: int, package: str) -> str:
        if not level:
            return name
        parts = package.split(".")
        return ".".join([*parts[: len(parts) - level + 1], *([name] if name else [])])

    add(entry)
    visited: set[str] = set()
    while queue:
        module = queue.pop()
        path = tree.module_path(module)
        if path is None or module in visited:
            continue
        visited.add(module)
        package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
        source = parse(path)
        nodes = list(_runtime_nodes(source))
        importers = {"import_module", "__import__"} | {
            alias.asname for node in nodes if isinstance(node, ast.ImportFrom)
            for alias in node.names if alias.name == "import_module" and alias.asname
        }

        def is_importer(node: ast.expr) -> bool:
            return (isinstance(node, ast.Name) and node.id in importers) or (
                isinstance(node, ast.Attribute) and node.attr in importers
            )

        followed: set[ast.expr] = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = absolute(node.module or "", node.level, package)
                add(base)
                base_path = tree.module_path(base)
                exports = (_lazy_exports(parse(base_path)) if base_path else None) or {}
                for alias in node.names:
                    add(f"{base}.{alias.name}")
                    for name, target in exports.items():
                        if alias.name in (name, "*"):
                            level = len(target) - len(target.lstrip("."))
                            add(absolute(target.lstrip("."), level, base))
            elif isinstance(node, ast.Call) and is_importer(node.func):
                target = node.args[0] if node.args else None
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    level = len(target.value) - len(target.value.lstrip("."))
                    add(absolute(target.value.lstrip("."), level, package))
                    followed.add(node.func)
        if _lazy_exports(source) is None:
            unresolved += [
                f"{path}:{node.lineno}" for node in nodes
                if isinstance(node, (ast.Name, ast.Attribute))
                and is_importer(node) and node not in followed
            ]
    return frozenset(parsed), unresolved


def _entry_module(dockerfile: str) -> str:
    match = re.search(r'(?m)^CMD\s+(\[.*\])\s*$', dockerfile)
    try:
        command = json.loads(match.group(1)) if match else []
        return command[command.index("-m") + 1]
    except (ValueError, IndexError) as exc:
        raise DriftError("could not find the cloud image entry point") from exc


def _copied_inputs(dockerfile: str) -> list[str]:
    """Return build-context COPY/ADD sources, normalized."""
    sources: list[str] = []
    for line in re.sub(r"\\\r?\n", " ", dockerfile).splitlines():
        words = line.split()
        if not words or words[0].upper() not in {"COPY", "ADD"}:
            continue
        if any(word.startswith("--from") for word in words):
            continue
        sources += [w for w in words[1:-1] if not w.startswith("--")]
    return [source.removeprefix("./").rstrip("/") for source in sources]


def image_files(tree: Tree) -> frozenset[str]:
    """Return the files at one commit whose content affects the running image."""
    if DOCKERFILE not in tree.files:
        raise DriftError(f"{DOCKERFILE} is missing from a compared commit")
    dockerfile = tree.read(DOCKERFILE)
    modules, unresolved = import_closure(tree, _entry_module(dockerfile))
    if unresolved:
        # Guessing here would quietly narrow the check.
        raise DriftError(
            "cannot tell what the cloud image imports: computed module name at "
            + ", ".join(unresolved)
        )
    # Data beside an imported module ships with it and may be read by it.
    packages = {str(PurePosixPath(path).parent) for path in modules}
    files = set(modules) | {DOCKERFILE, PYPROJECT}
    files |= {
        path for path in tree.files
        if not path.endswith((".py", ".md")) and str(PurePosixPath(path).parent) in packages
    }
    # Any other build input, such as a future lock file. Python packages are
    # narrowed by the closure above; the README is only package metadata.
    for source in _copied_inputs(dockerfile):
        if source != "README.md" and f"{source}/__init__.py" not in tree.files:
            files |= {p for p in tree.files if p == source or p.startswith(f"{source}/")}
    return frozenset(files)


def _image_build_config(tree: Tree) -> Any:
    """The parts of pyproject.toml that reach `pip install .[cloud]`.

    package-data is left out: today it lists only the desktop web assets, and
    data the cloud could read is already covered file by file in image_files.
    """
    if PYPROJECT not in tree.files:
        return None
    try:
        data = tomllib.loads(tree.read(PYPROJECT))
    except tomllib.TOMLDecodeError as exc:
        raise DriftError(f"{PYPROJECT} could not be parsed") from exc
    project = data.get("project", {})
    setuptools = dict(data.get("tool", {}).get("setuptools", {}))
    setuptools.pop("package-data", None)
    return (
        project.get("requires-python"),
        project.get("dependencies"),
        project.get("optional-dependencies", {}).get("cloud"),
        data.get("build-system"),
        setuptools,
    )


def is_template_file(path: str) -> bool:
    return (
        path.startswith(TEMPLATE_ROOT)
        and not path.startswith(FUNCTION_ROOT)
        and not path.endswith(".md")
    )


# --- Comparison --------------------------------------------------------------


@dataclass(frozen=True)
class Drift:
    paths: list[str] = field(default_factory=list)
    commits: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Result:
    main_commit: str
    record: Record | None
    image: Drift = Drift()
    template: Drift = Drift()

    @property
    def current(self) -> bool:
        return self.record is not None and not self.image.paths and not self.template.paths


def _changed(root: Path, old: str, new: str) -> list[str]:
    output = run_git(["diff", "--name-only", "--no-renames", "-z", old, new], root)
    return sorted(filter(None, output.split("\0")))


def _drift(root: Path, old: str, new: str, paths: list[str]) -> Drift:
    if not paths:
        return Drift()
    output = run_git(
        ["--literal-pathspecs", "log", "-z", "--format=%H %s", f"{old}..{new}", "--", *paths],
        root,
    )
    commits = [entry.partition(" ") for entry in output.split("\0") if entry]
    return Drift(paths, [(sha, subject) for sha, _, subject in commits])


def image_drift(root: Path, old: str, new: str) -> Drift:
    before, after = Tree(root, old), Tree(root, new)
    relevant = image_files(before) | image_files(after)
    paths = [path for path in _changed(root, old, new) if path in relevant]
    if PYPROJECT in paths and _image_build_config(before) == _image_build_config(after):
        paths.remove(PYPROJECT)
    return _drift(root, old, new, paths)


def template_drift(root: Path, old: str, new: str) -> Drift:
    return _drift(root, old, new, [p for p in _changed(root, old, new) if is_template_file(p)])


def _require_ancestor(root: Path, commit: str, main_commit: str) -> None:
    try:
        run_git(["merge-base", "--is-ancestor", commit, main_commit], root)
    except DriftError as exc:
        raise DriftError(f"recorded commit {commit} is not in the history of main") from exc


def compare(root: Path, record: Record | None) -> Result:
    main_commit = run_git(["rev-parse", "HEAD"], root).strip()
    if not _SHA_RE.fullmatch(main_commit):
        raise DriftError("git returned an invalid HEAD")
    if record is None:
        return Result(main_commit, None)
    _require_ancestor(root, record.image_commit, main_commit)
    image = image_drift(root, record.image_commit, main_commit)
    template = Drift()
    if record.template_commit is not None:
        _require_ancestor(root, record.template_commit, main_commit)
        template = template_drift(root, record.template_commit, main_commit)
    return Result(main_commit, record, image, template)


# --- The tracking issue ------------------------------------------------------


def quote(text: str) -> str:
    """Render untrusted text as an inert, single-line code span.

    The code span already stops mentions, references and markdown. The
    zero-width spaces keep that true if the text is ever copied out of it, and
    stop a runner from reading a printed line as a workflow command.
    """
    text = "".join(
        " " if char.isspace() else char for char in text
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    text = " ".join(text.replace("`", "'").split())
    if len(text) > 120:
        text = text[:119] + "\u2026"
    text = re.sub(r"(?i)(@|#|:(?=[:/])|\bGH(?=-\d))", "\\1\u200b", text)
    return f"`{text or '(empty)'}`"


def _commit_link(sha: str) -> str:
    return f"[`{sha[:12]}`](https://github.com/{REPOSITORY}/commit/{sha})"


def _bullets(lines: list[str]) -> list[str]:
    listed = [f"- {line}" for line in lines[:MAX_LISTED]]
    if len(lines) > MAX_LISTED:
        listed.append(f"- and {len(lines) - MAX_LISTED} more")
    return listed


def _template_label(record: Record) -> str:
    if record.template_commit is None:
        return "unknown (not recorded), so template drift is not checked"
    return _commit_link(record.template_commit)


def render(result: Result) -> str:
    """Return the issue body for a deployment that is behind or unrecorded."""
    if result.record is None:
        return "\n".join([
            MARKER,
            "No successful cloud deployment has been recorded, so whether the live "
            "deployment matches `main` is **unknown**.",
            "",
            "**Next step (owner):** record what is running now. This reads the running "
            "commit and does not touch Azure:",
            "",
            "```sh",
            ".venv/bin/python scripts/deploy_cloud.py --record-only",
            "```",
            "",
            "Add `--template-commit FULL_COMMIT_SHA` only if you know which commit's "
            "`infra/azure/main.bicep` was last deployed.",
        ])
    lines = [
        MARKER,
        "The recorded cloud deployment is behind `main`.",
        "",
        f"- Running image commit: {_commit_link(result.record.image_commit)}",
        f"- Deployed template commit: {_template_label(result.record)}",
        f"- `main` commit: {_commit_link(result.main_commit)}",
    ]
    for title, drift in (("Image", result.image), ("Template", result.template)):
        if drift.paths:
            lines += ["", f"### {title} commits not deployed", ""]
            lines += _bullets([f"{_commit_link(s)} {quote(t)}" for s, t in drift.commits])
            lines += ["", "Changed files:", "", *_bullets([quote(p) for p in drift.paths])]
    # Always --always-deploy: without it deploy_cloud.py stops, successfully, when
    # the local pins need no change. They can be current while the record is older,
    # for example after a rollback. Pins that are behind are still updated first.
    lines += [
        "",
        "**Next step (owner):** from a clean, current checkout of `main`:",
        "",
        "```sh",
        ".venv/bin/python scripts/deploy_cloud.py infra/azure/main.local.bicepparam \\",
        '  --resource-group "$RESOURCE_GROUP" --always-deploy',
        "```",
        "",
        "If this was already deployed by hand, run "
        "`.venv/bin/python scripts/deploy_cloud.py --record-only` instead "
        "(see `infra/azure/DEPLOY.md`).",
    ]
    return "\n".join(lines)


def tracking_issues() -> list[dict[str, Any]]:
    """Return this workflow's own issues, open ones first, then newest first.

    Anyone can file an issue carrying the marker, so authorship decides.
    """
    issues = api_list(
        f"repos/{REPOSITORY}/issues?state=all&creator=github-actions%5Bbot%5D"
    )
    owned = [
        issue for issue in issues
        if (issue.get("user") or {}).get("login") == BOT_LOGIN
        and (issue.get("user") or {}).get("type") == "Bot"
        and "pull_request" not in issue
        and (issue.get("body") or "").startswith(MARKER)
    ]
    try:
        return sorted(owned, key=lambda i: (i["state"] == "open", i["number"]), reverse=True)
    except (KeyError, TypeError) as exc:
        raise DriftError("gh returned an invalid issue") from exc


def _normalized(body: str) -> str:
    return body.replace("\r\n", "\n").strip()


def sync_issue(result: Result) -> str:
    issues = tracking_issues()
    base = f"repos/{REPOSITORY}/issues"
    if result.current:
        assert result.record is not None
        open_issues = [issue for issue in issues if issue["state"] == "open"]
        for issue in open_issues:
            path = f"{base}/{int(issue['number'])}"
            # Close first: a failure here must not add a comment on every run.
            api_write("PATCH", path, {"state": "closed", "state_reason": "completed"})
            api_write("POST", f"{path}/comments", {"body": (
                "The recorded cloud deployment is current with `main` at "
                f"{_commit_link(result.main_commit)}.\n\n"
                f"- Running image commit: {_commit_link(result.record.image_commit)}\n"
                f"- Deployed template commit: {_template_label(result.record)}"
            )})
        return "closed" if open_issues else "nothing to close"
    body = render(result)
    if not issues:
        api_write("POST", base, {"title": TITLE, "body": body})
        return "created"
    issue = issues[0]
    path = f"{base}/{int(issue['number'])}"
    if issue["state"] != "open":
        api_write("PATCH", path, {"state": "open", "body": body})
        return "reopened"
    if _normalized(issue["body"]) == _normalized(body):
        return "unchanged"
    api_write("PATCH", path, {"body": body})
    return "updated"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--update-issue", action="store_true",
        help="create, update or close the tracking issue (used by the workflow)",
    )
    args = parser.parse_args(argv)
    try:
        result = compare(args.repo_root.resolve(), latest_record())
        if result.current:
            print("status: current")
            print(f"template commit: {result.record.template_commit or 'unknown'}")
        else:
            print("status: " + ("behind" if result.record else "no deployment record"))
            print(render(result))
        if args.update_issue:
            print(f"tracking issue: {sync_issue(result)}")
    except DriftError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
