import hashlib
import importlib.util
import io
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("installer", Path(__file__).resolve().parents[1] /
                                              "scripts/install-worker-tools.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class WorkerToolAssets(unittest.TestCase):
    def test_arm64_archive_and_corruption(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            payload = b"\x7fELF\x02\x01" + bytes(12) + b"\xb7\x00"
            archive = directory / "fixture"
            with tarfile.open(archive, "w:gz") as bundle:
                member = tarfile.TarInfo("bin/buildctl")
                member.size = len(payload)
                bundle.addfile(member, io.BytesIO(payload))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            with patch.object(installer, "download", side_effect=lambda _, dest: shutil.copyfile(archive, dest)):
                cache = directory / "cache"
                cache.mkdir()
                def install(checksum):
                    installer.stage("moby/buildkit", "buildkit-v{}.linux-arm64.tar.gz", ("buildctl",),
                                    {"tag": "v1.2.3", "digest": "sha256:" + checksum}, directory, cache)
                with self.assertRaisesRegex(ValueError, "digest mismatch"):
                    install("0" * 64)
                self.assertFalse((directory / "buildctl").exists())
                install(digest)
                self.assertEqual((directory / "buildctl").read_bytes(), payload)
                (directory / "buildctl").unlink()
                with patch.object(installer, "download", side_effect=AssertionError("unexpected download")):
                    install(digest)
                self.assertEqual((directory / "buildctl").read_bytes(), payload)
