"""Phase-1 boundary of the xviz service: loopback only, read-only, no credentials, no trading,
no service control (ADR 0001, spec §1 / §10.6)."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from entropy_arb.xviz import server

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "entropy_arb" / "xviz"
SOURCES = sorted(PKG.glob("*.py")) + [ROOT / "tools" / "xviz.py"]
UNIT = ROOT / "deploy" / "systemd" / "entropy-xviz.service"

FORBIDDEN_IMPORTS = (
    "entropy_arb.maker", "entropy_arb.engine", "entropy_arb.cross.venues", "lighter", "hyperliquid",
    "eth_account", "web3", "ccxt", "requests", "httpx", "websockets", "dotenv", "paramiko", "socket",
)
FORBIDDEN_TEXT = (
    "systemctl", "os.system", "create_subprocess_shell", "shell=True", "private_key", "secret", "api_key",
    "mnemonic", "credential", ".env", "getenv", "os.environ", "ClientSession", "sudo",
)


def _imports(path: Path) -> set[str]:
    out = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module)
    return out


def test_no_trading_credential_or_service_control_code():
    assert len(SOURCES) >= 8
    for path in SOURCES:
        bad = {m for m in _imports(path) if m.startswith(FORBIDDEN_IMPORTS)}
        assert not bad, f"{path.name} imports {bad}"
        text = path.read_text().lower()
        hits = [w for w in FORBIDDEN_TEXT if w.lower() in text]
        assert not hits, f"{path.name} contains {hits}"


def test_only_subprocess_is_the_backtest_rerun():
    users = {p.name for p in SOURCES if "subprocess" in p.read_text()}
    assert users == {"reruns.py"}
    text = (PKG / "reruns.py").read_text()
    assert text.count("create_subprocess_exec(") == 1 and 'XBACKTEST = ROOT / "tools" / "xbacktest.py"' in text


def test_loopback_only_bind_and_unit_file():
    assert server.HOST == "127.0.0.1" and server.PORT == 8765
    assert "host=HOST" in (PKG / "server.py").read_text()
    cli = (ROOT / "tools" / "xviz.py").read_text()
    assert "--host" not in cli and "0.0.0.0" not in cli
    unit = UNIT.read_text()
    for need in ("Nice=10", "Restart=on-failure", "tools/xviz.py --port 8765", "ssh -L 8765:127.0.0.1:8765"):
        assert need in unit, need
    directives = "\n".join(line for line in unit.splitlines() if not line.startswith("#"))
    assert "--host" not in directives and "0.0.0.0" not in directives and "tailscale" not in directives


def test_static_page_loads_nothing_external():
    for f in sorted((PKG / "static").glob("*.*")):
        text = f.read_text()
        assert "http://" not in text and "https://" not in text, f.name


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def test_full_workflow_never_writes_outside_its_output_dirs(tmp_path):
    from tests.test_xviz_freeze import PAIR, _setup

    data, runs, fees = _setup(tmp_path)
    data_before, all_before = _tree(data), _tree(tmp_path)

    async def go() -> None:
        app = server.make_app(runs, data, freezes_dir=tmp_path / "xviz" / "freezes", fees_path=fees,
                              health_cache=tmp_path / "xcache" / "health")
        async with TestClient(TestServer(app)) as c:
            for _ in range(100):
                if (await (await c.get("/api/live")).json())["status"] == "ready":
                    break
                await asyncio.sleep(0.05)
            assert (await c.get("/api/pair", params={"run": "r1", "pair": PAIR})).status == 200
            assert (await c.get("/api/pair", params={"run": "r1", "pair": PAIR, "notional": "1000"})).status == 200
            fz = await (await c.post("/api/freezes", json={"run": "r1", "pair": PAIR})).json()
            assert (await c.get(f"/api/freezes/{fz['id']}")).status == 200
            day = (await (await c.get("/api/runs/r1")).json())["days"][0]
            assert (await c.get("/api/health", params={"day": day})).status == 200
            assert (await c.get("/api/health/overview")).status == 200
            job = await (await c.post("/api/runs", json={"entry": "10", "window": 1800})).json()
            for _ in range(300):
                if app[server.RERUNS_KEY].job.status != "running":
                    break
                await asyncio.sleep(0.05)
            assert app[server.RERUNS_KEY].job.status == "done", job

    asyncio.run(go())
    assert _tree(data) == data_before                                   # logs/xbooks untouched
    new = {p for p in _tree(tmp_path) if p not in all_before}
    allowed = ("runs/", "xviz/freezes/", "xcache/")
    assert new and all(p.startswith(allowed) for p in new), sorted(p for p in new if not p.startswith(allowed))
