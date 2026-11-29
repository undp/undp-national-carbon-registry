"""Unit tests for the input validation boundary (no Docker required)."""
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.kit = self.root / "kit"
        self.kit.mkdir()
        for path in build.SERVICES.values():
            (self.source / path).mkdir(parents=True)
            for name in ("package.json", "yarn.lock", "Dockerfile.offline"):
                (self.source / path / name).write_text(name, encoding="utf-8")
        images = {}
        for name in ("node", "nginx"):
            images[name] = "sha256:" + "1" * 64
            dest = self.kit / (name + "-oci")
            dest.mkdir()
            build.write_json(dest / "index.json", {"manifests": [{"digest": images[name]}]})
        (self.kit / "payload").write_bytes(b"input")
        self.manifest = {"schema": 1, "platform": "linux/amd64", "images": images,
                         "dependencies": build.dependency_hashes(self.source), "files": build.hashes(self.kit)}
        self.save()

    def save(self):
        build.write_json(self.kit / "manifest.json", self.manifest)

    def test_valid(self):
        self.assertEqual(build.verify_bundle(self.kit, self.source), self.manifest)

    def test_modified_payload(self):
        (self.kit / "payload").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "checksum"):
            build.verify_bundle(self.kit, self.source)

    def test_missing_payload(self):
        (self.kit / "payload").unlink()
        with self.assertRaisesRegex(ValueError, "checksum"):
            build.verify_bundle(self.kit, self.source)

    def test_extra_payload(self):
        (self.kit / "extra").write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "checksum"):
            build.verify_bundle(self.kit, self.source)

    def test_changed_lock(self):
        (self.source / "web/yarn.lock").write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            build.verify_bundle(self.kit, self.source)

    def test_invalid_digest(self):
        self.manifest["images"]["node"] = "sha256:../invalid"
        self.save()
        with self.assertRaisesRegex(ValueError, "digest"):
            build.verify_bundle(self.kit, self.source)

    def test_symlink(self):
        try:
            (self.kit / "link").symlink_to(self.kit / "payload")
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        with self.assertRaisesRegex(ValueError, "Links"):
            build.verify_bundle(self.kit, self.source)

    def test_build_requires_isolation_and_cold_flags(self):
        commands = []
        def fake_docker(context, *args, **kwargs):
            commands.append(args)
            if args[:2] == ("inspect", "--format"):
                return "none\n"
            if "ls" in args:
                return "lo\n"
            if "cat" in args:
                return "Iface\n"
            return ""
        with patch.object(build, "docker", side_effect=fake_docker):
            build.build("default", self.source, self.kit, "backend", "registry-test", [])
        cmd = next(c for c in commands if c[:2] == ("buildx", "build"))
        self.assertTrue({"--no-cache", "--network=none", "--pull=false"}.issubset(cmd))
        self.assertIn("--driver-opt", commands[0])
        self.assertEqual(commands[-1][:2], ("buildx", "rm"))

    def test_builder_network_rejected(self):
        with patch.object(build, "docker", side_effect=["bridge\n", "lo\neth0\n", "Iface\nroute\n"]):
            with self.assertRaisesRegex(ValueError, "not isolated"):
                build.isolation("default", "test")


class OciTests(unittest.TestCase):
    def make_archive(self, path, corrupt=False):
        members = {}
        def blob(data):
            digest = hashlib.sha256(data).hexdigest()
            members["blobs/sha256/" + digest] = data
            return {"digest": "sha256:" + digest, "size": len(data)}
        layer = blob(b"layer")
        config = blob(json.dumps({"os": "linux", "architecture": "amd64", "rootfs": {"type": "layers"}}).encode())
        manifest = blob(json.dumps({"config": config, "layers": [layer]}).encode())
        members["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
        members["index.json"] = json.dumps({"manifests": [manifest]}).encode()
        if corrupt:
            members["blobs/sha256/" + layer["digest"][7:]] = b"other"
        with tarfile.open(path, "w") as archive:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return manifest["digest"]

    def test_valid_oci(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = self.make_archive(root / "image.tar")
            self.assertEqual(build.export_oci(root / "image.tar", root / "oci"), expected)

    def test_corrupt_oci(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_archive(root / "image.tar", corrupt=True)
            with self.assertRaisesRegex(ValueError, "Corrupt OCI blob"):
                build.export_oci(root / "image.tar", root / "oci")


if __name__ == "__main__":
    unittest.main()
