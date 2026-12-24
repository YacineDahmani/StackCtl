from __future__ import annotations

import csv
import ctypes
import io
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Iterable

from stackctl.config import ServiceSpec

COMMON_DEV_PORTS = (3000, 4200, 5000, 5173, 5174, 8000, 8080, 8888)
DEV_IMAGE_HINTS = ("node.exe", "python.exe", "pythonw.exe", "uvicorn.exe", "node", "python", "python3")
NETSTAT_LINE_RE = re.compile(r"^\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$", re.IGNORECASE)

_BROWSER_PRESETS_WIN: dict[str, tuple[str, ...]] = {
    "helium": (
        r"%LOCALAPPDATA%\Programs\Helium\Application\helium.exe",
        r"%LOCALAPPDATA%\Helium\Application\helium.exe",
        r"%PROGRAMFILES%\Helium\Application\helium.exe",
    ),
    "brave": (
        r"%PROGRAMFILES%\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
    ),
    "chrome": (
        r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ),
    "edge": (
        r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
        r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
    ),
    "firefox": (
        r"%PROGRAMFILES%\Mozilla Firefox\firefox.exe",
    ),
}

_BROWSER_BINARIES: dict[str, tuple[str, ...]] = {
    "helium": ("helium", "helium-browser", "helium.exe"),
    "brave": ("brave", "brave-browser", "brave.exe"),
    "chrome": ("google-chrome", "chrome", "chrome.exe"),
    "edge": ("msedge", "msedge.exe"),
    "firefox": ("firefox", "firefox.exe"),
}


def get_process_create_time(pid: int) -> int | None:
    if pid <= 0:
        return None
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            class FILETIME(ctypes.Structure):
                _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

            creation = FILETIME()
            exit_t = FILETIME()
            kernel_t = FILETIME()
            user_t = FILETIME()
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            )
            if not ok:
                return None
            return (creation.high << 32) | creation.low
        finally:
            kernel32.CloseHandle(handle)
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.exists():
        try:
            parts = stat_file.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            return int(parts[19])
        except (IndexError, ValueError, OSError):
            return None
    return None


def is_pid_matching(pid: int, expected_create_time: int | None) -> bool:
    live_time = get_process_create_time(pid)
    if live_time is None:
        return False
    if expected_create_time is None:
        return True
    return live_time == expected_create_time


def is_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_port(
    port: int,
    *,
    timeout_s: float = 15.0,
    interval_s: float = 0.25,
    host: str = "127.0.0.1",
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if is_port_open(port, host=host, timeout=0.25):
            return True
        time.sleep(interval_s)
    return is_port_open(port, host=host, timeout=0.25)


def describe_port_owners(port: int) -> list[tuple[int, str]]:
    listening = list_listening_ports([port])
    pids = listening.get(port, [])
    if not pids:
        return []
    names = list_process_names()
    return [(pid, names.get(pid, "unknown")) for pid in pids]


def check_environment(*, browser: str = "default", editor: str = "code") -> list[tuple[str, str, str]]:
    checks: list[tuple[str, str, str]] = []
    checks.append(("python", "OK", f"{sys.version.split()[0]} ({sys.executable})"))
    for tool, hint in (
        ("git", "Install Git for .gitignore checks."),
        (editor, f"Install '{editor}' or change editor in projects.json."),
    ):
        found = shutil.which(tool)
        if found:
            checks.append((tool, "OK", found))
        else:
            checks.append((tool, "WARN", f"Not on PATH. {hint}"))

    if os.name == "nt":
        wt = shutil.which("wt.exe")
        checks.append(
            ("wt.exe", "OK", wt) if wt else ("wt.exe", "WARN", "Not found; services fall back to direct launch.")
        )
        wsl = shutil.which("wsl.exe")
        checks.append(
            ("wsl.exe", "OK", wsl) if wsl else ("wsl.exe", "WARN", "Not found; WSL projects unavailable.")
        )

    bkey = browser.strip().lower()
    if bkey in {"", "default", "system"}:
        checks.append(("browser", "OK", "system default"))
    else:
        bcmd = resolve_browser_cmd(browser)
        if bcmd:
            checks.append(("browser", "OK", f"{browser} ({bcmd[0]})"))
        else:
            checks.append(("browser", "WARN", f"'{browser}' not found; falls back to system default."))
    return checks


def parse_netstat_listening(output: str) -> dict[int, list[int]]:
    ports: dict[int, list[int]] = {}
    for line in output.splitlines():
        match = NETSTAT_LINE_RE.match(line)
        if not match:
            continue
        port = int(match.group(1))
        pid = int(match.group(2))
        if pid <= 0:
            continue
        bucket = ports.setdefault(port, [])
        if pid not in bucket:
            bucket.append(pid)
    return ports


def parse_tasklist_csv(output: str) -> dict[int, str]:
    names: dict[int, str] = {}
    reader = csv.reader(io.StringIO(output))
    for row in reader:
        if len(row) < 2:
            continue
        try:
            pid = int(row[1])
        except ValueError:
            continue
        names[pid] = row[0]
    return names


def list_listening_ports(target_ports: Iterable[int] | None = None) -> dict[int, list[int]]:
    wanted = set(target_ports) if target_ports is not None else None
    if os.name == "nt":
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            check=False,
        )
        found = parse_netstat_listening(proc.stdout)
        if wanted is None:
            return found
        return {p: pids for p, pids in found.items() if p in wanted}
    ports_to_check = wanted if wanted is not None else set(COMMON_DEV_PORTS)
    return {p: [] for p in sorted(ports_to_check) if is_port_open(p)}


def list_process_names() -> dict[int, str]:
    if os.name != "nt":
        return {}
    proc = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    return parse_tasklist_csv(proc.stdout)


def kill_process_tree(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def resolve_browser_cmd(browser: str) -> list[str] | None:
    key = browser.strip().lower()
    if key in {"", "default", "system"}:
        return None
    direct = Path(browser).expanduser()
    if direct.is_file():
        return [str(direct)]
    for bin_name in _BROWSER_BINARIES.get(key, (browser,)):
        found = shutil.which(bin_name)
        if found:
            return [found]
    if os.name == "nt":
        for template in _BROWSER_PRESETS_WIN.get(key, ()):
            expanded = Path(os.path.expandvars(template))
            if expanded.is_file():
                return [str(expanded)]
    return None


def open_browser(browser: str, url: str) -> tuple[bool, str]:
    cmd = resolve_browser_cmd(browser)
    if cmd is not None:
        subprocess.Popen(cmd + [url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, Path(cmd[0]).name
    if browser.strip().lower() in {"", "default", "system"}:
        webbrowser.open(url)
        return True, "default browser"
    webbrowser.open(url)
    return False, f"'{browser}' not found; opened system default browser instead"


def open_editor(editor: str, proj_path: Path) -> bool:
    exe = shutil.which(editor)
    if not exe:
        return False
    subprocess.Popen([exe, str(proj_path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def build_wt_command(
    project_name: str,
    services: Iterable[ServiceSpec],
    *,
    python_exe: str | None = None,
    proj_path: Path | None = None,
    wsl: bool = False,
) -> list[str]:
    py = python_exe or sys.executable
    svc_list = list(services)
    cmd = ["wt.exe"]
    if not svc_list:
        if wsl:
            cmd += ["-d", str(proj_path)] if proj_path else []
            cmd += ["wsl.exe"]
            if proj_path:
                cmd += ["--cd", str(proj_path)]
        else:
            if proj_path:
                cmd += ["-d", str(proj_path)]
        return cmd

    for idx, svc in enumerate(svc_list):
        if idx > 0:
            cmd.append(";")
            cmd.append("new-tab")
        cmd += ["--title", f"{project_name}:{svc.name}"]
        if wsl:
            cmd.append("wsl.exe")
            if proj_path:
                cmd += ["--cd", str(proj_path)]
            cmd += ["--", "python3", "-m", "stackctl", "_run", project_name, svc.name]
        else:
            if proj_path:
                cmd += ["-d", str(proj_path)]
            cmd += [py, "-m", "stackctl", "_run", project_name, svc.name]
    return cmd


def launch_services(
    project_name: str,
    services: list[ServiceSpec],
    proj_path: Path,
    *,
    wsl: bool = False,
) -> str:
    if os.name == "nt" and shutil.which("wt.exe"):
        cmd = build_wt_command(project_name, services, proj_path=proj_path, wsl=wsl)
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "wt"
    if not services:
        if wsl and shutil.which("wsl.exe"):
            subprocess.Popen(["wsl.exe", "--cd", str(proj_path)])
            return "wsl"
        return "none"
    for svc in services:
        subprocess.Popen(
            [sys.executable, "-m", "stackctl", "_run", project_name, svc.name],
            cwd=str(proj_path),
        )
    return "direct"


def is_dev_process_name(image_name: str) -> bool:
    lower = image_name.lower()
    return any(hint in lower for hint in DEV_IMAGE_HINTS)
