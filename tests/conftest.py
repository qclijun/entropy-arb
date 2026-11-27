"""Root pytest sandbox: isolate tests from .env secrets and external networks by default."""
from __future__ import annotations

import os
import socket
from typing import Any, Tuple

import dotenv.main
import pytest

_SENSITIVE_PREFIXES: Tuple[str, ...] = (
    "ARCUS_",
    "LIGHTER_",
    "ONDO_",
    "TELEGRAM_",
    "HYPERLIQUID_",
    "HL_",
)
_SENSITIVE_CONTAINS: Tuple[str, ...] = ("PRIVATE_KEY", "API_SECRET")
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1", ""))
_INET_FAMILIES = tuple(
    getattr(socket, name) for name in ("AF_INET", "AF_INET6") if hasattr(socket, name)
)
_AF_UNIX = getattr(socket, "AF_UNIX", -1)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-live",
        action="store_true",
        default=False,
        help="Allow @pytest.mark.live tests to use .env and external network",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live: test allowed to use live .env credentials and outbound network when --run-live is passed",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-live"):
        return
    skip_live = pytest.mark.skip(reason="live test skipped (pass --run-live)")
    for item in items:
        if item.get_closest_marker("live") is not None:
            item.add_marker(skip_live)


def _is_sensitive_env_key(name: str) -> bool:
    upper = name.upper()
    return upper.startswith(_SENSITIVE_PREFIXES) or any(tok in upper for tok in _SENSITIVE_CONTAINS)


def _check_socket_target(sock: socket.socket, address: Any) -> None:
    if sock.family == _AF_UNIX:
        return
    if sock.family in _INET_FAMILIES:
        if isinstance(address, tuple) and address and str(address[0]).lower() in _LOOPBACK_HOSTS:
            return
        raise RuntimeError(
            f"hermetic test sandbox blocked external network access to {address!r} "
            "(use @pytest.mark.live --run-live)"
        )


@pytest.fixture(autouse=True)
def _hermetic_offline_sandbox(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("live") is not None and request.config.getoption("--run-live"):
        return

    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setattr(dotenv.main.DotEnv, "set_as_environment_variables", lambda _self: False)
    for key in list(os.environ):
        if _is_sensitive_env_key(key):
            monkeypatch.delenv(key, raising=False)

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_sendto = socket.socket.sendto

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        _check_socket_target(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _check_socket_target(self, address)
        return orig_connect_ex(self, address)

    def guarded_sendto(self: socket.socket, data: Any, *args: Any) -> int:
        if args:
            _check_socket_target(self, args[-1])
        return orig_sendto(self, data, *args)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", guarded_sendto)
