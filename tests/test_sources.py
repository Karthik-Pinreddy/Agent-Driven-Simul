import io
import json
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from platform import ROOT
from platform.errors import RunnerError
from platform.sources import ProjectStore, SourceStore, read_repository, read_zip


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            entry = zipfile.ZipInfo()
            entry.filename = name
            archive.writestr(entry, content)
    return buffer.getvalue()


class SourceTests(unittest.TestCase):
    def test_operation_start_survives_progress_updates_and_resets_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = SourceStore(root / "sources", root / "state.sqlite3")
            source = sources.create("alice", {"app.py": b"print('ok')\n"}, {"kind": "zip"})
            projects = ProjectStore(sources)
            project = projects.create("alice", "Project", [source["source_id"]])
            with patch("platform.sources.time.time", return_value=100):
                project = projects.update(project["project_id"], "alice", project["revision"], {"state": "analyzing"})
            self.assertEqual(project["operation_started_at"], 100)
            with patch("platform.sources.time.time", return_value=120):
                project = projects.update(project["project_id"], "alice", project["revision"], {"progress": "Working"})
            self.assertEqual(project["operation_started_at"], 100)
            self.assertEqual(projects.get(project["project_id"], "alice")["operation_started_at"], 100)
            project = projects.update(project["project_id"], "alice", project["revision"], {"state": "analysis_failed"})
            self.assertNotIn("operation_started_at", project)
            with patch("platform.sources.time.time", return_value=200):
                project = projects.update(project["project_id"], "alice", project["revision"], {"state": "analyzing"})
            self.assertEqual(project["operation_started_at"], 200)
            with patch("platform.sources.time.time", return_value=300):
                project = projects.update(project["project_id"], "alice", project["revision"], {"state": "planning"})
            self.assertEqual(project["operation_started_at"], 300)

    def test_zip_wrapper_is_removed_and_secrets_are_excluded(self) -> None:
        result = read_zip(zip_bytes({"repo-main/app.py": b"app", "repo-main/.env": b"secret",
                                     "repo-main/.git/config": b"secret", "repo-main/node_modules/file.js": b"generated"}))
        self.assertEqual(result, {"app.py": b"app"})

    def test_unsafe_zip_paths_are_rejected_before_writing_anything(self) -> None:
        for name in ("../outside.py", "/root.py", "C:/file.py", "a\\b.py", "x/../y.py", "CON", "dir/file."):
            with self.subTest(name=name), self.assertRaises(RunnerError):
                read_zip(zip_bytes({name: b"bad"}))

    def test_links_case_collisions_and_invalid_archives_are_rejected(self) -> None:
        entry = zipfile.ZipInfo("link")
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(entry, "../secret")
        for content in (buffer.getvalue(), zip_bytes({"App.py": b"a", "app.py": b"b"}), b"not a zip"):
            with self.subTest(content_size=len(content)), self.assertRaises(RunnerError):
                read_zip(content)

    def test_lfs_pointer_requires_explicit_supported_source_and_large_files_are_accepted(self) -> None:
        with self.assertRaises(RunnerError):
            read_zip(zip_bytes({"large": b"version https://git-lfs.github.com/spec/v1\noid abc"}))
        large = b"x" * (9 * 1024 * 1024)
        self.assertEqual(read_zip(zip_bytes({"large": large, "app.py": b"pass"}))["large"], large)

    def test_snapshots_are_owned_hash_verified_and_include_reviewable_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SourceStore(root / "sources", root / "state.sqlite3")
            files = {path.name: path.read_bytes() for path in (ROOT / "examples" / "manual_web").iterdir() if path.is_file()}
            created = store.create("alice", files, {"kind": "zip"})
            source, metadata = store.get(created["source_id"], "alice")
            self.assertEqual(metadata["profile"]["schema_version"], 3)
            with self.assertRaises(RunnerError):
                store.get(created["source_id"], "bob")
            (source / "app.py").write_text("changed")
            with self.assertRaises(RunnerError):
                store.get(created["source_id"], "alice")
            with self.assertRaises(RunnerError):
                store.get("../escape", "alice")

    def test_git_host_url_and_ref_are_restricted(self) -> None:
        with patch("platform.sources.subprocess.run") as run:
            for url, revision in (("http://github.com/x/y", "main"), ("https://u:secret@github.com/x/y", "main"),
                                  ("https://unknown.example/x/y", "main"), ("https://github.com/x/y", "--help"),
                                  ("file:///tmp/repo", "main"), ("https://github.com/x/y?token=secret", "main")):
                with self.subTest(url=url, ref=revision), self.assertRaises(RunnerError):
                    read_repository(url, revision)
            run.assert_not_called()

    def test_generic_https_git_flow_fetches_and_archives_without_checkout_push_or_credentials_in_arguments(self) -> None:
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w") as archive:
            member = tarfile.TarInfo("app.py")
            member.size = 3
            archive.addfile(member, io.BytesIO(b"app"))
        calls = []

        def git(command, **kwargs):
            calls.append((command, kwargs))
            if "archive" in command:
                kwargs["stdout"].write(tar.getvalue())
            output = b"a" * 40 + b"\n" if "rev-parse" in command else b""
            return SimpleNamespace(stdout=output)

        token = "read-only-secret-token"
        with patch("platform.sources.subprocess.run", side_effect=git):
            files, provenance = read_repository("https://git.example/team/repo.git", "release/main",
                                               allowed_hosts=("git.example",), username="reader", token=token)
        self.assertEqual(files, {"app.py": b"app"})
        self.assertEqual(provenance["commit"], "a" * 40)
        self.assertNotIn(token, json.dumps(provenance))
        for command, options in calls:
            self.assertNotIn(token, " ".join(command))
            self.assertNotIn("checkout", command)
            self.assertNotIn("push", command)
            self.assertEqual(options["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertIn("Authorization: Basic", options["env"]["GIT_CONFIG_VALUE_0"])

    def test_git_failures_do_not_expose_tokens(self) -> None:
        token = "sensitive-private-token"
        with patch("platform.sources.subprocess.run", side_effect=OSError(token)), self.assertRaises(RunnerError) as failure:
            read_repository("https://github.com/team/private", "main", username="reader", token=token)
        self.assertNotIn(token, str(failure.exception))


if __name__ == "__main__":
    unittest.main()
