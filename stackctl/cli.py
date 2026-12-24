from __future__ import annotations

import argparse
import getpass
import os
import re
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
    record_process,
    remove_process,
)
from stackctl.ui import badge, confirm, print_error, print_warn, render_table

SUBCOMMANDS = frozenset({"list", "status", "kill", "init", "env", "config", "detect", "doctor", "_run"})


def _get_project(projects: dict[str, ProjectSpec], name: str) -> ProjectSpec | None:
    proj = projects.get(name)
    if proj is None:
        return None
    return merge_local_config(proj)


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-_").lower()
    return slug or "app"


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
        res = subprocess.run(list(setup.cmd), cwd=str(cwd), env=proc_env, check=False)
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

    port_owners: dict[int, str] = {}
    target_ports = set(COMMON_DEV_PORTS)
    for raw_proj in projects.values():
        proj = merge_local_config(raw_proj)
        for svc in proj.services:
            if svc.port is not None:
                target_ports.add(svc.port)
                port_owners[svc.port] = f"{proj.name}:{svc.name}"

    listening = list_listening_ports(target_ports)
    proc_names = list_process_names() if listening else {}

    tracked_rows: list[list[str]] = []
    for rec in sorted(state.values(), key=lambda r: (r.project, r.service)):
        alive = is_pid_matching(rec.pid, rec.create_time)
        status = "UP" if alive else "STALE"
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

    port_rows: list[list[str]] = []
    for port in sorted(listening):
        pids = listening[port]
        owner = port_owners.get(port, "untracked")
        if pids:
            for pid in pids:
                port_rows.append([str(port), str(pid), proc_names.get(pid, "-"), owner])
        else:
            port_rows.append([str(port), "-", "-", owner])

    if port_rows:
        print("Active dev ports:")
        print(render_table(["PORT", "PID", "PROCESS", "OWNER"], port_rows, right_align={0, 1}))
    elif not tracked_rows:
        print("No tracked services or active dev ports.")
    return 0


def _cmd_kill(project_name: str | None, *, assume_yes: bool) -> int:
    state = load_state()
    if project_name:
        matches = [r for r in state.values() if r.project == project_name]
        if not matches:
            print(f"No tracked processes for '{project_name}'.")
            return 0
        for rec in matches:
            if not is_pid_matching(rec.pid, rec.create_time):
                remove_process(rec.project, rec.service, only_if_pid=rec.pid)
                print(f"{badge('STALE')} Pruned stale record {rec.project}:{rec.service} (PID {rec.pid}).")
                continue
            ok = kill_process_tree(rec.pid)
            remove_process(rec.project, rec.service, only_if_pid=rec.pid)
            if ok:
                print(f"{badge('OK')} Stopped {rec.project}:{rec.service} (PID {rec.pid}).")
            else:
                print_error(f"Failed to stop {rec.project}:{rec.service} (PID {rec.pid}).")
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
        print("No lingering dev-port Node/Python processes found.")
        return 0

    print(
        render_table(
            ["PORT", "PID", "PROCESS"],
            [[str(p), str(pid), img] for p, pid, img in candidates],
            right_align={0, 1},
        )
    )
    if not assume_yes and not confirm(f"Terminate these {len(candidates)} process(es)?"):
        print("Cancelled.")
        return 0

    killed: set[int] = set()
    for _, pid, img in candidates:
        if pid in killed:
            continue
        killed.add(pid)
        if kill_process_tree(pid):
            print(f"{badge('OK')} Terminated {img} (PID {pid}).")
        else:
            print_error(f"Failed to terminate {img} (PID {pid}).")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    if not target.is_dir():
        print_error(f"Directory does not exist: {target}")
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
        print_error(
            f"Unknown project '{args.project}'.",
            fix="Run 'stackctl list' to see configured projects.",
        )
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
        print(f"{badge('OK')} All configured secrets and prompts are set.")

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
        print_error(f"Directory does not exist: {target}")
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
    proc = subprocess.Popen(list(svc.cmd), cwd=str(cwd))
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


def _cmd_start(
    project_name: str,
    *,
    no_code: bool,
    no_browser: bool,
    no_wait: bool = False,
) -> int:
    projects = load_projects()
    proj = _get_project(projects, project_name)
    if not proj:
        print_error(
            f"Unknown project '{project_name}'.",
            fix="Run 'stackctl list' or 'stackctl init' to configure it.",
        )
        return 1
    if not proj.path.exists():
        print_error(
            f"Project path does not exist: {proj.path}",
            fix=f"Update '{project_name}.path' in {projects_path()}.",
        )
        return 1

    for db_rel in proj.db_checks:
        db_path = resolve_contained(proj.path, db_rel, f"{proj.name}.db_checks")
        if not db_path.exists():
            print_warn(f"SQLite file missing: {db_rel}", "Verify migrations or seed data before requests.")
        elif db_path.stat().st_size == 0:
            print_warn(f"SQLite file is 0 bytes: {db_rel}", "Database exists but has no schema.")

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
                f"Env check found missing or placeholder values in {proj.env.file}.",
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

    collisions: list[tuple[str, int]] = []
    for svc in proj.services:
        if svc.port is not None and is_port_open(svc.port):
            collisions.append((svc.name, svc.port))
    if collisions:
        for svc_name, port in collisions:
            owners = describe_port_owners(port)
            if owners:
                owner_str = ", ".join(f"{img} (PID {pid})" for pid, img in owners)
                why = f"Held by {owner_str}."
            else:
                why = ""
            print_error(
                f"Port {port} required by '{svc_name}' is already in use.",
                why=why,
                fix="Run 'stackctl kill' to free lingering dev ports.",
            )
        return 1

    mode = launch_services(proj.name, list(proj.services), proj.path, wsl=proj.wsl)
    if mode == "wt":
        print(f"{badge('UP')} Opened Windows Terminal tabs for '{proj.name}'.")
    elif mode == "wsl":
        print(f"{badge('UP')} Opened WSL terminal in '{proj.path}'.")
    elif mode == "direct":
        print(f"{badge('UP')} Started {len(proj.services)} service(s) for '{proj.name}'.")

    if not no_code and proj.editor:
        if not open_editor(proj.editor, proj.path):
            print_warn(f"Editor '{proj.editor}' not found on PATH.")
    if not no_browser and proj.url:
        parsed_url = urlparse(proj.url)
        target_port = parsed_url.port
        if target_port and proj.services and not no_wait:
            print(f"Waiting for localhost:{target_port} ...")
            try:
                ready = wait_for_port(target_port, timeout_s=15.0)
            except KeyboardInterrupt:
                ready = False
            if not ready:
                print_warn(
                    f"Port {target_port} did not respond within 15s; opening browser anyway."
                )
        ok, detail = open_browser(proj.browser, proj.url)
        if not ok:
            print_warn(detail)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stackctl",
        description="Lightweight local dev stack launcher and process manager.",
    )
    parser.add_argument("--version", action="version", version=f"stackctl {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="List configured projects and port states.")
    sub.add_parser("status", help="Show tracked processes and active dev ports.")

    p_kill = sub.add_parser("kill", help="Stop tracked project PIDs or lingering dev ports.")
    p_kill.add_argument("project", nargs="?", help="Project name (omit to scan dev ports).")
    p_kill.add_argument("--yes", action="store_true", help="Skip confirmation prompt.")

    p_init = sub.add_parser("init", help="Detect stack and add a project to projects.json.")
    p_init.add_argument("path", nargs="?", default=".", help="Project directory (default: cwd).")
    p_init.add_argument("--name", help="Project key name.")
    p_init.add_argument("--browser", help="Browser preset (default/helium/brave/chrome/edge/firefox) or path.")
    p_init.add_argument("--wsl", action="store_true", help="Mark project to open inside WSL 2.")

    p_env = sub.add_parser("env", help="Audit .env, generate secrets, or run setup commands.")
    p_env.add_argument("project", help="Project name.")
    p_env.add_argument("--generate", action="store_true", help="Generate missing/placeholder secrets.")
    p_env.add_argument("--rotate", action="store_true", help="Rotate all configured secrets.")
    p_env.add_argument("--seed", action="store_true", help="Run configured setup_commands.")

    p_cfg = sub.add_parser("config", help="Show, validate, or edit projects.json.")
    p_cfg.add_argument("--check", action="store_true", help="Validate projects.json schema.")
    p_cfg.add_argument("--edit", action="store_true", help="Open projects.json in $EDITOR.")

    p_detect = sub.add_parser("detect", help="Preview detected stack and commands without saving.")
    p_detect.add_argument("path", nargs="?", default=".", help="Project directory (default: cwd).")

    p_doc = sub.add_parser("doctor", help="Check local tools, terminal, editor, and browser.")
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
            start_parser.add_argument("--no-code", action="store_true")
            start_parser.add_argument("--no-browser", action="store_true")
            start_parser.add_argument("--no-wait", action="store_true")
            ns = start_parser.parse_args(raw_args)
            return _cmd_start(
                ns.project,
                no_code=ns.no_code,
                no_browser=ns.no_browser,
                no_wait=ns.no_wait,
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
            return _cmd_kill(args.project, assume_yes=args.yes)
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
