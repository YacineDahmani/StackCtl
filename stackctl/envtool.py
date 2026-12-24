from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from stackctl.config import EnvSpec, ProjectSpec, SecretSpec, resolve_contained

ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
PLACEHOLDER_EXACT = frozenset(
    {
        "",
        "changeme",
        "change-me",
        "change_me",
        "secret",
        "your-secret",
        "your_secret",
        "your-secret-here",
        "your_secret_here",
        "replace-me",
        "replace_me",
        "todo",
        "dev-secret",
        "supersecret",
        "password",
        "admin",
        "xxx",
    }
)
PLACEHOLDER_HINTS = ("your-", "your_", "replace", "changeme", "change-me", "change_me", "todo")


@dataclass(frozen=True)
class EnvAudit:
    env_path: Path
    exists: bool
    missing_from_example: tuple[str, ...]
    missing_secrets: tuple[SecretSpec, ...]
    placeholder_secrets: tuple[SecretSpec, ...]
    missing_prompts: tuple[str, ...]
    gitignore_warning: bool


def parse_env_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = ENV_LINE_RE.match(line)
        if not match:
            continue
        key, raw_val = match.group(1), match.group(2).strip()
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in {"'", '"'}:
            raw_val = raw_val[1:-1]
        values[key] = raw_val
    return values


def read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return parse_env_text(path.read_text(encoding="utf-8"))


def is_placeholder_value(val: str) -> bool:
    cleaned = val.strip().lower()
    if cleaned in PLACEHOLDER_EXACT:
        return True
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return True
    return any(hint in cleaned for hint in PLACEHOLDER_HINTS) and len(cleaned) < 40


def generate_secret(spec: SecretSpec) -> str:
    if spec.kind == "hex":
        return secrets.token_hex(spec.num_bytes)
    if spec.kind == "token":
        return secrets.token_urlsafe(spec.num_bytes)
    raise ValueError(f"Secret kind '{spec.kind}' cannot be auto-generated.")


def update_env_file(path: Path, updates: dict[str, str]) -> None:
    if not updates:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(updates)
    out_lines: list[str] = []

    for line in lines:
        match = ENV_LINE_RE.match(line)
        if match and match.group(1) in remaining:
            key = match.group(1)
            out_lines.append(f"{key}={_format_env_value(remaining.pop(key))}")
        else:
            out_lines.append(line)

    if out_lines and out_lines[-1].strip() != "" and remaining:
        out_lines.append("")
    for key, val in remaining.items():
        out_lines.append(f"{key}={_format_env_value(val)}")

    content = "\n".join(out_lines) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".env-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
        if os.name != "nt":
            os.chmod(path, 0o600)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _format_env_value(value: str) -> str:
    if not value:
        return ""
    if any(ch.isspace() or ch in {'"', "#", "="} for ch in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def copy_example_env(example_path: Path, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(example_path, target_path)
    if os.name != "nt":
        os.chmod(target_path, 0o600)


def is_env_gitignored(project_root: Path, env_rel: str) -> bool:
    if not (project_root / ".git").exists():
        return True
    git_bin = shutil.which("git")
    if git_bin:
        proc = subprocess.run(
            [git_bin, "-C", str(project_root), "check-ignore", "-q", env_rel],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0
    gitignore = project_root / ".gitignore"
    if not gitignore.exists():
        return False
    entries = {
        line.strip().lstrip("/")
        for line in gitignore.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    return env_rel.lstrip("/") in entries or ".env" in entries or ".env*" in entries


def audit_env(project: ProjectSpec) -> EnvAudit | None:
    env_spec: EnvSpec | None = project.env
    if env_spec is None:
        return None
    env_path = resolve_contained(project.path, env_spec.file, f"{project.name}.env.file")
    exists = env_path.exists()
    current = read_env_file(env_path)

    missing_from_example: list[str] = []
    if env_spec.example:
        ex_path = resolve_contained(
            project.path, env_spec.example, f"{project.name}.env.example"
        )
        for key in read_env_file(ex_path):
            if key not in current:
                missing_from_example.append(key)

    missing_secrets: list[SecretSpec] = []
    placeholder_secrets: list[SecretSpec] = []
    for spec in env_spec.secrets:
        if spec.key not in current or not current[spec.key].strip():
            missing_secrets.append(spec)
        elif is_placeholder_value(current[spec.key]):
            placeholder_secrets.append(spec)

    missing_prompts = [
        p.key
        for p in env_spec.prompts
        if p.key not in current or not current[p.key].strip()
    ]

    gitignore_warning = project.path.exists() and not is_env_gitignored(
        project.path, env_spec.file
    )
    return EnvAudit(
        env_path=env_path,
        exists=exists,
        missing_from_example=tuple(missing_from_example),
        missing_secrets=tuple(missing_secrets),
        placeholder_secrets=tuple(placeholder_secrets),
        missing_prompts=tuple(missing_prompts),
        gitignore_warning=gitignore_warning,
    )
