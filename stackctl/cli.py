from __future__ import annotations

import argparse
import difflib
import getpass
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from urllib.parse import urlparse

from stackctl import __version__
from stackctl.config import (
    ConfigError,
    ProjectSpec,
    load_projects,
    load_raw_projects,
    merge_local_config,
    projects_path,
    resolve_contained,
    save_raw_projects,
)
from stackctl.detect import detect_project, inspect_project
from stackctl.envtool import (
    EnvAudit,
    audit_env,
    copy_example_env,
    generate_secret,
    read_env_file,
    update_env_file,
)
from stackctl.procs import (
    COMMON_DEV_PORTS,
    check_environment,
    describe_port_owners,
    get_process_create_time,
    is_dev_process_name,
    is_pid_matching,
    is_port_open,
    kill_process_tree,
    launch_services,
    list_listening_ports,
    list_process_names,
    open_browser,
    open_editor,
    wait_for_port,
)
from stackctl.state import (
    ProcessRecord,
    load_state,
    record_key,
    record_process,
    remove_process,
)
from stackctl.ui import badge, confirm, print_error, print_warn, render_table

SUBCOMMANDS = frozenset({"list", "status", "kill", "restart", "init", "env", "config", "detect", "doctor", "_run"})


def _get_project(projects: dict[str, ProjectSpec], name: str) -> ProjectSpec | None:
    proj = projects.get(name)
    if proj is None:
        return None
    return merge_local_config(proj)


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-_").lower()
    return slug or "app"


def _unknown_project_error(name: str, projects: dict[str, ProjectSpec]) -> None:
    close = difflib.get_close_matches(name, list(projects.keys()), n=2, cutoff=0.5)
    if close:
        hint = f"Did you mean '{close[0]}'? Or run 'stackctl list'."
    else:
        hint = "Run 'stackctl list' or 'stackctl init' to add it."
    print_error(f"No project named '{name}'.", fix=hint)


def _apply_env_fixes(project: ProjectSpec, audit: EnvAudit, *, rotate: bool = False) -> bool:
    updates: dict[str, str] = {}
    env_spec = project.env
    assert env_spec is not None

    if not audit.exists and env_spec.example:
        ex_path = resolve_contained(project.path, env_spec.example, f"{project.name}.env.example")
        if ex_path.exists():
            copy_example_env(ex_path, audit.env_path)
            print(f"{badge('OK')} Created {env_spec.file} from {env_spec.example}")

    if audit.gitignore_warning:
        print_warn(
            f"{env_spec.file} is not ignored by .gitignore.",
            f"Add '{env_spec.file}' to .gitignore before committing.",
        )

    targets = (
        list(env_spec.secrets)
        if rotate
        else list(audit.missing_secrets) + list(audit.placeholder_secrets)
    )
    seen: set[str] = set()
    for spec in targets:
        if spec.key in seen:
            continue
        seen.add(spec.key)
        if spec.kind == "password":
            if not sys.stdin.isatty():
                print_warn(f"Skipping {spec.key} (non-interactive shell; set it in {env_spec.file}).")
                continue
            first = getpass.getpass(f"Enter value for {spec.key} (hidden): ")
            if not first:
                print_warn(f"Skipped {spec.key} (empty input).")
                continue
            second = getpass.getpass(f"Confirm {spec.key}: ")
            if first != second:
                print_error(f"{spec.key} values did not match.", fix="Re-run 'stackctl env'.")
                return False
            updates[spec.key] = first
        else:
            updates[spec.key] = generate_secret(spec)
            print(f"{badge('OK')} Generated {spec.key} ({spec.kind}, {spec.num_bytes} bytes) -> {env_spec.file}")

    for pspec in env_spec.prompts:
        if pspec.key in audit.missing_prompts and sys.stdin.isatty():
            suffix = f" [{pspec.default}]" if pspec.default else ""
            raw = input(f"{pspec.label}{suffix}: ").strip()
            value = raw or pspec.default
            if value:
                updates[pspec.key] = value

    if updates:
        update_env_file(audit.env_path, updates)
        print(f"{badge('OK')} Updated {len(updates)} key(s) in {env_spec.file} (values not printed).")
    return True


def _resolve_cmd(cmd: tuple[str, ...], cwd: Path) -> list[str]:
    parts = list(cmd)
    if not parts:
        return parts
    head = parts[0]
    if "/" in head or "\\" in head:
        exe = Path(head)
        if not exe.is_absolute():
            candidate = cwd / exe
            if candidate.exists():
                parts[0] = str(candidate.resolve())
                return parts
            # Cross-platform fallback for shared .sctl.json venv paths
            norm = head.replace("\\", "/")
            alt = None
            if os.name != "nt" and "/Scripts/" in norm:
                alt = norm.replace("/Scripts/", "/bin/")
                if alt.lower().endswith(".exe"):
                    alt = alt[:-4]
            elif os.name == "nt" and "/bin/" in norm:
                alt = norm.replace("/bin/", "/Scripts/")
                if not alt.lower().endswith(".exe"):
                    alt = f"{alt}.exe"
            if alt:
                alt_cand = cwd / alt
                if alt_cand.exists():
                    parts[0] = str(alt_cand.resolve())
                    return parts
    elif os.name != "nt" and head.lower().endswith((".cmd", ".bat")):
        bare = head.rsplit(".", 1)[0]
        if shutil.which(bare):
            parts[0] = bare
    return parts


def _run_setup_commands(project: ProjectSpec) -> int:
    if not project.setup_commands:
        print(f"{badge('OK')} No setup_commands configured for '{project.name}'.")
        return 0
    env_values: dict[str, str] = {}
    if project.env:
        env_path = resolve_contained(project.path, project.env.file, f"{project.name}.env.file")
        env_values = read_env_file(env_path)

    for setup in project.setup_commands:
        cwd = resolve_contained(project.path, setup.cwd, f"{project.name}.setup_commands.{setup.name}")
        proc_env = os.environ.copy()
        missing: list[str] = []
        for key in setup.env_keys:
            if key in env_values and env_values[key]:
                proc_env[key] = env_values[key]
            elif key not in proc_env:
                missing.append(key)
        if missing:
            print_error(
                f"Setup command '{setup.name}' is missing env keys: {', '.join(missing)}.",
                fix=f"Run 'stackctl env {project.name} --generate' first.",
            )
            return 1
        print(f"{badge('UP')} Running setup '{setup.name}'...")
        res = subprocess.run(_resolve_cmd(setup.cmd, cwd), cwd=str(cwd), env=proc_env, check=False)
        if res.returncode != 0:
            print_error(f"Setup command '{setup.name}' exited with code {res.returncode}.")
            return res.returncode
        print(f"{badge('OK')} Setup '{setup.name}' finished.")
    return 0


def _cmd_list() -> int:
    projects = load_projects()
    if not projects:
        print(f"No projects configured in {projects_path()}.")
        print("Run 'stackctl init' inside a project directory to add one.")
        return 0

    rows: list[list[str]] = []
    for raw_proj in projects.values():
        proj = merge_local_config(raw_proj)
        ports = [s.port for s in proj.services if s.port is not None]
        live_ports = [p for p in ports if is_port_open(p)]
        if not ports:
            state = "WSL" if proj.wsl else "SHELL"
        elif len(live_ports) == len(ports):
            state = "UP"
        elif live_ports:
            state = f"{len(live_ports)}/{len(ports)}"
        else:
            state = "DOWN"

        flags: list[str] = []
        env_audit = audit_env(proj)
        if env_audit and (
            env_audit.missing_secrets or env_audit.placeholder_secrets or not env_audit.exists
        ):
            flags.append("ENV!")
        for db_rel in proj.db_checks:
            db_path = resolve_contained(proj.path, db_rel, f"{proj.name}.db_checks")
            if not db_path.exists() or db_path.stat().st_size == 0:
                flags.append("DB!")
                break
        if proj.wsl:
            flags.append("wsl")

        port_str = ",".join(str(p) for p in ports) if ports else "-"
        rows.append([proj.name, state, port_str, proj.browser, " ".join(flags) or "-"])

    print(render_table(["PROJECT", "STATE", "PORTS", "BROWSER", "FLAGS"], rows))
    return 0


def _cmd_status() -> int:
    projects = load_projects()
    state = load_state()

    port_candidates: dict[int, list[str]] = {}
    target_ports = set(COMMON_DEV_PORTS)
    for raw_proj in projects.values():
        proj = merge_local_config(raw_proj)
        for svc in proj.services:
            if svc.port is not None:
                target_ports.add(svc.port)
                port_candidates.setdefault(svc.port, []).append(f"{proj.name}:{svc.name}")

    listening = list_listening_ports(target_ports)
    proc_names = list_process_names() if listening else {}

    tracked_rows: list[list[str]] = []
    live_port_owners: dict[int, str] = {}
    for rec in sorted(state.values(), key=lambda r: (r.project, r.service)):
        alive = is_pid_matching(rec.pid, rec.create_time)
        status = "UP" if alive else "STALE"
        if alive and rec.port is not None:
            live_port_owners[rec.port] = f"{rec.project}:{rec.service}"
        tracked_rows.append(
            [
                f"{rec.project}:{rec.service}",
                status,
                str(rec.pid),
                str(rec.port) if rec.port else "-",
            ]
        )

    if tracked_rows:
        print("Tracked processes:")
        print(render_table(["SERVICE", "STATE", "PID", "PORT"], tracked_rows, right_align={2, 3}))
        print()

    def _owner_label(port: int) -> str:
        if port in live_port_owners:
            return live_port_owners[port]
        matches = port_candidates.get(port, [])
        if not matches:
            return "untracked"
        if len(matches) == 1:
            return matches[0]
        return f"{matches[0]} (+{len(matches) - 1} more)"

    port_rows: list[list[str]] = []
    for port in sorted(listening):
        pids = listening[port]
        owner = _owner_label(port)
        if pids:
            for pid in pids:
                port_rows.append([str(port), str(pid), proc_names.get(pid, "-"), owner])
        else:
            port_rows.append([str(port), "-", "-", owner])

    if port_rows:
        print("Active dev ports:")
        print(render_table(["PORT", "PID", "PROCESS", "OWNER"], port_rows, right_align={0, 1}))
    elif not tracked_rows:
        print("Nothing running right now.")
    return 0


def _is_service_running(
    project_name: str,
    svc: object,
    state: dict[str, ProcessRecord],
) -> bool:
    port = getattr(svc, "port", None)
    if port is not None:
        return is_port_open(port)
    rec = state.get(record_key(project_name, getattr(svc, "name")))
    if rec is None:
        return False
    return is_pid_matching(rec.pid, rec.create_time)


def _select_services(
    proj: ProjectSpec,
    *,
    service: str | None = None,
    only_down: bool = False,
) -> list | None:
    if service is not None:
        match = next((s for s in proj.services if s.name == service), None)
        if match is None:
            available = ", ".join(s.name for s in proj.services) or "none"
            print_error(
                f"No service named '{service}' in '{proj.name}'.",
                fix=f"Available: {available}.",
            )
            return None
        return [match]
    if only_down:
        state = load_state()
        return [s for s in proj.services if not _is_service_running(proj.name, s, state)]
    return list(proj.services)


def _stop_tracked(project_name: str, service_name: str | None = None) -> int:
    state = load_state()
    matches = [
        r
        for r in state.values()
        if r.project == project_name and (service_name is None or r.service == service_name)
    ]
    label = f"{project_name}:{service_name}" if service_name else project_name
    if not matches:
        print(f"Nothing tracked for '{label}'.")
        return 0
    stopped = 0
    for rec in matches:
        if not is_pid_matching(rec.pid, rec.create_time):
            remove_process(rec.project, rec.service, only_if_pid=rec.pid)
            print(f"{badge('STALE')} Cleaned up old record for {rec.project}:{rec.service} (PID {rec.pid}).")
            continue
        ok = kill_process_tree(rec.pid)
        remove_process(rec.project, rec.service, only_if_pid=rec.pid)
        if ok:
            stopped += 1
            print(f"{badge('OK')} Stopped {rec.project}:{rec.service} (PID {rec.pid}).")
        else:
            print_error(f"Couldn't stop {rec.project}:{rec.service} (PID {rec.pid}).")
    return stopped


def _check_port_collisions(services: list) -> bool:
    collisions: list[tuple[str, int]] = []
    for svc in services:
        if svc.port is not None and is_port_open(svc.port):
            collisions.append((svc.name, svc.port))
    if not collisions:
        return False
    for svc_name, port in collisions:
        owners = describe_port_owners(port)
        if owners:
            owner_str = ", ".join(f"{img} (PID {pid})" for pid, img in owners)
            why = f"Held by {owner_str}."
        else:
            why = ""
        print_error(
            f"Port {port} for '{svc_name}' is already in use.",
            why=why,
            fix="Run 'stackctl kill' to stop what's using it.",
        )
    return True


def _wait_for_port_close(port: int, *, timeout_s: float = 2.0, interval_s: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not is_port_open(port):
            return True
        time.sleep(interval_s)
    return not is_port_open(port)


def _cmd_kill(
    project_name: str | None,
    service_name: str | None = None,
    *,
    assume_yes: bool,
) -> int:
    if project_name:
        _stop_tracked(project_name, service_name)
        return 0

    projects = load_projects()
    target_ports = set(COMMON_DEV_PORTS)
    for raw_proj in projects.values():
        proj = merge_local_config(raw_proj)
        for svc in proj.services:
            if svc.port is not None:
                target_ports.add(svc.port)
    listening = list_listening_ports(target_ports)
    proc_names = list_process_names() if listening else {}

    candidates: list[tuple[int, int, str]] = []
    for port, pids in sorted(listening.items()):
        for pid in pids:
            img = proc_names.get(pid, "")
            if is_dev_process_name(img):
                candidates.append((port, pid, img))

    if not candidates:
        print("No leftover Node or Python processes found.")
        return 0

    print(
        render_table(
            ["PORT", "PID", "PROCESS"],
            [[str(p), str(pid), img] for p, pid, img in candidates],
            right_align={0, 1},
        )
    )
    if not assume_yes and not confirm(f"Stop these {len(candidates)} process(es)?"):
        print("Cancelled.")
        return 0

    killed: set[int] = set()
    for _, pid, img in candidates:
        if pid in killed:
            continue
        killed.add(pid)
        if kill_process_tree(pid):
            print(f"{badge('OK')} Stopped {img} (PID {pid}).")
        else:
            print_error(f"Couldn't stop {img} (PID {pid}).")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    if not target.is_dir():
        print_error(f"Folder not found: {target}")
        return 1

    name = args.name or _slugify(target.name)
    browser = args.browser or "default"
    if sys.stdin.isatty() and not args.name:
        entered = input(f"Project name [{name}]: ").strip()
        if entered:
            name = _slugify(entered)
    if sys.stdin.isatty() and not args.browser:
        entered_browser = input("Browser (default/helium/brave/chrome/edge/firefox) [default]: ").strip()
        if entered_browser:
            browser = entered_browser

    spec = detect_project(target, browser=browser)
    if args.wsl:
        spec["wsl"] = True

    cfg_path = projects_path()
    try:
        raw = load_raw_projects(cfg_path) if cfg_path.exists() else {}
    except ConfigError as exc:
        print_error(str(exc), fix=exc.hint)
        return 1

    if name in raw and not confirm(f"Project '{name}' already exists. Overwrite?"):
        print("Cancelled.")
        return 0
    raw[name] = spec
    try:
        save_raw_projects(raw, cfg_path)
    except ConfigError as exc:
        print_error(str(exc), fix=exc.hint)
        return 1

    print(f"{badge('OK')} Saved '{name}' to {cfg_path}")
    print(f"     Services: {', '.join(s['name'] for s in spec['services']) or 'none (shell only)'}")
    if "db_checks" in spec:
        print(f"     DB check: {', '.join(spec['db_checks'])}")
    if "env" in spec and spec["env"].get("secrets"):
        keys = ", ".join(s["key"] for s in spec["env"]["secrets"])
        print(f"     Secrets:  {keys} (run 'stackctl env {name} --generate')")
    return 0


def _cmd_env(args: argparse.Namespace) -> int:
    projects = load_projects()
    proj = _get_project(projects, args.project)
    if not proj:
        _unknown_project_error(args.project, projects)
        return 1

    audit = audit_env(proj)
    if audit is None:
        print(f"No 'env' section configured for '{proj.name}'.")
        if args.seed:
            return _run_setup_commands(proj)
        return 0

    print(f"Env file: {audit.env_path} ({'present' if audit.exists else 'missing'})")
    if audit.missing_secrets:
        print(f"{badge('ENV!')} Missing secrets: {', '.join(s.key for s in audit.missing_secrets)}")
    if audit.placeholder_secrets:
        print(
            f"{badge('ENV!')} Placeholder secrets: {', '.join(s.key for s in audit.placeholder_secrets)}"
        )
    if audit.missing_prompts:
        print(f"{badge('ENV!')} Missing values: {', '.join(audit.missing_prompts)}")
    if audit.missing_from_example:
        print(f"{badge('WARN')} Keys in example not in env: {', '.join(audit.missing_from_example)}")
    if audit.gitignore_warning:
        print_warn(
            f"{proj.env.file} is not ignored by .gitignore.",
            f"Add '{proj.env.file}' to .gitignore.",
        )
    if (
        audit.exists
        and not audit.missing_secrets
        and not audit.placeholder_secrets
        and not audit.missing_prompts
        and not args.rotate
    ):
        print(f"{badge('OK')} All secrets and settings are filled in.")

    if args.generate or args.rotate:
        if not _apply_env_fixes(proj, audit, rotate=args.rotate):
            return 1
    if args.seed:
        return _run_setup_commands(proj)
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    cfg = projects_path()
    if args.edit:
        if not cfg.exists():
            save_raw_projects({}, cfg)
        editor = os.environ.get("EDITOR", "code")
        if not open_editor(editor, cfg):
            print_error(f"Editor '{editor}' not found on PATH.", fix=f"Open {cfg} manually.")
            return 1
        return 0
    if args.check:
        projects = load_projects(cfg)
        print(f"{badge('OK')} {cfg} is valid ({len(projects)} project(s)).")
        return 0
    print(cfg)
    return 0


def _cmd_detect(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    if not target.is_dir():
        print_error(f"Folder not found: {target}")
        return 1
    result = inspect_project(target)
    if not result.items:
        print(f"No recognized stack files found in {target}.")
        return 0
    print(f"Detected in {target}:")
    print(
        render_table(
            ["SCOPE", "KIND", "DETAIL"],
            [[item.scope, item.kind, item.detail] for item in result.items],
        )
    )
    services = result.config.get("services", [])
    if services:
        print("\nSuggested commands:")
        print(
            render_table(
                ["SERVICE", "PORT", "COMMAND"],
                [
                    [
                        s["name"],
                        str(s.get("port", "-")),
                        " ".join(s["cmd"]),
                    ]
                    for s in services
                ],
                right_align={1},
            )
        )
    print(f"\nRun 'stackctl init {target}' to save this project to {projects_path()}.")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    checks = check_environment(browser=args.browser, editor=args.editor)
    rows = [[tool, status, detail] for tool, status, detail in checks]
    print(render_table(["CHECK", "STATUS", "DETAIL"], rows))
    cfg = projects_path()
    if cfg.exists():
        try:
            projects = load_projects(cfg)
            print(f"\n{badge('OK')} Config valid: {cfg} ({len(projects)} project(s)).")
        except ConfigError as exc:
            print_error(str(exc), fix=exc.hint)
            return 1
    else:
        print(f"\n{badge('WARN')} No config yet at {cfg}. Run 'stackctl init' inside a project.")
    return 0


def _cmd_internal_run(project_name: str, service_name: str) -> int:
    projects = load_projects()
    proj = _get_project(projects, project_name)
    if not proj:
        print_error(f"Unknown project '{project_name}'.")
        return 1
    svc = next((s for s in proj.services if s.name == service_name), None)
    if not svc:
        print_error(f"Unknown service '{service_name}' in project '{project_name}'.")
        return 1

    cwd = resolve_contained(proj.path, svc.cwd, f"{proj.name}.{svc.name}.cwd")
    popen_kwargs: dict[str, object] = {"cwd": str(cwd)}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(_resolve_cmd(svc.cmd, cwd), **popen_kwargs)
    rec = ProcessRecord(
        project=proj.name,
        service=svc.name,
        pid=proc.pid,
        create_time=get_process_create_time(proc.pid),
        port=svc.port,
        started_at=time.time(),
    )
    record_process(rec)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        kill_process_tree(proc.pid)
        return 130
    finally:
        remove_process(proj.name, svc.name, only_if_pid=proc.pid)


def _report_launch(project_name: str, mode: str, count: int, proj_path: Path) -> None:
    if mode == "wt":
        print(f"{badge('UP')} Opened Windows Terminal tabs for '{project_name}'.")
    elif mode == "wsl":
        print(f"{badge('UP')} Opened WSL terminal in '{proj_path}'.")
    elif mode == "tmux":
        print(f"{badge('UP')} Opened tmux window(s) for '{project_name}'.")
    elif mode == "terminal":
        print(f"{badge('UP')} Opened terminal window(s) for '{project_name}'.")
    elif mode == "direct":
        print(f"{badge('UP')} Started {count} service(s) for '{project_name}'.")


def _cmd_restart(
    project_name: str,
    service_name: str | None = None,
    *,
    wait: bool = False,
) -> int:
    projects = load_projects()
    proj = _get_project(projects, project_name)
    if not proj:
        _unknown_project_error(project_name, projects)
        return 1
    if not proj.path.exists():
        print_error(
            f"Project folder not found: {proj.path}",
            fix=f"Update '{project_name}.path' in {projects_path()}.",
        )
        return 1

    services = _select_services(proj, service=service_name)
    if services is None:
        return 1
    if not services:
        print(f"{badge('OK')} No services configured for '{proj.name}'.")
        return 0

    stopped = _stop_tracked(proj.name, service_name)
    if stopped > 0:
        for svc in services:
            if svc.port is not None:
                _wait_for_port_close(svc.port)

    if _check_port_collisions(services):
        return 1

    label = f"{proj.name}:{service_name}" if service_name else proj.name
    mode = launch_services(proj.name, services, proj.path, wsl=proj.wsl)
    _report_launch(label, mode, len(services), proj.path)

    if wait:
        wait_port = next((s.port for s in services if s.port is not None), None)
        if wait_port is not None:
            print(f"Waiting for localhost:{wait_port} ...")
            try:
                ready = wait_for_port(wait_port, timeout_s=15.0)
            except KeyboardInterrupt:
                ready = False
            if not ready:
                print_warn(f"Port {wait_port} did not respond within 15s.")
    return 0


def _cmd_start(
    project_name: str,
    *,
    no_code: bool,
    no_browser: bool,
    no_wait: bool = False,
    service: str | None = None,
    only_down: bool = False,
) -> int:
    projects = load_projects()
    proj = _get_project(projects, project_name)
    if not proj:
        _unknown_project_error(project_name, projects)
        return 1
    if not proj.path.exists():
        print_error(
            f"Project folder not found: {proj.path}",
            fix=f"Update '{project_name}.path' in {projects_path()}.",
        )
        return 1

    services = _select_services(proj, service=service, only_down=only_down)
    if services is None:
        return 1
    if only_down and not services:
        print(f"{badge('OK')} All services for '{proj.name}' are already running.")
        return 0

    for db_rel in proj.db_checks:
        db_path = resolve_contained(proj.path, db_rel, f"{proj.name}.db_checks")
        if not db_path.exists():
            print_warn(f"SQLite file missing: {db_rel}", "Run migrations or seed the database first.")
        elif db_path.stat().st_size == 0:
            print_warn(f"SQLite file is empty: {db_rel}", "Run migrations or seed the database first.")

    env_audit = audit_env(proj)
    if env_audit:
        needs_env = (
            not env_audit.exists
            or bool(env_audit.missing_secrets)
            or bool(env_audit.placeholder_secrets)
            or bool(env_audit.missing_prompts)
        )
        if needs_env:
            print_warn(
                f"{proj.env.file} is missing values or still has placeholders.",
                f"Run 'stackctl env {proj.name} --generate' to fix.",
            )
            if confirm("Generate missing secrets / fill values now?"):
                if not _apply_env_fixes(proj, env_audit):
                    return 1
        elif env_audit.gitignore_warning:
            print_warn(
                f"{proj.env.file} is not ignored by .gitignore.",
                f"Add '{proj.env.file}' to .gitignore.",
            )

    if _check_port_collisions(services):
        return 1

    partial = service is not None or only_down
    label = f"{proj.name}:{service}" if service else proj.name
    mode = launch_services(proj.name, services, proj.path, wsl=proj.wsl)
    _report_launch(label, mode, len(services), proj.path)

    if partial:
        return 0

    if not no_code and proj.editor:
        if not open_editor(proj.editor, proj.path):
            print_warn(f"Editor '{proj.editor}' not found on PATH.")
    if not no_browser and proj.url:
        if services and not no_wait:
            ports_to_wait: list[int] = [s.port for s in services if s.port is not None]
            parsed_url = urlparse(proj.url)
            if parsed_url.port and parsed_url.port not in ports_to_wait:
                ports_to_wait.append(parsed_url.port)
            deadline = time.monotonic() + 15.0
            for port in ports_to_wait:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print_warn(
                        f"Port {port} wasn't ready after 15s. Opening browser anyway."
                    )
                    continue
                print(f"Waiting for localhost:{port} ...")
                try:
                    ready = wait_for_port(port, timeout_s=remaining)
                except KeyboardInterrupt:
                    ready = False
                    break
                if not ready:
                    print_warn(
                        f"Port {port} wasn't ready after 15s. Opening browser anyway."
                    )
        ok, detail = open_browser(proj.browser, proj.url)
        if not ok:
            print_warn(detail)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stackctl",
        description="Start, check, and stop local dev stacks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  sctl init                    Detect and save the current folder\n"
            "  sctl myapp                   Start all services, editor, and browser\n"
            "  sctl myapp --only-down       Start only services that aren't running\n"
            "  sctl restart myapp api       Restart just one service\n"
            "  sctl kill myapp              Stop tracked services for myapp"
        ),
    )
    parser.add_argument("--version", action="version", version=f"stackctl {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="List configured projects and port states.")
    sub.add_parser("status", help="Show tracked processes and active dev ports.")

    p_kill = sub.add_parser("kill", help="Stop tracked services or leftover dev servers.")
    p_kill.add_argument("project", nargs="?", help="Project name (omit to scan dev ports).")
    p_kill.add_argument("service", nargs="?", help="Optional service name to stop.")
    p_kill.add_argument("--yes", action="store_true", help="Skip confirmation prompt.")

    p_restart = sub.add_parser("restart", help="Restart a project or a single service.")
    p_restart.add_argument("project", help="Project name.")
    p_restart.add_argument("service", nargs="?", help="Optional service name to restart.")
    p_restart.add_argument("--wait", action="store_true", help="Wait for the port to open.")

    p_init = sub.add_parser("init", help="Detect the stack and add a project to projects.json.")
    p_init.add_argument("path", nargs="?", default=".", help="Project folder (default: cwd).")
    p_init.add_argument("--name", help="Project key name.")
    p_init.add_argument("--browser", help="Browser preset (default/helium/brave/chrome/edge/firefox) or path.")
    p_init.add_argument("--wsl", action="store_true", help="Open this project in WSL 2.")

    p_env = sub.add_parser("env", help="Check .env, generate secrets, or run setup commands.")
    p_env.add_argument("project", help="Project name.")
    p_env.add_argument("--generate", action="store_true", help="Generate missing or placeholder secrets.")
    p_env.add_argument("--rotate", action="store_true", help="Rotate all configured secrets.")
    p_env.add_argument("--seed", action="store_true", help="Run setup_commands.")

    p_cfg = sub.add_parser("config", help="Show, validate, or edit projects.json.")
    p_cfg.add_argument("--check", action="store_true", help="Validate projects.json.")
    p_cfg.add_argument("--edit", action="store_true", help="Open projects.json in $EDITOR.")

    p_detect = sub.add_parser("detect", help="Preview detected stack and commands without saving.")
    p_detect.add_argument("path", nargs="?", default=".", help="Project folder (default: cwd).")

    p_doc = sub.add_parser("doctor", help="Check installed tools, terminal, editor, and browser.")
    p_doc.add_argument("--browser", default="default", help="Browser preset or path to check.")
    p_doc.add_argument("--editor", default="code", help="Editor executable to check.")

    p_run = sub.add_parser("_run")
    p_run.add_argument("project")
    p_run.add_argument("service")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw_args and not raw_args[0].startswith("-") and raw_args[0] not in SUBCOMMANDS:
            start_parser = argparse.ArgumentParser(prog="stackctl <project>")
            start_parser.add_argument("project")
            start_parser.add_argument("-s", "--service", help="Start only this service.")
            start_parser.add_argument(
                "--only-down",
                action="store_true",
                help="Start only services that are not currently running.",
            )
            start_parser.add_argument("--no-code", action="store_true")
            start_parser.add_argument("--no-browser", action="store_true")
            start_parser.add_argument("--no-wait", action="store_true")
            ns = start_parser.parse_args(raw_args)
            return _cmd_start(
                ns.project,
                no_code=ns.no_code,
                no_browser=ns.no_browser,
                no_wait=ns.no_wait,
                service=ns.service,
                only_down=ns.only_down,
            )

        parser = _build_parser()
        args = parser.parse_args(raw_args)
        if args.command is None:
            parser.print_help()
            return 0
        if args.command == "list":
            return _cmd_list()
        if args.command == "status":
            return _cmd_status()
        if args.command == "kill":
            return _cmd_kill(args.project, args.service, assume_yes=args.yes)
        if args.command == "restart":
            return _cmd_restart(args.project, args.service, wait=args.wait)
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "env":
            return _cmd_env(args)
        if args.command == "config":
            return _cmd_config(args)
        if args.command == "detect":
            return _cmd_detect(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "_run":
            return _cmd_internal_run(args.project, args.service)
        return 1
    except ConfigError as exc:
        print_error(str(exc), fix=exc.hint)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
