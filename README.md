# StackCtl

Zero-dependency Python 3.11+ CLI for launching, inspecting, and cleanly stopping local dev stacks on Windows 11 (with Windows Terminal tabs and WSL 2 support) and POSIX systems.

Config lives in `~/.sctl/projects.json` (override with `SCTL_HOME`). Both `stackctl` and `sctl` commands are installed.

## Install

```powershell
pip install -e .
```

## Quick Start

```powershell
sctl doctor --browser helium
cd C:\path\to\your-project
sctl detect
sctl init --browser helium
sctl env <project> --generate
sctl <project>
```

## Commands

| Command | Description |
| :--- | :--- |
| `sctl list` | List configured projects, port state, browser, and flags (`ENV!`, `DB!`, `wsl`). |
| `sctl <project> [--no-code] [--no-browser] [--no-wait]` | Run pre-flight checks, open Windows Terminal tabs, wait for app port, open editor and browser. |
| `sctl detect [path]` | Preview detected frameworks, lockfiles, DBs, `.env.example`, migrations, and commands without saving. |
| `sctl init [path] [--name N] [--browser B] [--wsl]` | Auto-detect stack and save/update an entry in `~/.sctl/projects.json`. |
| `sctl env <project> [--generate] [--rotate] [--seed]` | Audit `.env`, generate secrets with `secrets`, prompt passwords via `getpass`, and run `setup_commands`. |
| `sctl status` | Show tracked PIDs and active listening dev ports with owning processes. |
| `sctl kill [project] [--yes]` | Terminate tracked process trees (after verifying process creation time) or clean lingering dev ports. |
| `sctl config [--check] [--edit]` | Print config path, validate schema, or open `projects.json` in `$EDITOR`. |
| `sctl doctor [--browser B] [--editor E]` | Check Python, Git, Windows Terminal, WSL, editor, and browser availability. |

## Team Config (`.sctl.json`)

Drop an optional `.sctl.json` inside a repository to share `services`, `db_checks`, `env`, and `setup_commands` across a team. Personal preferences (`browser`, `editor`, `wsl`) stay in each developer's `~/.sctl/projects.json` and override shared defaults.

See [projects.example.json](projects.example.json) for a full example.

## Security Defaults

- Zero third-party dependencies.
- All subprocess calls use explicit argument lists (`shell=False`).
- Relative config paths (`cwd`, `db_checks`, `env.file`, `env.example`) are constrained inside the project root.
- Browser URLs are restricted to `http://` and `https://`.
- Generated secrets are written straight to `.env` and never printed to stdout.
- PID termination checks Win32 `GetProcessTimes` creation timestamps before running `taskkill /PID <pid> /T /F`.

## Tests

```powershell
python -m unittest discover -s tests -v
```
