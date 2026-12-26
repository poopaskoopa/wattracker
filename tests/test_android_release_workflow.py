"""Android signed release workflow: credential handling and temp cleanup.

Static checks parse .github/workflows/android-release.yml; behavioral checks
execute the shell steps against stubbed keytool/openssl/curl binaries and a
local loopback HTTP server. Nothing reaches the network or real secrets.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import yaml


WORKFLOW = Path(".github/workflows/android-release.yml")


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"]["release"]["steps"]


def _step(name: str) -> dict:
    return next(step for step in _steps() if step.get("name") == name)


def _strip_comments(script: str) -> str:
    return "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )


def _find_bash() -> str | None:
    if os.name != "nt":
        return "/bin/bash" if Path("/bin/bash").is_file() else shutil.which("bash")
    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    return str(git_bash) if git_bash.is_file() else None


def _to_bash_path(path: Path) -> str:
    text = str(path)
    if os.name != "nt":
        return text
    drive, rest = os.path.splitdrive(text)
    if drive:
        return f"/{drive[0].lower()}{rest.replace(os.sep, '/')}"
    return text.replace(os.sep, "/")


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _run_bash(
    script: str,
    env: dict[str, str],
    tmp_path: Path,
    stub_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    bash = _find_bash()
    if bash is None:
        pytest.skip("bash not available")
    base_env = dict(os.environ)
    if stub_dir is not None:
        stub_posix = _to_bash_path(stub_dir)
        # Put stubs first and provide a python3 shim for Windows Git Bash.
        py_posix = _to_bash_path(Path(sys.executable))
        _write_executable(
            stub_dir / "python3",
            f'#!/usr/bin/env bash\nexec "{py_posix}" "$@"\n',
        )
        prefix_script = f'export PATH="{stub_posix}:$PATH"\n'
    else:
        prefix_script = ""
    base_env.update(
        {
            "RUNNER_TEMP": _to_bash_path(tmp_path),
            "GITHUB_ENV": _to_bash_path(tmp_path / "github_env"),
            **env,
        }
    )
    return subprocess.run(
        [bash, "-c", prefix_script + script],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )


# ------------------------------------------------------------------ static checks


def test_every_run_step_has_valid_bash_syntax():
    bash = _find_bash()
    if bash is None:
        pytest.skip("bash not available")
    for step in _steps():
        script = step.get("run")
        if not script:
            continue
        result = subprocess.run(
            [bash, "-n"],
            input=script,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{step.get('name')}: {result.stderr}"


def test_keystore_step_removes_store_pass_after_keytool_and_on_exit():
    code = _strip_comments(_step("Decode and check the upload keystore")["run"])
    assert "trap 'rm -f \"$password_file\"' EXIT" in code
    assert 'chmod 600 "$password_file"' in code
    keytool_idx = code.index("keytool -list")
    rm_idx = code.rindex('rm -f "$password_file"')
    assert rm_idx > keytool_idx


def test_mint_step_keeps_jwt_assertion_off_curl_argv_and_cleans_temp_files():
    code = _strip_comments(_step("Mint a Play Developer API token")["run"])
    assert "--data-urlencode" not in code
    assert 'chmod 600 "$token_cfg"' in code
    assert '--config "$token_cfg"' in code
    assert "trap 'rm -f \"$key_path\" \"$pem\" \"$token_cfg\"' EXIT" in code


def test_upload_step_keeps_bearer_token_off_curl_argv_and_uses_0600_config():
    code = _strip_comments(_step("Upload to the internal track")["run"])
    assert 'auth=("--header"' not in code
    assert "--header \"Authorization:" not in code
    assert "--header 'Authorization:" not in code
    assert 'chmod 600 "$auth_cfg"' in code
    assert "trap 'rm -f \"$auth_cfg\"' EXIT" in code
    curl_calls = re.findall(r"\bcurl\b[^\n]*", code)
    assert len(curl_calls) == 4
    for call in curl_calls:
        assert '--config "$auth_cfg"' in call
        assert "Bearer" not in call
        assert "PLAY_ACCESS_TOKEN" not in call


def test_cleanup_step_always_removes_keystore_and_play_temp_dirs():
    steps = _steps()
    cleanup = steps[-1]
    assert cleanup["name"] == "Clean up temporary credentials"
    assert cleanup["if"] == "always()"
    code = _strip_comments(cleanup["run"])
    assert 'rm -rf "$RUNNER_TEMP/keystore" "$RUNNER_TEMP/play"' in code


# ------------------------------------------------------------------ behavioral checks


def test_keystore_step_deletes_store_pass_on_success_and_failure(tmp_path):
    script = _step("Decode and check the upload keystore")["run"]
    for exit_code in (0, 1):
        case_dir = tmp_path / f"case_{exit_code}"
        case_dir.mkdir()
        stub_dir = case_dir / "bin"
        stub_dir.mkdir()
        seen_pass = case_dir / "seen_pass.txt"
        _write_executable(
            stub_dir / "keytool",
            "#!/usr/bin/env bash\n"
            f'for ((i=1; i<=$#; i++)); do\n'
            f'  if [ "${{!i}}" = "-storepass:file" ]; then\n'
            f'    next=$((i+1))\n'
            f'    cat "${{!next}}" > "{_to_bash_path(seen_pass)}"\n'
            f'  fi\n'
            f'done\n'
            f'exit {exit_code}\n',
        )
        result = _run_bash(
            script,
            {
                "ANDROID_UPLOAD_KEYSTORE_B64": base64.b64encode(b"fake-keystore").decode(),
                "ANDROID_UPLOAD_KEYSTORE_PASSWORD": "secret-store-password",
            },
            case_dir,
            stub_dir=stub_dir,
        )
        assert result.returncode == exit_code, result.stderr
        assert seen_pass.read_text(encoding="utf-8") == "secret-store-password"
        assert not (case_dir / "keystore" / "store.pass").exists()
        assert (case_dir / "keystore" / "upload.jks").exists()


def test_mint_step_passes_assertion_via_config_and_cleans_up(tmp_path):
    script = _step("Mint a Play Developer API token")["run"]
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    argv_log = tmp_path / "curl_argv.txt"
    cfg_dump = tmp_path / "curl_cfg.txt"
    cfg_mode = tmp_path / "curl_mode.txt"

    _write_executable(
        stub_dir / "openssl",
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "base64" ]; then\n'
        '  python3 -c "import base64,sys; sys.stdout.write(base64.b64encode(sys.stdin.buffer.read()).decode())"\n'
        'else\n'
        '  printf "fake-signature-bytes"\n'
        'fi\n',
    )
    _write_executable(
        stub_dir / "curl",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{_to_bash_path(argv_log)}"\n'
        'cfg=""\n'
        'for ((i=1; i<=$#; i++)); do\n'
        '  if [ "${!i}" = "--config" ]; then\n'
        '    next=$((i+1))\n'
        '    cfg="${!next}"\n'
        '  fi\n'
        'done\n'
        f'cat "$cfg" > "{_to_bash_path(cfg_dump)}"\n'
        f'python3 -c "import os,stat,sys; print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode)))" "$cfg" > "{_to_bash_path(cfg_mode)}"\n'
        'printf \'{"access_token":"minted-play-token"}\'\n',
    )

    sa_json = json.dumps(
        {
            "client_email": "play-uploader@example.iam.gserviceaccount.com",
            "token_uri": "https://oauth2.googleapis.com/token",
            "private_key": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----\n",
        }
    )
    result = _run_bash(
        script,
        {"PLAY_SERVICE_ACCOUNT_JSON": sa_json},
        tmp_path,
        stub_dir=stub_dir,
    )
    assert result.returncode == 0, result.stderr
    argv_text = argv_log.read_text(encoding="utf-8")
    assert "assertion=" not in argv_text
    assert "--data-urlencode" not in argv_text
    assert "--config" in argv_text

    cfg_text = cfg_dump.read_text(encoding="utf-8")
    assert 'data-urlencode = "grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer"' in cfg_text
    assert 'data-urlencode = "assertion=' in cfg_text
    if os.name != "nt":
        assert cfg_mode.read_text(encoding="utf-8").strip() == "0o600"

    assert not (tmp_path / "play" / "service-account.json").exists()
    assert not (tmp_path / "play" / "private.pem").exists()
    assert not (tmp_path / "play" / "token.cfg").exists()
    assert "PLAY_ACCESS_TOKEN=minted-play-token" in (tmp_path / "github_env").read_text(encoding="utf-8")


def test_upload_step_passes_bearer_token_via_config_and_cleans_up(tmp_path):
    script = _step("Upload to the internal track")["run"]
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    argv_log = tmp_path / "upload_argv.txt"
    cfg_dump = tmp_path / "upload_cfg.txt"
    cfg_mode = tmp_path / "upload_mode.txt"

    _write_executable(
        stub_dir / "curl",
        "#!/usr/bin/env bash\n"
        f'printf "CALL:%s\\n" "$*" >> "{_to_bash_path(argv_log)}"\n'
        'cfg=""\n'
        'for ((i=1; i<=$#; i++)); do\n'
        '  if [ "${!i}" = "--config" ]; then\n'
        '    next=$((i+1))\n'
        '    cfg="${!next}"\n'
        '  fi\n'
        'done\n'
        f'cat "$cfg" > "{_to_bash_path(cfg_dump)}"\n'
        f'python3 -c "import os,stat,sys; print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode)))" "$cfg" > "{_to_bash_path(cfg_mode)}"\n'
        'if [[ "$*" == *"/edits" ]]; then\n'
        '  printf \'{"id":"edit-123"}\'\n'
        'elif [[ "$*" == *"uploadType=media"* ]]; then\n'
        '  printf \'{"versionCode":10203}\'\n'
        'else\n'
        '  printf \'{}\'\n'
        'fi\n',
    )

    result = _run_bash(
        script,
        {
            "PLAY_ACCESS_TOKEN": "ya29.super-secret-bearer-token",
            "RELEASE_TAG": "android/v1.2.3",
        },
        tmp_path,
        stub_dir=stub_dir,
    )
    assert result.returncode == 0, result.stderr
    calls = argv_log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 4
    for call in calls:
        assert "ya29.super-secret-bearer-token" not in call
        assert "Authorization" not in call
        assert "--config" in call
    assert cfg_dump.read_text(encoding="utf-8").strip() == (
        'header = "Authorization: Bearer ya29.super-secret-bearer-token"'
    )
    if os.name != "nt":
        assert cfg_mode.read_text(encoding="utf-8").strip() == "0o600"
    assert not (tmp_path / "play" / "auth.cfg").exists()


def test_cleanup_step_deletes_keystore_and_play_directories(tmp_path):
    script = _step("Clean up temporary credentials")["run"]
    (tmp_path / "keystore").mkdir()
    (tmp_path / "keystore" / "upload.jks").write_bytes(b"jks")
    (tmp_path / "play").mkdir()
    (tmp_path / "play" / "service-account.json").write_text("{}", encoding="utf-8")

    result = _run_bash(script, {}, tmp_path)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "keystore").exists()
    assert not (tmp_path / "play").exists()


def test_curl_config_format_sends_form_assertion_and_bearer_header(tmp_path):
    curl_bin = shutil.which("curl.exe" if os.name == "nt" else "curl")
    if curl_bin is None:
        pytest.skip("curl not available")

    received: list[tuple[str, dict[str, str], bytes]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        token_cfg = tmp_path / "token.cfg"
        token_cfg.write_text(
            'data-urlencode = "grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer"\n'
            'data-urlencode = "assertion=hdr.clm.sig"\n',
            encoding="utf-8",
            newline="\n",
        )
        r1 = subprocess.run(
            [
                curl_bin,
                "--silent",
                "--show-error",
                "--fail",
                "--header",
                "Content-Type: application/x-www-form-urlencoded",
                "--config",
                str(token_cfg),
                f"http://127.0.0.1:{port}/token",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r1.returncode == 0, r1.stderr

        auth_cfg = tmp_path / "auth.cfg"
        auth_cfg.write_text(
            'header = "Authorization: Bearer ya29.test-token"\n',
            encoding="utf-8",
            newline="\n",
        )
        r2 = subprocess.run(
            [
                curl_bin,
                "--silent",
                "--show-error",
                "--fail",
                "--config",
                str(auth_cfg),
                "--header",
                "Content-Type: application/json",
                "--request",
                "POST",
                f"http://127.0.0.1:{port}/edits",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r2.returncode == 0, r2.stderr
    finally:
        server.shutdown()
        server.server_close()

    assert len(received) == 2
    path1, headers1, body1 = received[0]
    assert path1 == "/token"
    assert headers1["content-type"] == "application/x-www-form-urlencoded"
    form = parse_qs(body1.decode("utf-8"))
    assert form == {
        "grant_type": ["urn:ietf:params:oauth:grant-type:jwt-bearer"],
        "assertion": ["hdr.clm.sig"],
    }

    path2, headers2, _ = received[1]
    assert path2 == "/edits"
    assert headers2["authorization"] == "Bearer ya29.test-token"
    assert headers2["content-type"] == "application/json"
