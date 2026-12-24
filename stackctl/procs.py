from __future__ import annotations

import calendar
import csv
import ctypes
import io
import os
import re
import shlex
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
DEV_IMAGE_HINTS = (
    "node.exe",
    "python.exe",
    "pythonw.exe",
    "uvicorn.exe",
    "node",
    "python",
    "python3",
    "uvicorn",
)
NETSTAT_LINE_RE = re.compile(r"^\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$", re.IGNORECASE)
SS_PORT_RE = re.compile(r":(\d+)\s*$")
SS_PID_RE = re.compile(r"\bpid=(\d+)")
LSOF_PORT_RE = re.compile(r":(\d+)(?:\s+\(LISTEN\))?\s*$")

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
    "chrome": ("google-chrome", "chromium", "chromium-browser", "chrome", "chrome.exe"),
    "edge": ("microsoft-edge", "msedge", "msedge.exe"),
    "firefox": ("firefox", "firefox.exe"),
}

_BROWSER_APPS_MACOS: dict[str, tuple[str, ...]] = {
    "helium": ("Helium",),
    "brave": ("Brave Browser",),
    "chrome": ("Google Chrome", "Chromium"),
    "edge": ("Microsoft Edge",),
    "firefox": ("Firefox",),
}

_LINUX_TERMINALS: tuple[str, ...] = (
    "gnome-terminal",
    "konsole",
    "xfce4-terminal",
    "kitty",
    "wezterm",
    "alacritty",
    "x-terminal-emulator",
)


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
    if shutil.which("ps"):
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        )
        raw = " ".join(proc.stdout.split())
        if proc.returncode == 0 and raw:
            try:
                dt = time.strptime(raw, "%a %b %d %H:%M:%S %Y")
                return calendar.timegm(dt)
            except ValueError:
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
    else:
        term = _detect_posix_terminal()
        if term:
            checks.append(("terminal", "OK", term))
        else:
            checks.append(("terminal", "WARN", "No terminal emulator/tmux detected; services launch directly."))
        for tool, hint in (
            ("ps", "Install procps for process inspection."),
        ):
            found = shutil.which(tool)
            checks.append((tool, "OK", found) if found else (tool, "WARN", f"Not on PATH. {hint}"))
        port_tool = shutil.which("ss") or shutil.which("lsof")
        if port_tool:
            checks.append(("ports", "OK", port_tool))
        else:
            checks.append(("ports", "WARN", "Install 'ss' or 'lsof' for PID lookup on listening ports."))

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


def parse_ss_listening(output: str) -> dict[int, list[int]]:
    ports: dict[int, list[int]] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        if parts[0].upper() == "STATE":
            continue
        local_addr = parts[3]
        port_match = SS_PORT_RE.search(local_addr)
        if not port_match:
            continue
        port = int(port_match.group(1))
        pids = [int(m) for m in SS_PID_RE.findall(line) if int(m) > 0]
        bucket = ports.setdefault(port, [])
        for pid in pids:
            if pid not in bucket:
                bucket.append(pid)
    return ports


def parse_lsof_listening(output: str) -> dict[int, list[int]]:
    ports: dict[int, list[int]] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 9 or parts[0].upper() == "COMMAND":
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        if pid <= 0:
            continue
        rest = " ".join(parts[8:])
        match = LSOF_PORT_RE.search(rest)
        if not match:
            continue
        port = int(match.group(1))
        bucket = ports.setdefault(port, [])
        if pid not in bucket:
            bucket.append(pid)
    return ports


def parse_ps_output(output: str) -> dict[int, str]:
    names: dict[int, str] = {}
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        comm = Path(parts[1].strip()).name
        if comm:
            names[pid] = comm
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

    found: dict[int, list[int]] = {}
    if shutil.which("ss"):
        proc = subprocess.run(
            ["ss", "-ltnp"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            found = parse_ss_listening(proc.stdout)
    elif shutil.which("lsof"):
        proc = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            found = parse_lsof_listening(proc.stdout)

    if found:
        if wanted is None:
            return found
        return {p: pids for p, pids in found.items() if p in wanted}

    ports_to_check = wanted if wanted is not None else set(COMMON_DEV_PORTS)
    return {p: [] for p in sorted(ports_to_check) if is_port_open(p)}


def list_process_names() -> dict[int, str]:
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return parse_tasklist_csv(proc.stdout)
    if shutil.which("ps"):
        proc = subprocess.run(
            ["ps", "-eo", "pid=,comm="],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return parse_ps_output(proc.stdout)
    return {}


def _posix_descendants(root_pid: int) -> list[int]:
    if not shutil.which("ps"):
        return []
    proc = subprocess.run(
        ["ps", "-eo", "pid=,ppid="],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    children: dict[int, list[int]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)
    order: list[int] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        cur = stack.pop()
        for child in children.get(cur, ()):
            if child not in seen:
                seen.add(child)
                order.append(child)
                stack.append(child)
    return list(reversed(order))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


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
        pgid = os.getpgid(pid)
    except OSError:
        return False

    if pgid == pid and hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            return False
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        if _pid_alive(pid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        return True

    targets = [*_posix_descendants(pid), pid]
    signaled = False
    for target in targets:
        try:
            os.kill(target, signal.SIGTERM)
            signaled = True
        except OSError:
            pass
    if not signaled:
        return False
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and any(_pid_alive(t) for t in targets):
        time.sleep(0.05)
    for target in targets:
        if _pid_alive(target):
            try:
                os.kill(target, signal.SIGKILL)
            except OSError:
                pass
    return True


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
    if sys.platform == "darwin":
        for app_name in _BROWSER_APPS_MACOS.get(key, ()):
            if Path(f"/Applications/{app_name}.app").exists():
                return ["open", "-a", app_name]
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
        return True, cmd[-1] if cmd[0] == "open" else Path(cmd[0]).name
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


def _detect_posix_terminal() -> str | None:
    if os.environ.get("TMUX") and shutil.which("tmux"):
        return "tmux"
    if sys.platform == "darwin" and shutil.which("osascript"):
        return "Terminal.app"
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        env_term = os.environ.get("TERMINAL", "").strip()
        if env_term and shutil.which(env_term):
            return env_term
        for candidate in _LINUX_TERMINALS:
            if shutil.which(candidate):
                return candidate
    return None


def build_tmux_command(
    project_name: str,
    svc: ServiceSpec,
    *,
    python_exe: str | None = None,
    proj_path: Path | None = None,
) -> list[str]:
    py = python_exe or sys.executable
    cmd = ["tmux", "new-window", "-n", f"{project_name}:{svc.name}"]
    if proj_path:
        cmd += ["-c", str(proj_path)]
    cmd += [py, "-m", "stackctl", "_run", project_name, svc.name]
    return cmd


def _build_linux_terminal_command(
    term: str,
    title: str,
    cwd: Path,
    run_cmd: list[str],
) -> list[str]:
    name = Path(term).name.lower()
    if name == "gnome-terminal":
        return [term, f"--title={title}", f"--working-directory={cwd}", "--", *run_cmd]
    if name == "konsole":
        return [term, "--workdir", str(cwd), "-e", *run_cmd]
    if name == "xfce4-terminal":
        return [term, f"--title={title}", f"--working-directory={cwd}", "-x", *run_cmd]
    if name == "kitty":
        return [term, "--title", title, "--directory", str(cwd), *run_cmd]
    if name == "wezterm":
        return [term, "start", "--cwd", str(cwd), "--", *run_cmd]
    if name == "alacritty":
        return [term, "--title", title, "--working-directory", str(cwd), "-e", *run_cmd]
    return [term, "-e", *run_cmd]


def _launch_macos_terminal(cwd: Path, run_cmd: list[str]) -> bool:
    shell_line = f"cd {shlex.quote(str(cwd))} && {shlex.join(run_cmd)}"
    escaped = shell_line.replace("\\", "\\\\").replace('"', '\\"')
    script = f'tell application "Terminal" to do script "{escaped}"'
    proc = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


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
        if os.name == "nt" and wsl and shutil.which("wsl.exe"):
            subprocess.Popen(["wsl.exe", "--cd", str(proj_path)])
            return "wsl"
        return "none"

    if os.name != "nt":
        term = _detect_posix_terminal()
        if term == "tmux":
            for svc in services:
                subprocess.Popen(
                    build_tmux_command(project_name, svc, proj_path=proj_path),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            return "tmux"
        if term == "Terminal.app":
            launched_all = True
            for svc in services:
                run_cmd = [sys.executable, "-m", "stackctl", "_run", project_name, svc.name]
                if not _launch_macos_terminal(proj_path, run_cmd):
                    launched_all = False
                    break
            if launched_all:
                return "terminal"
        elif term is not None:
            for svc in services:
                run_cmd = [sys.executable, "-m", "stackctl", "_run", project_name, svc.name]
                cmd = _build_linux_terminal_command(term, f"{project_name}:{svc.name}", proj_path, run_cmd)
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            return "terminal"

    for svc in services:
        subprocess.Popen(
            [sys.executable, "-m", "stackctl", "_run", project_name, svc.name],
            cwd=str(proj_path),
        )
    return "direct"


def is_dev_process_name(image_name: str) -> bool:
    lower = image_name.lower()
    return any(hint in lower for hint in DEV_IMAGE_HINTS)
