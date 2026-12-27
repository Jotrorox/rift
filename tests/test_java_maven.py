"""Verify that release artifacts rebuild a complete Maven repository on Pages."""

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile, ZipInfo

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/java-maven.py"
SPEC = importlib.util.spec_from_file_location("rift_maven", SCRIPT)
maven = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(maven)


def release(version, module="rift-api", suffixes=(".pom", ".jar")):
    data = io.BytesIO()
    root = maven.PREFIX / module
    with ZipFile(data, "w") as archive:
        archive.writestr(str(root / "maven-metadata.xml"), "stale index")
        archive.writestr(str(root / "maven-metadata.xml.sha256"), "stale digest")
        for suffix in suffixes:
            archive.writestr(str(root / version / f"{module}-{version}{suffix}"), version)
    return data.getvalue()


class JavaMavenTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.archives = Path(work.name)
        self.output = self.archives / "site" / "maven"
        self.module = self.output / maven.PREFIX / "rift-api"

    def test_merge_old_and_current_modules_without_losing_versions(self):
        versions = ["0.9.9", "0.10.0-rc2", "0.10.0-rc10", "0.10.0", "0.11.0-SNAPSHOT"]
        for version in versions:
            (self.archives / f"rift-maven-{version}.zip").write_bytes(release(version))
        (self.archives / "rift-maven-0.8.0.zip").write_bytes(release("0.8.0", "rift-permissions-api"))

        maven.pages(self.output, self.archives)
        index = self.module / "maven-metadata.xml"
        meta = ET.parse(index)
        self.assertEqual(meta.findtext("groupId"), maven.GROUP)
        self.assertEqual(meta.findtext("artifactId"), "rift-api")
        self.assertEqual(meta.findtext("versioning/latest"), versions[-1])
        self.assertEqual(meta.findtext("versioning/release"), versions[-2])
        self.assertEqual([v.text for v in meta.findall("versioning/versions/version")], versions)
        for version in versions:
            self.assertEqual((self.module / version / f"rift-api-{version}.jar").read_text(), version)
        for algorithm in ("md5", "sha1", "sha256", "sha512"):
            expected = hashlib.new(algorithm, index.read_bytes(), usedforsecurity=False).hexdigest()
            self.assertEqual(index.with_suffix(f".xml.{algorithm}").read_text(), expected)
        old = ET.parse(self.module.parent / "rift-permissions-api" / "maven-metadata.xml")
        self.assertEqual(old.findtext("versioning/latest"), "0.8.0")

    def test_reject_incomplete_or_mislabelled_archives_before_publishing(self):
        archive = self.archives / "rift-maven-1.0.zip"
        for contents in (release("1.0", suffixes=(".jar",)), release("2.0"), release("1.0", suffixes=())):
            archive.write_bytes(contents)
            with self.assertRaises(ValueError):
                maven.pages(self.output, self.archives)
            self.assertFalse(self.output.exists())

    def test_reject_path_traversal_and_symlinks(self):
        file = self.archives / "rift-maven-1.0.zip"
        link = ZipInfo(str(maven.PREFIX / "rift-api/1.0/rift-api-1.0.module"))
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in ("../../outside", str(maven.PREFIX / "../1.0/..-1.0.jar"), link):
            file.write_bytes(release("1.0"))
            with ZipFile(file, "a") as archive:
                archive.writestr(entry, "/target")
            with self.assertRaises(ValueError):
                maven.pages(self.output, self.archives)
            self.assertFalse(self.output.exists())

    def test_download_paginated_releases_skip_drafts_and_check_github_digest(self):
        files = {1: release("1.0"), 2: release("2.0")}
        assets = [{"id": index, "name": f"rift-maven-{index}.0.zip",
                   "digest": f"sha256:{hashlib.sha256(data).hexdigest()}"} for index, data in files.items()]
        pages = [[{"draft": False, "assets": [assets[1], {"name": "other.zip"}]},
                  {"draft": False, "tag_name": "nightly-weekly-dev", "assets": [assets[1]]},
                  {"draft": True, "assets": [{"name": "rift-maven-3.0.zip"}]}],
                 [{"draft": False, "assets": [assets[0]]}]]

        def download(command, *, stdout, check):
            self.assertTrue(check)
            self.assertEqual(command[3:], ["--header", "Accept: application/octet-stream"])
            self.assertTrue(command[2].startswith("repos/example/rift/releases/assets/"))
            stdout.write(files[int(command[2].split("/")[-1])])

        with patch.dict(os.environ, GH_REPO="example/rift"), \
                patch.object(maven.subprocess, "check_output", return_value=json.dumps(pages)) as releases, \
                patch.object(maven.subprocess, "run", side_effect=download) as downloads:
            maven.pages(self.output, None)
            releases.assert_called_once_with(["gh", "api", "--paginate", "--slurp",
                                              "repos/example/rift/releases?per_page=100"])
            self.assertEqual(downloads.call_count, 2)
            self.assertEqual(sorted(d.name for d in self.module.iterdir() if d.is_dir()), ["1.0", "2.0"])
            files[1] = b"unexpected content"
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                maven.pages(self.archives / "failed", None)
            self.assertFalse((self.archives / "failed").exists())
