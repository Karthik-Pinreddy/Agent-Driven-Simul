import unittest

from platform.config_overlay import apply_overlays, locate_configuration_file, overlay_format, render_overlay
from platform.errors import RunnerError


class ConfigOverlayTests(unittest.TestCase):
    def test_json_values_nest_on_colon_and_keep_existing_types(self) -> None:
        existing = b'{"ConnectionStrings": {"Main": "x"}, "Retries": 3, "Debug": false, "Flat:Key": "a"}'
        rendered = render_overlay("appsettings.json", existing, "ConnectionStrings:Main", "Server=db;")
        rendered = render_overlay("appsettings.json", rendered, "Retries", "5")
        rendered = render_overlay("appsettings.json", rendered, "Debug", "true")
        rendered = render_overlay("appsettings.json", rendered, "Flat:Key", "b")
        rendered = render_overlay("appsettings.json", rendered, "New__Nested", "v")
        import json
        document = json.loads(rendered)
        self.assertEqual(document["ConnectionStrings"]["Main"], "Server=db;")
        self.assertEqual(document["Retries"], 5)
        self.assertIs(document["Debug"], True)
        self.assertEqual(document["Flat:Key"], "b", "an existing literal key with a colon is kept as one key")
        self.assertEqual(document["New"]["Nested"], "v")
        self.assertEqual(json.loads(render_overlay("empty.json", b"", "a", "1")), {"a": "1"})
        with self.assertRaises(RunnerError):
            render_overlay("list.json", b"[]", "a", "1")
        with self.assertRaises(RunnerError):
            render_overlay("bad.json", b"{not json", "a", "1")

    def test_properties_and_dotenv_replace_in_place_or_append(self) -> None:
        existing = b"# comment\nexport DB_URL=old\nOTHER: 1\n"
        rendered = render_overlay(".env", existing, "DB_URL", "postgres://db/x")
        self.assertEqual(rendered, b"# comment\nexport DB_URL=postgres://db/x\nOTHER: 1\n")
        rendered = render_overlay("app.properties", rendered, "NEW_KEY", "multi\nline")
        self.assertTrue(rendered.endswith(b"NEW_KEY=multi\\nline\n"))
        self.assertEqual(overlay_format("config/.env.local"), "properties")
        self.assertEqual(overlay_format("settings.ini"), "properties")

    def test_yaml_supports_top_level_keys_only(self) -> None:
        rendered = render_overlay("config.yml", b"port: 1\nname: app\n", "port", "8080")
        self.assertEqual(rendered, b'port: "8080"\nname: app\n')
        self.assertEqual(render_overlay("config.yaml", b"", "key", "v"), b'key: "v"\n')
        with self.assertRaises(RunnerError):
            render_overlay("application.yml", b"", "spring.datasource.url", "x")

    def test_unknown_formats_are_rejected_not_guessed(self) -> None:
        self.assertIsNone(overlay_format("settings.toml"))
        with self.assertRaises(RunnerError):
            apply_overlays(b"", "settings.toml", [("a", "b")])

    def test_locate_prefers_the_component_directory_and_supported_formats(self) -> None:
        class Evidence:
            def summary(self, repository, roots):
                return [{"kind": "configuration", "path": "svc/appsettings.json", "line": 3, "variable": "Api:Key"},
                        {"kind": "configuration", "path": "appsettings.json", "line": 3, "variable": "Api:Key"},
                        {"kind": "configuration", "path": "svc/settings.toml", "line": 1, "variable": "Other"},
                        {"kind": "environment", "path": "svc/main.py", "line": 1, "variable": "Api:Key"}]

        component = {"directory": "svc", "evidence": [{"path": "svc/Program.cs", "line": 1}], "entrypoints": []}
        self.assertEqual(locate_configuration_file(Evidence(), "a" * 32, component, "Api:Key"), "svc/appsettings.json")
        self.assertIsNone(locate_configuration_file(Evidence(), "a" * 32, component, "Other"))
        self.assertIsNone(locate_configuration_file(Evidence(), "a" * 32, component, "Missing"))


if __name__ == "__main__":
    unittest.main()
