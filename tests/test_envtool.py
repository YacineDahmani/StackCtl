import tempfile
import unittest
from pathlib import Path

from stackctl.config import EnvSpec, ProjectSpec, PromptSpec, SecretSpec
from stackctl.envtool import (
    audit_env,
    generate_secret,
    is_placeholder_value,
    parse_env_text,
    read_env_file,
    update_env_file,
)


class EnvToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_env_text(self) -> None:
        parsed = parse_env_text(
            """
            # comment
            JWT_SECRET="abc=123"
            export PORT=8000
            EMPTY=
            SINGLE='hello world'
            """
        )
        self.assertEqual(parsed["JWT_SECRET"], "abc=123")
        self.assertEqual(parsed["PORT"], "8000")
        self.assertEqual(parsed["EMPTY"], "")
        self.assertEqual(parsed["SINGLE"], "hello world")

    def test_placeholder_detection(self) -> None:
        self.assertTrue(is_placeholder_value(""))
        self.assertTrue(is_placeholder_value("changeme"))
        self.assertTrue(is_placeholder_value("<your-secret>"))
        self.assertTrue(is_placeholder_value("your-jwt-secret-here"))
        self.assertFalse(is_placeholder_value("a" * 48))

    def test_generate_secret_entropy(self) -> None:
        s1 = generate_secret(SecretSpec(key="JWT_SECRET", kind="token", num_bytes=32))
        s2 = generate_secret(SecretSpec(key="JWT_SECRET", kind="token", num_bytes=32))
        self.assertNotEqual(s1, s2)
        self.assertGreaterEqual(len(s1), 40)

        h = generate_secret(SecretSpec(key="API_KEY", kind="hex", num_bytes=32))
        self.assertEqual(len(h), 64)

        with self.assertRaises(ValueError):
            generate_secret(SecretSpec(key="ADMIN_PASSWORD", kind="password"))

    def test_update_env_preserves_comments_and_other_keys(self) -> None:
        env_path = self.root / ".env"
        env_path.write_text("# header\nKEEP=1\nJWT_SECRET=changeme\n", encoding="utf-8")
        update_env_file(env_path, {"JWT_SECRET": "real-token-value", "NEW_KEY": "has space"})

        text = env_path.read_text(encoding="utf-8")
        self.assertIn("# header", text)
        parsed = read_env_file(env_path)
        self.assertEqual(parsed["KEEP"], "1")
        self.assertEqual(parsed["JWT_SECRET"], "real-token-value")
        self.assertEqual(parsed["NEW_KEY"], "has space")

    def test_audit_detects_missing_placeholder_and_gitignore(self) -> None:
        (self.root / ".git").mkdir()
        (self.root / ".env.example").write_text("JWT_SECRET=\nEXTRA_KEY=1\n", encoding="utf-8")
        (self.root / ".env").write_text("JWT_SECRET=changeme\n", encoding="utf-8")

        proj = ProjectSpec(
            name="demo",
            path=self.root,
            env=EnvSpec(
                file=".env",
                example=".env.example",
                secrets=(
                    SecretSpec(key="JWT_SECRET", kind="token", num_bytes=32),
                    SecretSpec(key="ADMIN_PASSWORD", kind="password"),
                ),
                prompts=(PromptSpec(key="ADMIN_EMAIL", label="Admin email"),),
            ),
        )
        audit = audit_env(proj)
        self.assertIsNotNone(audit)
        self.assertEqual([s.key for s in audit.missing_secrets], ["ADMIN_PASSWORD"])
        self.assertEqual([s.key for s in audit.placeholder_secrets], ["JWT_SECRET"])
        self.assertEqual(audit.missing_prompts, ("ADMIN_EMAIL",))
        self.assertEqual(audit.missing_from_example, ("EXTRA_KEY",))
        self.assertTrue(audit.gitignore_warning)


if __name__ == "__main__":
    unittest.main()
