import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stackctl.cli import _resolve_cmd
from stackctl.config import ServiceSpec
from stackctl.procs import (
    _build_linux_terminal_command,
    build_tmux_command,
    build_wt_command,
    check_environment,
    is_dev_process_name,
    parse_lsof_listening,
    parse_netstat_listening,
    parse_ps_output,
    parse_ss_listening,
    parse_tasklist_csv,
    wait_for_port,
)


class ProcsTests(unittest.TestCase):
    def test_parse_netstat_listening(self) -> None:
        sample = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:5173           0.0.0.0:0              LISTENING       4321
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       9876
  TCP    127.0.0.1:5173         127.0.0.1:55000        ESTABLISHED     4321
  TCP    [::1]:8000             [::]:0                 LISTENING       9876
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       0
"""
        parsed = parse_netstat_listening(sample)
        self.assertEqual(parsed, {5173: [4321], 8000: [9876]})

    def test_parse_ss_listening(self) -> None:
        sample = """State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process
LISTEN 0      128        127.0.0.1:8000      0.0.0.0:*     users:(("uvicorn",pid=1234,fd=3))
LISTEN 0      511            [::1]:5173         [::]:*     users:(("node",pid=5678,fd=21),("node",pid=5679,fd=22))
LISTEN 0      128          0.0.0.0:22        0.0.0.0:*
"""
        parsed = parse_ss_listening(sample)
        self.assertEqual(parsed, {8000: [1234], 5173: [5678, 5679], 22: []})

    def test_parse_lsof_listening(self) -> None:
        sample = """COMMAND   PID USER   FD   TYPE             DEVICE SIZE/OFF NODE NAME
node     5678  dev   21u  IPv6 0x1234      0t0  TCP *:5173 (LISTEN)
Python   1234  dev    3u  IPv4 0x5678      0t0  TCP 127.0.0.1:8000 (LISTEN)
"""
        parsed = parse_lsof_listening(sample)
        self.assertEqual(parsed, {5173: [5678], 8000: [1234]})

    def test_parse_ps_output(self) -> None:
        sample = "  1234 /usr/bin/python3\n  5678 node\n  9999 uvicorn\n"
        parsed = parse_ps_output(sample)
        self.assertEqual(parsed, {1234: "python3", 5678: "node", 9999: "uvicorn"})

    def test_parse_tasklist_csv(self) -> None:
        sample = '"node.exe","4321","Console","1","85,120 K"\n"python.exe","9876","Console","1","42,300 K"\n'
        parsed = parse_tasklist_csv(sample)
        self.assertEqual(parsed[4321], "node.exe")
        self.assertEqual(parsed[9876], "python.exe")

    def test_build_wt_command_multi_tab(self) -> None:
        svcs = [
            ServiceSpec(name="api", cmd=("python",), port=8000),
            ServiceSpec(name="web", cmd=("npm", "run", "dev"), port=5173),
        ]
        cmd = build_wt_command(
            "demo",
            svcs,
            python_exe="python.exe",
            proj_path=Path("C:/work/demo"),
        )
        self.assertEqual(cmd[0], "wt.exe")
        self.assertIn(";", cmd)
        self.assertIn("new-tab", cmd)
        self.assertIn("demo:api", cmd)
        self.assertIn("demo:web", cmd)
        self.assertIn("_run", cmd)

    def test_build_wt_command_wsl_shell_only(self) -> None:
        cmd = build_wt_command("os-lab", [], proj_path=Path("C:/uni/os"), wsl=True)
        self.assertEqual(cmd[0], "wt.exe")
        self.assertIn("wsl.exe", cmd)
        self.assertIn("--cd", cmd)

    def test_build_tmux_command(self) -> None:
        svc = ServiceSpec(name="api", cmd=("python3",), port=8000)
        cmd = build_tmux_command("demo", svc, python_exe="python3", proj_path=Path("/work/demo"))
        self.assertEqual(cmd[:4], ["tmux", "new-window", "-n", "demo:api"])
        self.assertIn("-c", cmd)
        self.assertIn("_run", cmd)

    def test_build_linux_terminal_command(self) -> None:
        cmd = _build_linux_terminal_command(
            "kitty", "demo:api", Path("/work/demo"), ["python3", "-m", "stackctl", "_run", "demo", "api"]
        )
        self.assertEqual(cmd[0], "kitty")
        self.assertIn("--directory", cmd)
        self.assertIn("_run", cmd)

    def test_dev_process_name_filter(self) -> None:
        self.assertTrue(is_dev_process_name("node.exe"))
        self.assertTrue(is_dev_process_name("python.exe"))
        self.assertTrue(is_dev_process_name("python3"))
        self.assertTrue(is_dev_process_name("uvicorn"))
        self.assertFalse(is_dev_process_name("explorer.exe"))

    def test_resolve_cmd_cross_platform_venv_and_cmd_ext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            bin_dir = cwd / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            uvicorn_bin = bin_dir / "uvicorn"
            uvicorn_bin.write_text("", encoding="utf-8")

            with mock.patch("stackctl.cli.os.name", "posix"):
                resolved = _resolve_cmd((r".venv\Scripts\uvicorn.exe", "app:app"), cwd)
                self.assertEqual(resolved[0], str(uvicorn_bin.resolve()))
                with mock.patch("stackctl.cli.shutil.which", return_value="/usr/bin/npm"):
                    self.assertEqual(_resolve_cmd(("npm.cmd", "run", "dev"), cwd), ["npm", "run", "dev"])

    def test_wait_for_port_times_out_cleanly(self) -> None:
        self.assertFalse(wait_for_port(59997, timeout_s=0.1, interval_s=0.05))

    def test_check_environment_returns_python_ok(self) -> None:
        results = dict((name, status) for name, status, _ in check_environment())
        self.assertEqual(results["python"], "OK")


if __name__ == "__main__":
    unittest.main()
