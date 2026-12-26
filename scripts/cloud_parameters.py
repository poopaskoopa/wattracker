"""Read the cloud settings in a `.bicepparam` file, or refuse the file.

Every tool that acts on the parameter file (`check_cloud_image_drift.py`,
`deploy_cloud.py` and `check_running_images.py`) reads it here, so they cannot
disagree about which settings are active.  This is not a Bicep parser.  It
accepts a small part of the language, one statement per line:

* blank lines and `//` comments, also after a statement;
* one `using './main.bicep'`;
* `param NAME = VALUE`, each name once.  VALUE is a single-quoted string without
  `${...}`, a whole number, `true`, `false`, `null`, or a function call on such
  values, for example `readEnvironmentVariable('NAME')`.

The six settings below must be plain values: a function call, an escape or a `$`
is refused.  Everything else is refused too, because it can hide or replace a
setting: block comments, multi-line strings, `var`, `import`, `extends`, a value
taken from a variable, double quotes, a statement over several lines, hidden
characters.  Errors name the setting or the kind of syntax and the line, never
what the line contains.
"""

import re
from pathlib import Path
from typing import NamedTuple

IMAGES = ("readImage", "syncImage")
_DOMAINS = ("readCustomDomain", "syncCustomDomain")
_LOCK = "restrictIngressToCloudflare"
SETTINGS = (*IMAGES, *_DOMAINS, "customDomainCertificateName", _LOCK)

_STRING = r"'(?:[^'\\$]|\\(?:[\\'nrt$]|u\{[0-9a-fA-F]{1,6}\})|\$(?!\{))*'"
_TOKEN_RE = re.compile(
    rf"(?P<string>{_STRING})|(?P<word>[A-Za-z_][A-Za-z0-9_]*)|(?P<number>-?[0-9]+)|(?P<mark>[=(),.])"
)
_PLAIN_STRING_RE = re.compile(r"'[^'\\$]*'")
# The last label starts with a letter, so that no spelling of an IP address fits.
_HOST_RE = re.compile(
    r"\A(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)


class ParameterError(Exception):
    """The file cannot be read with certainty.  The text is safe to print."""


class CloudParameters(NamedTuple):
    """The active settings.  ``None`` means that the file does not set it."""

    read_image: "str | None"
    sync_image: "str | None"
    read_domain: "str | None"
    sync_domain: "str | None"
    certificate_name: "str | None"
    restrict_ingress: bool
    image_spans: tuple  # byte positions of the two image values, in file order

    @property
    def locked_read_endpoint(self) -> "str | None":
        """The only read endpoint that answers when ingress is restricted.

        ``None`` when it is not.  With the restriction on, Azure refuses the
        generated hostname from anywhere but Cloudflare.
        """

        return f"https://{self.read_domain}" if self.restrict_ingress else None


class _Token(NamedTuple):
    kind: str
    text: str
    start: int


def _tokens(line: str, number: int) -> "list[_Token]":
    """One line as tokens, without spaces and the `//` comment."""

    tokens = []
    position = 0
    while position < len(line):
        if line[position] in " \t":
            position += 1
            continue
        if line.startswith("//", position):
            break
        if line.startswith("/*", position):
            raise ParameterError(
                f"line {number} has a block comment (/* */); put // before each line instead"
            )
        if line.startswith("'''", position):
            raise ParameterError(f"line {number} has a multi-line string ('''), which is not supported")
        match = _TOKEN_RE.match(line, position)
        if match is None:
            what = "quoted text" if line[position] == "'" else "syntax"
            raise ParameterError(f"line {number} has {what} that is not supported")
        tokens.append(_Token(str(match.lastgroup), match.group(), position))
        position = match.end()
    return tokens


def _value_end(tokens: "list[_Token]", index: int) -> int:
    """The index after one supported value, or -1."""

    def mark(at: int) -> str:
        return tokens[at].text if at < len(tokens) and tokens[at].kind == "mark" else ""

    if index >= len(tokens):
        return -1
    token = tokens[index]
    index += 1
    if token.kind in ("string", "number") or (
        token.text in ("true", "false", "null") and mark(index) not in (".", "(")
    ):
        return index
    if token.kind != "word":
        return -1
    while mark(index) == ".":
        if index + 1 >= len(tokens) or tokens[index + 1].kind != "word":
            return -1
        index += 2
    if mark(index) != "(":
        return -1  # a variable
    if mark(index + 1) == ")":
        return index + 2
    while True:
        index = _value_end(tokens, index + 1)
        if index < 0 or mark(index) not in (",", ")"):
            return -1
        if mark(index) == ")":
            return index + 1


def _using(tokens: "list[_Token]", number: int) -> None:
    if [token.kind for token in tokens] != ["word", "string"] or tokens[1].text not in (
        "'./main.bicep'", "'main.bicep'",
    ):
        raise ParameterError(f"line {number} must be: using './main.bicep'")


def _setting_value(name: str, tokens: "list[_Token]", number: int) -> str:
    """The text of a setting's plain value, quotes removed."""

    token = tokens[3] if len(tokens) == 4 else None
    if name == _LOCK:
        if token is None or token.text not in ("true", "false"):
            raise ParameterError(f"{name} on line {number} must be true or false, without quotes")
        return token.text
    if token is None or not _PLAIN_STRING_RE.fullmatch(token.text):
        raise ParameterError(f"{name} on line {number} must be a plain value in single quotes")
    return token.text[1:-1]


def _domain(name: str, value: "str | None") -> "str | None":
    value = value or ""
    host = value.lower()
    # Before lower(), which turns some other characters into plain letters.
    if value and not (value.isascii() and _HOST_RE.fullmatch(host)):
        raise ParameterError(
            f"{name} must be a bare hostname such as cloud.example.com, "
            "without a scheme, port, path or spaces"
        )
    return host or None


def parse(contents: bytes) -> CloudParameters:
    """The active settings of a parameter file, or :class:`ParameterError`."""

    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError:
        raise ParameterError("the file is not UTF-8 text") from None
    known = {name.lower(): name for name in SETTINGS}
    seen: "set[str]" = set()
    values: "dict[str, str]" = {}
    spans = []
    line_start = 0
    # Not splitlines(): it also splits at characters that Bicep does not treat as
    # the end of a line.
    for number, line in enumerate(text.split("\n"), start=1):
        next_start = line_start + len(line.encode("utf-8")) + 1
        line = line[:-1] if line.endswith("\r") else line
        if not line.replace("\t", "").isprintable():
            raise ParameterError(f"line {number} has a hidden or unusual character")
        tokens = _tokens(line, number)
        kind = tokens[0].text if tokens else ""
        if kind == "using":
            _using(tokens, number)
            if kind in seen:
                raise ParameterError("the file has more than one using line")
            seen.add(kind)
        elif kind == "param":
            name = tokens[1].text if len(tokens) > 1 and tokens[1].kind == "word" else ""
            setting = known.get(name.lower())
            label = setting or "a parameter"
            if setting is not None and name != setting:
                raise ParameterError(f"line {number} spells {setting} with other capital letters")
            key = f"param {name.lower()}"
            if name and key in seen:
                raise ParameterError(f"the file sets {label} more than once (line {number})")
            seen.add(key)
            if not name or len(tokens) < 4 or tokens[2].text != "=":
                raise ParameterError(f"line {number} must set {label} to a value on the same line")
            if setting is not None:
                values[setting] = _setting_value(setting, tokens, number)
                if setting in IMAGES:
                    start = line_start + len(line[: tokens[3].start + 1].encode("utf-8"))
                    spans.append((start, start + len(values[setting].encode("utf-8"))))
            elif _value_end(tokens, 3) != len(tokens):
                raise ParameterError(
                    f"line {number} sets a parameter to something other than a plain value "
                    "or a call such as readEnvironmentVariable('NAME')"
                )
        elif tokens:
            raise ParameterError(f"line {number} is not a comment, using or param line")
        line_start = next_start

    result = CloudParameters(
        read_image=values.get("readImage"),
        sync_image=values.get("syncImage"),
        read_domain=_domain("readCustomDomain", values.get("readCustomDomain")),
        sync_domain=_domain("syncCustomDomain", values.get("syncCustomDomain")),
        certificate_name=values.get("customDomainCertificateName") or None,
        restrict_ingress=values.get(_LOCK) == "true",
        image_spans=tuple(spans),
    )
    if result.restrict_ingress and result.read_domain is None:
        raise ParameterError(f"{_LOCK} needs readCustomDomain")
    return result


def read(path: "str | Path") -> bytes:
    """The bytes of a parameter file, which must be a regular file."""

    path = Path(path)
    try:
        if not path.is_file():
            raise ParameterError("it does not exist or is not a regular file")
        return path.read_bytes()
    except OSError as exc:
        raise ParameterError(exc.strerror or "I/O error") from None


def load(path: "str | Path") -> CloudParameters:
    """Read and parse a parameter file."""

    return parse(read(path))


def replace_images(contents: bytes, image_ref: str) -> bytes:
    """``contents`` with both active image values changed and nothing else."""

    before = parse(contents)
    if len(before.image_spans) != len(IMAGES):
        raise ParameterError("the file must set readImage and syncImage")
    updated = bytearray(contents)
    for start, end in reversed(before.image_spans):
        updated[start:end] = image_ref.encode("ascii")
    after = parse(bytes(updated))
    if after._replace(image_spans=()) != before._replace(
        read_image=image_ref, sync_image=image_ref, image_spans=()
    ):
        raise ParameterError("the two image values could not be changed safely")
    return bytes(updated)
