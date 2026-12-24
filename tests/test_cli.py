import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stackctl import cli
from stackctl.config import ProjectSpec, ServiceSpec
from stackctl.state import ProcessRecord


def _make_project(root: Path) -> ProjectSpec:
    return ProjectSpec(
        name="demo",
        path=root,
        services=(
            ServiceSpec(name="api", cmd=("python", "-m", "uvicorn"), port=8000),
            ServiceSpec(name="web", cmd=("npm", "run", "dev"), port=5173),
        ),
        url="http://localhost:5173",
        editor="code",
        browser="default",
    )


def _make_state() -> dict[str, ProcessRecord]:
    return {
        "demo:api": ProcessRecord(
            project="demo", service="api", pid=111, create_time=1, port=8000, started_at=1.0
        ),
        "demo:web": ProcessRecord(
            project="demo", service="web", pid=222, create_time=2, port=5173, started_at=1.0
        ),
    }


class CliServiceControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = _make_project(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_restart_single_service(self) -> None:
        state = _make_state()
        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "load_state", return_value=state),
            patch.object(cli, "is_pid_matching", return_value=True),
            patch.object(cli, "kill_process_tree", return_value=True) as mock_kill,
            patch.object(cli, "remove_process") as mock_rm,
            patch.object(cli, "is_port_open", return_value=False),
            patch.object(cli, "launch_services", return_value="wt") as mock_launch,
        ):
            rc = cli.main(["restart", "demo", "api"])

        self.assertEqual(rc, 0)
        mock_kill.assert_called_once_with(111)
        mock_rm.assert_called_once_with("demo", "api", only_if_pid=111)
        self.assertEqual([s.name for s in mock_launch.call_args.args[1]], ["api"])

    def test_restart_all_services(self) -> None:
        state = _make_state()
        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "load_state", return_value=state),
            patch.object(cli, "is_pid_matching", return_value=True),
            patch.object(cli, "kill_process_tree", return_value=True) as mock_kill,
            patch.object(cli, "remove_process"),
            patch.object(cli, "is_port_open", return_value=False),
            patch.object(cli, "launch_services", return_value="wt") as mock_launch,
        ):
            rc = cli.main(["restart", "demo"])

        self.assertEqual(rc, 0)
        self.assertEqual(mock_kill.call_count, 2)
        self.assertEqual([s.name for s in mock_launch.call_args.args[1]], ["api", "web"])

    def test_restart_unknown_service_errors(self) -> None:
        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "launch_services") as mock_launch,
        ):
            rc = cli.main(["restart", "demo", "worker"])

        self.assertEqual(rc, 1)
        mock_launch.assert_not_called()

    def test_restart_aborts_on_untracked_port_collision(self) -> None:
        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "load_state", return_value={}),
            patch.object(cli, "is_port_open", return_value=True),
            patch.object(cli, "describe_port_owners", return_value=[(999, "python.exe")]),
            patch.object(cli, "launch_services") as mock_launch,
        ):
            rc = cli.main(["restart", "demo", "api"])

        self.assertEqual(rc, 1)
        mock_launch.assert_not_called()

    def test_start_only_down_launches_stopped_service(self) -> None:
        def port_open(port: int) -> bool:
            return port == 5173

        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "load_state", return_value={}),
            patch.object(cli, "audit_env", return_value=None),
            patch.object(cli, "is_port_open", side_effect=port_open),
            patch.object(cli, "launch_services", return_value="wt") as mock_launch,
            patch.object(cli, "open_editor") as mock_editor,
            patch.object(cli, "open_browser") as mock_browser,
        ):
            rc = cli.main(["demo", "--only-down"])

        self.assertEqual(rc, 0)
        self.assertEqual([s.name for s in mock_launch.call_args.args[1]], ["api"])
        mock_editor.assert_not_called()
        mock_browser.assert_not_called()

    def test_start_only_down_noop_when_all_up(self) -> None:
        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "load_state", return_value={}),
            patch.object(cli, "is_port_open", return_value=True),
            patch.object(cli, "launch_services") as mock_launch,
        ):
            rc = cli.main(["demo", "--only-down"])

        self.assertEqual(rc, 0)
        mock_launch.assert_not_called()

    def test_start_single_service_skips_editor_and_browser(self) -> None:
        with (
            patch.object(cli, "load_projects", return_value={"demo": self.proj}),
            patch.object(cli, "audit_env", return_value=None),
            patch.object(cli, "is_port_open", return_value=False),
            patch.object(cli, "launch_services", return_value="wt") as mock_launch,
            patch.object(cli, "open_editor") as mock_editor,
            patch.object(cli, "open_browser") as mock_browser,
        ):
            rc = cli.main(["demo", "--service", "web"])

        self.assertEqual(rc, 0)
        self.assertEqual([s.name for s in mock_launch.call_args.args[1]], ["web"])
        mock_editor.assert_not_called()
        mock_browser.assert_not_called()

    def test_kill_single_service(self) -> None:
        state = _make_state()
        with (
            patch.object(cli, "load_state", return_value=state),
            patch.object(cli, "is_pid_matching", return_value=True),
            patch.object(cli, "kill_process_tree", return_value=True) as mock_kill,
            patch.object(cli, "remove_process") as mock_rm,
        ):
            rc = cli.main(["kill", "demo", "api"])

        self.assertEqual(rc, 0)
        mock_kill.assert_called_once_with(111)
        mock_rm.assert_called_once_with("demo", "api", only_if_pid=111)


if __name__ == "__main__":
    unittest.main()
