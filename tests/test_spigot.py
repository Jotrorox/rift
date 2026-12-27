"""Reproducible, offline tests for the optional BuildTools server fixtures."""

import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import minecraft


class Spigot(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.root = Path(cache.name)
        self.enterContext(patch.object(minecraft, "CACHE", self.root))
        self.tool = b"test BuildTools"
        self.name = "spigot-1.21.11"
        self.fixture = dict(minecraft.SERVERS[self.name], buildtools_sha256=hashlib.sha256(self.tool).hexdigest())
        self.enterContext(patch.dict(minecraft.SERVERS, {self.name: self.fixture}))
        self.enterContext(patch.object(minecraft, "java_binary", return_value="java"))
        self.open = self.enterContext(patch.object(minecraft.urllib.request, "urlopen"))
        self.run_tool = self.enterContext(patch.object(minecraft.subprocess, "run"))

    def test_catalog(self):
        fixtures = {name: row for name, row in minecraft.SERVERS.items() if name.startswith("spigot-")}
        self.assertEqual({name: row["protocol"] for name, row in fixtures.items()}, {
            "spigot-1.12.2": 340, "spigot-1.16.5": 754, "spigot-1.20.4": 765,
            "spigot-1.21.11": 774, "spigot-26.3": 777,
        })
        for name, row in fixtures.items():
            self.assertEqual(row["filename"], name + ".jar")
            self.assertEqual(row["build"], "buildtools")
            self.assertRegex(row["buildtools_sha256"], "^[a-f0-9]{64}$")
            self.assertIn(row["protocol"], minecraft.PROTOCOLS)

    def test_download_build_and_reuse(self):
        def run(args, **kw):
            self.assertEqual(args[args.index("--rev") + 1], "1.21.11")
            self.assertEqual(Path(args[args.index("-jar") + 1]).read_bytes(), self.tool)
            self.assertEqual(args[-2:], ["--compile", "spigot"])
            output = Path(args[args.index("--output-dir") + 1])
            self.assertTrue(output.is_relative_to(kw["cwd"]))
            (output / self.fixture["filename"]).write_bytes(b"fixture jar")
            return subprocess.CompletedProcess(args, 0)
        self.open.side_effect = [io.BytesIO(self.tool), io.BytesIO(b'{"refs":{"BuildData":"version"}}')]
        self.run_tool.side_effect = run
        jar = minecraft.download(self.name)
        self.assertEqual(jar.read_bytes(), b"fixture jar")
        record = json.loads((jar.parent / "build-info.json").read_text())
        self.assertEqual(record["refs"]["BuildData"], "version")
        self.assertEqual(record["sha256"], hashlib.sha256(jar.read_bytes()).hexdigest())
        self.assertEqual(minecraft.download(self.name), jar)
        jar.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            minecraft.download(self.name)
        self.run_tool.assert_called_once()
        self.assertEqual(self.open.call_count, 2)

    def test_unverified_tool_is_never_run(self):
        self.open.return_value = io.BytesIO(b"unexpected response")
        with self.assertRaisesRegex(ValueError, "BuildTools checksum changed"):
            minecraft.download(self.name)
        self.assertEqual(list((self.root / "spigot").iterdir()), [])
        tool = self.root / "spigot" / f"BuildTools-{self.fixture['buildtools_sha256']}.jar"
        tool.write_bytes(b"bad cache")
        with self.assertRaisesRegex(ValueError, "BuildTools checksum mismatch"):
            minecraft.download(self.name)
        self.run_tool.assert_not_called()

    def test_failed_build_is_not_published(self):
        self.open.side_effect = [io.BytesIO(self.tool), io.BytesIO(b'{"refs":{}}')]
        self.run_tool.return_value = subprocess.CompletedProcess([], 1)
        with self.assertRaisesRegex(RuntimeError, "BuildTools failed"):
            minecraft.download(self.name)
        self.assertFalse((self.root / "spigot" / self.fixture["version"]).exists())


if __name__ == "__main__":
    unittest.main()
