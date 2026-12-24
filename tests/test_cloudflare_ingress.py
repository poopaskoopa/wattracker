"""Cloudflare in front of the cloud apps: template, range list, tools, runbook.

Offline. The Bicep checks are static text, like tests/test_cloud_deployment.py;
CI compiles the template but nothing here evaluates it.
"""

import importlib.util
import json
import re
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


# --- the runbook -----------------------------------------------------------


def _waf_expression():
    return next(
        block for block in re.findall(r"```text\n(.*?)```", RUNBOOK, re.DOTALL)
        if "not ssl" in block
    )


def _allowed_prefixes(host):
    """The paths the runbook's custom rule lets through for one hostname."""
    clause = re.search(
        rf'http\.host eq "{re.escape(host)}" and not \((.*?)\n\s*\)\)', _waf_expression(), re.DOTALL
    ).group(1)
    prefixes = re.findall(r'starts_with\(http\.request\.uri\.path, "([^"]+)"\)', clause)
    assert len(prefixes) == clause.count("starts_with")
    return prefixes


@pytest.mark.parametrize("plane, host", [
    ("read", "cloud.wattracker.com"), ("sync", "sync.wattracker.com"),
])
def test_the_custom_rule_forwards_every_real_route_and_nothing_else(plane, host):
    from wattracker.cloud.api import CloudConfig, create_cloud_app

    app = create_cloud_app(CloudConfig(
        server_secret=b"cloud-test-server-secret-32-bytes-long",
        operator_token="operator-token",
        plane=plane,
        require_gateway_proof=False,
        allow_account_wipe=True,
    ))
    paths = {route.path for route in app.routes}
    assert len(paths) >= 3
    prefixes = _allowed_prefixes(host)
    assert [p for p in sorted(paths) if not p.startswith(tuple(prefixes))] == []
    # And no prefix is left over from a route that no longer exists.
    assert [p for p in prefixes if not any(path.startswith(p) for path in paths)] == []
    for junk in ("/", "/.env", "/wp-login.php", "/docs", "/openapi.json", "/api/v1/", "/api/v2/context"):
        assert not junk.startswith(tuple(prefixes)), junk


def test_the_rules_fit_the_free_plan():
    assert "matches(" not in _waf_expression() and " ~ " not in _waf_expression()
    # The rate rule may use the path only: no hostname on the Free plan.
    assert "```text\n   starts_with(http.request.uri.path, \"/api/v1/\")\n   ```" in RUNBOOK
    assert "per **10 seconds**" in RUNBOOK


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
    "param readCustomDomain = readEnvironmentVariable('X')\n",
])
def test_deploy_keeps_the_operators_endpoint_when_ingress_is_open(text, tmp_path):
    assert _load("deploy_cloud")._restricted_read_endpoint(_params(tmp_path, text)) is None


def test_deploy_checks_the_version_through_the_custom_domain_when_locked(tmp_path, monkeypatch):
    """The Azure host in the operator's shell would 403 and roll the pins back."""
    module = _load("deploy_cloud")
    monkeypatch.setenv("WATTRACKER_CLOUD_READ_ENDPOINT", "https://old.example.net")
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: "")
    seen = []

    def run(command, **kwargs):
        assert "env" not in kwargs  # the child inherits os.environ
        seen.append(module.os.environ["WATTRACKER_CLOUD_READ_ENDPOINT"])
        return module.subprocess.CompletedProcess(command, 0, json.dumps({"commit": "a" * 40}), "")

    module._run_azure_deployment(_params(tmp_path, LOCKED), "rg", "name")
    monkeypatch.setattr(module.subprocess, "run", run)
    assert module._running_commit() == "a" * 40
    assert seen == ["https://cloud.example.com"]


@pytest.mark.parametrize("text", [
    "param restrictIngressToCloudflare = true\n",
    "param restrictIngressToCloudflare = true\nparam readCustomDomain = ''\n",
    "param restrictIngressToCloudflare = true\nparam readCustomDomain = 'https://a.example.com'\n",
    "param restrictIngressToCloudflare = true\nparam readCustomDomain = readEnvironmentVariable('X')\n",
    "param restrictIngressToCloudflare = bool(readEnvironmentVariable('X'))\n" + LOCKED.splitlines()[0],
    LOCKED + "param restrictIngressToCloudflare = false\n",
])
def test_deploy_stops_before_azure_when_it_cannot_tell_the_endpoint(text, tmp_path, monkeypatch):
    module = _load("deploy_cloud")
    monkeypatch.setattr(module, "_run_process", lambda *_a, **_k: pytest.fail("ran az"))
    with pytest.raises(module.DeployError):
        module._run_azure_deployment(_params(tmp_path, text), "rg", "name")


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
    import sys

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
