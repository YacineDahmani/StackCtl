import json
import tempfile
import unittest
from pathlib import Path

from stackctl.detect import detect_project, inspect_project


class DetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_detects_fastapi_vite_sqlite_and_env(self) -> None:
        backend = self.root / "backend"
        frontend = self.root / "frontend"
        backend.mkdir()
        frontend.mkdir()

        (backend / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
        (backend / "app.db").write_bytes(b"sqlite")
        (backend / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
        (frontend / "package.json").write_text(
            json.dumps({"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^5.0.0"}}),
            encoding="utf-8",
        )
        (self.root / ".env.example").write_text(
            "JWT_SECRET=\nADMIN_PASSWORD=\nPORT=8000\n", encoding="utf-8"
        )

        spec = detect_project(self.root, browser="helium")
        self.assertEqual(spec["browser"], "helium")
        self.assertEqual(spec["url"], "http://localhost:5173")
        self.assertEqual(spec["db_checks"], ["backend/app.db"])
        self.assertEqual([s["name"] for s in spec["services"]], ["backend", "frontend"])
        self.assertEqual([s["name"] for s in spec["setup_commands"]], ["alembic-migrate"])
        self.assertEqual(
            [s["key"] for s in spec["env"]["secrets"]],
            ["JWT_SECRET", "ADMIN_PASSWORD"],
        )

    def test_detects_pnpm_monorepo_nextjs(self) -> None:
        (self.root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        web = self.root / "apps" / "web"
        web.mkdir(parents=True)
        (web / "package.json").write_text(
            json.dumps({"scripts": {"dev": "next dev"}, "dependencies": {"next": "15.0.0"}}),
            encoding="utf-8",
        )
        result = inspect_project(self.root)
        self.assertEqual(result.config["services"][0]["name"], "apps-web")
        self.assertIn("pnpm", result.config["services"][0]["cmd"][0])
        self.assertEqual(result.config["url"], "http://localhost:3000")

    def test_detects_procfile_fallback(self) -> None:
        (self.root / "Procfile").write_text("web: python -m http.server 8000\n", encoding="utf-8")
        spec = detect_project(self.root)
        self.assertEqual(spec["services"][0]["name"], "web")
        self.assertEqual(spec["services"][0]["cmd"], ["python", "-m", "http.server", "8000"])

    def test_detects_compose_fallback(self) -> None:
        (self.root / "compose.yml").write_text("services: {}\n", encoding="utf-8")
        spec = detect_project(self.root)
        self.assertEqual(spec["services"][0]["name"], "compose")

    def test_detects_empty_dir_cleanly(self) -> None:
        spec = detect_project(self.root)
        self.assertEqual(spec["services"], [])
        self.assertNotIn("url", spec)
        self.assertNotIn("env", spec)


if __name__ == "__main__":
    unittest.main()
