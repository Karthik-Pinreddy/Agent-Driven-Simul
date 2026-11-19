import io
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from platform.errors import RunnerError
from platform.intake import git_snapshot, load_source, source_digest, zip_snapshot
from platform.profile import ProfileError
from platform.repository import repository_archive, validate_repository


class SourceIntakeTests(unittest.TestCase):
    def test_zip_and_folder_produce_the_same_filtered_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            (folder / "service.py").write_bytes(b"print('manual environment')")
            (folder / ".env").write_text("SECRET=not-for-container", encoding="utf-8")
            archive = root / "project.zip"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("project/service.py", (folder / "service.py").read_bytes())
                zipped.writestr("project/.env", "SECRET=not-for-container")
            local = load_source(folder)
            compressed = load_source(archive)
            self.assertEqual(local.files, compressed.files)
            self.assertEqual(local.digest, compressed.digest)
            self.assertEqual(compressed.origin["removed_wrapper"], "project/")
            self.assertEqual(sorted(folder.iterdir()), sorted([folder / "service.py", folder / ".env"]))

    def test_zip_rejects_traversal_links_duplicates_and_special_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "source.zip"
            for name in ("../escape.py", "/absolute.py", "C:/outside.py", "folder\\escape.py", "folder/NUL", "folder/file. ", "null\0hidden", "folder/file?.py"):
                with self.subTest(name=name):
                    with zipfile.ZipFile(archive, "w") as zipped:
                        entry = zipfile.ZipInfo("placeholder")
                        entry.filename = name
                        zipped.writestr(entry, "content")
                    with self.assertRaises(ProfileError):
                        zip_snapshot(archive)
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr(link, "../outside")
            with self.assertRaises(ProfileError):
                zip_snapshot(archive)
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("File.py", "one")
                zipped.writestr("file.py", "two")
            with self.assertRaises(ProfileError):
                zip_snapshot(archive)

    def test_zip_rejects_expansion_and_file_directory_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "source.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
                zipped.writestr("expansion.txt", b"x" * 100000)
            with self.assertRaises(ProfileError):
                zip_snapshot(archive)
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("folder", "file")
                zipped.writestr("folder/file.txt", "child")
            with self.assertRaises(ProfileError):
                zip_snapshot(archive)

    def test_repository_urls_never_accept_embedded_https_credentials(self) -> None:
        self.assertEqual(validate_repository("git@example.org:team/project.git"), "ssh://git@example.org/team/project.git")
        self.assertEqual(validate_repository("https://example.org/team/project.git", "main"), "https://example.org/team/project.git")
        for url in ("https://token@example.org/repo", "https://user:password@example.org/repo", "file:///repo", "ext::bad", "https://example.org/repo?token=secret"):
            with self.subTest(url=url), self.assertRaises(RunnerError):
                validate_repository(url)
        with self.assertRaises(RunnerError):
            validate_repository("https://example.org/repo", "--upload-pack=bad")

    def test_repository_fetch_is_read_only_without_checkout_or_inline_credentials(self) -> None:
        commit = "a" * 40
        with patch("platform.repository._git", side_effect=[b"", b"", (commit + "\n").encode(), b"archive"]) as git:
            archive, origin = repository_archive("https://example.org/team/project.git", "main")
        self.assertEqual(archive, b"archive")
        self.assertEqual(origin["commit"], commit)
        commands = [call.args[1] for call in git.call_args_list]
        self.assertEqual([command[0] for command in commands], ["init", "fetch", "rev-parse", "archive"])
        self.assertIn("--no-recurse-submodules", commands[1])
        self.assertNotIn("checkout", str(commands))

    def test_git_archive_is_parsed_without_extracting_links(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            entry = tarfile.TarInfo("api/service.py")
            entry.size = 4
            archive.addfile(entry, io.BytesIO(b"code"))
        with patch("platform.intake.repository_archive", return_value=(buffer.getvalue(), {"commit": "a" * 40})):
            snapshot = git_snapshot("https://example.org/project.git")
        self.assertEqual(snapshot.files, {"api/service.py": b"code"})
        self.assertEqual(snapshot.digest, source_digest(snapshot.files))
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            entry = tarfile.TarInfo("linked.py")
            entry.type = tarfile.SYMTYPE
            entry.linkname = "../outside"
            archive.addfile(entry)
        with patch("platform.intake.repository_archive", return_value=(buffer.getvalue(), {})), self.assertRaises(ProfileError):
            git_snapshot("https://example.org/project.git")


if __name__ == "__main__":
    unittest.main()