"""Hermetic offline sandbox regression tests for tests/conftest.py."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from dotenv import load_dotenv

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.maker import live_gate  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_hermetic_sandbox_disables_dotenv_and_allows_test_monkeypatch(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ARCUS_API_PRIVATE_KEY=0xdeadbeef\n"
        "LIGHTER_API_PRIVATE_KEY=0xbead\n"
        "TELEGRAM_BOT_TOKEN=999:tok\n"
    )
    assert os.getenv("PYTHON_DOTENV_DISABLED") == "1"
    for key in ("ARCUS_API_PRIVATE_KEY", "LIGHTER_API_PRIVATE_KEY", "TELEGRAM_BOT_TOKEN"):
        assert key not in os.environ

    assert load_dotenv(env_file, override=True) is False
    for key in ("ARCUS_API_PRIVATE_KEY", "LIGHTER_API_PRIVATE_KEY", "TELEGRAM_BOT_TOKEN"):
        assert key not in os.environ

    # Already-imported `from dotenv import load_dotenv` bindings remain blocked even without PYTHON_DOTENV_DISABLED.
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    try:
        assert live_gate.load_dotenv(env_file, override=True) is False
    finally:
        for key in ("ARCUS_API_PRIVATE_KEY", "LIGHTER_API_PRIVATE_KEY", "TELEGRAM_BOT_TOKEN"):
            os.environ.pop(key, None)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    # Child subprocesses spawned inside tests must inherit dotenv isolation too.
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from dotenv import load_dotenv; "
            "assert load_dotenv(sys.argv[1], override=True) is False; "
            "assert 'ARCUS_API_PRIVATE_KEY' not in os.environ",
            str(env_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Explicit in-test monkeypatch.setenv remains fully functional.
    monkeypatch.setenv("LIGHTER_ACCOUNT_INDEX", "47768")
    assert os.environ["LIGHTER_ACCOUNT_INDEX"] == "47768"


def test_hermetic_sandbox_blocks_external_sockets_but_allows_loopback_and_unix():
    # AF_UNIX datagrams (asyncio loop internals, SdNotifier) must remain open.
    sock_name = f"\0sandbox_test_{uuid.uuid4().hex}"
    srv_unix = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    cli_unix = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        srv_unix.bind(sock_name)
        cli_unix.sendto(b"READY=1", sock_name)
        assert srv_unix.recv(64) == b"READY=1"
    finally:
        cli_unix.close()
        srv_unix.close()

    # Loopback TCP must remain open for local server fixtures.
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli.connect(("127.0.0.1", port))
        conn, _ = srv.accept()
        conn.close()
    finally:
        cli.close()
        srv.close()

    # External INET connections / datagrams must be blocked immediately.
    ext_tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ext_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(RuntimeError, match="hermetic test sandbox blocked external network access"):
            ext_tcp.connect(("1.1.1.1", 443))
        with pytest.raises(RuntimeError, match="hermetic test sandbox blocked external network access"):
            ext_tcp.connect_ex(("1.1.1.1", 443))
        with pytest.raises(RuntimeError, match="hermetic test sandbox blocked external network access"):
            ext_udp.sendto(b"x", ("8.8.8.8", 53))
        with pytest.raises(RuntimeError, match="hermetic test sandbox blocked external network access"):
            ext_udp.sendto(b"x", 0, ("8.8.8.8", 53))
    finally:
        ext_udp.close()
        ext_tcp.close()


def test_live_gate_confirm_live_cannot_read_env_or_connect_externally(tmp_path, monkeypatch):
    # Even with a .env in cwd (and even in CI without a repo-root .env), load_dotenv is blocked.
    (tmp_path / ".env").write_text(
        "LIGHTER_ACCOUNT_INDEX=47768\n"
        "LIGHTER_API_KEY_INDEX=4\n"
        "LIGHTER_API_PRIVATE_KEY=" + ("11" * 32) + "\n"
    )
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="LIGHTER_ACCOUNT_INDEX"):
        live_gate.main([
            "--gate", live_gate.GATE_RH_LIVE,
            "--config", str(ROOT / "live" / "config-spy.yaml"),
            "--ledger", str(tmp_path / "gate1.db"),
            "--confirm-live",
        ])

    # Even when credentials are set explicitly, outbound sockets are blocked before contacting RH.
    monkeypatch.setenv("LIGHTER_ACCOUNT_INDEX", "47768")
    monkeypatch.setenv("LIGHTER_API_KEY_INDEX", "4")
    monkeypatch.setenv("LIGHTER_API_PRIVATE_KEY", "11" * 32)
    monkeypatch.setenv("LIGHTER_RH_BASE_URL", "https://203.0.113.10")
    monkeypatch.setenv("LIGHTER_RH_WS_URL", "wss://203.0.113.10/stream")
    with pytest.raises(RuntimeError, match="hermetic test sandbox blocked external network access"):
        live_gate.main([
            "--gate", live_gate.GATE_RH_LIVE,
            "--config", str(ROOT / "live" / "config-spy.yaml"),
            "--ledger", str(tmp_path / "gate2.db"),
            "--confirm-live",
        ])


def test_hermetic_sandbox_scrubs_preexisting_parent_env_secrets():
    if os.getenv("_SANDBOX_CHILD_CHECK") == "1":
        return
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", __file__, "-k", "disables_dotenv"],
        env={
            **os.environ,
            "ARCUS_API_PRIVATE_KEY": "0xleaked",
            "TELEGRAM_BOT_TOKEN": "999:leaked",
            "_SANDBOX_CHILD_CHECK": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
