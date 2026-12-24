import json
import os
import tempfile
import unittest
from pathlib import Path

from stackctl.config import (
    ConfigError,
    config_home,
    load_projects,
    merge_local_config,
    parse_projects,
    resolve_contained,
    save_raw_projects,
)


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_project_parses(self) -> None:
        raw = {
            "demo-app": {
                "path": str(self.root),
                "browser": "helium",
                "url": "http://localhost:5173",
                "db_checks": ["backend/app.db"],
                "env": {
                    "file": ".env",
                    "example": ".env.example",
                    "secrets": [
                        {"key": "JWT_SECRET", "kind": "token", "bytes": 32},
                        {"key": "ADMIN_PASSWORD", "kind": "password"},
                    ],
                    "prompts": [
                        {"key": "ADMIN_EMAIL", "label": "Admin email", "default": "admin@localhost"}
                    ],
                },
                "services": [
                    {"name": "api", "cmd": ["python", "-m", "http.server", "8000"], "port": 8000}
                ],
            }
        }
        projects = parse_projects(raw)
        proj = projects["demo-app"]
        self.assertEqual(proj.browser, "helium")
        self.assertEqual(proj.services[0].port, 8000)
        self.assertEqual(proj.env.secrets[0].num_bytes, 32)

    def test_rejects_reserved_name(self) -> None:
        with self.assertRaises(ConfigError):
            parse_projects({"status": {"path": str(self.root), "services": []}})

    def test_rejects_non_list_cmd(self) -> None:
        with self.assertRaises(ConfigError):
            parse_projects(
                {
                    "app": {
                        "path": str(self.root),
                        "services": [{"name": "api", "cmd": "uvicorn app:app"}],
                    }
                }
            )

    def test_rejects_path_traversal(self) -> None:
        with self.assertRaises(ConfigError):
            resolve_contained(self.root, "../outside.db", "app.db_checks[0]")

    def test_rejects_absolute_relative_path(self) -> None:
        with self.assertRaises(ConfigError):
            resolve_contained(self.root, str(self.root / "app.db"), "app.db_checks[0]")

    def test_rejects_non_http_url(self) -> None:
        with self.assertRaises(ConfigError):
            parse_projects(
                {"app": {"path": str(self.root), "url": "javascript:alert(1)", "services": []}}
            )

    def test_rejects_bool_port(self) -> None:
        with self.assertRaises(ConfigError):
            parse_projects(
                {
                    "app": {
                        "path": str(self.root),
                        "services": [{"name": "api", "cmd": ["python"], "port": True}],
                    }
                }
            )

    def test_rejects_short_secret_bytes(self) -> None:
        with self.assertRaises(ConfigError):
            parse_projects(
                {
                    "app": {
                        "path": str(self.root),
                        "env": {"secrets": [{"key": "JWT_SECRET", "kind": "token", "bytes": 4}]},
                    }
                }
            )

    def test_sctl_home_override(self) -> None:
        old = os.environ.get("SCTL_HOME")
        os.environ["SCTL_HOME"] = str(self.root / "custom")
        try:
            self.assertEqual(config_home(), self.root / "custom")
        finally:
            if old is None:
                os.environ.pop("SCTL_HOME", None)
            else:
                os.environ["SCTL_HOME"] = old

    def test_save_and_reload_roundtrip(self) -> None:
        target = self.root / "projects.json"
        raw = {"alpha": {"path": str(self.root), "services": []}}
        save_raw_projects(raw, target)
        loaded = load_projects(target)
        self.assertIn("alpha", loaded)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), raw)

    def test_merge_local_sctl_json(self) -> None:
        (self.root / ".sctl.json").write_text(
            json.dumps(
                {
                    "url": "http://localhost:3000",
                    "browser": "chrome",
                    "services": [{"name": "web", "cmd": ["npm", "run", "dev"], "port": 3000}],
                }
            ),
            encoding="utf-8",
        )
        base = parse_projects({"team-app": {"path": str(self.root), "browser": "helium", "services": []}})["team-app"]
        merged = merge_local_config(base)
        self.assertEqual(merged.browser, "helium")
        self.assertEqual(merged.url, "http://localhost:3000")
        self.assertEqual(merged.services[0].name, "web")


if __name__ == "__main__":
    unittest.main()
