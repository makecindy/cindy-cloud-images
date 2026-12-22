import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error

from automation import releases


def _desktop_manifest(version, digest, arch="x64", file_path=None):
    return {
        "app": {
            "version": version,
            "installer": {
                "file": file_path or f"app/linux-{arch}/cindy-{version}-amd64.deb",
                "sha256": digest,
            },
        }
    }


def _host_manifest(version, edition, archive_sha, inv_sha, size=1024, arch="x64", file_path=None):
    return {
        "schema": 1,
        "version": version,
        "edition": edition,
        "arch": arch,
        "archive": {
            "file": file_path or f"host/linux-{arch}/cindy-host-{version}-linux-{arch}-{edition}.tar.gz",
            "sha256": archive_sha,
            "size": size,
        },
        "inventorySha256": inv_sha,
        "publishedAt": "2026-12-11T00:00:00Z",
    }


class _FakeResponse:
    def __init__(self, data, status=200, headers=None):
        self._buf = io.BytesIO(data)
        self.status = status
        self.headers = headers or {}

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    def __init__(self, data, status=200):
        self._data = data
        self._status = status

    def open(self, req, timeout=None):
        return _FakeResponse(self._data, status=self._status)


class ReleasesTest(unittest.TestCase):
    def test_fetch_and_roundtrip_desktop_pair(self):
        manifests = {
            "https://hotfix.cindy.com.cn/cindy/manifest-linux-x64.json": _desktop_manifest("0.1.147", "a" * 64),
            "https://hotfix.cindy.app/cindy/manifest-linux-x64.json": _desktop_manifest("0.1.147", "b" * 64),
        }
        pair = releases.fetch_release_pair("desktop", fetch_json=lambda u: manifests[u])
        self.assertEqual(pair.runtime, "desktop")
        self.assertEqual(pair.cn.url, "https://hotfix.cindy.com.cn/cindy/app/linux-x64/cindy-0.1.147-amd64.deb")
        self.assertEqual(pair.global_.url, "https://hotfix.cindy.app/cindy/app/linux-x64/cindy-0.1.147-amd64.deb")
        self.assertEqual(len(pair.fingerprint), 8)

        restored = releases.ReleasePair.from_dict(pair.to_dict())
        self.assertEqual(restored, pair)

        self.assertEqual(len(pair.recipe), 64)
        other_recipe = {**pair.to_dict(), "recipe": "0" * 64}
        with self.assertRaises(releases.ReleaseManifestError):
            releases.ReleasePair.from_dict(other_recipe)

        tampered = pair.to_dict()
        tampered["fingerprint"] = "deadbeef"
        with self.assertRaises(releases.ReleaseManifestError):
            releases.ReleasePair.from_dict(tampered)

    def test_recipe_changes_the_fingerprint_but_tests_docs_and_the_updater_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("automation/prepare_builder.py", "common/a.py", "host/b.py", "desktop/c.sh"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("1")
            host, desktop = (releases.recipe_digest(runtime, root) for runtime in ("host", "desktop"))
            self.assertNotEqual(host, desktop)
            for name in ("common/test_a.py", "host/README.md", "host/update-host.py", "host/build-update-command.py"):
                (root / name).write_text("x")
            self.assertEqual(releases.recipe_digest("host", root), host)
            (root / "host/b.py").write_text("2")
            self.assertNotEqual(releases.recipe_digest("host", root), host)
            self.assertEqual(releases.recipe_digest("desktop", root), desktop)
            (root / "common/a.py").write_text("2")
            self.assertNotEqual(releases.recipe_digest("desktop", root), desktop)

    def test_fetch_and_validate_host_pair(self):
        manifests = {
            "https://hotfix.cindy.com.cn/cindy/manifest-host-linux-x64.json": _host_manifest(
                "0.1.160", "cn", "1" * 64, "2" * 64, size=4096
            ),
            "https://hotfix.cindy.app/cindy/manifest-host-linux-x64.json": _host_manifest(
                "0.1.161", "global", "3" * 64, "4" * 64, size=5000
            ),
        }
        pair = releases.fetch_release_pair("host", fetch_json=lambda u: manifests[u])
        self.assertEqual(pair.cn.version, "0.1.160")
        self.assertEqual(pair.global_.version, "0.1.161")
        self.assertEqual(releases.ReleasePair.from_dict(pair.to_dict()), pair)

    def test_rejects_mismatched_edition_bad_paths_and_identical_digests(self):
        bad_edition = _host_manifest("0.1.160", "global", "1" * 64, "2" * 64)
        with self.assertRaises(releases.ReleaseManifestError):
            releases.parse_host_manifest(
                bad_edition, "https://hotfix.cindy.com.cn/cindy/manifest-host-linux-x64.json", "cn"
            )

        bad_path = _desktop_manifest("0.1.147", "a" * 64, file_path="https://evil.example/a.deb")
        with self.assertRaises(releases.ReleaseManifestError):
            releases.parse_desktop_manifest(
                bad_path, "https://hotfix.cindy.com.cn/cindy/manifest-linux-x64.json", "cn"
            )

        same_digests = {
            "https://hotfix.cindy.com.cn/cindy/manifest-linux-x64.json": _desktop_manifest("0.1.147", "a" * 64),
            "https://hotfix.cindy.app/cindy/manifest-linux-x64.json": _desktop_manifest("0.1.147", "a" * 64),
        }
        with self.assertRaises(releases.ReleaseManifestError):
            releases.fetch_release_pair("desktop", fetch_json=lambda u: same_digests[u])

    def test_image_name_and_description_fit_cloud_limits_and_match_tokens(self):
        manifests = {
            "https://hotfix.cindy.com.cn/cindy/manifest-host-linux-x64.json": _host_manifest(
                "0.1.160", "cn", "1" * 64, "2" * 64
            ),
            "https://hotfix.cindy.app/cindy/manifest-host-linux-x64.json": _host_manifest(
                "0.1.161", "global", "3" * 64, "4" * 64
            ),
        }
        pair = releases.fetch_release_pair("host", fetch_json=lambda u: manifests[u])
        name = releases.format_image_name(pair, build_date="261211")
        self.assertLessEqual(len(name), 60)
        self.assertRegex(name, releases.IMAGE_NAME_RE)
        self.assertTrue(releases.name_matches_release(name, pair))

        # Collision appends -r2 while keeping length <= 60 and matching fingerprint.
        name_r2 = releases.format_image_name(pair, build_date="261211", existing_names=[name])
        self.assertNotEqual(name, name_r2)
        self.assertLessEqual(len(name_r2), 60)
        self.assertTrue(releases.name_matches_release(name_r2, pair))

        desc = releases.format_image_description(pair, git_ref="17a7309abcdef123456")
        self.assertLessEqual(len(desc), 60)
        self.assertIn(f"fp={pair.fingerprint}", desc)

        # Very long versions still produce a valid <= 60 char name containing runtime + cn + global + fp.
        long_manifests = {
            "https://hotfix.cindy.com.cn/cindy/manifest-linux-x64.json": _desktop_manifest("1234.5678.901234", "a" * 64),
            "https://hotfix.cindy.app/cindy/manifest-linux-x64.json": _desktop_manifest("1234.5678.901235", "b" * 64),
        }
        long_pair = releases.fetch_release_pair("desktop", fetch_json=lambda u: long_manifests[u])
        long_name = releases.format_image_name(long_pair, build_date="261211")
        self.assertLessEqual(len(long_name), 60)
        self.assertTrue(releases.name_matches_release(long_name, long_pair))
        self.assertFalse(releases.name_matches_release(long_name, pair))

    def test_download_verified_checks_digest_and_size(self):
        payload = b"hello-cindy-artifact"
        expected_sha = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pkg.bin"
            releases.download_verified(
                "https://hotfix.cindy.app/cindy/pkg.bin",
                out,
                expected_sha,
                expected_size=len(payload),
                opener=_FakeOpener(payload),
            )
            self.assertEqual(out.read_bytes(), payload)

            bad_out = Path(tmp) / "bad.bin"
            with self.assertRaises(releases.ReleaseManifestError):
                releases.download_verified(
                    "https://hotfix.cindy.app/cindy/pkg.bin",
                    bad_out,
                    "f" * 64,
                    expected_size=len(payload),
                    opener=_FakeOpener(payload),
                )
            self.assertFalse(bad_out.exists())

            with self.assertRaises(releases.ReleaseManifestError):
                releases.download_verified(
                    "https://hotfix.cindy.app/cindy/pkg.bin",
                    bad_out,
                    expected_sha,
                    expected_size=len(payload) + 1,
                    opener=_FakeOpener(payload),
                )

    def test_download_verified_retries_transient_errors_only(self):
        payload = b"retry-cindy-artifact"
        expected_sha = hashlib.sha256(payload).hexdigest()

        class _FlakyOpener:
            def __init__(self, failures_left, exc):
                self.calls = 0
                self._failures_left = failures_left
                self._exc = exc

            def open(self, req, timeout=None):
                self.calls += 1
                if self.calls <= self._failures_left:
                    raise self._exc
                return _FakeResponse(payload, status=200)

        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ok.bin"
            opener = _FlakyOpener(2, urllib.error.URLError("transient reset"))
            releases.download_verified(
                "https://hotfix.cindy.app/cindy/ok.bin",
                out,
                expected_sha,
                expected_size=len(payload),
                opener=opener,
                max_attempts=3,
                retry_delay=1,
                sleep=sleeps.append,
            )
            self.assertEqual(out.read_bytes(), payload)
            self.assertEqual(opener.calls, 3)
            self.assertEqual(sleeps, [1, 2])

            bad_opener = _FakeOpener(payload, status=502)
            with self.assertRaises(releases.ReleaseManifestError):
                releases.download_verified(
                    "https://hotfix.cindy.app/cindy/bad.bin",
                    Path(tmp) / "bad.bin",
                    expected_sha,
                    opener=bad_opener,
                    max_attempts=3,
                    sleep=sleeps.append,
                )
            self.assertEqual(sleeps, [1, 2])

            # Truncated Content-Length response retries and succeeds on next attempt.
            class _TruncatedThenOkOpener:
                def __init__(self):
                    self.calls = 0

                def open(self, req, timeout=None):
                    self.calls += 1
                    if self.calls == 1:
                        return _FakeResponse(
                            payload[:5],
                            status=200,
                            headers={"Content-Length": str(len(payload))},
                        )
                    return _FakeResponse(
                        payload,
                        status=200,
                        headers={"Content-Length": str(len(payload))},
                    )

            trunc_sleeps = []
            trunc_opener = _TruncatedThenOkOpener()
            trunc_out = Path(tmp) / "trunc.bin"
            releases.download_verified(
                "https://hotfix.cindy.app/cindy/trunc.bin",
                trunc_out,
                expected_sha,
                expected_size=len(payload),
                opener=trunc_opener,
                max_attempts=2,
                retry_delay=1,
                sleep=trunc_sleeps.append,
            )
            self.assertEqual(trunc_out.read_bytes(), payload)
            self.assertEqual(trunc_opener.calls, 2)
            self.assertEqual(trunc_sleeps, [1])

    def test_extract_host_archive_verifies_inventory_and_rejects_unsafe_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inv_bytes = json.dumps({"release.json": "a" * 64}).encode("utf-8")
            inv_sha = hashlib.sha256(inv_bytes).hexdigest()

            good_tar = tmp_path / "good.tar.gz"
            with tarfile.open(good_tar, "w:gz") as tar:
                info = tarfile.TarInfo("cindy-host-0.1.160/SHA256SUMS.json")
                info.size = len(inv_bytes)
                tar.addfile(info, io.BytesIO(inv_bytes))

            extracted = releases.extract_host_archive(good_tar, tmp_path / "out", inv_sha)
            self.assertEqual(extracted, tmp_path / "out" / "cindy-host-0.1.160")

            # Wrong inventory sha256 fails.
            with self.assertRaises(releases.ReleaseManifestError):
                releases.extract_host_archive(good_tar, tmp_path / "out2", "0" * 64)

            # Symlink member fails.
            link_tar = tmp_path / "link.tar.gz"
            with tarfile.open(link_tar, "w:gz") as tar:
                sym = tarfile.TarInfo("evil-link")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "/etc/passwd"
                tar.addfile(sym)
            with self.assertRaises(releases.ReleaseManifestError):
                releases.extract_host_archive(link_tar, tmp_path / "out3", inv_sha)

            # Path traversal member fails.
            trav_tar = tmp_path / "trav.tar.gz"
            with tarfile.open(trav_tar, "w:gz") as tar:
                bad = tarfile.TarInfo("../escape.txt")
                bad.size = 4
                tar.addfile(bad, io.BytesIO(b"nope"))
            with self.assertRaises(releases.ReleaseManifestError):
                releases.extract_host_archive(trav_tar, tmp_path / "out4", inv_sha)

    def test_host_archive_size_is_bounded_and_checked_against_free_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inv_bytes = json.dumps({"release.json": "a" * 64}).encode("utf-8")
            inv_sha = hashlib.sha256(inv_bytes).hexdigest()
            payload = b"\0" * 4096
            archive = tmp_path / "host.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for name, data in (("r/SHA256SUMS.json", inv_bytes), ("r/bin/cindy-host", payload)):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            unpacked = len(inv_bytes) + len(payload)
            self.assertLess(archive.stat().st_size, unpacked)

            self.assertEqual(releases.host_archive_unpacked_size(archive), unpacked)
            with self.assertRaises(releases.ReleaseManifestError):
                releases.host_archive_unpacked_size(archive, limit=unpacked - 1)
            with self.assertRaises(releases.ReleaseManifestError):
                releases.extract_host_archive(archive, tmp_path / "big", inv_sha, limit=unpacked - 1)
            self.assertFalse((tmp_path / "big" / "r").exists())

            def free(amount):
                return lambda path: SimpleNamespace(free=amount)

            with self.assertRaises(releases.ReleaseManifestError) as ctx:
                releases.extract_host_archive(archive, tmp_path / "full", inv_sha, disk_usage=free(unpacked - 1))
            self.assertIn("Not enough free disk space", str(ctx.exception))
            self.assertFalse((tmp_path / "full" / "r").exists())

            self.assertEqual(
                releases.extract_host_archive(archive, tmp_path / "ok", inv_sha, disk_usage=free(unpacked)),
                tmp_path / "ok" / "r",
            )


if __name__ == "__main__":
    unittest.main()
