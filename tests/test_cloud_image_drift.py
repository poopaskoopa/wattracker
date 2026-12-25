import importlib.util
import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_cloud_image_drift", ROOT / "scripts" / "check_cloud_image_drift.py"
)
drift = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(drift)

DIGEST = "a" * 64
PUBLISHED = "1" * 40
MAIN = "2" * 40


def params(tmp_path, read, sync=None):
    path = tmp_path / "main.local.bicepparam"
    path.write_text(f"param readImage = '{read}'\nparam syncImage = '{sync or read}'\n")
    return path


def fake_gh(monkeypatch, main_sha=MAIN, ahead=3, behind=0):
    calls = []

    def run(args):
        calls.append(args)
        if args[:3] == ["run", "list", "--workflow"]:
            return json.dumps([{"databaseId": 42, "headSha": PUBLISHED}])
        if args[:3] == ["run", "view", "42"]:
            return f"Published ghcr.io/poopaskoopa/wattracker-cloud@sha256:{DIGEST}\n"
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
    path = params(tmp_path, f"{drift.IMAGE}@sha256:{DIGEST}")
    monkeypatch.setattr(drift, "run_gh", lambda args: "[]" if args[0:2] == ["run", "list"] else "")
    with pytest.raises(drift.DriftError, match="not found"):
        drift.check(path)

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
    assert any("--workflow" in call for call in calls)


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


def test_digest_match_cannot_have_extra_hex_suffix(tmp_path, monkeypatch):
    path = params(tmp_path, f"{drift.IMAGE}@sha256:{DIGEST}")

    def run(args):
        if args[:3] == ["run", "list", "--workflow"]:
            return json.dumps([{"databaseId": 42, "headSha": PUBLISHED}])
        if args[:3] == ["run", "view", "42"]:
            return f"Published {drift.IMAGE}@sha256:{DIGEST}deadbeef\n"
        raise AssertionError(args)

    monkeypatch.setattr(drift, "run_gh", run)
    with pytest.raises(drift.DriftError, match="not found"):
        drift.resolve_published_run(DIGEST)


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
