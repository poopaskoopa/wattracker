"""Where the connector's diagnostics go once there is no console to print to.

The frozen tray build is windowed. It has no stderr, and on Windows a write to
that closed handle raises rather than being quietly dropped, so "log to stderr"
stops being a harmless default and becomes a crash. The log file replaces it -
which makes the file the one place a rider's credential could end up sitting in
plaintext, and that is what most of this module is about.
"""
import logging
import os
import stat
import subprocess
import sys

import pytest

from wattracker_connector import config as connector_config
from wattracker_connector.__main__ import (
    _ConnectorHandler,
    _ConnectorStreamHandler,
    _fatal,
    _pair_interactively,
    _SecretRedactingFilter,
    _configure_logging,
    forget_secrets,
    main,
    redact_secret,
)

TOKEN = "s3cret-device-token-value-that-is-long-enough-abc"


@pytest.fixture(autouse=True)
def connector_dir(tmp_path, monkeypatch):
    """A private config dir, and a root logger returned to how it was found."""
    directory = tmp_path / "connector-config"
    monkeypatch.setenv("WATTRACKER_CONNECTOR_DIR", str(directory))
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    forget_secrets()
    yield directory
    for handler in [h for h in root.handlers if h not in before]:
        root.removeHandler(handler)
        handler.close()
    root.handlers[:] = before
    root.setLevel(level)
    # A secret registered by one test must not make the next one pass for free.
    forget_secrets()


def _log_text(directory) -> str:
    path = directory / "connector.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ------------------------------------------------------------- the file
def test_logging_writes_to_a_file_in_the_config_dir(connector_dir):
    _configure_logging(False)
    logging.getLogger("wattracker_connector.test").info("hello from the tray")

    assert "hello from the tray" in _log_text(connector_dir)
    assert connector_config.log_path() == str(connector_dir / "connector.log")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes are inert on Windows")
def test_the_log_is_owner_only(connector_dir):
    """It records what the connector does with the rider's files."""
    _configure_logging(False)
    logging.getLogger("wattracker_connector.test").info("something")

    mode = stat.S_IMODE(os.stat(connector_config.log_path()).st_mode)
    assert mode == 0o600, oct(mode)


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes are inert on Windows")
def test_a_rotated_log_is_owner_only_too(connector_dir, monkeypatch):
    """Restricting only the first file would protect the wrong one by morning."""
    monkeypatch.setattr("wattracker_connector.__main__._LOG_MAX_BYTES", 256)
    _configure_logging(False)
    log = logging.getLogger("wattracker_connector.test")
    for index in range(40):
        log.info("a line long enough to push this over the rotation size %d", index)

    rotated = connector_dir / "connector.log.1"
    assert rotated.exists(), sorted(p.name for p in connector_dir.iterdir())
    mode = stat.S_IMODE(os.stat(rotated).st_mode)
    assert mode == 0o600, oct(mode)


@pytest.mark.parametrize("verbose", [False, True])
def test_a_rotated_log_that_cannot_be_restricted_says_so_once(
    connector_dir, monkeypatch, verbose
):
    """The refusal is logged by the handler that is opening the file."""
    from wattracker_connector import __main__ as connector_main

    _configure_logging(verbose)
    (handler,) = [
        h for h in logging.getLogger().handlers
        if isinstance(h, connector_main._OwnerOnlyRotatingFileHandler)
    ]
    attempts = []

    def refuse(argv, *args, **kwargs):
        attempts.append(argv)
        raise subprocess.CalledProcessError(5, argv)

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(subprocess, "run", refuse)
    handler.acquire()
    try:
        handler.doRollover()
    finally:
        handler.release()
    logging.getLogger("wattracker_connector.test").info("still logging")

    assert len(attempts) == 3  # one probe, one reset, one grant
    text = _log_text(connector_dir)
    assert text.count("WARNING") == 1
    assert "connector.log to your Windows account" in text
    assert text.count("still logging") == 1
    assert ("returned non-zero exit status" in text) is verbose


# ------------------------------------------------------ the missing stderr
def test_a_windowed_process_with_no_stderr_still_logs(connector_dir, monkeypatch):
    """The whole reason this module exists.

    A frozen ``console=False`` build has ``sys.stderr is None``. Adding a
    StreamHandler for it would blow up on the first log line, on the machine
    furthest from a developer.
    """
    monkeypatch.setattr(sys, "stderr", None)
    _configure_logging(False)

    # Only our own handlers are inspected: pytest installs several of its own
    # on the root logger, and they are not what this is about.
    assert not any(
        isinstance(h, _ConnectorStreamHandler)
        for h in logging.getLogger().handlers
    )
    logging.getLogger("wattracker_connector.test").info("still recorded")
    assert "still recorded" in _log_text(connector_dir)


def test_a_console_run_still_gets_its_stream_handler(connector_dir):
    """The pip-installed console script must behave exactly as it did."""
    _configure_logging(False)

    assert any(
        isinstance(h, _ConnectorStreamHandler)
        for h in logging.getLogger().handlers
    )


def test_configuring_twice_does_not_double_every_line(connector_dir):
    _configure_logging(False)
    _configure_logging(True)
    logging.getLogger("wattracker_connector.test").info("once please")

    assert _log_text(connector_dir).count("once please") == 1


def test_an_unwritable_config_dir_costs_the_log_and_nothing_else(
    connector_dir, monkeypatch, capsys
):
    """Losing the log must never be what stops a rider connecting."""
    monkeypatch.setattr(
        "wattracker_connector.__main__.log_path",
        lambda: str(connector_dir / "no-such-subdir" / "connector.log"),
    )
    _configure_logging(False)
    logging.getLogger("wattracker_connector.test").info("carry on")

    assert "could not open the connector log file" in capsys.readouterr().err


# ---------------------------------------------------------- the credential
def test_the_token_never_reaches_the_log(connector_dir, capsys):
    """The property the PR #41 review confirmed, as an assertion.

    ``--show-config`` is the one command whose entire job is to show the saved
    settings, so it is where a token is most likely to be printed or logged by
    someone being helpful.
    """
    connector_config.save(
        {"server": "http://192.168.1.10:8000", "token": TOKEN,
         "activities_dir": None, "workouts_dir": None}
    )

    assert main(["--show-config"]) == 0

    captured = capsys.readouterr()
    assert TOKEN not in captured.out
    assert TOKEN not in captured.err
    assert "(set)" in captured.out
    assert TOKEN not in _log_text(connector_dir)


def test_a_token_passed_on_the_command_line_is_not_logged(connector_dir, capsys):
    """--save is the one path that is handed the plaintext directly."""
    assert main(
        ["--server", "http://192.168.1.10:8000", "--token", TOKEN, "--save",
         "--show-config"]
    ) == 0

    assert TOKEN not in _log_text(connector_dir)
    assert TOKEN not in capsys.readouterr().out


# ------------------------------------------------------------- -v
# The PR #93 review's third finding. --show-config and --save were pinned above
# and -v was not, so this file read as covering the credential when the one
# switch that actually writes it went untested.
#
# The exact line, from a real run with -v:
#   DEBUG websockets.client: > Authorization: Bearer FnI9DQ...
# websockets/client.py logs `"> %s: %s"` once per request header during the
# handshake, and this PR gave that output a persistent home (512 KiB x 3).
# "Send me your connector.log" then becomes "send me your device token", and
# with the escalation this branch adds, that is account takeover.
_HANDSHAKE_HEADER = "> %s: %s"


def _verbose_websockets_handshake(token=TOKEN):
    """Replay the handshake logging websockets does, at its own logger."""
    log = logging.getLogger("websockets.client")
    log.debug("> GET %s HTTP/1.1", "/ws/connector")
    log.debug(_HANDSHAKE_HEADER, "Host", "192.168.1.10:8000")
    log.debug(_HANDSHAKE_HEADER, "Authorization", f"Bearer {token}")


def test_verbose_does_not_write_the_bearer_token_to_the_log(connector_dir):
    _configure_logging(True)
    _verbose_websockets_handshake()

    text = _log_text(connector_dir)
    assert TOKEN not in text
    assert "Bearer [REDACTED]" in text


def test_verbose_does_not_write_the_bearer_token_to_stderr_either(
    connector_dir, capsys
):
    """The console script logs to both, and both outlive the moment."""
    _configure_logging(True)
    _verbose_websockets_handshake()

    err = capsys.readouterr().err
    assert TOKEN not in err
    assert "Bearer [REDACTED]" in err


def test_verbose_still_records_the_handshake_it_is_for(connector_dir):
    """Redaction must not be a level cut in disguise.

    -v exists so a rider with a flaky link can send a log that shows the
    handshake failing. Everything except the credential still has to be in it,
    including the other headers - a wrong Host is a real diagnosis.
    """
    _configure_logging(True)
    _verbose_websockets_handshake()

    text = _log_text(connector_dir)
    assert "> GET /ws/connector HTTP/1.1" in text
    assert "> Host: 192.168.1.10:8000" in text
    assert "> Authorization: " in text, "the header's presence is diagnostic"


def test_a_run_without_verbose_is_unchanged(connector_dir):
    """DEBUG stays off without -v; this fix must not turn it on."""
    _configure_logging(False)
    _verbose_websockets_handshake()

    assert "/ws/connector" not in _log_text(connector_dir)


def test_a_registered_token_is_redacted_in_any_shape(connector_dir):
    """Belt and braces: the scheme prefix is not the only way one gets out.

    The Bearer pattern only catches a credential that arrives spelled the way
    the header spells it. Anything that logs the configured settings, or a
    repr of the headers dict, prints the bare value - so the connector also
    registers its own token as a literal to scrub.
    """
    redact_secret(TOKEN)
    _configure_logging(True)

    logging.getLogger("wattracker_connector.test").debug(
        "connecting with %s", {"token": TOKEN}
    )
    text = _log_text(connector_dir)
    assert TOKEN not in text
    assert "[REDACTED]" in text


def test_registering_a_short_value_is_refused(connector_dir):
    """A one-character "secret" would redact the whole log into uselessness."""
    redact_secret("abc")
    _configure_logging(True)

    logging.getLogger("wattracker_connector.test").info("abcdefg is fine")
    assert "abcdefg is fine" in _log_text(connector_dir)


def test_the_filter_never_breaks_a_log_call(connector_dir):
    """Logging that raises is worse than logging that leaks."""
    class Explodes:
        def __str__(self):
            raise RuntimeError("no")

    redact_secret(TOKEN)
    record = logging.LogRecord(
        "x", logging.DEBUG, __file__, 0, "%s", (Explodes(),), None
    )
    assert _SecretRedactingFilter().filter(record) is True


def test_a_verbose_run_installs_the_redaction_on_every_handler(connector_dir):
    """Handler-level, not logger-level, and that distinction is the whole fix.

    A filter on the connector's root *logger* would never see this record:
    logger filters run only for records logged through that logger, and
    ``websockets.client`` is a different logger that merely propagates to the
    same handlers. Attaching to the handlers is what puts the filter in the
    path of every library the connector pulls in.
    """
    _configure_logging(True)

    ours = [
        h for h in logging.getLogger().handlers
        if isinstance(h, _ConnectorHandler)
    ]
    assert ours, "this run should have installed at least the file handler"
    for handler in ours:
        assert any(
            isinstance(f, _SecretRedactingFilter) for f in handler.filters
        ), handler


def test_a_traceback_carrying_the_credential_is_redacted(connector_dir):
    """The formatter renders exc_info long after the filter has run.

    Scrubbing msg and args does not touch a traceback: the formatter builds it
    from exc_info afterwards and appends it to the line. So a library that
    raises with the handshake header in the exception message writes the live
    credential into the file the rider is asked to email - past a filter that
    reports itself as covering the log.
    """
    redact_secret(TOKEN)
    _configure_logging(True)

    try:
        raise RuntimeError(f"handshake failed: Authorization: Bearer {TOKEN}")
    except RuntimeError:
        logging.getLogger("wattracker_connector.test").debug(
            "connection attempt failed", exc_info=True
        )

    text = _log_text(connector_dir)
    assert TOKEN not in text
    assert "[REDACTED]" in text
    # The diagnosis itself must survive: redacting by dropping the traceback
    # would take away the reason -v exists.
    assert "RuntimeError" in text


def test_a_non_string_message_is_redacted_like_an_argument(connector_dir):
    """``getMessage()`` renders a non-string msg with ``str()``.

    The guard used to be ``isinstance(record.msg, str)``, so a dict logged as
    the message itself walked straight past - while the very same dict passed
    as an *argument* was scrubbed, because the argument path already rendered
    non-strings. One rule for both is the fix.
    """
    redact_secret(TOKEN)
    _configure_logging(True)

    logging.getLogger("wattracker_connector.test").debug(
        {"authorization": f"Bearer {TOKEN}"}
    )

    text = _log_text(connector_dir)
    assert TOKEN not in text
    assert "[REDACTED]" in text


def test_a_record_that_cannot_be_scrubbed_loses_its_traceback_too(
    connector_dir, monkeypatch
):
    """The drop path must drop the traceback, not just the message.

    A record whose scrubbing raised is precisely the one most likely to be
    carrying something. Blanking the message while leaving exc_info for the
    formatter to render would defeat the point of blanking it.

    Redaction is made to fail outright rather than fed an awkward value: every
    natural candidate is already handled (_scrub catches a __str__ that raises,
    and a non-tuple, non-dict args matches neither branch), so the only honest
    way to reach the except is to break the thing the try block calls.
    """
    redact_secret(TOKEN)

    def explode(_value):
        raise RuntimeError("redaction itself failed")

    monkeypatch.setattr(_SecretRedactingFilter, "redact", staticmethod(explode))

    try:
        raise RuntimeError(f"Bearer {TOKEN}")
    except RuntimeError:
        record = logging.LogRecord(
            "x", logging.DEBUG, __file__, 0, "a message", (), sys.exc_info()
        )

    assert _SecretRedactingFilter().filter(record) is True
    assert record.exc_info is None
    assert not record.exc_text
    rendered = logging.Formatter().format(record)
    assert TOKEN not in rendered
    assert "could not be redacted" in rendered


# --------------------------------------------- failing where it can be seen
def test_a_startup_failure_with_no_stderr_is_shown_in_a_dialog(
    connector_dir, monkeypatch
):
    """The windowed build's only way to say anything before the tray exists.

    Found the hard way: a frozen connector whose config file was somewhere it
    could not see printed to a stderr that was None, logged to a file nobody
    had been told about, and exited 2. What the rider saw was an executable
    that flashes and vanishes.
    """
    _configure_logging(False)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(os, "name", "nt")

    shown = []

    class _FakeUser32:
        def MessageBoxW(self, hwnd, text, caption, flags):
            shown.append((text, caption, flags))
            return 1

    import ctypes

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: _FakeUser32(),
                        raising=False)

    _fatal("Missing: server, token.")

    assert shown and shown[0][0] == "Missing: server, token."
    # And the log still gets it, because that is what a rider gets asked for.
    assert "Missing: server, token." in _log_text(connector_dir)


def test_a_startup_failure_with_a_stderr_shows_no_dialog(connector_dir, capsys):
    """A console run and the packaging smoke test must never block on a modal.

    smoke_frozen_connector.py drives the same binary with pipes attached and
    reads the exit code; a dialog there is a hang, which is the failure mode
    this whole file exists to keep out of the frozen build.
    """
    _configure_logging(False)

    import ctypes

    def _refuse(*_args, **_kwargs):
        raise AssertionError("no dialog when there is a stream to print to")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ctypes, "WinDLL", _refuse, raising=False)
        _fatal("Missing: server, token.")

    assert "Missing: server, token." in capsys.readouterr().err
    assert "Missing: server, token." in _log_text(connector_dir)


# ------------------------------------------------- the unpaired frozen build
def test_a_cancelled_setup_window_exits_without_a_second_dialog(
    connector_dir, monkeypatch
):
    """They just closed the window that asked. Saying it again is nagging."""
    from wattracker_connector import setup_win32

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(setup_win32, "prompt_for_settings", lambda initial: None)
    # The mutex is per-process and held for its lifetime, so a second main()
    # in one test session would be turned away before it ever paired.
    monkeypatch.setattr(
        "wattracker_connector.__main__._claim_or_signal", lambda: True
    )

    assert main(["--tray"]) == 2
    log = _log_text(connector_dir)
    assert "cancelled" in log
    assert "Missing" not in log


def test_a_setup_window_that_cannot_open_falls_back_to_the_instructions(
    connector_dir, monkeypatch
):
    """No window means the rider has been told nothing at all yet."""
    from wattracker_connector import setup_win32

    def _refuse(_initial):
        raise setup_win32.SetupUnavailable("no desktop")

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(setup_win32, "prompt_for_settings", _refuse)
    monkeypatch.setattr(
        "wattracker_connector.__main__._claim_or_signal", lambda: True
    )

    assert main(["--tray"]) == 2
    log = _log_text(connector_dir)
    assert "Missing: server, token" in log


def test_a_setup_window_that_raises_is_not_what_kills_the_connector(
    connector_dir, monkeypatch
):
    """A broken dialog must degrade to the old behaviour, not to a traceback."""
    from wattracker_connector import setup_win32

    def _explode(_initial):
        raise RuntimeError("CreateWindowExW said no")

    monkeypatch.setattr(setup_win32, "prompt_for_settings", _explode)
    _configure_logging(False)

    assert _pair_interactively({}) == (None, False)
    assert "the setup window failed" in _log_text(connector_dir)


def test_a_pairing_from_the_window_is_saved_and_redacted(connector_dir, monkeypatch):
    """What the window returns has to survive a restart, and not land in the log."""
    from wattracker_connector import setup_win32

    # "nt" so main() reaches the tray branch rather than refusing it; the ACL
    # helper underneath save() is a best-effort icacls that is simply absent
    # off Windows, and swallows its own OSError.
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        setup_win32, "prompt_for_settings",
        lambda initial: {"server": "http://192.168.1.9:8000", "token": TOKEN},
    )
    # Stop main() before it dials out; pairing is all this test is about.
    monkeypatch.setattr(
        "wattracker_connector.__main__._tray_wanted",
        lambda args: True,
    )
    monkeypatch.setattr(
        "wattracker_connector.__main__._setup_wanted",
        lambda args: True,
    )
    monkeypatch.setattr(
        "wattracker_connector.__main__._run_with_tray",
        lambda connector, settings: 0,
    )
    monkeypatch.setattr(
        "wattracker_connector.__main__._claim_or_signal", lambda: True
    )

    assert main([]) == 0
    saved = connector_config.load()
    assert saved["server"] == "http://192.168.1.9:8000"
    assert saved["token"] == TOKEN
    # Registered on the way through, so the log never carries it.
    assert TOKEN not in _log_text(connector_dir)


def test_a_second_launch_is_turned_away_before_it_asks_for_a_pairing(
    connector_dir, monkeypatch
):
    """The mutex decides first, so two double-clicks are not two dialogs.

    A desktop shortcut plus a hurried second click is the ordinary way a
    second launch happens. Asking first and checking afterwards puts two
    identical windows on the screen wanting the same token, one of which
    exits whatever is typed into it.
    """
    from wattracker_connector import setup_win32

    asked = []
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        setup_win32, "prompt_for_settings",
        lambda initial: asked.append(initial) or {"server": "http://s:8000",
                                                  "token": TOKEN},
    )
    monkeypatch.setattr(
        "wattracker_connector.__main__._claim_or_signal", lambda: False
    )

    assert main(["--tray"]) == 0
    assert asked == []          # never got as far as a window
    assert connector_config.load() == {}   # and never wrote anything
