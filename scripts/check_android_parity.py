#!/usr/bin/env python3
"""Fail a product pull request that does not answer for all four components.

A feature starts in one component - usually the desktop app - and the matching
work in the cloud, iOS or Android used to depend on someone remembering to ask.
This makes the answer part of the pull request: one that touches product code
must say, in its body, what it means for each of Desktop, Cloud, iOS and
Android. docs/mobile-parity.md has the rules this enforces.

The file keeps the name it had when it only asked about Android.

Run by .github/workflows/mobile-parity.yml. The PR body arrives through the
PR_BODY environment variable, never through the workflow's `run:` text, and the
changed files come from `git diff` between BASE_SHA and HEAD_SHA. The body is
attacker-controlled, so it is never echoed: only component names and digits
taken from it are printed.
"""

import http.client
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

COMPONENTS = ("Desktop", "Cloud", "iOS", "Android")

# wattracker/cloud/ is one package with two sides. Everything in it is Cloud
# (the server the containers run) except the modules below. The desktop app
# imports the package too (server.py -> desktop_sync), so a change to a module
# both sides run counts for either.
_DESKTOP_CLOUD_MODULES = frozenset({
    "wattracker/cloud/desktop_sync.py",  # the desktop's sync coordinator
    "wattracker/cloud/snapshot.py",      # reads the desktop's SQLite database
})
_SHARED_CLOUD_MODULES = frozenset({
    "wattracker/cloud/__init__.py",
    "wattracker/cloud/client.py",       # sync client; api.py uses its endpoint check
    "wattracker/cloud/credentials.py",  # writer keychain; admin.py uses its backend
    "wattracker/cloud/models.py",       # wire models, built by one side, parsed by the other
    "wattracker/cloud/security.py",     # request signing and its verification
})
_PREFIXES = (
    ("ios/", "iOS"),
    ("android/", "Android"),
    ("wattracker/cloud/", "Cloud"),
    ("infra/", "Cloud"),
    ("Dockerfile.cloud", "Cloud"),
    ("wattracker/", "Desktop"),
    ("wattracker_connector/", "Desktop"),
    ("packaging/", "Desktop"),
)
# Shared by every client and owned by none: obliges the block, but does not
# make `this PR` true of any component.
_VECTORS = "tests/vectors/"
# Inside a component's tree, but not something it ships.
_NOT_PRODUCT = re.compile(
    r".*\.md"
    r"|(?:.*/)?\.gitignore"
    r"|ios/WatTracker/WatTrackerTests/.*"
    r"|android/(?:[^/]+/)+src/(?:test|androidTest)[^/]*/.*",
    re.DOTALL,
)

# A line of its own: `<Component>: <value>`, optionally after a list marker so
# it can sit in a bulleted summary.
_LINE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(desktop|cloud|ios|android):(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_THIS_PR = re.compile(r"this pr\b", re.IGNORECASE)
# `#N` for this repository. `owner/repo#N` names some other repository's issue
# and `&#39;` is an HTML entity; neither is a reference here.
_ISSUE_REF = re.compile(r"(?<![\w&])#([0-9]+)(?!\w)")
# `n/a` and a reason. A bare `n/a`, `n/a.` or `n/abc` is not a reason
# (`n/a, <reason>` is fine), and neither is a placeholder.
_NA = re.compile(r"n/a(?!\w)", re.IGNORECASE)
_NOT_APPLICABLE = re.compile(r"n/a[,:;.]?[ \t]+(.+)", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"<[^<>]*>|\b(?:todo|tbd)\b", re.IGNORECASE)
_WORD = re.compile(r"[^\W_]{2,}|#[0-9]+")
# Text a reader does not see as a statement: HTML comments (the PR template
# explains the format inside one, examples and all) and fenced code blocks.
# An unclosed comment or fence runs to the end of the body, as it renders.
_HIDDEN = re.compile(r"<!--.*?(?:-->|\Z)|^[ \t]*```.*?(?:^[ \t]*```|\Z)", re.DOTALL | re.MULTILINE)

# The body decides how many lookups happen, so it does not get to ask for many.
MAX_LOOKUPS = 20
_MAX_DIGITS = 9
_ATTEMPTS = 3

FAILURE = """\
This pull request changes product files:
{files}
so its description must say what it means for every component. Problems:

{problems}

Put four lines in the description, each on a line of its own, for example:

  Desktop: this PR
  Cloud: #<N>
  iOS: #<N>
  Android: n/a - <reason>

Each value is one of:

  this PR         this pull request changes that component's product files
  #<N>            the issue or PR in this repository that carries the work
  n/a <reason>    why that component needs nothing
                  (for example: "n/a - server-only refactor, no client-visible change")

File the follow-up issue first, then reference it. An Android note goes on the
specific Android screen issue, not the epic. See docs/mobile-parity.md. Edit
the PR description; this check re-runs on edit."""


class LookupFailed(Exception):
    """GitHub did not say whether the reference exists."""


def components_of(path):
    """The components whose product code `path` is part of."""
    if _NOT_PRODUCT.fullmatch(path):
        return frozenset()
    if path in _DESKTOP_CLOUD_MODULES:
        return frozenset({"Desktop"})
    if path in _SHARED_CLOUD_MODULES:
        return frozenset({"Desktop", "Cloud"})
    for prefix, component in _PREFIXES:
        if path.startswith(prefix):
            return frozenset({component})
    return frozenset()


def product_files(paths):
    """The changed paths that oblige the four lines, in input order."""
    return [
        p for p in paths
        if components_of(p) or (p.startswith(_VECTORS) and not _NOT_PRODUCT.fullmatch(p))
    ]


def impact_lines(body):
    """Every non-empty value given for each component, in body order."""
    values = {name: [] for name in COMPONENTS}
    names = {name.lower(): name for name in COMPONENTS}
    visible = _HIDDEN.sub("", (body or "").replace("\r\n", "\n"))
    for match in _LINE.finditer(visible):
        value = match.group(2).strip()
        if value:
            values[names[match.group(1).lower()]].append(value)
    return values


def _has_reason(value):
    match = _NOT_APPLICABLE.fullmatch(value)
    return bool(match) and bool(_WORD.search(_PLACEHOLDER.sub("", match.group(1))))


def _problem(name, value, touched, own_number, exists):
    """Why `value` does not answer for `name`, or None when it does."""
    refs = list(dict.fromkeys(n.lstrip("0") or "0" for n in _ISSUE_REF.findall(value)))
    not_applicable = bool(_NA.match(value))
    if not_applicable and not _has_reason(value):
        return "`n/a` needs a real reason after it"
    this_pr = bool(_THIS_PR.match(value))
    if not (not_applicable or this_pr or refs):
        return "the value must be `this PR`, `#<N>`, or `n/a <reason>`"
    # Naming this pull request's own number is `this PR` by another spelling.
    if this_pr or (not not_applicable and refs == [own_number]):
        if name not in touched:
            return (f"it says `this PR`, but this pull request changes no {name} "
                    "product files (docs and tests do not count)")
    for number in refs:
        if number == own_number:
            continue
        try:
            found = exists(number)
        except LookupFailed as exc:
            return f"could not verify #{number[:_MAX_DIGITS]}: {exc}"
        if not found:
            shown = number if len(number) <= _MAX_DIGITS else f"{number[:_MAX_DIGITS]}..."
            return f"#{shown} is not an issue or pull request in this repository"
    return None


def find_problems(paths, body, exists, own_number=None):
    """One message per component that is not answered for."""
    touched = frozenset().union(*(components_of(p) for p in paths))
    cache = {}

    def lookup(number):
        if len(number) > _MAX_DIGITS:
            return False
        if number not in cache:
            if len(cache) >= MAX_LOOKUPS:
                raise LookupFailed(
                    f"the description references more than {MAX_LOOKUPS} numbers; "
                    "name only the issue that carries the work")
            try:
                cache[number] = exists(number)
            except LookupFailed as exc:
                cache[number] = exc
        if isinstance(cache[number], LookupFailed):
            raise cache[number]
        return cache[number]

    problems = []
    for name, values in impact_lines(body).items():
        if not values:
            problems.append(f"{name}: no `{name}:` line, or nothing after it")
            continue
        # One good line is enough: prose such as "- iOS: now shows X" elsewhere
        # in the description also looks like an impact line. When none is good,
        # report the last, because the template puts the block at the end.
        for value in values:
            problem = _problem(name, value, touched, own_number, lookup)
            if problem is None:
                break
        else:
            problems.append(f"{name}: {problem}")
    return problems


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_lookup(env, opener=None, sleep=time.sleep):
    """Return exists(number), backed by GitHub's issues endpoint.

    That endpoint answers for pull requests too. 404, 410 (deleted) and a
    redirect (transferred to another repository) mean the number is not here.
    Anything else that is not a 200 raises LookupFailed, after retrying what
    may be transient. Later lookups then fail with the same reason at once, so
    an outage cannot run the job into its timeout before it says what is wrong.
    """
    opener = opener or urllib.request.build_opener(_NoRedirect)
    base = env.get("GITHUB_API_URL") or "https://api.github.com"

    outage = None

    def exists(number):
        nonlocal outage
        if outage:
            raise LookupFailed(outage)
        repository, token = env.get("GITHUB_REPOSITORY"), env.get("GITHUB_TOKEN")
        if not repository or not token:
            raise LookupFailed("GITHUB_REPOSITORY and GITHUB_TOKEN are not both set")
        request = urllib.request.Request(
            f"{base}/repos/{repository}/issues/{number}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "pr-impact-check",
            },
        )
        for attempt in range(_ATTEMPTS):
            if attempt:
                sleep(2 ** attempt)
            try:
                with opener.open(request, timeout=10):
                    return True
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code in (301, 302, 307, 308, 404, 410):
                    return False
                reason = f"the GitHub API answered HTTP {exc.code}"
                if exc.code < 500 and exc.code != 429:
                    break
            except (OSError, http.client.HTTPException) as exc:  # URLError, timeouts, resets
                reason = f"the GitHub API was unreachable ({type(exc).__name__})"
        # Fail closed: a pass would say the reference was checked. Re-running
        # the job costs nothing once the API is back.
        outage = f"{reason}. This is not a problem with the description; re-run the job"
        raise LookupFailed(outage)

    return exists


def changed_files(base, head):
    # --no-renames: a file moved out of ios/ must list its old path too, or
    # moving it would be a way past this check. -z: without it git quotes a
    # non-ASCII path, and `"ios/...` matches no prefix.
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", f"{base}...{head}"],
        capture_output=True, check=True,
    )
    return [os.fsdecode(name) for name in result.stdout.split(b"\0") if name]


def check(paths, body, exists, own_number=None):
    """Return a failure message, or None when the pull request passes."""
    product = product_files(paths)
    if not product:
        return None
    problems = find_problems(paths, body, exists, own_number)
    if not problems:
        return None
    # ascii(): a path may hold a newline, which could forge a workflow command.
    files = "".join(f"  {ascii(p)[1:-1]}\n" for p in product[:10])
    if len(product) > 10:
        files += f"  ... and {len(product) - 10} more\n"
    return FAILURE.format(files=files, problems="\n".join(f"  - {p}" for p in problems))


def main(env=None, paths=None, exists=None):
    env = os.environ if env is None else env
    if paths is None:
        paths = changed_files(env["BASE_SHA"], env["HEAD_SHA"])
    exists = exists or github_lookup(env)
    failure = check(paths, env.get("PR_BODY", ""), exists, env.get("PR_NUMBER"))
    if failure:
        print("::error title=PR impact block incomplete::"
              "PR description needs valid Desktop, Cloud, iOS and Android lines; see the log.")
        print(failure)
        return 1
    print("All four components are answered for." if product_files(paths)
          else "No product files changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
