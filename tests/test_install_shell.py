"""Exercise the executable shell wrapper with isolated identity/hostname/installer tools."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallShellTests(unittest.TestCase):
    """No test invokes sudo, deploys services, or runs the production installer."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="install shell ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.checkout = self.root / "checkout with spaces"
        (self.checkout / "scripts").mkdir(parents=True)
        shutil.copy2(ROOT / "install.sh", self.checkout / "install.sh")
        shutil.copy2(ROOT / "scripts/install_prompts.py", self.checkout / "scripts/install_prompts.py")
        # The stub records exec arguments instead of executing any installer code.
        (self.checkout / "install.py").write_text("# fixture only\n")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.record = self.root / "invocation.json"
        scripts = {
            "id": '#!/bin/sh\nprintf "%s\\n" "$WRAPPER_TEST_UID"\n',
            "hostname": '#!/bin/sh\nprintf "%s\\n" "$WRAPPER_TEST_HOST"\nexit "$WRAPPER_TEST_HOST_EXIT"\n',
            "python3": f'''#!{sys.executable}
import json
import os
from pathlib import Path
import sys
if Path(sys.argv[1]).name == "install_prompts.py":
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
Path(os.environ["WRAPPER_TEST_RECORD"]).write_text(json.dumps(sys.argv[1:]))
raise SystemExit(int(os.environ["WRAPPER_TEST_INSTALL_EXIT"]))
''',
        }
        for name, text in scripts.items():
            path = self.bin / name
            path.write_text(text)
            path.chmod(0o755)
        self.environment = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                            "WRAPPER_TEST_UID": "0", "WRAPPER_TEST_HOST": "unknown",
                            "WRAPPER_TEST_HOST_EXIT": "0", "WRAPPER_TEST_RECORD": str(self.record),
                            "WRAPPER_TEST_INSTALL_EXIT": "0"}

    def run_wrapper(self, host="unknown", answer="", *arguments):
        self.environment["WRAPPER_TEST_HOST"] = host
        self.record.unlink(missing_ok=True)
        return subprocess.run([str(self.checkout / "install.sh"), *arguments],
                              input=answer, capture_output=True, text=True,
                              cwd=self.root, env=self.environment, timeout=10)

    def assert_role(self, role, *arguments):
        self.assertEqual(json.loads(self.record.read_text()),
                         [str(self.checkout / "install.py"), role, *arguments])

    def test_executable_mode_and_shell_syntax(self):
        self.assertEqual((ROOT / "install.sh").stat().st_mode & 0o777, 0o755)
        subprocess.run(["sh", "-n", str(ROOT / "install.sh")], check=True)

    def test_all_six_exact_hostname_aliases_and_case_normalization(self):
        for role, aliases in {"omv": ("filer", "omv", "openmediavault"),
                              "media": ("mediamanager", "media-manager", "media")}.items():
            for alias in aliases:
                for host in (alias, alias.upper()):
                    with self.subTest(host=host):
                        result = self.run_wrapper(host)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assert_role(role)
                        self.assertNotIn("Select 1 or 2", result.stderr)

    def test_unknown_host_prompts_for_both_numbered_choices(self):
        for choice, role in (("1", "media"), ("2", "omv")):
            with self.subTest(choice=choice):
                result = self.run_wrapper("custom-server", choice + "\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_role(role)
                self.assertIn("1. media\n2. omv", result.stderr)
                self.assertIn("There is no default", result.stderr)

    def test_invalid_blank_and_shell_input_cannot_choose_a_role(self):
        result = self.run_wrapper("filer-other", "\n3\n$(touch injected)\nomv\n2\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("Invalid selection"), 4)
        self.assert_role("omv")
        self.assertFalse((self.root / "injected").exists())

    def test_eof_cancels_without_starting_installer(self):
        result = self.run_wrapper("media.example.invalid", "")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cancelled", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.record.exists())

    def test_nonroot_exits_with_sudo_guidance_before_prompt_or_install(self):
        self.environment["WRAPPER_TEST_UID"] = "1000"
        for host in ("filer", "media", "unknown"):
            with self.subTest(host=host):
                result = self.run_wrapper(host, "1\n")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("sudo ./install.sh", result.stderr)
                self.assertNotIn("Select 1 or 2", result.stderr)
                self.assertFalse(self.record.exists())

    def test_failed_hostname_lookup_ignores_even_matching_partial_output(self):
        self.environment["WRAPPER_TEST_HOST_EXIT"] = "1"
        result = self.run_wrapper("filer", "1\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_role("media")
        self.assertIn("not recognized", result.stderr)

    def test_flags_are_quoted_and_installer_exit_status_is_preserved(self):
        self.environment["WRAPPER_TEST_INSTALL_EXIT"] = "23"
        result = self.run_wrapper("media", "", "--no-update", "literal $(touch injected)")
        self.assertEqual(result.returncode, 23)
        self.assert_role("media", "--no-update", "literal $(touch injected)")
        self.assertFalse((self.root / "injected").exists())

    def test_missing_python_installer_fails_before_hostname_prompt(self):
        (self.checkout / "install.py").unlink()
        result = self.run_wrapper("unknown", "1\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("install.py is missing", result.stderr)
        self.assertFalse(self.record.exists())

    def test_failed_uid_lookup_refuses_even_if_it_prints_zero(self):
        (self.bin / "id").write_text('#!/bin/sh\nprintf "0\\n"\nexit 1\n')
        result = self.run_wrapper("media")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sudo ./install.sh", result.stderr)
        self.assertFalse(self.record.exists())

    def test_missing_python_prints_dependency_guidance_without_installing(self):
        (self.bin / "python3").unlink()
        (self.bin / "dirname").symlink_to(shutil.which("dirname"))
        self.environment["PATH"] = str(self.bin)
        result = self.run_wrapper("media")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Python 3 is required", result.stderr)
        self.assertFalse(self.record.exists())
