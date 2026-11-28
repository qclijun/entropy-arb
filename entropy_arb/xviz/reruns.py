"""Full backtest reruns: one `tools/xbacktest.py --out` child process at a time.

The service never opens a `Pool` itself; the child does, in its own process
group so a cancel (SIGTERM to the group) also stops its workers.
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from entropy_arb.cross import sim
from entropy_arb.cross.quotes import ROOT

XBACKTEST = ROOT / "tools" / "xbacktest.py"
_PROGRESS = re.compile(r"^\[(\d+)/(\d+)\]")
LOG_KEEP = 400   # lines kept in memory for late SSE subscribers; the full log is on disk


class Busy(RuntimeError):
    pass


@dataclass
class Job:
    id: str
    argv: list[str]
    params: dict[str, Any]
    status: str = "running"         # running | done | failed | cancelled
    done: int = 0
    total: int = 0
    returncode: Optional[int] = None
    lines: list[str] = field(default_factory=list)
    cancelled: bool = False

    def progress(self) -> dict[str, Any]:
        return {"id": self.id, "status": self.status, "done": self.done, "total": self.total,
                "pct": 100.0 if self.status == "done" else (self.done / self.total * 100 if self.total else 0.0)}

    def snapshot(self) -> dict[str, Any]:
        return {**self.progress(), "params": self.params, "returncode": self.returncode,
                "lines": self.lines[-LOG_KEEP:]}


def cli_args(p: sim.Params, entries: Sequence[float], last: Optional[int]) -> list[str]:
    """`tools/xbacktest.py` flags for one global parameter set."""
    args = ["--notional", f"{p.notional:g}", "--entry", ",".join(f"{e:g}" for e in entries),
            "--window", str(p.window), "--exit", f"{p.exit_bps:g}", "--stop", f"{p.stop_bps:g}",
            "--max-hold", str(p.max_hold), "--lag", str(p.lag), "--max-age-ms", str(p.max_age_ms)]
    return args + (["--last", str(last)] if last else [])


class Reruns:
    def __init__(self, runs_dir: Path, data_root: Path,
                 publish: Callable[[str, dict[str, Any]], None], script: Path = XBACKTEST) -> None:
        self.runs_dir, self.data_root, self.publish, self.script = runs_dir, data_root, publish, script
        self.job: Optional[Job] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._task: Optional[asyncio.Task[None]] = None

    def running(self) -> bool:
        return self.job is not None and self.job.status == "running"

    def _new_dir(self) -> tuple[str, Path]:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        for n in range(100):
            run_id = stamp if n == 0 else f"{stamp}-{n}"
            try:
                (self.runs_dir / run_id).mkdir(parents=True)
                return run_id, self.runs_dir / run_id
            except FileExistsError:
                continue
        raise RuntimeError("cannot allocate a run directory")

    async def start(self, args: list[str], params: dict[str, Any]) -> Job:
        if self.running():
            raise Busy(f"run {self.job.id if self.job else ''} is still running")
        run_id, run_dir = self._new_dir()
        argv = [sys.executable, str(self.script), "--data", str(self.data_root),
                "--out", str(run_dir / "result.json"), *args]
        job = Job(run_id, argv, params)
        self._proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
        self.job = job
        self.publish("rerun", job.snapshot())
        self._task = asyncio.create_task(self._pump(job, self._proc, run_dir))
        return job

    async def _pump(self, job: Job, proc: asyncio.subprocess.Process, run_dir: Path) -> None:
        assert proc.stderr is not None
        with (run_dir / "stderr.log").open("w") as log:
            async for raw in proc.stderr:
                line = raw.decode(errors="replace").rstrip("\n")
                log.write(line + "\n")
                log.flush()
                job.lines.append(line)
                del job.lines[:-LOG_KEEP]
                m = _PROGRESS.match(line)
                if m:
                    job.done, job.total = int(m.group(1)), int(m.group(2))
                self.publish("rerun_line", {**job.progress(), "line": line})
        job.returncode = await proc.wait()
        ok = job.returncode == 0 and (run_dir / "result.json").is_file()
        job.status = "cancelled" if job.cancelled else "done" if ok else "failed"
        self.publish("rerun", job.snapshot())

    def cancel(self, run_id: str) -> bool:
        """SIGTERM the running child's whole process group; False if `run_id` is not running."""
        if not self.running() or self.job is None or self.job.id != run_id or self._proc is None:
            return False
        self.job.cancelled = True
        try:
            os.killpg(self._proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        return True

    async def close(self) -> None:
        """Stop a running child when the service shuts down."""
        if self.job is not None and self.running():
            self.cancel(self.job.id)
        if self._task is not None:
            await self._task
