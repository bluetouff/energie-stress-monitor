import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("web_release", Path(__file__).parent / "deploy/activate-web-release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
REVISION = "a" * 40


class WebReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.target = self.base / "web"
        self.target.mkdir()
        self.files = {name: (Path(__file__).parent / name).read_bytes()
                      for name in (*release.WEB_FILES, release.ENTRYPOINT)}
        (self.target / "index.html").write_bytes(b"old index")
        (self.target / "snapshot.json").write_bytes(b"snapshot must be preserved")
        (self.target / "app.css").write_bytes(b"old stylesheet")
        (self.target / "app.js").write_bytes(b"old script")

    def archive(self, extra=None):
        path = self.base / "release.tar.gz"
        with tarfile.open(path, "w:gz") as bundle:
            for name, data in self.files.items():
                info = tarfile.TarInfo("energie-web-" + REVISION + "/" + name)
                info.size = len(data)
                bundle.addfile(info, io.BytesIO(data))
            if extra is not None:
                bundle.addfile(extra, io.BytesIO(b""))
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_verified_archive_and_versioned_assets(self):
        path, digest = self.archive()
        self.assertEqual(release.read_release(path, digest, REVISION), self.files)
        assets, manifest = release.prepare_files(self.files, REVISION)
        self.assertIn(('href="app.' + REVISION + '.css"').encode(), assets["index.html"])
        self.assertIn(('src="app.' + REVISION + '.js"').encode(), assets["index.html"])
        self.assertEqual(manifest["revision"], REVISION)
        for name in release.WEB_ASSETS:
            stem, extension = name.rsplit(".", 1)
            versioned = stem + "." + REVISION + "." + extension
            self.assertIn(('"' + versioned + '"').encode(), assets["index.html"])
            self.assertEqual(assets[versioned], self.files["web/" + name])
            self.assertEqual(manifest["files"][versioned], hashlib.sha256(assets[versioned]).hexdigest())

    def test_favicons_are_identical_to_verified_l0g_public_assets(self):
        expected = {
            "favicon.svg": "73ff2df7e3dcc29516c8fc89cfe50c54bfaa95861930027b862d742740a32fb5",
            "favicon.ico": "378ebed8b57179e19aea1d4747fc0410f705e5fc83a8725c7152d1206daaa779",
            "favicon-32x32.png": "01e349f470d82a7d3890097f91541897951968f6a8f8e4336174b017d9c817bc",
            "apple-touch-icon.png": "65470a4b86514f70b3cb88680830265b43f796e8e6985c92257b3216e4ab2fc6",
        }
        for name, digest in expected.items():
            self.assertEqual(hashlib.sha256(self.files["web/" + name]).hexdigest(), digest, name)

    def test_wrong_hash_revision_and_missing_files_fail_closed(self):
        path, digest = self.archive()
        for expected_hash, revision in (("b" * 64, REVISION), (digest, "../bad"), (digest, "b" * 40)):
            with self.assertRaises(ValueError):
                release.read_release(path, expected_hash, revision)
        del self.files["web/app.js"]
        path, digest = self.archive()
        with self.assertRaises(ValueError):
            release.read_release(path, digest, REVISION)

    def test_unexpected_path_link_and_duplicate_are_rejected(self):
        for name, kind in (("../snapshot.json", tarfile.REGTYPE),
                           ("energie-web-" + REVISION + "/web/snapshot.json", tarfile.REGTYPE),
                           ("energie-web-" + REVISION + "/web/app.js", tarfile.SYMTYPE),
                           ("energie-web-" + REVISION + "/web/app.js", tarfile.REGTYPE)):
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = "/etc/passwd" if kind == tarfile.SYMTYPE else ""
            path, digest = self.archive(info)
            with self.assertRaises(ValueError):
                release.read_release(path, digest, REVISION)

    def test_activation_preserves_snapshot_legacy_assets_and_saves_backup(self):
        result = release.activate(self.files, REVISION, self.target, self.base)
        self.assertEqual((self.target / "snapshot.json").read_bytes(), b"snapshot must be preserved")
        self.assertEqual((self.target / "app.css").read_bytes(), b"old stylesheet")
        self.assertEqual((self.target / "app.js").read_bytes(), b"old script")
        self.assertEqual((Path(result["backup"]) / "index.html").read_bytes(), b"old index")
        for name, digest in result["files"].items():
            self.assertEqual(hashlib.sha256((self.target / name).read_bytes()).hexdigest(), digest)

    def test_failure_rolls_back_index_and_manifest(self):
        (self.target / "web-release.json").write_bytes(b"old manifest")
        original = release.atomic_write
        failed = False

        def fail_once(path, data, attributes):
            nonlocal failed
            if path.name == "index.html" and not failed:
                failed = True
                raise OSError("Simulated disk failure")
            return original(path, data, attributes)

        with patch.object(release, "atomic_write", side_effect=fail_once):
            with self.assertRaises(OSError):
                release.activate(self.files, REVISION, self.target, self.base)
        self.assertEqual((self.target / "index.html").read_bytes(), b"old index")
        self.assertEqual((self.target / "web-release.json").read_bytes(), b"old manifest")
        self.assertEqual((self.target / "snapshot.json").read_bytes(), b"snapshot must be preserved")

    def test_failure_removes_new_manifest_and_unsafe_targets_are_rejected(self):
        original = release.atomic_write
        failed = False

        def fail_once(path, data, attributes):
            nonlocal failed
            if path.name == "index.html" and not failed:
                failed = True
                raise OSError("Simulated disk failure after publishing the manifest")
            return original(path, data, attributes)

        with patch.object(release, "atomic_write", side_effect=fail_once):
            with self.assertRaises(OSError):
                release.activate(self.files, REVISION, self.target, self.base)
        self.assertFalse((self.target / "web-release.json").exists())
        self.assertEqual((self.target / "index.html").read_bytes(), b"old index")
        versioned = self.target / ("app." + REVISION + ".css")
        versioned.unlink()
        versioned.symlink_to(self.target / "snapshot.json")
        with self.assertRaises(ValueError):
            release.activate(self.files, REVISION, self.target, self.base)

    def test_postflight_failure_restores_previously_switched_html(self):
        original = release.atomic_write
        corrupted = False

        def corrupt_once(path, data, attributes):
            nonlocal corrupted
            if path.name == "index.html" and not corrupted:
                corrupted = True
                return original(path, b"corrupt index", attributes)
            return original(path, data, attributes)

        with patch.object(release, "atomic_write", side_effect=corrupt_once):
            with self.assertRaises(RuntimeError):
                release.activate(self.files, REVISION, self.target, self.base)
        self.assertEqual((self.target / "index.html").read_bytes(), b"old index")
        self.assertFalse((self.target / "web-release.json").exists())

    def test_conflicting_immutable_asset_is_not_overwritten(self):
        versioned = self.target / ("app." + REVISION + ".css")
        versioned.write_bytes(b"unexpected content")
        with self.assertRaises(ValueError):
            release.activate(self.files, REVISION, self.target, self.base)
        self.assertEqual(versioned.read_bytes(), b"unexpected content")


if __name__ == "__main__":
    unittest.main()
