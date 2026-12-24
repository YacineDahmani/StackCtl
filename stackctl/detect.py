from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stackctl.envtool import read_env_file

SECRET_KEY_HINT_RE = re.compile(r"(SECRET|JWT|TOKEN|API_KEY|SESSION_KEY|SIGNING_KEY)$")
PASSWORD_KEY_HINT_RE = re.compile(r"(ADMIN_PASSWORD|SUPERUSER_PASSWORD|ROOT_PASSWORD)$")
PROCFILE_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.+)$")


@dataclass(frozen=True)
class DetectionItem:
    scope: str
    kind: str
    detail: str


@dataclass(frozen=True)
class DetectionResult:
    items: tuple[DetectionItem, ...]
    config: dict[str, Any]


def _win_exe(base: str) -> str:
    return f"{base}.cmd" if os.name == "nt" else base


def _detect_js_runner(root: Path, sub: Path) -> str:
    for folder in (sub, root):
        if (folder / "bun.lockb").exists() or (folder / "bun.lock").exists():
            return _win_exe("bun")
        if (folder / "pnpm-lock.yaml").exists():
            return _win_exe("pnpm")
        if (folder / "yarn.lock").exists():
            return _win_exe("yarn")
    return _win_exe("npm")


def _detect_py_runner(root: Path, sub: Path) -> list[str]:
    for folder in (sub, root):
        if (folder / "uv.lock").exists():
            return ["uv", "run"]
        if (folder / "poetry.lock").exists():
            return ["poetry", "run"]
        if (folder / "Pipfile").exists():
            return ["pipenv", "run"]
    venv_candidates = (
        (
            Path(".venv/Scripts/python.exe"),
            Path("venv/Scripts/python.exe"),
            Path(".venv/bin/python"),
            Path("venv/bin/python"),
        )
        if os.name == "nt"
        else (
            Path(".venv/bin/python"),
            Path("venv/bin/python"),
            Path(".venv/Scripts/python.exe"),
            Path("venv/Scripts/python.exe"),
        )
    )
    for base in (sub, root):
        for rel in venv_candidates:
            cand = base / rel
            if cand.exists():
                return [str(cand.relative_to(sub)) if base == sub else str(cand)]
    if os.name != "nt" and not shutil.which("python") and shutil.which("python3"):
        return ["python3"]
    return ["python"]


def _find_uvicorn_cmd(root: Path, sub: Path) -> list[str]:
    runner = _detect_py_runner(root, sub)
    if runner[0] in {"uv", "poetry", "pipenv"}:
        return [*runner, "uvicorn"]
    uvicorn_rels = (
        (Path(".venv/Scripts/uvicorn.exe"), Path(".venv/bin/uvicorn"))
        if os.name == "nt"
        else (Path(".venv/bin/uvicorn"), Path(".venv/Scripts/uvicorn.exe"))
    )
    for rel in uvicorn_rels:
        cand = sub / rel
        if cand.exists():
            return [str(rel)]
    return [*runner, "-m", "uvicorn"]


def _detect_python_service(
    root: Path, sub: Path, name: str, items: list[DetectionItem]
) -> dict[str, Any] | None:
    rel_cwd = "." if sub == root else sub.relative_to(root).as_posix()
    deps_text = ""
    for fname in ("requirements.txt", "pyproject.toml", "Pipfile"):
        fpath = sub / fname
        if fpath.exists():
            deps_text += "\n" + fpath.read_text(encoding="utf-8", errors="ignore").lower()
    if not deps_text:
        return None

    runner = _detect_py_runner(root, sub)
    runner_label = runner[0]
    if "fastapi" in deps_text or "uvicorn" in deps_text:
        module = "app.main:app" if (sub / "app" / "main.py").exists() else "main:app"
        cmd = [*_find_uvicorn_cmd(root, sub), module, "--reload", "--port", "8000"]
        items.append(DetectionItem(rel_cwd, "python", f"FastAPI/Uvicorn via {runner_label}"))
        return {"name": name, "cmd": cmd, "cwd": rel_cwd, "port": 8000}
    if "django" in deps_text and (sub / "manage.py").exists():
        cmd = [*runner, "python", "manage.py", "runserver", "8000"] if runner[0] in {"uv", "poetry", "pipenv"} else [*runner, "manage.py", "runserver", "8000"]
        items.append(DetectionItem(rel_cwd, "python", f"Django via {runner_label}"))
        return {"name": name, "cmd": cmd, "cwd": rel_cwd, "port": 8000}
    if "flask" in deps_text:
        cmd = [*runner, "flask", "run", "--port", "5000"] if runner[0] in {"uv", "poetry", "pipenv"} else [*runner, "-m", "flask", "run", "--port", "5000"]
        items.append(DetectionItem(rel_cwd, "python", f"Flask via {runner_label}"))
        return {"name": name, "cmd": cmd, "cwd": rel_cwd, "port": 5000}
    return None


def _detect_node_service(
    root: Path, sub: Path, name: str, items: list[DetectionItem]
) -> dict[str, Any] | None:
    pkg_path = sub / "package.json"
    if not pkg_path.exists():
        return None
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    scripts = pkg.get("scripts", {})
    if not isinstance(scripts, dict):
        return None
    script_name = next((s for s in ("dev", "start", "serve", "watch") if s in scripts), None)
    if not script_name:
        return None

    rel_cwd = "." if sub == root else sub.relative_to(root).as_posix()
    deps: dict[str, Any] = {}
    if isinstance(pkg.get("dependencies"), dict):
        deps.update(pkg["dependencies"])
    if isinstance(pkg.get("devDependencies"), dict):
        deps.update(pkg["devDependencies"])

    runner = _detect_js_runner(root, sub)
    if "next" in deps:
        framework, port = "Next.js", 3000
    elif "nuxt" in deps:
        framework, port = "Nuxt", 3000
    elif "@sveltejs/kit" in deps:
        framework, port = "SvelteKit", 5173
    elif "astro" in deps:
        framework, port = "Astro", 4321
    elif (sub / "angular.json").exists() or "@angular/core" in deps:
        framework, port = "Angular", 4200
    elif "vite" in deps:
        framework, port = "Vite", 5173
    else:
        framework, port = "Node.js", 3000

    cmd = [runner, "run", script_name]
    items.append(DetectionItem(rel_cwd, "node", f"{framework} ({Path(runner).stem} run {script_name})"))
    return {"name": name, "cmd": cmd, "cwd": rel_cwd, "port": port}


def _detect_other_service(
    root: Path, sub: Path, name: str, items: list[DetectionItem]
) -> dict[str, Any] | None:
    rel_cwd = "." if sub == root else sub.relative_to(root).as_posix()
    if (sub / "artisan").exists() and (sub / "composer.json").exists():
        items.append(DetectionItem(rel_cwd, "php", "Laravel (php artisan serve)"))
        return {"name": name, "cmd": ["php", "artisan", "serve"], "cwd": rel_cwd, "port": 8000}
    if (sub / "Gemfile").exists() and (sub / "bin" / "rails").exists():
        items.append(DetectionItem(rel_cwd, "ruby", "Rails (bundle exec rails server)"))
        return {"name": name, "cmd": ["bundle", "exec", "rails", "server"], "cwd": rel_cwd, "port": 3000}
    if (sub / "pom.xml").exists():
        mvn = "mvnw.cmd" if (sub / "mvnw.cmd").exists() and os.name == "nt" else ("./mvnw" if (sub / "mvnw").exists() else "mvn")
        items.append(DetectionItem(rel_cwd, "java", f"Maven/Spring ({mvn})"))
        return {"name": name, "cmd": [mvn, "spring-boot:run"], "cwd": rel_cwd, "port": 8080}
    if (sub / "build.gradle").exists() or (sub / "build.gradle.kts").exists():
        gradle = "gradlew.bat" if (sub / "gradlew.bat").exists() and os.name == "nt" else ("./gradlew" if (sub / "gradlew").exists() else "gradle")
        items.append(DetectionItem(rel_cwd, "java", f"Gradle/Spring ({gradle})"))
        return {"name": name, "cmd": [gradle, "bootRun"], "cwd": rel_cwd, "port": 8080}
    if any(sub.glob("*.csproj")):
        items.append(DetectionItem(rel_cwd, "dotnet", ".NET (dotnet run)"))
        return {"name": name, "cmd": ["dotnet", "run"], "cwd": rel_cwd, "port": 5000}
    if (sub / "go.mod").exists():
        items.append(DetectionItem(rel_cwd, "go", "Go (go run .)"))
        return {"name": name, "cmd": ["go", "run", "."], "cwd": rel_cwd, "port": 8080}
    if (sub / "Cargo.toml").exists():
        items.append(DetectionItem(rel_cwd, "rust", "Rust (cargo run)"))
        return {"name": name, "cmd": ["cargo", "run"], "cwd": rel_cwd, "port": 8080}
    return None


def _detect_procfile(root: Path, items: list[DetectionItem]) -> list[dict[str, Any]]:
    procfile = root / "Procfile"
    if not procfile.exists():
        return []
    found: list[dict[str, Any]] = []
    for line in procfile.read_text(encoding="utf-8", errors="ignore").splitlines():
        match = PROCFILE_LINE_RE.match(line.strip())
        if not match:
            continue
        name, raw_cmd = match.group(1), match.group(2).strip()
        parts = raw_cmd.split()
        if not parts:
            continue
        items.append(DetectionItem(".", "procfile", f"{name}: {raw_cmd}"))
        found.append({"name": name, "cmd": parts, "cwd": "."})
    return found


def _detect_setup_commands(root: Path, candidate_dirs: list[tuple[Path, str]], items: list[DetectionItem]) -> list[dict[str, Any]]:
    setups: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sub, _ in candidate_dirs:
        rel_cwd = "." if sub == root else sub.relative_to(root).as_posix()
        if (sub / "alembic.ini").exists() and "alembic-migrate" not in seen:
            runner = _detect_py_runner(root, sub)
            cmd = [*runner, "alembic", "upgrade", "head"] if runner[0] in {"uv", "poetry", "pipenv"} else [*runner, "-m", "alembic", "upgrade", "head"]
            setups.append({"name": "alembic-migrate", "cmd": cmd, "cwd": rel_cwd})
            items.append(DetectionItem(rel_cwd, "setup", "Alembic migration (alembic upgrade head)"))
            seen.add("alembic-migrate")
        if (sub / "manage.py").exists() and "django-migrate" not in seen:
            runner = _detect_py_runner(root, sub)
            cmd = [*runner, "python", "manage.py", "migrate"] if runner[0] in {"uv", "poetry", "pipenv"} else [*runner, "manage.py", "migrate"]
            setups.append({"name": "django-migrate", "cmd": cmd, "cwd": rel_cwd})
            items.append(DetectionItem(rel_cwd, "setup", "Django migration (manage.py migrate)"))
            seen.add("django-migrate")
        if (sub / "prisma" / "schema.prisma").exists() and "prisma-migrate" not in seen:
            runner = _detect_js_runner(root, sub)
            cmd = [_win_exe("npx"), "prisma", "migrate", "dev"] if Path(runner).stem == "npm" else [runner, "exec", "prisma", "migrate", "dev"]
            setups.append({"name": "prisma-migrate", "cmd": cmd, "cwd": rel_cwd})
            items.append(DetectionItem(rel_cwd, "setup", "Prisma migration (prisma migrate dev)"))
            seen.add("prisma-migrate")
    return setups


def _detect_env(root: Path, items: list[DetectionItem]) -> dict[str, Any] | None:
    example_candidates = (".env.example", "backend/.env.example", ".env.sample")
    example_rel = next((c for c in example_candidates if (root / c).exists()), None)
    if not example_rel and not (root / ".env").exists():
        return None
    env_file = (
        "backend/.env"
        if example_rel and example_rel.startswith("backend/")
        else ".env"
    )
    secrets_list: list[dict[str, Any]] = []
    if example_rel:
        items.append(DetectionItem(example_rel, "env", f"template for {env_file}"))
        for key in read_env_file(root / example_rel):
            upper = key.upper()
            if PASSWORD_KEY_HINT_RE.search(upper):
                secrets_list.append({"key": upper, "kind": "password"})
                items.append(DetectionItem(env_file, "secret", f"{upper} (password prompt)"))
            elif SECRET_KEY_HINT_RE.search(upper):
                secrets_list.append({"key": upper, "kind": "token", "bytes": 48})
                items.append(DetectionItem(env_file, "secret", f"{upper} (auto-generated token)"))

    spec: dict[str, Any] = {"file": env_file}
    if example_rel:
        spec["example"] = example_rel
    if secrets_list:
        spec["secrets"] = secrets_list
    return spec


def _collect_candidate_dirs(root: Path) -> list[tuple[Path, str]]:
    candidates: list[tuple[Path, str]] = [(root, "app")]
    for child_name in ("backend", "api", "server", "frontend", "web", "client"):
        child = root / child_name
        if child.is_dir():
            candidates.append((child, child_name))
    for group in ("apps", "packages"):
        group_dir = root / group
        if group_dir.is_dir():
            for child in sorted(group_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    candidates.append((child, f"{group}-{child.name}"))
    return candidates


def inspect_project(root: Path, *, browser: str = "default", editor: str = "code") -> DetectionResult:
    root = root.resolve()
    items: list[DetectionItem] = []
    services: list[dict[str, Any]] = []
    candidate_dirs = _collect_candidate_dirs(root)

    seen_cwds: set[str] = set()
    for sub, svc_name in candidate_dirs:
        rel = "." if sub == root else sub.relative_to(root).as_posix()
        if rel in seen_cwds:
            continue
        detected = (
            _detect_python_service(root, sub, svc_name, items)
            or _detect_node_service(root, sub, svc_name, items)
            or _detect_other_service(root, sub, svc_name, items)
        )
        if detected:
            services.append(detected)
            seen_cwds.add(rel)

    if not services:
        services.extend(_detect_procfile(root, items))

    if not services:
        for compose_name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            if (root / compose_name).exists():
                items.append(DetectionItem(".", "compose", f"{compose_name} (docker compose up)"))
                services.append({"name": "compose", "cmd": ["docker", "compose", "up"], "cwd": "."})
                break

    db_checks: list[str] = []
    for pattern in ("*.db", "*.sqlite", "*.sqlite3"):
        for found in sorted(root.glob(pattern)):
            rel = found.relative_to(root).as_posix()
            db_checks.append(rel)
            items.append(DetectionItem(rel, "db", "SQLite database"))
        for sub_name in ("backend", "data", "db"):
            sub_dir = root / sub_name
            if sub_dir.is_dir():
                for found in sorted(sub_dir.glob(pattern)):
                    rel = found.relative_to(root).as_posix()
                    db_checks.append(rel)
                    items.append(DetectionItem(rel, "db", "SQLite database"))

    setup_commands = _detect_setup_commands(root, candidate_dirs, items)

    url = None
    for svc in services:
        if svc.get("port") in {3000, 4200, 4321, 5173}:
            url = f"http://localhost:{svc['port']}"
            break
    if url is None and services and services[0].get("port"):
        url = f"http://localhost:{services[0]['port']}"

    config: dict[str, Any] = {
        "path": str(root),
        "editor": editor,
        "browser": browser,
        "wsl": False,
        "services": services,
    }
    if url:
        config["url"] = url
    if db_checks:
        config["db_checks"] = db_checks
    if setup_commands:
        config["setup_commands"] = setup_commands
    env_spec = _detect_env(root, items)
    if env_spec:
        config["env"] = env_spec
    return DetectionResult(items=tuple(items), config=config)


def detect_project(root: Path, *, browser: str = "default", editor: str = "code") -> dict[str, Any]:
    return inspect_project(root, browser=browser, editor=editor).config
