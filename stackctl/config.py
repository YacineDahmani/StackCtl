from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PROJECT_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
RESERVED_NAMES = frozenset(
    {"list", "status", "kill", "init", "env", "config", "detect", "doctor", "_run", "help"}
)
VALID_SECRET_KINDS = frozenset({"token", "hex", "password"})


class ConfigError(ValueError):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    cmd: tuple[str, ...]
    cwd: str = "."
    port: int | None = None


@dataclass(frozen=True)
class SecretSpec:
    key: str
    kind: str = "token"
    num_bytes: int = 48


@dataclass(frozen=True)
class PromptSpec:
    key: str
    label: str
    default: str = ""


@dataclass(frozen=True)
class EnvSpec:
    file: str = ".env"
    example: str | None = None
    secrets: tuple[SecretSpec, ...] = ()
    prompts: tuple[PromptSpec, ...] = ()


@dataclass(frozen=True)
class SetupSpec:
    name: str
    cmd: tuple[str, ...]
    cwd: str = "."
    env_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectSpec:
    name: str
    path: Path
    editor: str = "code"
    browser: str = "default"
    url: str | None = None
    wsl: bool = False
    db_checks: tuple[str, ...] = ()
    env: EnvSpec | None = None
    setup_commands: tuple[SetupSpec, ...] = ()
    services: tuple[ServiceSpec, ...] = ()


def config_home() -> Path:
    override = os.environ.get("SCTL_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".sctl"


def projects_path() -> Path:
    return config_home() / "projects.json"


def state_path() -> Path:
    return config_home() / "state.json"


def resolve_contained(root: Path, rel: str, field: str) -> Path:
    if not isinstance(rel, str) or not rel.strip():
        raise ConfigError(f"{field}: expected a non-empty relative path.")
    candidate = Path(rel)
    if candidate.is_absolute():
        raise ConfigError(
            f"{field}: path '{rel}' must be relative to the project root.",
            hint="Use a relative path like 'backend/app.db' instead of an absolute path.",
        )
    root_resolved = root.resolve()
    target_resolved = (root_resolved / candidate).resolve()
    if not target_resolved.is_relative_to(root_resolved):
        raise ConfigError(
            f"{field}: path '{rel}' escapes project root '{root}'.",
            hint="Remove '..' segments that leave the project directory.",
        )
    return target_resolved


def _require_str(raw: dict[str, Any], key: str, ctx: str, *, allow_empty: bool = False) -> str:
    val = raw.get(key)
    if not isinstance(val, str) or (not allow_empty and not val.strip()):
        raise ConfigError(f"{ctx}.{key}: expected a non-empty string.")
    return val.strip()


def _parse_cmd(raw: dict[str, Any], ctx: str) -> tuple[str, ...]:
    cmd = raw.get("cmd")
    if not isinstance(cmd, list) or not cmd:
        raise ConfigError(
            f"{ctx}.cmd: expected a non-empty array of command arguments.",
            hint='Example: ["uvicorn", "app.main:app", "--port", "8000"]',
        )
    parts: list[str] = []
    for idx, item in enumerate(cmd):
        if not isinstance(item, str) or not item:
            raise ConfigError(f"{ctx}.cmd[{idx}]: expected a non-empty string.")
        parts.append(item)
    return tuple(parts)


def _parse_port(val: Any, ctx: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 65535):
        raise ConfigError(f"{ctx}.port: expected an integer between 1 and 65535.")
    return val


def _parse_url(val: Any, ctx: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"{ctx}.url: expected a valid http/https URL.")
    url = val.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(
            f"{ctx}.url: invalid URL '{url}'.",
            hint="Only http:// and https:// URLs are allowed.",
        )
    return url


def _parse_env_key(val: Any, ctx: str) -> str:
    if not isinstance(val, str) or not ENV_KEY_RE.match(val):
        raise ConfigError(
            f"{ctx}: invalid env key '{val}'.",
            hint="Use uppercase letters, digits, and underscores (e.g. JWT_SECRET).",
        )
    return val


def _parse_env_spec(raw: Any, root: Path, ctx: str) -> EnvSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}.env: expected an object.")
    env_file = raw.get("file", ".env")
    resolve_contained(root, env_file, f"{ctx}.env.file")
    example = raw.get("example")
    if example is not None:
        resolve_contained(root, example, f"{ctx}.env.example")

    secrets_list: list[SecretSpec] = []
    raw_secrets = raw.get("secrets", [])
    if not isinstance(raw_secrets, list):
        raise ConfigError(f"{ctx}.env.secrets: expected an array.")
    for idx, entry in enumerate(raw_secrets):
        sctx = f"{ctx}.env.secrets[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{sctx}: expected an object.")
        key = _parse_env_key(entry.get("key"), f"{sctx}.key")
        kind = entry.get("kind", "token")
        if kind not in VALID_SECRET_KINDS:
            raise ConfigError(
                f"{sctx}.kind: expected one of {sorted(VALID_SECRET_KINDS)}."
            )
        default_bytes = 48 if kind == "token" else 32
        num_bytes = entry.get("bytes", default_bytes)
        if kind != "password":
            if isinstance(num_bytes, bool) or not isinstance(num_bytes, int) or not (16 <= num_bytes <= 128):
                raise ConfigError(f"{sctx}.bytes: expected an integer between 16 and 128.")
        secrets_list.append(SecretSpec(key=key, kind=kind, num_bytes=num_bytes))

    prompts_list: list[PromptSpec] = []
    raw_prompts = raw.get("prompts", [])
    if not isinstance(raw_prompts, list):
        raise ConfigError(f"{ctx}.env.prompts: expected an array.")
    for idx, entry in enumerate(raw_prompts):
        pctx = f"{ctx}.env.prompts[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{pctx}: expected an object.")
        key = _parse_env_key(entry.get("key"), f"{pctx}.key")
        label = entry.get("label", key)
        if not isinstance(label, str) or not label.strip():
            raise ConfigError(f"{pctx}.label: expected a non-empty string.")
        default = entry.get("default", "")
        if not isinstance(default, str):
            raise ConfigError(f"{pctx}.default: expected a string.")
        prompts_list.append(PromptSpec(key=key, label=label.strip(), default=default))

    return EnvSpec(
        file=env_file,
        example=example,
        secrets=tuple(secrets_list),
        prompts=tuple(prompts_list),
    )


def parse_projects(raw: Any) -> dict[str, ProjectSpec]:
    if not isinstance(raw, dict):
        raise ConfigError(
            "projects.json root must be an object mapping project names to configs."
        )
    projects: dict[str, ProjectSpec] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not PROJECT_KEY_RE.match(name):
            raise ConfigError(
                f"Invalid project key '{name}'.",
                hint="Use letters, digits, hyphens, or underscores starting with a letter/digit.",
            )
        if name in RESERVED_NAMES:
            raise ConfigError(
                f"Project name '{name}' conflicts with a reserved stackctl command."
            )
        if not isinstance(entry, dict):
            raise ConfigError(f"{name}: expected an object.")

        proj_path = Path(_require_str(entry, "path", name)).expanduser()
        editor = entry.get("editor", "code")
        if not isinstance(editor, str) or not editor.strip():
            raise ConfigError(f"{name}.editor: expected a non-empty string.")
        browser = entry.get("browser", "default")
        if not isinstance(browser, str) or not browser.strip():
            raise ConfigError(f"{name}.browser: expected a non-empty string.")
        url = _parse_url(entry.get("url"), name)
        wsl = entry.get("wsl", False)
        if not isinstance(wsl, bool):
            raise ConfigError(f"{name}.wsl: expected a boolean.")

        raw_dbs = entry.get("db_checks", [])
        if not isinstance(raw_dbs, list):
            raise ConfigError(f"{name}.db_checks: expected an array of relative paths.")
        db_checks: list[str] = []
        for idx, db_rel in enumerate(raw_dbs):
            resolve_contained(proj_path, db_rel, f"{name}.db_checks[{idx}]")
            db_checks.append(db_rel)

        env_spec = _parse_env_spec(entry.get("env"), proj_path, name)

        raw_setups = entry.get("setup_commands", [])
        if not isinstance(raw_setups, list):
            raise ConfigError(f"{name}.setup_commands: expected an array.")
        setups: list[SetupSpec] = []
        seen_setup: set[str] = set()
        for idx, item in enumerate(raw_setups):
            sctx = f"{name}.setup_commands[{idx}]"
            if not isinstance(item, dict):
                raise ConfigError(f"{sctx}: expected an object.")
            sname = _require_str(item, "name", sctx)
            if not PROJECT_KEY_RE.match(sname):
                raise ConfigError(f"{sctx}.name: invalid name '{sname}'.")
            if sname in seen_setup:
                raise ConfigError(f"{sctx}.name: duplicate setup name '{sname}'.")
            seen_setup.add(sname)
            cmd = _parse_cmd(item, sctx)
            cwd = item.get("cwd", ".")
            resolve_contained(proj_path, cwd, f"{sctx}.cwd")
            raw_keys = item.get("env_keys", [])
            if not isinstance(raw_keys, list):
                raise ConfigError(f"{sctx}.env_keys: expected an array.")
            env_keys = tuple(
                _parse_env_key(k, f"{sctx}.env_keys[{ki}]")
                for ki, k in enumerate(raw_keys)
            )
            setups.append(SetupSpec(name=sname, cmd=cmd, cwd=cwd, env_keys=env_keys))

        raw_services = entry.get("services", [])
        if not isinstance(raw_services, list):
            raise ConfigError(f"{name}.services: expected an array.")
        services: list[ServiceSpec] = []
        seen_svc: set[str] = set()
        for idx, item in enumerate(raw_services):
            sctx = f"{name}.services[{idx}]"
            if not isinstance(item, dict):
                raise ConfigError(f"{sctx}: expected an object.")
            sname = _require_str(item, "name", sctx)
            if not PROJECT_KEY_RE.match(sname):
                raise ConfigError(f"{sctx}.name: invalid service name '{sname}'.")
            if sname in seen_svc:
                raise ConfigError(f"{sctx}.name: duplicate service name '{sname}'.")
            seen_svc.add(sname)
            cmd = _parse_cmd(item, sctx)
            cwd = item.get("cwd", ".")
            resolve_contained(proj_path, cwd, f"{sctx}.cwd")
            port = _parse_port(item.get("port"), sctx)
            services.append(ServiceSpec(name=sname, cmd=cmd, cwd=cwd, port=port))

        projects[name] = ProjectSpec(
            name=name,
            path=proj_path,
            editor=editor.strip(),
            browser=browser.strip(),
            url=url,
            wsl=wsl,
            db_checks=tuple(db_checks),
            env=env_spec,
            setup_commands=tuple(setups),
            services=tuple(services),
        )
    return projects


def load_raw_projects(path: Path | None = None) -> dict[str, Any]:
    target = path or projects_path()
    if not target.exists():
        raise ConfigError(
            f"Config file not found: {target}",
            hint="Run 'stackctl init' inside a project directory to create it.",
        )
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Invalid JSON in {target} (line {exc.lineno}, col {exc.colno}): {exc.msg}",
            hint="Fix the JSON syntax or run 'stackctl config --edit'.",
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{target}: root JSON value must be an object.")
    return data


def load_projects(path: Path | None = None) -> dict[str, ProjectSpec]:
    return parse_projects(load_raw_projects(path))


def merge_local_config(project: ProjectSpec) -> ProjectSpec:
    local_file = project.path / ".sctl.json"
    if not local_file.is_file():
        return project
    try:
        raw_local = json.loads(local_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Invalid JSON in {local_file} (line {exc.lineno}, col {exc.colno}): {exc.msg}",
            hint="Fix syntax errors in the repository's .sctl.json.",
        ) from exc
    if not isinstance(raw_local, dict):
        raise ConfigError(f"{local_file}: root JSON value must be an object.")
    merged_entry = dict(raw_local)
    merged_entry["path"] = str(project.path)
    shared = parse_projects({project.name: merged_entry})[project.name]
    return ProjectSpec(
        name=project.name,
        path=project.path,
        editor=project.editor,
        browser=project.browser,
        url=project.url or shared.url,
        wsl=project.wsl or shared.wsl,
        db_checks=project.db_checks or shared.db_checks,
        env=project.env or shared.env,
        setup_commands=project.setup_commands or shared.setup_commands,
        services=project.services or shared.services,
    )


def save_raw_projects(data: dict[str, Any], path: Path | None = None) -> Path:
    parse_projects(data)
    target = path or projects_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".projects-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target
