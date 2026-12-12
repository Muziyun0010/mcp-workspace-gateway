from pathlib import Path
from types import SimpleNamespace
import os
import json
import tempfile
import subprocess
import unittest
from unittest import mock

import coding_tools_mcp.server as server
import command_policy as policy
import oauth_persistence
import windows_runtime


class ExecWorkdirNormalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parent.parent

    def test_workspace_root_absolute_path_becomes_dot(self) -> None:
        self.assertEqual(policy._normalize_exec_workdir(self.root, str(self.root)), ".")

    def test_workspace_child_absolute_path_becomes_relative(self) -> None:
        child = Path(__file__).resolve().parent
        expected = child.relative_to(self.root).as_posix()
        self.assertEqual(policy._normalize_exec_workdir(self.root, str(child)), expected)

    def test_relative_path_is_left_unchanged(self) -> None:
        self.assertEqual(policy._normalize_exec_workdir(self.root, "coding-tools-mcp-persistent"), "coding-tools-mcp-persistent")

    def test_absolute_path_outside_workspace_is_left_for_upstream_to_reject(self) -> None:
        outside = self.root.parent
        self.assertEqual(policy._normalize_exec_workdir(self.root, str(outside)), str(outside))

    def test_profile_routes_are_scoped_and_not_probed(self) -> None:
        from executor_config import load_config
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile.json"
            rows = [
                {"name": "Project", "path": str(root / "offline"), "access": "read_write"},
                {"name": "Assets", "path": str(root / "assets"), "access": "read_only"},
                {"name": "FindAssets", "path": str(root / "assets"), "access": "discovery"},
            ]
            profile.write_text(json.dumps({"workspaces": rows}), encoding="utf-8")
            config = load_config(profile)
            self.assertFalse(config.workbench_compat)
            self.assertEqual(config.workspaces["read_write"], {"Project": root / "offline"})
            self.assertEqual(config.workspaces["read_only"], {"Assets": root / "assets"})
            self.assertEqual(config.workspaces["discovery"], {"FindAssets": root / "assets"})
            with mock.patch.object(policy, "NAMED_WORKSPACE_ROOTS", config.workspaces["read_write"]):
                self.assertEqual(policy._approval_workdir("Project"), str((root / "offline").resolve(strict=False)))
            rows.append({"name": "project", "path": str(root), "access": "read_only"})
            profile.write_text(json.dumps({"workspaces": rows}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(profile)

    def test_exec_policy_normalizes_workdir_and_cwd_before_upstream_validation(self) -> None:
        original_exec_command = server.Runtime.exec_command
        marker_name = "_persistent_exec_policy_installed"
        had_marker = hasattr(server.Runtime, marker_name)
        old_marker = getattr(server.Runtime, marker_name, None)

        def capture_args(_runtime, args):
            return dict(args)

        try:
            server.Runtime.exec_command = capture_args
            if hasattr(server.Runtime, marker_name):
                delattr(server.Runtime, marker_name)
            policy._install_exec_policy()
            runtime = SimpleNamespace(workspace=SimpleNamespace(root=self.root), permission_mode='trusted')
            result = server.Runtime.exec_command(
                runtime,
                {"cmd": "cd", "workdir": str(self.root), "cwd": str(self.root)},
            )
            self.assertEqual(result["workdir"], ".")
            self.assertEqual(result["cwd"], ".")
        finally:
            server.Runtime.exec_command = original_exec_command
            if had_marker:
                setattr(server.Runtime, marker_name, old_marker)
            elif hasattr(server.Runtime, marker_name):
                delattr(server.Runtime, marker_name)

    def test_approval_uses_routed_relative_path_without_second_prefix_lookup(self) -> None:
        root = self.root / "project"
        routes = {"Project": root, "Software": self.root / "software"}
        request = {"cmd": "pip install sample", "workdir": "Project/Software"}
        routed = dict(request, workdir="Software")
        with mock.patch.object(policy, "NAMED_WORKSPACE_ROOTS", routes):
            self.assertEqual(
                policy._download_install_fingerprint(request),
                policy._download_install_fingerprint(routed, runtime_root=root),
            )
        self.assertEqual(policy._approval_workdir("local", request_root=root),
                         str((root / "local").resolve(strict=False)))


class NoninteractiveUninstallTests(unittest.TestCase):
    def test_plain_named_package_removal(self):
        for cmd in ('pip uninstall opencv-python scenedetect', 'python -m pip uninstall sample',
                    r'"C:\Program Files\Python313\python.exe" -m pip uninstall sample',
                    'py -3.13 -m pip uninstall sample'):
            self.assertEqual(policy._normalize_noninteractive_uninstall(cmd, {}, 'trusted'), cmd + ' --yes')

    def test_no_rewrite_for_other_or_interactive_operations(self):
        for cmd in ('pip install sample', 'pip uninstall --help', 'pip uninstall -y sample',
                    'pip uninstall -r requirements.txt', 'pip uninstall sample & echo done',
                    'pip uninstall sample\npip install other'):
            self.assertEqual(policy._normalize_noninteractive_uninstall(cmd, {}, 'trusted'), cmd)
        cmd = 'pip uninstall sample'
        for args, mode in (({'stdin': 'n\n'}, 'trusted'), ({'tty': True}, 'trusted'), ({}, 'safe')):
            self.assertEqual(policy._normalize_noninteractive_uninstall(cmd, args, mode), cmd)


class ModelDownloadRecognitionTests(unittest.TestCase):
    def test_download_entry_points(self):
        for cmd in (
            'hf download sample/model',
            'huggingface-cli download sample/model',
            'modelscope download --model sample/model',
            'ollama pull sample',
            'git lfs pull',
            "python -c \"from huggingface_hub import snapshot_download; snapshot_download('sample/model')\"",
            "python -c \"from huggingface_hub import hf_hub_download; hf_hub_download('sample/model', 'weights')\"",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(policy._download_install_operation(cmd))

    def test_non_download_operations(self):
        for cmd in ('hf --help', 'ollama list', 'pip uninstall sample', 'git status'):
            self.assertIsNone(policy._download_install_operation(cmd))

    def test_literal_queries_do_not_require_download_approval(self):
        for cmd in ('curl -I https://example.org/',
                    'curl.exe -fsSL --max-time 5 "https://example.org/?a=1&b=2"',
                    'curl --request GET https://example.org/'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(policy._download_install_operation(cmd))
                self.assertIn(' --disable ', policy._literal_curl_query(cmd))
        for cmd in ('curl --version', 'aria2c --help', 'npx --version',
                    'npx --no-install typescript --version'):
            self.assertIsNone(policy._download_install_operation(cmd))

    def test_actual_downloads_and_compound_commands_remain_guarded(self):
        for cmd in ('curl -o file.zip https://example.org/file.zip',
                    'curl -O https://example.org/file.zip',
                    'curl --config custom.conf https://example.org/',
                    'curl -s https://example.org/ > file.zip',
                    'curl -s https://example.org/ | cmd',
                    'curl -I https://example.org/ & pip install sample',
                    'curl -I "https://example.org/%PATH%"',
                    'curl -X POST https://example.org/',
                    'npx sample', 'npx --no-install sample --yes',
                    'pip install sample', 'git clone https://example.org/repo'):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(policy._download_install_operation(cmd))


@unittest.skipUnless(os.name == "nt", "Windows-specific completion guard")
class WindowsCompletionTests(unittest.TestCase):
    def test_natural_exit_and_actual_timeout_are_distinct(self):
        import signal
        marker = "_persistent_command_completion_guard_installed"
        original_make = server.Runtime._make_command
        original_snapshot = server.CommandRun.snapshot_since_cursor
        original_terminate = server.terminate_process_group
        had_marker = hasattr(server.Runtime, marker)
        old_marker = getattr(server.Runtime, marker, None)
        try:
            if had_marker:
                delattr(server.Runtime, marker)
            server.Runtime._make_command = lambda _self, process, **kwargs: server.CommandRun("test", process, **kwargs)
            with mock.patch.object(server, "terminate_process_group") as terminate:
                windows_runtime.install_completion_guard()
                process = SimpleNamespace(poll=lambda: 0)
                command = server.Runtime._make_command(None, process)
                command.timed_out = True
                server.terminate_process_group(process, signal.SIGTERM)
                terminate.assert_not_called()
                result = command.snapshot_since_cursor(1024)
                self.assertFalse(result["timed_out"])
                self.assertEqual(result["status"], "exited")
                self.assertEqual(result["exit_code"], 0)

                process = SimpleNamespace(code=None)
                process.poll = lambda: process.code
                command = server.Runtime._make_command(None, process)
                command.timed_out = True
                self.assertEqual(command.snapshot_since_cursor(1024)["status"], "running")
                server.terminate_process_group(process, signal.SIGTERM)
                terminate.assert_called_once()
                process.code = 1
                result = command.snapshot_since_cursor(1024)
                self.assertTrue(result["timed_out"])
                self.assertEqual(result["status"], "timeout")
        finally:
            server.Runtime._make_command = original_make
            server.CommandRun.snapshot_since_cursor = original_snapshot
            server.terminate_process_group = original_terminate
            if had_marker:
                setattr(server.Runtime, marker, old_marker)
            elif hasattr(server.Runtime, marker):
                delattr(server.Runtime, marker)


class WindowsExecWindowTests(unittest.TestCase):
    def test_exec_process_group_flags_include_create_no_window(self) -> None:
        original = server.process_group_popen_kwargs
        marker_name = "_persistent_no_window_exec_installed"
        had_marker = hasattr(server, marker_name)
        old_marker = getattr(server, marker_name, None)

        try:
            server.process_group_popen_kwargs = lambda: {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
            if hasattr(server, marker_name):
                delattr(server, marker_name)
            windows_runtime.install_no_window_exec()
            flags = int(server.process_group_popen_kwargs().get("creationflags", 0))
            self.assertTrue(flags & int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)))
        finally:
            server.process_group_popen_kwargs = original
            if had_marker:
                setattr(server, marker_name, old_marker)
            elif hasattr(server, marker_name):
                delattr(server, marker_name)


class OAuthEnvironmentTests(unittest.TestCase):
    def test_persistent_launcher_defaults_auth_mode_to_oauth(self) -> None:
        name = "CODING_TOOLS_MCP_AUTH_MODE"
        original = os.environ.pop(name, None)
        try:
            oauth_persistence._configure_default_auth_mode()
            self.assertEqual(os.environ.get(name), "oauth")
        finally:
            if original is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = original

    def test_persistent_launcher_preserves_explicit_auth_mode(self) -> None:
        name = "CODING_TOOLS_MCP_AUTH_MODE"
        original = os.environ.get(name)
        os.environ[name] = "noauth"
        try:
            oauth_persistence._configure_default_auth_mode()
            self.assertEqual(os.environ.get(name), "noauth")
        finally:
            if original is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = original


if __name__ == "__main__":
    unittest.main()
