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

import bisect
import http.client
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

COMPONENTS = ("Desktop", "Cloud", "iOS", "Android")

_EITHER = frozenset({"Desktop", "Cloud"})
# Exact paths, looked up before _PREFIXES. wattracker/cloud/ is one package with
# two sides: the server and its operator tools (Cloud), and the sync that the
# desktop app runs out of it (server.py -> desktop_sync). A file used on both
# sides may be answered for by either.
_FILES = {
    "wattracker/cloud/desktop_sync.py": frozenset({"Desktop"}),
    "wattracker/cloud/__init__.py": _EITHER,
    "wattracker/cloud/client.py": _EITHER,       # sync client; api.py uses its endpoint check
    "wattracker/cloud/credentials.py": _EITHER,  # writer keychain; admin.py uses its backend
    "wattracker/cloud/models.py": _EITHER,       # wire models, built by one side, parsed by the other
    "wattracker/cloud/security.py": _EITHER,     # request signing and its verification
    "wattracker/cloud/snapshot.py": _EITHER,     # publisher; the server loads it through client.py
    "Dockerfile.cloud": frozenset({"Cloud"}),
    # The local server's image and launchers.
    "Dockerfile": frozenset({"Desktop"}),
    "docker-compose.yml": frozenset({"Desktop"}),
    "start.sh": frozenset({"Desktop"}),
    "stop.sh": frozenset({"Desktop"}),
    # Dependencies of both, beside pytest and packaging settings.
    "pyproject.toml": _EITHER,
}
# Often edited for tooling alone, so a change here does not rule out `n/a`.
_NEVER_FORCES = frozenset({"pyproject.toml"})
_PREFIXES = (
    ("ios/", "iOS"),
    ("android/", "Android"),
    ("wattracker/cloud/", "Cloud"),
    ("infra/", "Cloud"),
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
# it can sit in a bulleted list, and optionally with the name in bold.
_LINE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?(desktop|cloud|ios|android)(?::\*\*|\*\*:|:)(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_THIS_PR = re.compile(r"this pr\b", re.IGNORECASE)
# `#N` for this repository. `owner/repo#N` names some other repository's issue
# and `&#39;` is an HTML entity; neither is a reference here.
_ISSUE_REF = re.compile(r"(?<![\w&])#([0-9]+)(?!\w)")
# `n/a` and a reason. A bare `n/a`, `n/a.` or `n/abc` is not a reason
# (`n/a, <reason>` and `n/a—<reason>` are fine), and neither is a placeholder.
_NA = re.compile(r"n/a(?!\w)", re.IGNORECASE)
_NOT_APPLICABLE = re.compile(r"n/a(?:[,:;.]?[ \t]+|[—–])(.+)", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"<[^<>]*>|\b(?:todo|tbd)\b", re.IGNORECASE)
_WORD = re.compile(r"[^\W_]{2,}|#[0-9]+")

# What visible_text() needs of Markdown's block structure, each matched at a
# column of one line. A backtick fence has no backtick after the opening run:
# "```x```" is inline code.
_FENCE = re.compile(r"(`{3,})[^`]*$|(~{3,})")
_PRE = re.compile(r"<pre(?=[ >]|$)", re.IGNORECASE)
_LIST_MARKER = re.compile(r"([-+*]|[0-9]{1,9}[.)])( +|$)")
_RULE = re.compile(r"([-*_])(?: *\1){2,} *$")
_HEADING = re.compile(r"#{1,6}(?: |$)")
_FENCE_RUN = re.compile(r"`{3,}|~{3,}")
_TAG = re.compile(r"</?[a-z]", re.IGNORECASE)
_COMMENT = re.compile(r"<!--")
# An escaped character or a code span, both stepped over, or a comment's start.
_INLINE = re.compile(r"\\.|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<!--")

# The body decides how many lookups happen, so it does not get to ask for many.
MAX_LOOKUPS = 20
_MAX_DIGITS = 9
_ATTEMPTS = 3

FAILURE = """\
This pull request changes product files:
{files}
so its description must say what it means for every component. Problems:

{problems}

End the description with four lines, each on a line of its own, for example:

  Desktop: this PR
  Cloud: #<N>
  iOS: #<N>
  Android: n/a - <reason>

Each value is one of:

  this PR         this pull request changes that component's product files
  #<N>            the issue or PR in this repository that carries the work
  n/a <reason>    why that component needs nothing
                  (for example: "n/a - server-only refactor, no client-visible change");
                  not valid for a component whose product files this one changes

The last line for each component counts, even when it is blank, so put the block
at the end and nothing that looks like `iOS: ...` after it. A line inside a
comment, a code block or a quote does not count; check that the ones above the
block are closed.

File the follow-up issue first, then reference it. An Android note goes on the
specific Android screen issue, not the epic. See docs/mobile-parity.md. Edit
the PR description; this check re-runs on edit."""


class LookupFailed(Exception):
    """GitHub did not say whether the reference exists."""


def components_of(path):
    """The components whose product code `path` is part of."""
    if _NOT_PRODUCT.fullmatch(path):
        return frozenset()
    if path in _FILES:
        return _FILES[path]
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


def _without_comments(line, inside, raw=False):
    """`line` minus HTML comments, and whether one is still open at its end.

    In `raw` HTML backticks and backslashes do not protect a `<!--`.
    """
    starts = _COMMENT if raw else _INLINE
    kept, pos = [], 0
    while True:
        if inside:
            end = line.find("-->", pos)
            if end < 0:
                return "".join(kept), True
            pos = end + 3
        found = starts.search(line, pos)
        while found and found.group() != "<!--":
            found = starts.search(line, found.end())
        if not found:
            return "".join(kept) + line[pos:], False
        kept.append(line[pos:found.start()])
        pos, inside = found.start() + 2, True  # +2: "<!-->" is a whole comment


def _name_only(line):
    """An impact line without its value, which counts as a blank one."""
    return line[:line.find(":") + 1]


def visible_text(body):
    """The body with every line blanked that is not its author's own statement.

    Those are HTML comments (the PR template explains the format inside one,
    examples and all), code blocks (fenced, indented or <pre>) and quotes. A
    line is blanked, never removed, so the text on either side cannot join up.

    Hiding too much is as bad as too little: were an empty block swallowed, a
    summary bullet above it would answer. So this starts and ends each construct
    where GitHub does. In particular a fence indented four columns past its list
    item is not a fence, and one inside a list item ends with the item. What is
    never closed runs to the end of the body, but an empty impact line in there
    is kept: it is the block, swallowed by a slip further up.

    Some lines are neither clearly hidden nor clearly statements. There an impact
    line keeps its name and loses its value, so it does not answer and no earlier
    line does. These are the lines
    - between a `<!--` that carries on a paragraph and the next `-->`: GitHub
      shows them if the paragraph ends first;
    - between two runs of "```" or "~~~" of which the first does not open a fence,
      for its indentation or a backtick after it: they may be a code span;
    - that carry on a quoted paragraph without a `>`;
    - that carry on a paragraph but are indented like code.
    """
    lines = [line.expandtabs(4) for line in re.sub(r"\r\n?", "\n", body or "").split("\n")]
    last = {mark: max((i for i, line in enumerate(lines) if mark in line), default=-1)
            for mark in ("-->", "```", "~~~")}
    shown = []
    items = []         # content column of each open list item, outermost first
    empty_item = False  # whether the line above was a bare list marker
    paragraph = False  # whether the line above was paragraph text...
    quoted = False     # ...in a quote
    fence = None       # (character, length) of the open fence; ("pre", 0) for <pre>
    comment = None     # "block"; or, begun mid-line, "inline" (its paragraph also
                       # ends it) or "stray" (only `-->` does)
    opened = 0         # the line the latest fence or comment began on
    raw = False        # whether this may be an HTML block, which a blank line ends
    doubtful = ""      # what ends the current run of doubtful lines, if in one
    ending = False     # whether the line above had it
    for number, line in enumerate(lines):
        shown.append("")
        doubtful = "" if ending else doubtful
        ending = bool(doubtful) and doubtful in line
        begun = "inline" if number < last["-->"] else "stray"
        col = len(line) - len(line.lstrip(" "))
        blank = col == len(line)
        depth = len(items) if blank else bisect.bisect_right(items, col)
        base = items[depth - 1] if depth else 0
        code = col - base >= 4

        if fence and depth == len(items):
            char, length = fence
            run = line.strip(" ")
            if char == "pre":
                closed = "</pre>" in line.lower()
            else:
                closed = not code and len(run) >= length and not run.strip(char)
            fence = None if closed else fence
            continue
        fence = None  # or the list item it was in has ended

        marker = None if code else _LIST_MARKER.match(line, col)
        if (marker and paragraph and not quoted and depth == len(items)
                and (marker.end() == len(line) or marker.group(1)[:-1] not in ("", "1"))):
            marker = None  # an empty item, or one numbered 2, cannot interrupt a paragraph
        starts_block = not code and bool(
            marker or line.startswith((">", "<!--"), col) or _FENCE.match(line, col)
            or _PRE.match(line, col) or _HEADING.match(line, col) or _RULE.match(line, col))

        if comment == "inline" and (blank or starts_block):
            comment, ending, doubtful = None, False, "" if "-->" in line else "-->"
        if comment:
            rest, still_open = _without_comments(line, True)
            if not still_open:
                shown[-1], comment = rest, None
            elif comment != "block":
                shown[-1] = _name_only(line)
            continue
        if blank:
            if empty_item:
                items.pop()  # nothing after the blank line belongs to it
            paragraph = empty_item = raw = False
            continue
        empty_item = False
        raw = raw or bool(_TAG.match(line, col))
        run = _FENCE_RUN.match(line, col)
        if (run and not doubtful and (code or not _FENCE.match(line, col))
                and number < last[run.group()[:3]] and line.find(run.group(), run.end()) < 0):
            doubtful = run.group()
        if starts_block or not paragraph:
            paragraph = quoted = False
            del items[depth:]  # else the line carries on a paragraph, however indented
        if code:
            if paragraph:
                shown[-1] = _name_only(line)
                if _without_comments(line, False, raw)[1]:
                    comment, opened = begun, number
            continue

        # Step over list markers to the content, which may itself start a block.
        rule = _RULE.match(line, col)
        while marker and not rule:
            char, col = line[col], marker.end()
            wide = len(marker.group(2)) > 4 or col == len(line)
            items.append(marker.end(1) + 1 if wide else col)
            code = col - items[-1] >= 4
            marker = None if code else _LIST_MARKER.match(line, col)
            # A failed _RULE need not be retried on the same character.
            rule = marker and line[col] != char and _RULE.match(line, col)
        empty_item = col == len(line)
        if code or rule or empty_item:
            continue

        opening = _FENCE.match(line, col)
        if opening:
            run = opening.group(1) or opening.group(2)
            fence, opened = (run[0], len(run)), number
            continue
        if _PRE.match(line, col):
            fence, opened = None if "</pre>" in line.lower() else ("pre", 0), number
            continue
        quote = line.startswith(">", col)
        if quote:
            quoted = True
            col = len(line) - len(line[col:].lstrip("> "))
        block = line.startswith("<!--", col)
        rest, still_open = _without_comments(line, False, raw)
        if still_open:
            opened = number
            comment = begun if not block else "stray" if quote else "block"
        if not quote:
            shown[-1] = _name_only(rest) if quoted or doubtful else rest
        paragraph = not (block or col == len(line) or _FENCE.match(line, col)
                         or _HEADING.match(line, col))
    if fence or comment:
        for number in range(opened + 1, len(lines)):
            impact = _LINE.match(lines[number])
            if impact and not impact.group(2).strip():
                shown[number] = lines[number]
    return "\n".join(shown)


def impact_lines(body):
    """The value on the last visible line for each component; "" when absent.

    The last line decides even when it is blank: a summary bullet such as
    "- iOS: same as #502" must not answer for an unfilled block below it.
    """
    values = dict.fromkeys(COMPONENTS, "")
    names = {name.lower(): name for name in COMPONENTS}
    for match in _LINE.finditer(visible_text(body)):
        # Backticks are formatting: "`n/a` - reason" reads as "n/a - reason".
        values[names[match.group(1).lower()]] = match.group(2).replace("`", "").strip()
    return values


def _has_reason(value):
    match = _NOT_APPLICABLE.fullmatch(value)
    return bool(match) and bool(_WORD.search(_PLACEHOLDER.sub("", match.group(1))))


def _shown(paths, limit):
    """Paths for the log. ascii(): a newline in one could forge a workflow command."""
    listed = [ascii(p)[1:-1] for p in paths[:limit]]
    if len(paths) > limit:
        listed.append(f"... and {len(paths) - limit} more")
    return listed


def _problem(name, value, paths, own_number, exists):
    """Why `value` does not answer for `name`, or None when it does."""
    refs = list(dict.fromkeys(n.lstrip("0") or "0" for n in _ISSUE_REF.findall(value)))
    not_applicable = bool(_NA.match(value))
    if not_applicable and not _has_reason(value):
        return "`n/a` needs a real reason after it"
    own_files = [p for p in paths if components_of(p) == {name}]
    if not_applicable and own_files:
        return (f"it says `n/a`, but this pull request changes {name} files: "
                f"{', '.join(_shown(own_files, 3))}. If the change is internal to "
                f"{name}, `this PR` is the answer")
    this_pr = bool(_THIS_PR.match(value))
    if not (not_applicable or this_pr or refs):
        return "the value must be `this PR`, `#<N>`, or `n/a <reason>`"
    # Naming this pull request's own number is `this PR` by another spelling.
    if this_pr or (not not_applicable and refs == [own_number]):
        if not any(name in components_of(p) for p in paths):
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
    """Every way the description fails to answer for the components."""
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
    values = impact_lines(body)
    for name, value in values.items():
        if not value:
            problems.append(f"{name}: the last `{name}:` line is blank, or there is none")
            continue
        problem = _problem(name, value, paths, own_number, lookup)
        if problem:
            problems.append(f"{name}: {problem}")
    either = [p for p in paths if components_of(p) == _EITHER and p not in _NEVER_FORCES]
    if either and all(_NA.match(values[name]) for name in _EITHER):
        problems.append("Desktop, Cloud: both say `n/a`, but this pull request changes files "
                        f"used on both sides: {', '.join(_shown(either, 3))}. At least one "
                        "must be `this PR` or `#<N>`")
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
                with opener.open(request, timeout=10) as response:
                    if response.status == 200:
                        return True
                    # A 202 or 204 says nothing about the issue, and asking
                    # again would not change what the API means by it.
                    reason = f"the GitHub API answered HTTP {response.status}"
                    break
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
    files = "".join(f"  {p}\n" for p in _shown(product, 10))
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
