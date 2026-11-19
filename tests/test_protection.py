import unittest

from platform.change_policy import is_check_path, path_matches, protected_from_command
from platform.redact import redact


class SourceProtectionTests(unittest.TestCase):
    def test_startup_script_and_module_paths_are_protected(self) -> None:
        self.assertIn("service.py", protected_from_command(["python", "service.py"]))
        self.assertIn("service.py", protected_from_command(["python", "-m", "service"]))
        self.assertIn("api/server/**", protected_from_command(["python", "-m", "api.server"]))

    def test_tests_and_build_configuration_remain_protected(self) -> None:
        for path in ("tests/test_service.py", "PriceTests.cs", "package.json", ".github/workflows/check.yml"):
            with self.subTest(path=path):
                self.assertTrue(is_check_path(path))
        self.assertFalse(is_check_path("service.py"))

    def test_protected_path_patterns_and_directories(self) -> None:
        self.assertTrue(path_matches("config/settings.json", {"config"}))
        self.assertTrue(path_matches("src/ready_http.py", {"src/ready_*.py"}))
        self.assertFalse(path_matches("src/service.py", {"config/**"}))

    def test_configured_secrets_are_redacted(self) -> None:
        self.assertEqual(redact("token synthetic-secret appears", ["synthetic-secret"]), "token [redacted] appears")


if __name__ == "__main__":
    unittest.main()