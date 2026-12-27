"""Release assembly must publish exactly the assets tested by CI."""

import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile

from scripts import release
from scripts.package import check_executable


class PackageTests(unittest.TestCase):
    def test_only_production_session_verifier_can_ship(self):
        # Give both variants the same accepted architecture and release name.
        header = b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00"
        production = b"RIFT_TEST_SESSION_URL requires the session-test build"
        fixture = b"A local test server will verify logins"
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "rift"
            binary.write_bytes(header + production)
            check_executable(binary, "linux-x86_64", "rift")
            for content in (fixture, production + fixture):
                binary.write_bytes(header + content)
                with self.assertRaisesRegex(ValueError, "session-test build"):
                    check_executable(binary, "linux-x86_64", "rift")
            binary.write_bytes(header)
            with self.assertRaisesRegex(ValueError, "missing production session verifier"):
                check_executable(binary, "linux-x86_64", "rift")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        for target in (*release.TARGETS, "source"):
            label = f"rift-{release.VERSION}-{target}"
            if target.startswith("windows"):
                file = self.directory / (label + ".zip")
                with zipfile.ZipFile(file, "w") as archive:
                    archive.writestr(label + "/rift.exe", target.encode())
            else:
                file = self.directory / (label + ".tar.gz")
                with tarfile.open(file, "w:gz") as package:
                    member = tarfile.TarInfo(label + "/rift")
                    member.size = len(target)
                    package.addfile(member, io.BytesIO(target.encode()))
            (self.directory / (file.name + ".sha256")).write_text(self.line(file))
        self.java = self.directory / "java.sha256"
        with self.java.open("w") as stream:
            for name in ("RiftPerms-{}.jar", "rift-client-{}-all.jar", "rift-maven-{}.zip"):
                file = self.directory / name.format(release.VERSION)
                file.write_bytes(name.encode())
                stream.write(self.line(file))

    @staticmethod
    def line(path):
        return f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"

    def test_extract_exact_proxies_and_preserve_manifests(self):
        release.assemble(self.directory)
        manifest = (self.directory / "SHA256SUMS").read_text()
        self.assertEqual(len(manifest.splitlines()), len(release.TARGETS) * 2 + 4)
        for target in release.TARGETS:
            path = self.directory / (f"rift-{release.VERSION}-{target}" +
                                     (".exe" if target.startswith("windows") else ""))
            self.assertEqual(path.read_bytes(), target.encode())
            self.assertIn(self.line(path), manifest)
        self.assertTrue(all(line in manifest for line in self.java.read_text().splitlines()))
        release.assemble(self.directory)
        self.assertEqual(manifest, (self.directory / "SHA256SUMS").read_text())

    def test_incomplete_duplicate_and_unexpected_files(self):
        lines = self.java.read_text().splitlines(keepends=True)
        for entries in (lines[1:], [*lines, lines[0]], [*lines, "0" * 64 + "  ../outside\n"]):
            self.java.write_text("".join(entries))
            with self.assertRaises(ValueError):
                release.assemble(self.directory)
        self.assertFalse((self.directory / "SHA256SUMS").exists())

    def test_reject_modified_assets_and_missing_platform(self):
        next(self.directory.glob("*.jar")).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            release.assemble(self.directory)
        next(self.directory.glob("*.tar.gz.sha256")).unlink()
        with self.assertRaisesRegex(ValueError, "missing checksums"):
            release.assemble(self.directory)
