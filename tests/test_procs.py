import unittest
from pathlib import Path

from stackctl.config import ServiceSpec
from stackctl.procs import (
    build_wt_command,
    check_environment,
    is_dev_process_name,
    parse_netstat_listening,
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

    def test_dev_process_name_filter(self) -> None:
        self.assertTrue(is_dev_process_name("node.exe"))
        self.assertTrue(is_dev_process_name("python.exe"))
        self.assertFalse(is_dev_process_name("explorer.exe"))

    def test_wait_for_port_times_out_cleanly(self) -> None:
        self.assertFalse(wait_for_port(59997, timeout_s=0.1, interval_s=0.05))

    def test_check_environment_returns_python_ok(self) -> None:
        results = dict((name, status) for name, status, _ in check_environment())
        self.assertEqual(results["python"], "OK")


if __name__ == "__main__":
    unittest.main()
