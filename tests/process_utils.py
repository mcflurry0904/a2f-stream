"""Process helpers shared by the phase 3/4 acceptance scripts.

On Windows ``.venv\\Scripts\\python.exe`` is a small launcher stub that spawns
the real interpreter as a *child*, so ``Popen.pid`` is not the server process:
terminating it would orphan the server, and measuring its RSS would report a few
megabytes. Everything here therefore works on the whole process tree.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_health(base_url: str, timeout_s: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1.0) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def spawn_server(
    port: int, env_overrides: dict[str, str] | None = None
) -> subprocess.Popen[bytes]:
    """Start ``python -m src.main`` on ``port`` with the given environment."""
    env = os.environ.copy()
    env.update(
        {
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "LOG_LEVEL": "warning",
            "PYTHONPATH": str(ROOT),
        }
    )
    env.update(env_overrides or {})
    kwargs: dict[str, Any] = {}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:  # pragma: no cover - CI/Linux path
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        [sys.executable, "-m", "src.main"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **kwargs,
    )


def kill_tree(pid: int) -> None:
    """Terminate ``pid`` and every descendant (server + Chromium children)."""
    if sys.platform.startswith("win"):
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            timeout=60,
        )
        return
    import signal  # pragma: no cover - CI/Linux path

    try:  # pragma: no cover
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        pass


def stop_server(process: subprocess.Popen[bytes]) -> str:
    """Kill the whole server tree and return whatever it logged."""
    output = ""
    if process.poll() is None:
        kill_tree(process.pid)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
    if process.stdout is not None:
        try:
            output = process.stdout.read().decode("utf-8", "replace")
        finally:
            process.stdout.close()
    return output


def process_tree_rss_mb(pid: int) -> float | None:
    """Resident memory of ``pid`` plus its descendants, in MB."""
    try:
        if sys.platform.startswith("win"):
            script = (
                "$all = Get-CimInstance Win32_Process | "
                "Select-Object ProcessId,ParentProcessId,WorkingSetSize; "
                f"$ids = New-Object System.Collections.Generic.List[int]; $ids.Add({pid}); "
                "$changed = $true; "
                "while ($changed) { $changed = $false; "
                "foreach ($p in $all) { "
                "if ($ids.Contains([int]$p.ParentProcessId) -and -not $ids.Contains([int]$p.ProcessId)) "
                "{ $ids.Add([int]$p.ProcessId); $changed = $true } } }; "
                "$sum = ($all | Where-Object { $ids.Contains([int]$_.ProcessId) } | "
                "Measure-Object WorkingSetSize -Sum).Sum; "
                "if ($sum) { [int64]$sum } else { 0 }"
            )
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=90,
            )
            return round(int(completed.stdout.strip()) / (1024 * 1024), 1)
        rss = 0  # pragma: no cover - CI/Linux path
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    rss += int(line.split()[1])
        children = subprocess.run(
            ["ps", "-o", "pid=", "--ppid", str(pid)],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.split()
        for child in children:
            child_rss = process_tree_rss_mb(int(child))
            if child_rss:
                rss += int(child_rss * 1024)
        return round(rss / 1024.0, 1)
    except Exception:  # pragma: no cover - diagnostics only
        return None


def count_marker_processes(marker: str) -> int:
    """How many live processes carry ``marker`` in their command line.

    The marker is passed through an environment variable on purpose: embedding it
    in the PowerShell command line would make the checker match itself.
    """
    if not marker:
        return 0
    env = os.environ.copy()
    env["A2F_PROCESS_MARKER"] = marker
    if sys.platform.startswith("win"):
        # Only non-shell processes carry the marker we care about (Chromium
        # browser/zygote/gpu children); excluding the checker shells also keeps
        # a stray PowerShell command line from matching itself.
        script = (
            "$needle = '*' + $env:A2F_PROCESS_MARKER + '*'; "
            "(Get-CimInstance Win32_Process | Where-Object { "
            "$_.ProcessId -ne $PID "
            "-and $_.Name -notlike 'pwsh*' -and $_.Name -notlike 'powershell*' "
            "-and $_.CommandLine -like $needle } | Measure-Object).Count"
        )
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=90,
            env=env,
        )
    else:  # pragma: no cover - CI/Linux path
        completed = subprocess.run(
            [
                "bash",
                "-lc",
                "ps -eo args | grep -F -- \"$A2F_PROCESS_MARKER\" "
                "| grep -v grep | grep -v 'bash -lc' | wc -l",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
    try:
        return int(completed.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):  # pragma: no cover - unexpected output
        return 0


def wait_for_marker_exit(marker: str, timeout_s: float = 15.0) -> int:
    """Poll until no process carries ``marker``; returns the last count."""
    deadline = time.monotonic() + timeout_s
    count = count_marker_processes(marker)
    while count and time.monotonic() < deadline:
        time.sleep(0.25)
        count = count_marker_processes(marker)
    return count
