import copy
import hashlib
import importlib.util
import io
import json
import re
import urllib.error
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_cloud_image_drift", ROOT / "scripts" / "check_cloud_image_drift.py"
)
drift = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(drift)

PUBLISHED = "1" * 40
MAIN = "2" * 40
PLATFORM = "sha256:" + "c" * 64
PROVENANCE = {
    "predicateType": "https://slsa.dev/provenance/v1",
    "subject": [{"digest": {"sha256": "c" * 64}}],
    "predicate": {
        "buildDefinition": {"externalParameters": {"request": {
            "args": {"build-arg:WATTRACKER_CLOUD_COMMIT": PUBLISHED},
        }}},
        "runDetails": {
            "builder": {
                "id": "https://github.com/poopaskoopa/wattracker/actions/runs/42/attempts/2"
            },
            "metadata": {"buildkit_metadata": {"vcs": {"revision": PUBLISHED}}},
        },
    },
}
RUN = {
    "id": 42, "run_attempt": 2, "path": ".github/workflows/cloud-publish.yml",
    "head_branch": "main", "head_sha": PUBLISHED, "event": "push",
    "repository": {"full_name": "poopaskoopa/wattracker"},
    "head_repository": {"full_name": "poopaskoopa/wattracker"},
    "status": "completed", "conclusion": "success",
}


class Registry:
    """A content-addressed registry holding one image and its provenance."""

    def __init__(self, provenance=PROVENANCE, reference=PLATFORM):
        self.documents, self.requests = {}, []
        layer = self._add("blobs", provenance)
        attestation = self._add("manifests", {"layers": [{
            "digest": layer,
            "annotations": {"in-toto.io/predicate-type": "https://slsa.dev/provenance/v1"},
        }]})
        self.pin = self._add("manifests", {"manifests": [
            {"digest": PLATFORM},
            {"digest": attestation, "annotations": {
                "vnd.docker.reference.type": "attestation-manifest",
                "vnd.docker.reference.digest": reference,
            }},
        ]}).removeprefix("sha256:")

    def _add(self, kind, document):
        body = json.dumps(document).encode()
        digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        self.documents[f"https://ghcr.io/v2/poopaskoopa/wattracker-cloud/{kind}/{digest}"] = body
        return digest

    def fetch(self, url, *, token=None, accept=None):
        self.requests.append((url, token))
        if url.startswith("https://ghcr.io/token?"):
            return b'{"token": "anonymous"}'
        if url not in self.documents:
            raise drift.DriftError("pinned digest was not found in the image registry")
        return self.documents[url]


DIGEST = Registry().pin


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    registry = Registry()
    monkeypatch.setattr(drift, "_fetch", registry.fetch)
    return registry


def params(tmp_path, read, sync=None):
    path = tmp_path / "main.local.bicepparam"
    path.write_text(f"param readImage = '{read}'\nparam syncImage = '{sync or read}'\n")
    return path


def fake_gh(monkeypatch, main_sha=MAIN, ahead=3, behind=0):
    calls = []

    def run(args):
        calls.append(args)
        # Any log request fails here, as it does for real after 90 days.
        if args == ["api", "repos/poopaskoopa/wattracker/actions/runs/42/attempts/2"]:
            return json.dumps(RUN)
        if args[:2] == ["api", "repos/poopaskoopa/wattracker/commits/main"]:
            return json.dumps({"sha": main_sha})
        if args[:2] == ["api", f"repos/poopaskoopa/wattracker/compare/{PUBLISHED}...main"]:
            return json.dumps({"ahead_by": ahead, "behind_by": behind})
        raise AssertionError(args)

    monkeypatch.setattr(drift, "run_gh", run)
    return calls


def test_rejects_malformed_and_mismatched_parameters(tmp_path):
    with pytest.raises(drift.DriftError, match="same image"):
        drift.read_image_reference(params(tmp_path, "not-an-image", "other"))
    with pytest.raises(drift.DriftError, match="full sha256"):
        drift.read_image_reference(params(tmp_path, f"{drift.IMAGE}:latest"))


def test_fails_closed_for_unknown_digest_or_failing_gh(tmp_path, monkeypatch):
    with pytest.raises(drift.DriftError, match="not found"):
        drift.check(params(tmp_path, f"{drift.IMAGE}@sha256:{'f' * 64}"))
    path = params(tmp_path, f"{drift.IMAGE}@sha256:{DIGEST}")

    def fail(_args):
        raise drift.DriftError("gh failed")

    monkeypatch.setattr(drift, "run_gh", fail)
    with pytest.raises(drift.DriftError, match="gh failed"):
        drift.check(path)


def test_maps_digest_and_reports_ahead_behind(tmp_path, monkeypatch, capsys):
    calls = fake_gh(monkeypatch, ahead=6, behind=1)
    path = params(tmp_path, f"{drift.IMAGE}@sha256:{DIGEST}")
    assert drift.main([str(path), "--deployment-commit", PUBLISHED]) == 0
    output = capsys.readouterr().out
    assert PUBLISHED in output
    assert MAIN in output
    assert "publishing run: 42" in output
    assert "main ahead: 6; main behind: 1" in output
    assert not any("--log" in call for call in calls)


def test_rejects_deployment_commit_mismatch(tmp_path, monkeypatch):
    fake_gh(monkeypatch)
    path = params(tmp_path, f"{drift.IMAGE}@sha256:{DIGEST}")
    with pytest.raises(drift.DriftError, match="different commit"):
        drift.check(path, "f" * 40)


def test_missing_gh_is_a_user_facing_error(monkeypatch):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(drift.subprocess, "run", missing)
    with pytest.raises(drift.DriftError, match="install and authenticate"):
        drift.run_gh(["run", "list"])


def test_resolution_uses_a_fixed_number_of_requests_and_no_gh_token(monkeypatch, registry):
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    calls = fake_gh(monkeypatch)
    assert drift.resolve_published_run(DIGEST) == (42, PUBLISHED)
    assert len(registry.requests) == 4
    assert {token for _, token in registry.requests} == {None, "anonymous"}
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"id": 43}, {"run_attempt": 1}, {"path": ".github/workflows/cloud.yml"},
    {"head_branch": "topic"}, {"event": "pull_request"},
    {"repository": {"full_name": "mallory/wattracker"}},
    {"head_repository": {"full_name": "mallory/wattracker"}},
    {"status": "in_progress"}, {"conclusion": "failure"}, {"conclusion": None},
])
def test_only_a_successful_main_publishing_attempt_counts(monkeypatch, change):
    monkeypatch.setattr(drift, "run_gh", lambda _args: json.dumps({**RUN, **change}))
    with pytest.raises(drift.DriftError, match="not built by a successful main publishing run"):
        drift.resolve_published_run(DIGEST)


@pytest.mark.parametrize("head_sha", [MAIN, PUBLISHED[:7], None])
def test_the_run_and_the_image_must_name_the_same_full_commit(monkeypatch, head_sha):
    monkeypatch.setattr(drift, "run_gh", lambda _args: json.dumps({**RUN, "head_sha": head_sha}))
    with pytest.raises(drift.DriftError, match="different commits"):
        drift.resolve_published_run(DIGEST)


def _provenance(**changes):
    document = copy.deepcopy(PROVENANCE)
    details = document["predicate"]["runDetails"]
    request = document["predicate"]["buildDefinition"]["externalParameters"]["request"]
    if "builder" in changes:
        details["builder"]["id"] = changes["builder"]
    if "revision" in changes:
        details["metadata"]["buildkit_metadata"]["vcs"]["revision"] = changes["revision"]
    if "args" in changes:
        request["args"] = changes["args"]
        if changes["args"] is None:
            del request["args"]
    if "subject" in changes:
        document["subject"] = changes["subject"]
    return document


def _use(monkeypatch, registry):
    monkeypatch.setattr(drift, "_fetch", registry.fetch)
    return registry.pin


def test_images_older_than_the_build_argument_resolve(monkeypatch):
    fake_gh(monkeypatch)
    pin = _use(monkeypatch, Registry(_provenance(args=None)))
    assert drift.resolve_published_run(pin) == (42, PUBLISHED)


def test_an_abbreviated_commit_is_refused_even_when_all_agree(monkeypatch):
    short = PUBLISHED[:7]
    monkeypatch.setattr(drift, "run_gh", lambda _args: json.dumps({**RUN, "head_sha": short}))
    pin = _use(monkeypatch, Registry(_provenance(revision=short, args=None)))
    with pytest.raises(drift.DriftError, match="different commits"):
        drift.resolve_published_run(pin)


@pytest.mark.parametrize("change", [
    {"revision": MAIN},
    {"args": {"build-arg:WATTRACKER_CLOUD_COMMIT": MAIN}},
    {"revision": PUBLISHED[:7]},
])
def test_any_disagreeing_commit_in_the_image_is_refused(monkeypatch, change):
    fake_gh(monkeypatch)
    pin = _use(monkeypatch, Registry(_provenance(**change)))
    with pytest.raises(drift.DriftError, match="different commits"):
        drift.resolve_published_run(pin)


@pytest.mark.parametrize("registry", [
    Registry(_provenance(builder="")),
    Registry(_provenance(builder="https://github.com/mallory/wattracker/actions/runs/42/attempts/2")),
    Registry(_provenance(builder=PROVENANCE["predicate"]["runDetails"]["builder"]["id"] + "/x")),
    Registry(_provenance(subject=[{"digest": {"sha256": "d" * 64}}])),
    Registry(reference="sha256:" + "d" * 64),
    # Consistent provenance, but for an image the pinned index does not hold.
    Registry(_provenance(subject=[{"digest": {"sha256": "d" * 64}}]), "sha256:" + "d" * 64),
    Registry({"predicateType": "other"}),
    Registry([]),
])
def test_invalid_provenance_is_refused(monkeypatch, registry):
    fake_gh(monkeypatch)
    pin = _use(monkeypatch, registry)
    with pytest.raises(drift.DriftError, match="invalid build provenance"):
        drift.resolve_published_run(pin)


@pytest.mark.parametrize("kind", ["manifests", "blobs"])
def test_registry_content_must_match_its_digest(monkeypatch, registry, kind):
    fake_gh(monkeypatch)
    url = next(url for url in registry.documents if f"/{kind}/" in url)
    registry.documents[url] += b" "
    with pytest.raises(drift.DriftError, match="does not match its digest"):
        drift.resolve_published_run(DIGEST)


# The real fetcher, over a fake transport. Loaded apart from the autouse fake.
_FETCH = drift._fetch


class _Opener:
    def __init__(self, result):
        self.result, self.request = result, None

    def open(self, request, timeout):
        assert timeout
        self.request = request
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _http_error(code):
    return urllib.error.HTTPError("https://ghcr.io/x", code, "secret", {}, io.BytesIO(b"secret"))


@pytest.mark.parametrize("failure, message", [
    (_http_error(404), "not found"),
    (_http_error(503), "answered HTTP 503; try again later"),
    (_http_error(429), "answered HTTP 429; try again later"),
    (urllib.error.URLError("down"), "could not reach the image registry"),
    (TimeoutError(), "could not reach the image registry"),
])
def test_an_outage_is_not_reported_as_a_missing_digest(monkeypatch, failure, message):
    monkeypatch.setattr(drift.urllib.request, "build_opener", lambda *_: _Opener(failure))
    with pytest.raises(drift.DriftError, match=message) as caught:
        _FETCH("https://ghcr.io/x")
    assert "secret" not in str(caught.value)
    assert ("not found" in str(caught.value)) == (message == "not found")


def test_fetch_is_bounded_and_never_forwards_the_token(monkeypatch):
    opener = _Opener(io.BytesIO(b"x" * 11))
    monkeypatch.setattr(drift.urllib.request, "build_opener", lambda *_: opener)
    monkeypatch.setattr(drift, "_MAX_REGISTRY_BYTES", 10)
    with pytest.raises(drift.DriftError, match="oversized"):
        _FETCH("https://ghcr.io/x", token="anonymous")
    handler = drift._HttpsOnlyRedirects()
    redirected = handler.redirect_request(
        opener.request, None, 307, "", {}, "https://storage.example/x"
    )
    assert opener.request.get_header("Authorization") == "Bearer anonymous"
    assert not redirected.has_header("Authorization")
    with pytest.raises(drift.DriftError, match="insecure"):
        handler.redirect_request(opener.request, None, 307, "", {}, "http://storage.example/x")


# --- which settings are active ---------------------------------------------

PIN = f"{drift.IMAGE}@sha256:{DIGEST}"
PINS = f"param readImage = '{PIN}'\nparam syncImage = '{PIN}'\n"
TEMPLATE = (ROOT / "infra" / "azure" / "main.bicepparam").read_text()
parameters = drift.cloud_parameters


def test_the_checked_in_template_is_read():
    active = parameters.parse(TEMPLATE.encode())
    assert active.read_image.startswith("TODO_") and active.sync_image.startswith("TODO_")
    assert active[2:6] == (None, None, None, False)
    assert active.locked_read_endpoint is None


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_an_ordinary_edited_copy_of_the_template_is_read(tmp_path, newline):
    text = TEMPLATE
    for name, value in {
        "allowedOrigin": "'https://app.example.com'",
        "staticRepositoryUrl": "'https://github.com/o/r' // the site",
        "readImage": f"'{PIN}'", "syncImage": f"'{PIN}'   // same",
        "enableAccountWipe": "true",
        "operatorToken": "az.getSecret('id', 'rg', 'vault', 'token')",
        "readCustomDomain": "'Cloud.Example.com'", "syncCustomDomain": "'sync.example.com'",
        "customDomainCertificateName": "'origin'", "restrictIngressToCloudflare": "true",
    }.items():
        text, count = re.subn(rf"(?m)^param {name} = .*$", f"  param  {name}= {value}", text)
        assert count == 1, name
    text += "// see https://example.com/* and \u00fcber /* notes */\n"
    path = tmp_path / "main.local.bicepparam"
    path.write_bytes(text.replace("\n", newline).encode())
    active = parameters.load(path)
    assert active[:6] == (PIN, PIN, "cloud.example.com", "sync.example.com", "origin", True)
    assert active.locked_read_endpoint == "https://cloud.example.com"
    assert drift.read_image_reference(path) == (PIN, DIGEST)


@pytest.mark.parametrize("value", [
    "'x'", "''", "'it\\'s'", "'cost $5'", "'\\${x}'", "'// not a comment'", "'/* nor this */'", "12",
    "-1", "true", "null", "readEnvironmentVariable('X')", "readEnvironmentVariable('X', '')",
    "bool(readEnvironmentVariable( 'X' , 'false' ))", "f()", "'x'//c",
])
def test_ordinary_values_of_other_settings_are_accepted(value):
    assert parameters.parse(f"{PINS}param location = {value}\n".encode()).read_image == PIN


@pytest.mark.parametrize("value", [
    "", "other", "other.name", "'${other}'", "'a${f('x')}'", "'''x'''", "'x", "\"x\"", "[", "{", "['x']",
    "'x' 'y'", "'x' + 'y'", "true ? 'x' : 'y'", "f('x'", "f('x',)", "f(,)", "f('x'('y'))", "f(other)",
    "f('x').y", "f.('x')", "'\\x'", "/* c */ 'x'", "'x' /* c */", "'x' param syncImage = 'y'",
])
def test_unclear_values_are_refused_without_being_shown(value):
    with pytest.raises(parameters.ParameterError) as error:
        parameters.parse(f"{PINS}param location = {value}\n".encode())
    assert "line 3" in str(error.value)
    assert "other" not in str(error.value).replace("something other than", "")


@pytest.mark.parametrize("text, reason", [
    (f"/*\n{PINS}*/\n", "line 1 has a block comment"),
    (f"/*\n{PINS}*/\n{PINS}", "line 1 has a block comment"),
    (PINS + "param notes = '''\n" + PINS + "'''\n", "multi-line string"),
    (PINS + "param readImage = 'x'\n", "sets readImage more than once"),
    (PINS + "param location = 'x'\nparam location = 'x'\n", "more than once"),
    (PINS.replace("readImage", "ReadImage"), "spells readImage with other capital letters"),
    (PINS.replace(PIN, "${x}"), "line 1 has quoted text that is not supported"),
    (PINS.replace(PIN, "a$b"), "readImage on line 1 must be a plain value"),
    (PINS.replace(f"'{PIN}'", "image"), "readImage on line 1 must be a plain value"),
    (PINS + "var x = 'y'\n", "line 3 is not a comment, using or param line"),
    (PINS + "import 'x'\n", "line 3 is not"),
    (PINS + "extends 'x'\n", "line 3 is not"),
    (PINS + "@secure()\n", "line 3 has syntax that is not supported"),
    (PINS + "using 'x'\n", "line 3 must be: using './main.bicep'"),
    (PINS + "using none\n", "line 3 must be"),
    ("using './main.bicep'\nusing './main.bicep'\n" + PINS, "more than one using"),
    ("\ufeff" + PINS, "line 1 has a hidden"),
    (PINS + "// a\u202eb\n", "line 3 has a hidden"),
    (PINS + "// a\x85param syncImage = 'x'\n", "line 3 has a hidden"),
])
def test_files_that_cannot_be_read_with_certainty_are_refused(text, reason, tmp_path):
    path = tmp_path / "main.local.bicepparam"
    path.write_bytes(text.encode())
    with pytest.raises(drift.DriftError, match=re.escape(reason)) as error:
        drift.read_image_reference(path)
    assert DIGEST not in str(error.value)


def test_files_that_are_not_ordinary_text_files_are_refused(tmp_path):
    with pytest.raises(parameters.ParameterError, match="not UTF-8"):
        parameters.parse(b"// \xff\n")
    for path in (tmp_path, tmp_path / "missing"):
        with pytest.raises(parameters.ParameterError, match="not a regular file"):
            parameters.load(path)


def test_replacing_the_images_leaves_every_other_byte():
    text = f"// {PIN} \u00e9\r\nparam syncImage='{PIN}'// {PIN}\r\n\tparam readImage = '{PIN}'"
    new = f"{drift.IMAGE}@sha256:{'b' * 64}"
    updated = parameters.replace_images(text.encode(), new).decode()
    assert updated == text.replace(f"'{PIN}'", f"'{new}'")
    with pytest.raises(parameters.ParameterError, match="readImage and syncImage"):
        parameters.replace_images(b"param readImage = 'x'\n", new)


@pytest.mark.parametrize("name", ["readCustomDomain", "syncCustomDomain"])
@pytest.mark.parametrize("host", [
    "\u212aloud.example.com",  # KELVIN SIGN, which lower() turns into a plain k
    "cloud.example.\u212ay", "\u0441loud.example.com", "cloud\uff0eexample.com",
    "10.0.0.1", "0x7f.1", "127.1", "1.0x7f", "cloud.example.1", "cloud.example.1com",
])
def test_names_that_are_not_plain_dns_names_are_refused(name, host):
    with pytest.raises(parameters.ParameterError, match=f"{name} must be a bare hostname") as error:
        parameters.parse(f"{PINS}param {name} = '{host}'\n".encode())
    assert host not in str(error.value)


@pytest.mark.parametrize("host", [
    "cloud.example.com", "CLOUD.Example.COM", "1.2.3.example.com", "0x7f.example.io",
    "xn--e1afmkfd.xn--p1ai", "cloud.example.x1",
])
def test_ordinary_and_punycode_names_are_accepted(host):
    active = parameters.parse(f"{PINS}param readCustomDomain = '{host}'\n".encode())
    assert active.read_domain == host.lower()
