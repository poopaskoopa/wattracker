"""Cloudflare in front of the cloud apps: template, range list, tools, runbook.

Offline. The Bicep checks are static text, like tests/test_cloud_deployment.py;
CI compiles the template but nothing here evaluates it.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
AZURE = ROOT / "infra" / "azure"
BICEP = (AZURE / "main.bicep").read_text()
PARAMS = (AZURE / "main.bicepparam").read_text()
RUNBOOK = (ROOT / "docs" / "cloudflare-front-door.md").read_text()
IP_LIST = AZURE / "cloudflare-ipv4.json"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_ingress", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _var(name):
    """One top-level `var` of the template, comments removed."""
    body = BICEP.split(f"\nvar {name} = ", 1)[1]
    body = re.split(r"\n(?:var|resource|param|output) ", body, maxsplit=1)[0]
    return " ".join(re.sub(r"(?m)^//.*$", "", body).split())


def _app(name):
    block = BICEP.split(f"resource {name} 'Microsoft.App/containerApps@", 1)[1]
    return block.split("\nresource ", 1)[0]


# --- main.bicep ------------------------------------------------------------


def test_everything_is_off_by_default():
    for name in ("readCustomDomain", "syncCustomDomain", "customDomainCertificateName"):
        assert re.search(rf"(?m)^param {name} string = ''$", BICEP)
        assert re.search(rf"(?m)^param {name} = ''$", PARAMS)
    assert re.search(r"(?m)^param restrictIngressToCloudflare bool = false$", BICEP)
    assert re.search(r"(?m)^param restrictIngressToCloudflare = false$", PARAMS)
    assert _var("ingressAllowRules").startswith("!restrictIngressToCloudflare ? [] : ")
    assert _var("customDomainsEnabled").startswith(
        "empty(readCustomDomain) && empty(syncCustomDomain) && "
        "empty(customDomainCertificateName) ? false : "
    )


def test_half_configured_combinations_stop_the_deployment():
    domains = _var("customDomainsEnabled")
    assert (
        ": empty(readCustomDomain) || empty(syncCustomDomain) || "
        "empty(customDomainCertificateName) ? fail(" in domains
    )
    assert ": toLower(readCustomDomain) == toLower(syncCustomDomain) ? fail(" in domains
    assert (
        ": length(filter(['/', ':', ' '], mark => "
        "contains('${readCustomDomain}${syncCustomDomain}', mark))) > 0 ? fail(" in domains
    )
    rules = _var("ingressAllowRules")
    assert ": !customDomainsEnabled ? fail(" in rules
    # An empty rule list means "allow everyone" to Container Apps.
    assert ": empty(cloudflareIpv4Cidrs) ? fail(" in rules


@pytest.mark.parametrize("app, domain", [
    ("readApp", "readCustomDomain"), ("syncApp", "syncCustomDomain"),
])
def test_both_apps_declare_their_binding_and_the_same_allow_rules(app, domain):
    """Declared even when off, so a redeploy sets both rather than keeping either."""
    ingress = _app(app).split("      ingress: {", 1)[1].split("\n      }\n", 1)[0]
    text = " ".join(re.sub(r"(?m)^\s*//.*$", "", ingress).split())
    assert (
        f"customDomains: customDomainsEnabled ? [ {{ name: {domain} "
        "certificateId: customDomainCertificateId bindingType: 'SniEnabled' } ] : []"
    ) in text
    assert "ipSecurityRestrictions: ingressAllowRules" in text


def test_allow_rules_come_from_the_checked_in_list_only():
    assert _var("cloudflareIpv4Cidrs") == "loadJsonContent('cloudflare-ipv4.json', 'ipv4_cidrs')"
    rules = _var("ingressAllowRules")
    assert "map(cloudflareIpv4Cidrs, (cidr, index) => {" in rules
    assert "ipAddressRange: cidr action: 'Allow'" in rules
    assert "'Deny'" not in rules
    assert BICEP.count("ipSecurityRestrictions:") == 2


def test_desktops_learn_the_custom_sync_hostname():
    assert (
        "value: 'https://${customDomainsEnabled ? syncCustomDomain : "
        "syncApp.properties.configuration.ingress.fqdn}'" in _app("readApp")
    )


def test_the_certificate_is_referenced_by_name_and_no_key_reaches_the_template():
    assert _var("customDomainCertificateId") == (
        "'${appEnv.id}/certificates/${customDomainCertificateName}'"
    )
    assert "managedEnvironments/certificates@" not in BICEP
    assert "managedCertificates" not in BICEP
    for text in (BICEP, PARAMS):
        assert not re.search(r"(?i)param \w*(privatekey|pfx|certificatepassword)", text)
        assert "BEGIN" not in text


# --- the range list and its drift check ------------------------------------


def _published():
    return "\n".join(json.loads(IP_LIST.read_text())["ipv4_cidrs"]) + "\n"


def test_checked_in_ranges_are_valid_and_dated():
    ranges, retrieved = _load("check_cloudflare_ips").load_checked_in()
    assert len(ranges) >= 10
    assert re.fullmatch(r"20\d\d-\d\d-\d\d", retrieved)


def test_drift_check_accepts_the_same_ranges_in_any_order(capsys):
    published = "\r\n".join(reversed(_published().split()))
    assert _load("check_cloudflare_ips").main([], fetch=lambda: published) == 0
    assert "matches" in capsys.readouterr().out


@pytest.mark.parametrize("remove, add", [
    ("131.0.72.0/22\n", ""), ("", "8.8.8.0/24\n"), ("131.0.72.0/22\n", "8.8.8.0/24\n"),
])
def test_drift_check_names_missing_and_extra_ranges(remove, add, capsys):
    published = _published().replace(remove, "") + add
    assert _load("check_cloudflare_ips").main([], fetch=lambda: published) == 1
    captured = capsys.readouterr()
    assert ("missing: 8.8.8.0/24" in captured.out) == bool(add)
    assert ("extra: 131.0.72.0/22" in captured.out) == bool(remove)
    assert "--always-deploy" in captured.err


@pytest.mark.parametrize("published", [
    "", "<html>challenge</html>", "0.0.0.0/0", "10.0.0.0/8", "173.245.48.0",
    "2400:cb00::/32", "173.245.48.1/20", "173.245.48.0/20\n173.245.48.0/20",
])
def test_drift_check_refuses_an_implausible_published_list(published, capsys):
    assert _load("check_cloudflare_ips").main([], fetch=lambda: published) == 1
    assert "error: the published list" in capsys.readouterr().err


@pytest.mark.parametrize("change", [
    {"ipv4_cidrs": []}, {"ipv4_cidrs": ["0.0.0.0/0"]}, {"source": "https://example.com"},
    {"retrieved": "yesterday"}, {"extra": 1},
])
def test_drift_check_refuses_a_bad_checked_in_file(change, tmp_path, capsys):
    path = tmp_path / "list.json"
    path.write_text(json.dumps({**json.loads(IP_LIST.read_text()), **change}))
    assert _load("check_cloudflare_ips").main([], fetch=_published, path=path) == 1
    assert "error:" in capsys.readouterr().err


def test_drift_check_runs_on_a_schedule_without_credentials():
    workflow = (ROOT / ".github/workflows/cloudflare-ip-drift.yml").read_text()
    assert "schedule:" in workflow
    assert "run: python3 scripts/check_cloudflare_ips.py" in workflow
    assert "secrets." not in workflow
    assert re.search(r"(?m)^permissions:\n  contents: read\n\njobs:", workflow)
    assert workflow.count("permissions:") == 1
    assert "persist-credentials: false" in workflow


def test_a_pull_request_that_edits_the_ranges_is_compared_with_cloudflare():
    """`pull_request`, never `pull_request_target`: a fork's code runs without secrets."""
    workflow = (ROOT / ".github/workflows/cloudflare-ip-drift.yml").read_text()
    assert (
        "\n  pull_request:\n    paths:\n      - infra/azure/cloudflare-ipv4.json\n  schedule:\n"
    ) in workflow
    assert "pull_request_target" not in workflow
    assert "${{" not in workflow


# --- the runbook -----------------------------------------------------------


READ_HOST, SYNC_HOST = "cloud.wattracker.com", "sync.wattracker.com"


def _rule(name):
    """One numbered rule of Part C, by its bold name."""
    part = RUNBOOK.split("\n## Part C.", 1)[1].split("\n## Part D.", 1)[0]
    rules = [rule for rule in re.split(r"\n(?=\d\. \*\*)", part) if f". **{name}" in rule[:80]]
    assert len(rules) == 1, name
    return rules[0]


def _prose(name):
    return " ".join(_rule(name).split())


def _expression(name):
    blocks = re.findall(r"```text\n(.*?)```", _rule(name), re.DOTALL)
    assert len(blocks) == 1, name
    return blocks[0]


def _matches(expression, host, path="/", tls=True):
    """Evaluate the small part of Cloudflare's rules language the runbook uses.

    `and`, `or`, `not` and parentheses mean the same in Python, and bind the same.
    """
    code = re.sub(r'lower\(http\.host\) contains "([^"]+)"', r'("\1" in HOST)', expression)
    code = re.sub(r'starts_with\(http\.request\.uri\.path, "([^"]+)"\)', r'PATH.startswith("\1")', code)
    code = re.sub(r"\bssl\b", "TLS", code)
    left = re.sub(r'"[^"]*"|PATH\.startswith|HOST|TLS|\b(?:in|and|or|not)\b|[()\s]', "", code)
    assert left == "", f"not understood: {left}"
    names = {"__builtins__": {}, "HOST": host.lower(), "PATH": path, "TLS": tls}
    return eval("(" + code + ")", names)


@pytest.mark.parametrize("plane, host", [("read", READ_HOST), ("sync", SYNC_HOST)])
def test_the_custom_rule_forwards_every_real_route_and_nothing_else(plane, host):
    from wattracker.cloud.api import CloudConfig, create_cloud_app

    app = create_cloud_app(CloudConfig(
        server_secret=b"cloud-test-server-secret-32-bytes-long",
        operator_token="operator-token",
        plane=plane,
        require_gateway_proof=False,
        allow_account_wipe=True,
    ))
    paths = sorted({route.path for route in app.routes})
    assert len(paths) >= 3
    blocked = _expression("Custom rule")
    assert [path for path in paths if _matches(blocked, host, path)] == []
    for spelling in (host, host.upper(), host + ":443", host + "."):
        for junk in (
            "/", "/.env", "/wp-login.php", "/docs", "/openapi.json", "/api/v1/", "/api/v2/context",
        ):
            assert _matches(blocked, spelling, junk), (spelling, junk)
    # No allowed prefix is left over from a route that no longer exists.
    clause = re.split(r"\n\s*\)\)", blocked.split(f'contains "{host}" and not (', 1)[1], maxsplit=1)[0]
    prefixes = re.findall(r'"(/[^"]+)"', clause)
    assert prefixes
    assert [p for p in prefixes if not any(path.startswith(p) for path in paths)] == []


@pytest.mark.parametrize("host, path", [
    (READ_HOST, "/api/v1/context"), (SYNC_HOST, "/api/v1/sync/status"),
])
def test_the_custom_rule_refuses_plain_http_on_both_names(host, path):
    blocked = _expression("Custom rule")
    assert not _matches(blocked, host, path, tls=True)
    for spelling in (host, host.upper()):
        assert _matches(blocked, spelling, path, tls=False)


def test_the_rules_leave_other_sites_on_the_domain_alone():
    for name in ("Configuration rule", "Custom rule"):
        for host in ("wattracker.com", "www.wattracker.com"):
            assert not _matches(_expression(name), host, "/", tls=False)


def test_the_custom_rule_blocks():
    assert "action **Block**." in _prose("Custom rule")


def test_answers_are_never_cached_at_the_edge_for_either_name():
    text = _prose("Cache rule")
    assert "**Cache eligibility: Bypass cache**, with the same expression as step 2." in text
    assert _rule("Configuration rule").startswith("2. ")
    for host in (READ_HOST, SYNC_HOST, READ_HOST.upper(), SYNC_HOST.upper()):
        assert _matches(_expression("Configuration rule"), host)


def test_the_configuration_rule_is_strict_and_lets_python_clients_in():
    text = _prose("Configuration rule")
    assert "- **SSL: Strict**." in text
    assert "- **Browser Integrity Check: Off**." in text


def test_the_rules_fit_the_free_plan():
    # `matches` (regex) needs a paid plan, and one rule of each kind is used.
    assert "matches" not in _expression("Custom rule")
    # The rate rule may use the path only: no hostname on the Free plan.
    assert _expression("Rate limiting rule").strip() == (
        'starts_with(http.request.uri.path, "/api/v1/")'
    )
    text = _prose("Rate limiting rule")
    assert "- When rate exceeds: **300 requests** per **10 seconds**" in text
    assert "- Action: **Block**, for **10 seconds**" in text


def test_every_variable_is_set_before_the_commands_that_need_it():
    def first(text):
        return RUNBOOK.index(text)

    secrets = ("WATTRACKER_CLOUD_SERVER_SECRET", "WATTRACKER_OPERATOR_TOKEN")
    # Every environment variable the template's skeleton insists on.
    assert set(re.findall(r"readEnvironmentVariable\('(\w+)'\)", PARAMS)) == set(secrets)
    for name in secrets:
        assert first(f"export {name}=") < first("scripts/deploy_cloud.py infra/azure")
    for name in ("RESOURCE_GROUP", "WATTRACKER_CLOUD_OPERATOR_TOKEN", "WATTRACKER_CLOUD_READ_ENDPOINT"):
        assert first(f"export {name}=") < first("python -m wattracker.cloud.admin"), name


def test_undoing_the_lock_while_cloudflare_is_down_uses_the_azure_host_first():
    undo = RUNBOOK.split("**Cloudflare itself is down.**", 1)[1].split("\n- **", 1)[0]
    order = [undo.index(text) for text in (
        'export WATTRACKER_CLOUD_READ_ENDPOINT="https://$(az containerapp show --name wattracker-read',
        "`restrictIngressToCloudflare = false`, deploy",
        "-m wattracker.cloud.admin version",
    )]
    assert order == sorted(order)


def test_the_emergency_deployment_validates_first_and_names_no_secret():
    step = RUNBOOK.split("**The deployment script refuses to run", 1)[1].split("\n- **", 1)[0]
    commands = re.findall(r"```sh\n(.*?)```", step, re.DOTALL)
    validate, create = (c.strip() for c in commands if "az deployment group" in c)
    common = '--resource-group "$RESOURCE_GROUP" --parameters infra/azure/main.local.bicepparam'
    # The name is deploy_cloud.py's default, so its printed status command still works.
    assert validate.startswith(f"az deployment group validate {common} --query ")
    assert create.startswith(f"az deployment group create --name wattracker-cloud {common} --query ")
    # A failed deployment puts the old pins back, so the file is compared with Azure first.
    assert _documented_image_check() == (
        ".venv/bin/python scripts/check_running_images.py "
        'infra/azure/main.local.bicepparam --resource-group "$RESOURCE_GROUP"'
    )
    assert step.index(_documented_image_check()) < step.index(validate) < step.index(create)
    flat = " ".join(step.split())
    assert "**If the last line is anything else, stop.**" in flat
    assert "Run this check again after every edit" in flat
    for command in commands:
        assert "SECRET" not in command and "TOKEN" not in command
    for name in ("WATTRACKER_CLOUD_SERVER_SECRET", "WATTRACKER_OPERATOR_TOKEN", "readImage", "syncImage"):
        assert f"`{name}`" in step, name


def test_two_different_images_are_reconciled_from_a_verified_build():
    """Neither app's image is copied to the other; both are checked afterwards."""
    section = RUNBOOK.split("### The two apps run different images", 1)[1].split("\n## ", 1)[0]
    order = [section.index(text) for text in (
        "gh run list --workflow cloud-publish.yml --branch main --status success",
        "cosign verify",
        "check_cloud_image_drift.py infra/azure/main.local.bicepparam --deployment-commit",
        "az deployment group validate", "az deployment group create",
        _documented_image_check(),
    )]
    assert order == sorted(order)
    for app in ("wattracker-read", "wattracker-sync"):
        assert section.index("version --endpoint") > order[-1]
        assert app in section
    # The checker prints this name.
    source = (ROOT / "scripts/check_running_images.py").read_text()
    assert '\\"The two apps run different images\\"' in source


def test_the_emergency_tool_is_installed_before_the_emergency():
    before = RUNBOOK.split("## Before you start", 1)[1].split("\n## ", 1)[0]
    assert "/opt/homebrew/bin/brew install cosign\n" in before


def test_repairing_removes_the_old_pairing_with_labels_the_apps_really_use():
    step = RUNBOOK.split("5. **Pair every phone again.**", 1)[1].split("\n6. ", 1)[0]
    iphone, android = step.split("On an iPhone or iPad:", 1)[1].split("On Android:", 1)
    ios = "".join(
        (ROOT / "ios/WatTracker/WatTracker" / name).read_text()
        for name in ("Screens/SettingsScreen.swift", "Screens/PairingScreen.swift", "Shell/SessionGate.swift")
    )
    strings = (ROOT / "android/app/src/main/res/values/strings.xml").read_text()
    for labels, text, source, quote in (
        (("Remove this device", "Remove", "Pair"), iphone, ios, 'Button("{}"'),
        (("Read data from", "Data source"), iphone, ios, 'Picker("{}"'),
        (("Cloud", "This desktop"), iphone, ios, 'return "{}"'),
        (("Cloud", "Backend Source", "Remove this device", "Pair Cloud Device", "Pair Device"),
         android, strings, ">{}</string>"),
    ):
        flat = " ".join(text.split())
        for label in labels:
            assert f"**{label}**" in flat, label
            assert quote.format(label) in source, label
    for text in (iphone, android):
        assert text.index("**Remove this device**") < text.index("**Generate pairing code**")


def test_installations_are_proven_before_any_is_revoked():
    """The list holds 64 rows and names nobody, so being on it proves nothing."""
    room = "disaster-recovery.md#check-for-room-first"
    before = RUNBOOK.split("## Before you start", 1)[1].split("\n## ", 1)[0]
    rider = "a **rider** is one WatTracker account on one computer"
    assert " ".join(before.split()).index(rider) < " ".join(before.split()).index(room)
    assert before.index(room) < before.index("cloud.admin list-installations")

    move = RUNBOOK.split("## Part E.", 1)[1].split("\n## ", 1)[0]
    order = [move.index(text) for text in (
        room, "#lost-or-stolen-phone", "cloud.admin invite", "**tells you straight away**",
        "disaster-recovery.md#rule-1", "Pair every phone again", "disaster-recovery.md#rule-3",
        "#after-revoking-check-it-was-the-right-one", "cloud.admin revoke-installation",
    )]
    assert order == sorted(order)
    # A person's account that has not moved yet keeps its live handle.
    revoke = " ".join(move.split("\n6. ", 1)[1].split())
    assert "is **not the newest proven handle** of any rider you keep connected" in revoke
    assert "the latest attempt of **every** rider you keep connected is proven" in revoke

    # Once the names are gone, a desktop that moved can neither revoke nor pair.
    undo = RUNBOOK.split("- **Everything.**", 1)[1].split("\n### ", 1)[0]
    order = [undo.index(text) for text in (
        "Point this terminal at the Azure hostname", room, "disaster-recovery.md#lost-or-stolen-phone",
        "Set the iOS and Android release host", "Set `readCustomDomain`",
        "Part E step 4", "Part E step 5", "Part E step 6", "delete the DNS",
    )]
    assert order == sorted(order)


def test_the_lock_is_turned_on_after_every_client_has_moved():
    order = [RUNBOOK.index(text) for text in (
        "env certificate upload", "param restrictIngressToCloudflare = false",
        "**CNAME** records", "WATTRACKER_IOS_API_HOST", "cloud.admin invite",
        "Pair every phone again", "scripts/check_cloudflare_ips.py\n",
        "param restrictIngressToCloudflare = true",
    )]
    assert order == sorted(order)


def test_shell_blocks_are_single_commands_without_trailing_comments():
    blocks = re.findall(r"```sh\n(.*?)```", RUNBOOK, re.DOTALL)
    assert len(blocks) > 30
    for block in blocks:
        assert len(block.strip().splitlines()) == 1, block
        assert not re.search(r"(^|\s)#", block), block
        # Unquoted, zsh treats these as globs and stops with "no matches found".
        assert not re.search(r"[?*\[]", re.sub(r"'[^']*'|\"[^\"]*\"", "", block)), block


def test_docs_never_name_a_real_azure_host():
    for path in (ROOT / "docs" / "cloudflare-front-door.md", AZURE / "main.bicep", AZURE / "main.bicepparam"):
        assert not re.search(r"[a-z0-9]\.azurecontainerapps\.io", path.read_text()), path


def test_the_deployment_runbooks_link_here():
    for path in (AZURE / "DEPLOY.md", AZURE / "README.md", ROOT / "docs" / "cloud-sync.md"):
        assert "cloudflare-front-door.md" in path.read_text(), path


# --- the image check before an emergency deployment ------------------------

IMAGE_A = "ghcr.io/poopaskoopa/wattracker-cloud@sha256:" + "a" * 64
IMAGE_B = "ghcr.io/poopaskoopa/wattracker-cloud@sha256:" + "b" * 64

FAKE_AZ = """
import json, os, sys
from pathlib import Path
here = Path(__file__).parent
with (here / "calls").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
app = sys.argv[sys.argv.index("--name") + 1]
code, out = json.loads((here / "answers").read_text())[app]
sys.stdout.write(out)
sys.stderr.write("az-diagnostic")
raise SystemExit(code)
"""


def _pins(read, sync=None):
    return f"param readImage = '{read}'\nparam syncImage = '{sync or read}'\n"


def _documented_image_check():
    """The command the emergency steps give for comparing the file with Azure."""
    step = RUNBOOK.split("**The deployment script refuses to run", 1)[1].split("\n- **", 1)[0]
    before_validate = step.split("az deployment group validate", 1)[0]
    commands = re.findall(r"```sh\n(.*?)```", before_validate, re.DOTALL)
    return commands[-1].strip()


def _run_image_check(tmp_path, text, read, sync, *, az=True):
    """Run the documented command in a copy of the checkout, with a fake `az`."""
    checkout, tools = tmp_path / "checkout", tmp_path / "tools"
    (checkout / "infra/azure").mkdir(parents=True)
    (checkout / ".venv/bin").mkdir(parents=True)
    tools.mkdir()
    shutil.copytree(ROOT / "scripts", checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    parameters = checkout / "infra/azure/main.local.bicepparam"
    parameters.write_text("using './main.bicep'\n" + text)
    before = parameters.read_bytes()
    (tools / "answers").write_text(json.dumps({"wattracker-read": read, "wattracker-sync": sync}))
    (tools / "fake_az.py").write_text(FAKE_AZ)
    python = checkout / ".venv/bin/python"
    python.write_text(f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n")
    python.chmod(0o755)
    if az:
        (tools / "az").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tools}/fake_az.py' \"$@\"\n")
        (tools / "az").chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", "-c", _documented_image_check()], cwd=checkout, text=True,
        capture_output=True, timeout=60,
        env={
            # Without the fake, nothing else on PATH may answer as `az`.
            "PATH": f"{tools}:/usr/bin:/bin" if az else str(tools),
            "HOME": str(tmp_path), "RESOURCE_GROUP": "rg",
        },
    )
    assert parameters.read_bytes() == before
    log = tools / "calls"
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    for call in calls:
        assert call[:2] == ["containerapp", "show"], call
        assert call[call.index("--resource-group") + 1] == "rg"
    return result, calls


needs_shell = pytest.mark.skipif(sys.platform == "win32", reason="runs the documented zsh/bash command")
OK_A, OK_B = (0, IMAGE_A + "\n"), (0, IMAGE_B + "\n")


def _refused(result):
    assert result.returncode != 0, result.stdout
    assert "match" not in result.stdout + result.stderr
    assert "az-diagnostic" not in result.stdout + result.stderr


@needs_shell
def test_the_image_check_passes_when_both_apps_run_the_file(tmp_path):
    result, calls = _run_image_check(tmp_path, _pins(IMAGE_A), OK_A, OK_A)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "match"
    assert [call[call.index("--name") + 1] for call in calls] == ["wattracker-read", "wattracker-sync"]


@needs_shell
@pytest.mark.parametrize("text", [
    f"/*\n{_pins(IMAGE_A)}*/\nvar image = '{IMAGE_B}'\nparam readImage = image\nparam syncImage = image\n",
    f"/*\n{_pins(IMAGE_A)}*/\n{_pins(IMAGE_B)}",
    f"param notes = '''\n{_pins(IMAGE_A)}'''\n",
    "extends 'base.bicepparam'\n" + _pins(IMAGE_A),
    f"param readImage = '{IMAGE_A}'\n",
    _pins(IMAGE_A, IMAGE_B),
    "",
], ids=["commented and variable", "commented and literal", "multi-line string", "inherited",
        "one missing", "split in the file", "none"])
def test_the_image_check_refuses_a_file_it_cannot_read_with_certainty(text, tmp_path):
    result, calls = _run_image_check(tmp_path, text, OK_A, OK_A)
    _refused(result)
    assert calls == []


@needs_shell
@pytest.mark.parametrize("read, sync", [
    (OK_B, OK_A), (OK_A, OK_B), (OK_B, OK_B),
    ((1, ""), OK_A), (OK_A, (1, "")), (OK_A, (1, IMAGE_A + "\n")), ((1, IMAGE_A + "\n"), OK_A),
    ((0, ""), OK_A), (OK_A, (0, "")), ((0, ""), (0, "")), ((0, "\n"), (0, "\n")),
    (OK_A, (0, "None\n")), (OK_A, (0, IMAGE_A + "\n" + IMAGE_A + "\n")),
    ((0, IMAGE_A + "\n" + IMAGE_A + "\n"), (0, "")),
    (OK_A, (0, IMAGE_A[:-1] + "\n")), (OK_A, (0, "ghcr.io/poopaskoopa/wattracker-cloud:latest\n")),
    (OK_A, (0, f"\"{IMAGE_A}\"\n")), (OK_A, (0, IMAGE_A + " extra\n")),
])
def test_the_image_check_needs_a_correct_answer_from_each_app(read, sync, tmp_path):
    result, calls = _run_image_check(tmp_path, _pins(IMAGE_A), read, sync)
    _refused(result)
    assert len(calls) <= 2


@needs_shell
def test_the_image_check_says_when_the_apps_run_different_images(tmp_path):
    result, _calls = _run_image_check(tmp_path, _pins(IMAGE_A), OK_A, OK_B)
    _refused(result)
    assert "the two apps run different images" in result.stderr
    assert IMAGE_A in result.stderr and IMAGE_B in result.stderr


@needs_shell
def test_the_image_check_stops_without_the_azure_cli(tmp_path):
    result, calls = _run_image_check(tmp_path, _pins(IMAGE_A), OK_A, OK_A, az=False)
    _refused(result)
    assert calls == []


def test_the_image_check_refuses_a_file_that_was_edited_meanwhile(monkeypatch, tmp_path, capsys):
    module = _load("check_running_images")
    path = _params(tmp_path, _pins(IMAGE_A))

    def show(command, **_kwargs):
        path.write_text(_pins(IMAGE_B))
        return subprocess.CompletedProcess(command, 0, IMAGE_A + "\n", "")

    monkeypatch.setattr(subprocess, "run", show)
    assert module.main([str(path), "--resource-group", "rg"]) == 1
    captured = capsys.readouterr()
    assert "edited during the check" in captured.err
    assert "match" not in captured.out + captured.err


def test_the_image_check_says_which_file_is_missing(tmp_path, capsys):
    module = _load("check_running_images")
    assert module.main([str(tmp_path / "missing.bicepparam"), "--resource-group", "rg"]) == 1
    captured = capsys.readouterr()
    assert "error: cannot use the parameter file: " in captured.err
    assert "match" not in captured.out + captured.err


def test_the_image_check_can_only_read(monkeypatch, tmp_path, capsys):
    """It has one Azure command, and a stuck one times out."""
    module = _load("check_running_images")
    source = (ROOT / "scripts/check_running_images.py").read_text()
    assert source.count('"az"') == 1
    assert '"create"' not in source and '"update"' not in source

    def stuck(command, **kwargs):
        assert command[:3] == ["az", "containerapp", "show"]
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", stuck)
    path = _params(tmp_path, _pins(IMAGE_A))
    assert module.main([str(path), "--resource-group", "rg"]) == 1
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("ran az"))
    monkeypatch.delenv("RESOURCE_GROUP", raising=False)
    for group in ("", "--all", "a b"):
        assert module.main([str(path), f"--resource-group={group}"]) == 1
    assert "match" not in "".join(capsys.readouterr())


# --- the tools that call the apps ------------------------------------------


def _params(tmp_path, text):
    path = tmp_path / "main.local.bicepparam"
    path.write_text(text)
    return path


LOCKED = (
    "param readCustomDomain = 'Cloud.Example.com' // read\n"
    "param restrictIngressToCloudflare = true\n"
)


@pytest.mark.parametrize("text", [
    "", "param restrictIngressToCloudflare = false\n",
    "// param restrictIngressToCloudflare = true\n",
    "param readCustomDomain = 'cloud.example.com'\nparam syncCustomDomain = 'sync.example.com'\n",
])
def test_deploy_keeps_the_operators_endpoint_when_ingress_is_open(text, tmp_path):
    parameters = _load("deploy_cloud").cloud_parameters
    assert parameters.load(_params(tmp_path, text)).locked_read_endpoint is None


def test_deploy_checks_the_version_through_the_custom_domain_when_locked(tmp_path, monkeypatch):
    """The Azure host in the operator's shell would answer 403."""
    module = _load("deploy_cloud")
    monkeypatch.setenv("WATTRACKER_CLOUD_READ_ENDPOINT", "https://old.example.net")
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: "")
    seen = []

    def run(command, **kwargs):
        assert "env" not in kwargs
        seen.append(command[-2:])
        return subprocess.CompletedProcess(command, 0, json.dumps({"commit": "a" * 40}), "")

    path = _params(tmp_path, LOCKED)
    endpoint = module._run_azure_deployment(path, "rg", "name", path.read_bytes(), ["again"])
    monkeypatch.setattr(subprocess, "run", run)
    assert module._running_commit(endpoint) == "a" * 40
    assert seen == [["--endpoint", "https://cloud.example.com"]]
    # The next deployment in this process must not inherit it.
    assert os.environ["WATTRACKER_CLOUD_READ_ENDPOINT"] == "https://old.example.net"


@pytest.mark.parametrize("text", [
    "param restrictIngressToCloudflare = true\n",
    "param restrictIngressToCloudflare = true\nparam readCustomDomain = ''\n",
    "param restrictIngressToCloudflare = bool(readEnvironmentVariable('X'))\n" + LOCKED.splitlines()[0],
    LOCKED + "param restrictIngressToCloudflare = false\n",
])
def test_deploy_stops_before_azure_when_it_cannot_tell_the_endpoint(text, tmp_path, monkeypatch):
    module = _load("deploy_cloud")
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: pytest.fail("ran az"))
    with pytest.raises(module.DeployError):
        module._read_parameter_file(_params(tmp_path, text))


@pytest.mark.parametrize("locked", ["true", "false"])
@pytest.mark.parametrize("name, other", [
    ("readCustomDomain", "syncCustomDomain"), ("syncCustomDomain", "readCustomDomain"),
])
@pytest.mark.parametrize("value", [
    "'https://a.example.com'", "'a.example.com/'", "'a.example.com:443'", "'a.example.com '",
    "' a.example.com'", "'a example.com'", "'*.example.com'", "'example'", "'a..example.com'",
    "readEnvironmentVariable('X')",
])
def test_deploy_refuses_a_malformed_domain_before_azure(
    locked, name, other, value, tmp_path, monkeypatch
):
    module = _load("deploy_cloud")
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: pytest.fail("ran az"))
    path = _params(tmp_path, (
        f"param {name} = {value}\nparam {other} = 'ok.example.com'\n"
        f"param restrictIngressToCloudflare = {locked}\n"
    ))
    with pytest.raises(module.DeployError, match=name):
        module._read_parameter_file(path)


class _FakeResponse:
    status = 200
    headers: dict = {}

    def read(self, _limit=-1):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_every_python_client_sends_its_own_user_agent(monkeypatch):
    """Cloudflare answers urllib's default agent with error 1010."""
    from wattracker.cloud import admin, client

    migrate = _load_migrate()
    drift = _load("check_cloudflare_ips")
    sent = []

    class Opener:
        def open(self, request, timeout=None):
            sent.append(request.get_header("User-agent"))
            return _FakeResponse()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: Opener())
    monkeypatch.setattr(client, "build_opener", lambda *_a: Opener())
    client.https_transport()("https://cloud.example.com/api/v1/context", {}, b"", "GET")
    admin._request_json("https://cloud.example.com", "/api/v1/admin/version", "t", method="GET")
    migrate.default_http("GET", "https://cloud.example.com/x", {}, 1.0)
    drift.fetch_published()
    assert len(sent) == 4
    assert all(agent and agent.startswith("wattracker-") for agent in sent), sent


@pytest.mark.parametrize("command", [["version"], ["revoke-installation", "a" * 64]])
def test_admin_cli_explains_a_403_from_in_front_of_the_app(command, monkeypatch, capsys):
    from wattracker.cloud import admin

    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: Opener())
    monkeypatch.setenv("WATTRACKER_CLOUD_OPERATOR_TOKEN", "operator-token-for-tests")
    assert admin.main([*command, "--endpoint", "https://azure.example.net"]) == 2
    err = capsys.readouterr().err
    assert "custom domain" in err
    assert "operator-token-for-tests" not in err


def _load_migrate():
    path = ROOT / "scripts" / "migrate_budget_hook.py"
    spec = importlib.util.spec_from_file_location("migrate_budget_hook_ingress", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


ALLOW = [{"name": "cloudflare-0", "action": "Allow", "ipAddressRange": "173.245.48.0/20"}]
BOUND = [
    {"name": "pending.example.com", "bindingType": "Disabled"},
    {"name": "cloud.example.com", "bindingType": "SniEnabled"},
]


def _probe_host(ingress):
    migrate = _load_migrate()
    migrator = object.__new__(migrate.Migrator)
    migrator.cmd_read_app_show = lambda: []
    migrator.az_json = lambda *_a, **_k: {
        "properties": {"configuration": {"ingress": {"fqdn": "read.example.net", **ingress}}}
    }
    try:
        return migrator.read_app_host()
    except migrate.MigrationError as exc:
        return str(exc)


def test_budget_drill_probes_a_host_that_can_answer():
    assert _probe_host({}) == "read.example.net"
    assert _probe_host({"customDomains": BOUND, "ipSecurityRestrictions": None}) == "read.example.net"
    assert _probe_host({"customDomains": BOUND, "ipSecurityRestrictions": ALLOW}) == "cloud.example.com"
    assert "no bound custom domain" in _probe_host(
        {"customDomains": BOUND[:1], "ipSecurityRestrictions": ALLOW}
    )
