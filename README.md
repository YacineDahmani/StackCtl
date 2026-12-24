# StackCtl

A zero-dependency Python 3.11+ CLI that starts, monitors, and stops local dev stacks with a single command.

Instead of opening three terminal tabs, remembering each repo's start commands, checking whether `.env` or SQLite files exist, hunting down leftover `node`/`python` processes on port 8000, and manually opening your editor and browser, you register a project once and run:

```powershell
sctl myapp
```

Works on **Windows 11** (Windows Terminal tabs & WSL 2), **macOS** (Terminal.app / tmux), and **Linux** (`tmux`, `gnome-terminal`, `konsole`, `xfce4-terminal`, `kitty`, `wezterm`, `alacritty`, `x-terminal-emulator`).

## How It Works

1. **You register a project** with `sctl init` inside the repo. StackCtl inspects the folder and saves its services, ports, editor, browser, DB checks, `.env` rules, and setup commands to `~/.sctl/projects.json`.
2. **You launch it** with `sctl <project>`. StackCtl:
   - Checks configured SQLite files (`db_checks`) and warns if missing or empty.
   - Audits `.env` against `.env.example`, checks `.gitignore`, and offers to generate missing/placeholder secrets or prompt for values.
   - Checks for port collisions and tells you which PID/process is holding a port.
   - Opens each service in its own terminal tab/window via `python -m stackctl _run <project> <service>`, recording each process's PID and start time in `~/.sctl/state.json`.
   - Waits up to 15s for service ports (and the project URL port) to listen.
   - Opens your editor and browser.
3. **You stop or restart cleanly** with `sctl kill` or `sctl restart`. Tracked processes are verified against their recorded start time before terminating the process tree (so a reused PID is never killed by mistake).

## Prerequisites

- **Python 3.11+** (no third-party packages required)
- **Git** (optional, used to warn if `.env` is not gitignored)
- **Terminal multiplexer/emulator** (optional, falls back to direct launch if none is found):
  - Windows: Windows Terminal (`wt.exe`), plus `wsl.exe` for WSL 2 projects
  - macOS: `Terminal.app` or `tmux`
  - Linux: `tmux` or a desktop terminal; `ss` or `lsof` for port-to-PID lookup

## Installation

Clone the repository and install it in editable mode:

```powershell
git clone https://github.com/your-org/StackCtl.git
cd StackCtl
pip install -e .
```

This installs two equivalent commands: `stackctl` and `sctl`.

Verify your environment:

```powershell
sctl doctor
```

> If `sctl` isn't recognized after installing, make sure Python's `Scripts` directory (Windows) or `~/.local/bin` (macOS/Linux) is on your `PATH`, or run `python -m stackctl`.

## Getting Started (Step by Step)

1. **Preview what StackCtl detects** in your project folder (does not save anything):

   ```powershell
   cd C:\path\to\your-project
   sctl detect
   ```

2. **Register the project** in `~/.sctl/projects.json`:

   ```powershell
   sctl init
   ```

   You'll be prompted for a project name and browser (`default`, `helium`, `brave`, `chrome`, `edge`, `firefox`, or a direct executable path). Pass `--name myapp --browser default` to skip prompts, or `--wsl` for WSL 2 projects.

3. **Set up `.env` and run migrations** (if your project uses them):

   ```powershell
   sctl env myapp --generate   # copy .env.example if missing, generate secrets, prompt for passwords
   sctl env myapp --seed       # run configured setup_commands (e.g., Alembic/Django/Prisma migrations)
   ```

4. **Start the stack:**

   ```powershell
   sctl myapp
   ```

5. **Check what's running or stop everything:**

   ```powershell
   sctl status
   sctl kill myapp
   ```

## Everyday Commands

```powershell
sctl list                         # configured projects, port status, browser, ENV! / DB! flags
sctl status                       # tracked PIDs and active dev ports with owning service
sctl myapp                        # check env/DBs, start services, wait for ports, open editor & browser
sctl myapp --only-down            # start only services that aren't running (skips editor/browser)
sctl myapp -s api                 # start one service (skips editor/browser)
sctl myapp --no-code --no-browser # start services only
sctl myapp --no-wait              # open browser immediately without waiting for ports
sctl restart myapp api --wait     # stop and relaunch one service, wait for its port
sctl kill myapp                   # stop all tracked services for myapp
sctl kill myapp api               # stop one tracked service
sctl kill                         # scan common dev ports and stop leftover Node/Python servers
sctl config                       # print config file path
sctl config --check               # validate projects.json
sctl config --edit                # open projects.json in $EDITOR (defaults to 'code')
```

### Full Command Reference

| Command | Description |
| :--- | :--- |
| `sctl list` | List configured projects, port state (`UP`, `DOWN`, `1/2`, `WSL`, `SHELL`), browser, and flags (`ENV!`, `DB!`, `wsl`). |
| `sctl <project> [-s SERVICE] [--only-down] [--no-code] [--no-browser] [--no-wait]` | Check env and DBs, launch services in tabs/windows, wait up to 15s for ports, then open editor and browser. |
| `sctl restart <project> [service] [--wait]` | Stop and relaunch a project or single service without reopening editor or browser. |
| `sctl detect [path]` | Preview detected frameworks, lockfiles, DBs, `.env.example`, setup commands, and suggested commands. |
| `sctl init [path] [--name N] [--browser B] [--wsl]` | Detect the stack and save it to `~/.sctl/projects.json`. |
| `sctl env <project> [--generate] [--rotate] [--seed]` | Audit `.env`, generate/rotate secrets, prompt for passwords/values, and run `setup_commands`. |
| `sctl status` | Show tracked PIDs (`UP`/`STALE`) and listening dev ports (`3000`, `4200`, `5000`, `5173`, `5174`, `8000`, `8080`, `8888`, plus configured ports). |
| `sctl kill [project] [service] [--yes]` | Stop tracked services for a project/service, or scan and stop leftover dev servers (`--yes` skips confirmation). |
| `sctl config [--check] [--edit]` | Print the path to `projects.json`, validate it, or open it in `$EDITOR`. |
| `sctl doctor [--browser B] [--editor E]` | Check Python, Git, editor, terminal/WSL, port tools (`ss`/`lsof`), browser, and config validity. |

## What `sctl detect` Recognizes

It scans the project root, `backend`/`api`/`server`/`frontend`/`web`/`client`, and subdirectories of `apps/` and `packages/`:

- **Python**: FastAPI/Uvicorn, Django, Flask — auto-selects `uv run`, `poetry run`, `pipenv run`, or local `.venv`/`venv`
- **Node/JS**: Next.js, Nuxt, SvelteKit, Astro, Angular, Vite, generic Node scripts (`dev`/`start`/`serve`/`watch`) — auto-selects `bun`, `pnpm`, `yarn`, or `npm`
- **Other stacks**: Laravel (`php artisan serve`), Rails, Spring Boot (Maven/Gradle), .NET (`dotnet run`), Go (`go run .`), Rust (`cargo run`)
- **Fallbacks**: `Procfile` entries, then `docker-compose.yml` / `compose.yml`
- **Databases & migrations**: `*.db`/`*.sqlite`/`*.sqlite3` files (root, `backend/`, `data/`, `db/`), Alembic (`alembic.ini`), Django (`manage.py`), Prisma (`prisma/schema.prisma`)
- **Environment**: `.env.example`, `backend/.env.example`, `.env.sample` — keys ending in `SECRET`, `JWT`, `TOKEN`, `API_KEY`, `SESSION_KEY`, or `SIGNING_KEY` become auto-generated tokens; keys ending in `ADMIN_PASSWORD`, `SUPERUSER_PASSWORD`, or `ROOT_PASSWORD` become hidden prompts

If a detected command isn't quite right (for example, `python -m flask run` when you use `python run.py`), edit `~/.sctl/projects.json` with `sctl config --edit`.

## Configuration

Global config lives at `~/.sctl/projects.json` and runtime state at `~/.sctl/state.json`. Override the directory with `SCTL_HOME`.

### Project Fields

| Field | Required | Description |
| :--- | :---: | :--- |
| `path` | Yes | Absolute path to the project directory. |
| `services` | Yes | Array of `{ name, cmd, cwd, port }`. Leave empty for a shell-only or WSL 2 project. |
| `editor` | No | Editor command on `PATH` (default: `"code"`). |
| `browser` | No | Preset (`default`, `helium`, `brave`, `chrome`, `edge`, `firefox`) or executable path (default: `"default"`). |
| `url` | No | `http://` or `https://` URL to open after ports are ready. |
| `wsl` | No | Set `true` to run services or open a shell inside WSL 2 (default: `false`). |
| `db_checks` | No | Relative paths to SQLite files to verify exist and are non-empty before launch. |
| `env` | No | `{ file, example, secrets, prompts }`. Secret `kind` can be `token`, `hex` (`bytes`: 16–128), or `password` (prompted interactively). |
| `setup_commands` | No | Array of `{ name, cmd, cwd, env_keys }` executed by `sctl env <project> --seed`. |

### Example: FastAPI + Vite

Relative executables (like `.venv\Scripts\uvicorn.exe`) resolve against each service's `cwd`.

```json
{
  "my-fastapi-app": {
    "path": "D:\\repos\\my-fastapi-app",
    "editor": "code",
    "browser": "default",
    "url": "http://localhost:5173",
    "db_checks": ["backend/app.db"],
    "env": {
      "file": "backend/.env",
      "example": "backend/.env.example",
      "secrets": [
        { "key": "SECRET_KEY", "kind": "hex", "bytes": 32 },
        { "key": "ADMIN_PASSWORD", "kind": "password" }
      ],
      "prompts": [
        { "key": "ADMIN_EMAIL", "label": "Admin email", "default": "admin@localhost" }
      ]
    },
    "setup_commands": [
      {
        "name": "alembic-migrate",
        "cmd": [".venv\\Scripts\\alembic.exe", "upgrade", "head"],
        "cwd": "backend"
      }
    ],
    "services": [
      {
        "name": "backend",
        "cmd": [".venv\\Scripts\\uvicorn.exe", "app.main:app", "--reload", "--port", "8000"],
        "cwd": "backend",
        "port": 8000
      },
      {
        "name": "frontend",
        "cmd": ["npm.cmd", "run", "dev"],
        "cwd": "frontend",
        "port": 5173
      }
    ]
  }
}
```

### Example: WSL 2 Shell Project

```json
{
  "systems-lab": {
    "path": "D:\\repos\\os-lab",
    "editor": "code",
    "wsl": true,
    "services": []
  }
}
```

See [projects.example.json](projects.example.json) for a full reference config.

### Team Config (`.sctl.json`)

Commit an optional `.sctl.json` inside a repository to share `url`, `services`, `db_checks`, `env`, and `setup_commands` with your team. Each developer keeps their own `path`, `editor`, `browser`, and `wsl` in `~/.sctl/projects.json`, and local fields override the shared defaults. When running shared configs across Windows and macOS/Linux, StackCtl automatically translates `.venv\Scripts\*.exe` ↔ `.venv/bin/*` and strips `.cmd`/`.bat` suffixes on POSIX.

## Troubleshooting

- **Port already in use**: Run `sctl status` to see what's holding the port, then `sctl kill` (or `sctl kill <project>`).
- **Secrets not generated**: `sctl <project>` prompts before generating secrets. Run `sctl env <project> --generate` explicitly in scripts or non-interactive shells (`password` keys are skipped when not interactive).
- **Config error after editing**: Run `sctl config --check` to see the exact field or JSON line that failed validation.

## Security

- Zero third-party dependencies.
- All subprocess calls pass argument lists with `shell=False`.
- Relative paths (`cwd`, `db_checks`, `env.file`, `env.example`) are validated to stay inside the project root.
- Browser URLs are restricted to `http://` and `https://`.
- Generated secrets are written straight to `.env` (with mode `0600` on POSIX) and never printed.
- Process kills verify start time (Win32 `GetProcessTimes`, Linux `/proc/<pid>/stat`, or POSIX `ps -o lstart=`) before terminating the process tree (`taskkill /T /F` on Windows, process group / descendant `SIGTERM` → `SIGKILL` on POSIX).

## Tests

```powershell
python -m unittest discover -s tests -v
```
