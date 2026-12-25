"""Offline regression of the restore path. No service, credentials or customer databases."""
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import restore_host as guard
from test_host_image import image, make_release


def release(folder, edition, last):
    make_release(folder, edition)
    meta = folder / "release.json"
    version = "0.1.200" if last == 182 else "0.1.204"
    meta.write_text(json.dumps({**json.loads(meta.read_bytes()), "version": version}))
    drizzle = folder / "resources/drizzle"
    (drizzle / "scripts").mkdir(parents=True)
    for seq in range(last + 1):
        (drizzle / f"{seq:04d}_migration.sql").write_bytes(b"SELECT 1;\r\n")
    (drizzle / "scripts/0001_migration.ts").write_text("export default 1")
    manifest = folder / guard.INVENTORY
    manifest.write_text(json.dumps({str(p.relative_to(folder)): guard.digest(p.read_bytes())
                                    for p in folder.rglob("*") if p.is_file() and p != manifest}))
    return guard.digest(manifest.read_bytes())


def profile(home, edition, rows, last):
    folder = home / ".config/CindyHost" / edition
    folder.mkdir(parents=True)
    db = folder / "cindy-fixture.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE migration_meta(key, value)")
    con.execute("INSERT INTO migration_meta VALUES ('schema_version', ?)", (str(last),))
    con.execute("CREATE TABLE migration_history(seq, file_name, content_hash)")
    con.executemany("INSERT INTO migration_history VALUES (?,?,?)", [row[:3] for row in rows[:last + 1]])
    con.commit()
    con.close()
    entries = [dict(zip(("seq", "fileName", "sqlHash", "scriptHash"), row)) for row in rows]
    Path(str(db) + ".migration-runtime.json").write_text(json.dumps(dict(version=1, migrations=entries)))
    return db


class ImageHistoryTest(unittest.TestCase):
    def test_published_history_accepts_appends_but_rejects_rewrites_in_either_edition(self):
        # Identities only, computed independently from makecindy/cindy 3cf4b5c1e3 (v0.1.204-beta).
        fixture = Path(__file__).with_name("fixtures") / "restore-history-0183.json"
        rows = json.loads(fixture.read_text())
        self.assertEqual(len(rows), 184)
        extended = rows + [[184, "0184_next.sql", "a" * 64, None]]
        releases = {"cn": rows, "global": extended}
        with patch.object(guard, "migrations", side_effect=releases.__getitem__):
            image.verify_restore_history(releases)
            script = next(i for i, row in enumerate(rows) if row[3])
            for edition, index, column in (("global", 183, 2), ("cn", script, 3), ("cn", 0, 1)):
                with self.subTest(edition=edition, index=index, column=column):
                    changed = [row.copy() for row in releases[edition]]
                    changed[index][column] = "b" * 64
                    with patch.dict(releases, {edition: changed}), self.assertRaisesRegex(ValueError, "0183"):
                        image.verify_restore_history(releases)

    def test_migration_identity_normalizes_both_sql_and_optional_script(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            drizzle = root / "resources/drizzle"
            (drizzle / "scripts").mkdir(parents=True)
            (drizzle / "0000_create.sql").write_bytes(b"SELECT 1;\r\n")
            (drizzle / "0001_repair.sql").write_bytes(b"SELECT 2;\n")
            (drizzle / "scripts/0001_repair.ts").write_bytes(b"export default 1;\r\n")
            self.assertEqual(guard.migrations(root), [
                [0, "0000_create.sql", hashlib.sha256(b"SELECT 1;\n").hexdigest(), None],
                [1, "0001_repair.sql", hashlib.sha256(b"SELECT 2;\n").hexdigest(),
                 hashlib.sha256(b"export default 1;\n").hexdigest()],
            ])


class HostRestoreTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        for name, target in (("BASE", "opt"), ("UNIT", "unit"), ("RUN", "run")):
            self.replace(name, self.work / target)
        self.replace("protected", lambda path: None)
        self.replace("probe", lambda edition, rows: guard.inspect_home(self.work, edition, rows))
        for module, name, value in ((guard.platform, "machine", lambda: "x86_64"), (guard.os, "sync", lambda: None)):
            mock = patch.object(module, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        guard.BASE.mkdir()
        self.install = patch.object(guard, "atomic", side_effect=self.atomic).start()
        self.addCleanup(patch.stopall)
        self.run_command = patch.object(guard.subprocess, "run").start()
        self.owner = SimpleNamespace(pw_uid=1234, pw_gid=1235)
        patch.object(guard.pwd, "getpwnam", return_value=self.owner).start()
        self.network = patch.object(guard.urllib.request, "build_opener").start()

    def replace(self, name, value):
        mock = patch.object(guard, name, value)
        mock.start()
        self.addCleanup(mock.stop)

    def atomic(self, path, text, mode):
        if path in (guard.UNIT, guard.RUN):
            path.write_text(text)

    def setup_pair(self, edition, last=183, dual=True):
        base, package = self.work / "baseline", self.work / "candidate"
        old = release(base, edition, 182)
        new = release(package, edition, 183)
        base.rename(guard.BASE / old)
        self.old, self.new = old, new
        guard.UNIT.write_text(image.unit_text(old, use_region_runner=dual))
        guard.RUN.write_text(image.runner({"cn": old if edition == "cn" else "a" * 64,
                                           "global": old if edition == "global" else "b" * 64}))
        self.rows = guard.migrations(package)
        self.db = profile(self.work, edition, self.rows, last)
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as archive:
            archive.add(package, arcname="host")
        self.archive = data.getvalue()
        self.network.return_value.open.side_effect = lambda *a, **kw: io.BytesIO(self.archive)
        self.plan = {"edition": edition, "release": {"version": "0.1.204", "inventorySha256": new,
                     "archiveUrl": "https://example.invalid/host", "archiveSize": len(self.archive),
                     "archiveSha256": guard.digest(self.archive)}}

    def exercise(self, edition, dual=True):
        self.setup_pair(edition, dual=dual)
        original = self.db.read_bytes()
        self.plan["proof"] = guard.prepare(self.plan, False)
        self.assertEqual(self.plan["proof"]["schema"], 183)
        self.assertEqual(guard.active(edition)[2], self.old)
        self.assertFalse((guard.BASE / self.new).exists())
        self.assertEqual(guard.prepare(self.plan, True), self.plan["proof"])
        self.assertEqual(guard.active(edition)[2], self.new)
        self.network.reset_mock()
        guard.prepare(self.plan, True)
        self.network.assert_not_called()
        self.assertEqual(original, self.db.read_bytes())
        self.assertTrue((guard.BASE / self.old).exists())

    def test_cn_old_image_rehearsal(self):
        self.exercise("cn")

    def test_global_old_image_rehearsal(self):
        self.exercise("global")
        self.assertFalse(any("systemctl" in c.args[0][0] for c in self.run_command.call_args_list))

    def test_legacy_direct_launcher_before_first_user_session(self):
        self.run_command.return_value = subprocess.CompletedProcess([], 0, "inactive\n")
        self.exercise("cn", False)
        commands = [c.args[0] for c in self.run_command.call_args_list]
        self.assertTrue(any("user@1234.service" in command for command in commands))
        self.assertFalse(any("--user" in command for command in commands))

    def test_loaded_user_unit_is_reloaded_after_switch_and_retried_on_failure(self):
        self.setup_pair("cn", dual=False)
        self.plan["proof"] = guard.prepare(self.plan, False)
        self.run_command.assert_not_called()
        attempts = []

        def systemctl(command, **kwargs):
            if "show" in command:
                self.assertIn("user@1234.service", command)
                return subprocess.CompletedProcess(command, 0, "active\n")
            if "--user" in command:
                self.assertEqual(command[1:], ["--user", "daemon-reload"])
                self.assertEqual((kwargs["user"], kwargs["group"]), (1234, 1235))
                self.assertEqual(kwargs["env"]["XDG_RUNTIME_DIR"], "/run/user/1234")
                self.assertEqual(guard.active("cn")[2], self.new)
                attempts.append(command)
                return subprocess.CompletedProcess(command, 1 if len(attempts) == 1 else 0)
            self.assertEqual(command[0], "/usr/sbin/apparmor_parser")
            return subprocess.CompletedProcess(command, 0)

        self.run_command.side_effect = systemctl
        with self.assertRaisesRegex(guard.Refused, "^host-reload$"):
            guard.prepare(self.plan, True)
        self.network.reset_mock()
        self.assertEqual(guard.prepare(self.plan, True), self.plan["proof"])
        self.assertEqual(len(attempts), 2)
        self.network.assert_not_called()

    def test_unknown_manager_state_cannot_report_a_successful_restore(self):
        self.setup_pair("cn", last=182, dual=False)
        self.plan["proof"] = guard.inspect_home(self.work, "cn", self.rows)
        self.run_command.return_value = subprocess.CompletedProcess([], 1, "")
        with self.assertRaisesRegex(guard.Refused, "^host-reload$"):
            guard.prepare(self.plan, True)
        self.install.assert_not_called()

    def test_early_installer_missing_inventory_requires_a_verified_archive(self):
        self.setup_pair("cn")
        (guard.BASE / self.old / guard.INVENTORY).unlink()
        self.plan["proof"] = guard.prepare(self.plan, False)
        self.assertFalse((guard.BASE / self.new).exists())
        self.assertEqual(guard.prepare(self.plan, True), self.plan["proof"])
        self.assertEqual(guard.active("cn")[2], self.new)
        (guard.BASE / self.new / guard.INVENTORY).unlink()
        self.assertEqual(guard.prepare(self.plan, False), self.plan["proof"])
        self.assertFalse((guard.BASE / self.new / guard.INVENTORY).exists())
        (guard.BASE / self.new / "bin/host.mjs").write_bytes(b"changed")
        with self.assertRaisesRegex(guard.Refused, "host-inventory"):
            guard.prepare(self.plan, False)

    def test_no_network_when_image_covers_applied_prefix(self):
        self.setup_pair("cn", 182)
        self.plan["proof"] = guard.inspect_home(self.work, "cn", self.rows)
        guard.prepare(self.plan, True)
        self.network.assert_not_called()
        self.install.assert_not_called()

    def test_reject_changed_applied_script_and_history(self):
        self.setup_pair("cn")
        self.rows[1][3] = "f" * 64
        with self.assertRaisesRegex(guard.Refused, "host-history"):
            guard.database(self.db, self.rows)
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE migration_history SET content_hash='different' WHERE seq=183")
        with self.assertRaisesRegex(guard.Refused, "host-history"):
            guard.prepare(self.plan, False)
        self.install.assert_not_called()

    def test_mismatch_and_interrupted_install_leave_old_runner(self):
        self.setup_pair("global")
        self.plan["proof"] = guard.inspect_home(self.work, "global", self.rows)
        for key, bad in (("archiveSha256", "0" * 64), ("archiveSize", 123), ("inventorySha256", "0" * 64)):
            with patch.dict(self.plan["release"], {key: bad}), self.assertRaises(guard.Refused):
                guard.prepare(self.plan, True)
        with patch.dict(self.plan["proof"], {"schema": 182}), self.assertRaisesRegex(guard.Refused, "host-backup-changed"):
            guard.prepare(self.plan, True)
        self.network.return_value.open.side_effect = OSError()
        with self.assertRaises(OSError):
            guard.prepare(self.plan, True)
        self.assertEqual(guard.active("global")[2], self.old)
        self.install.assert_not_called()

    def test_no_downgrade_or_wrong_edition(self):
        self.setup_pair("cn")
        with patch.dict(self.plan["release"], {"version": "0.1.198"}), self.assertRaisesRegex(guard.Refused, "host-downgrade"):
            guard.prepare(self.plan, False)
        with self.assertRaisesRegex(guard.Refused, "host-edition"):
            guard.verify(guard.BASE / self.old, self.old, "global")
        self.network.assert_not_called()

    def test_wal_and_read_only(self):
        self.setup_pair("cn", 182)
        writer = sqlite3.connect(self.db)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE migration_meta SET value='183'")
        writer.execute("INSERT INTO migration_history VALUES (?,?,?)", self.rows[183][:3])
        writer.commit()
        with self.assertRaisesRegex(guard.Refused, "host-too-old"):
            guard.database(self.db, self.rows[:-1])
        self.assertEqual(guard.database(self.db, self.rows)[0], 183)

    def test_missing_migration_or_symlink_fails_closed(self):
        self.setup_pair("cn")
        with self.assertRaisesRegex(ValueError, "0183"):
            image.verify_restore_history([guard.BASE / self.old])
        self.db.rename(self.work / "other")
        self.db.symlink_to(self.work / "other")
        with self.assertRaises(guard.Refused):
            guard.inspect_home(self.work, "cn", self.rows)
