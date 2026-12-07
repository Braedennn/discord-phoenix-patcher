from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from phoenix_patcher.core import (
    BytePatch,
    PatchSpec,
    PatchState,
    PhoenixPatcher,
    PhoenixRunningError,
    UnsupportedBuildError,
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def make_fixture(offset: int = 64, size: int = 4096):
    original = bytes.fromhex("55 56 57")
    replacement = bytes.fromhex("B0 02 C3")
    clean = bytearray((index * 37) % 256 for index in range(size))
    clean[offset : offset + len(original)] = original
    patched = bytearray(clean)
    patched[offset : offset + len(replacement)] = replacement
    spec = PatchSpec(
        build="test-build",
        file_size=size,
        offset=offset,
        original=original,
        replacement=replacement,
        clean_sha256=digest(clean),
        patched_sha256=digest(patched),
    )
    return spec, bytes(clean), bytes(patched)


def make_multi_patch_fixture():
    base, clean, legacy = make_fixture()
    expiry = BytePatch(
        name="build_expiry",
        offset=128,
        original=bytes.fromhex("0F B6 42 11 48 83 F8 03"),
        replacement=bytes.fromhex("31 C0 89 01 48 89 C8 C3"),
    )
    clean = bytearray(clean)
    legacy = bytearray(legacy)
    clean[expiry.offset : expiry.offset + len(expiry.original)] = expiry.original
    legacy[expiry.offset : expiry.offset + len(expiry.original)] = expiry.original
    patched = bytearray(legacy)
    patched[expiry.offset : expiry.offset + len(expiry.original)] = expiry.replacement
    spec = PatchSpec(
        build=base.build,
        file_size=base.file_size,
        offset=base.offset,
        original=base.original,
        replacement=base.replacement,
        clean_sha256=digest(clean),
        patched_sha256=digest(patched),
        additional_patches=(expiry,),
        legacy_patched_sha256=digest(legacy),
    )
    return spec, bytes(clean), bytes(legacy), bytes(patched)


class PhoenixPatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.executable = self.root / "Discord.exe"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def patcher(self, spec: PatchSpec, process_finder=None) -> PhoenixPatcher:
        return PhoenixPatcher(
            self.executable,
            backup_dir=self.root / "backup",
            spec=spec,
            process_finder=process_finder or (lambda _path: ()),
            notification_manager=Mock(),
        )

    def test_patch_is_idempotent_and_restore_is_verified(self) -> None:
        spec, clean, patched = make_fixture()
        self.executable.write_bytes(clean)
        patcher = self.patcher(spec)

        first = patcher.patch()
        self.assertTrue(first.changed)
        self.assertEqual(first.inspection.state, PatchState.PATCHED)
        self.assertEqual(digest(self.executable.read_bytes()), spec.patched_sha256)
        self.assertTrue(first.inspection.backup_valid)
        self.assertEqual(patcher.backup_path.read_bytes(), clean)
        self.assertTrue(patcher.manifest_path.is_file())

        second = patcher.patch()
        self.assertFalse(second.changed)
        self.assertEqual(second.inspection.state, PatchState.PATCHED)
        self.assertEqual(self.executable.read_bytes(), patched)

        restored = patcher.restore()
        self.assertTrue(restored.changed)
        self.assertEqual(restored.inspection.state, PatchState.CLEAN)
        self.assertEqual(self.executable.read_bytes(), clean)

        restored_again = patcher.restore()
        self.assertFalse(restored_again.changed)
        self.assertEqual(self.executable.read_bytes(), clean)

    def test_patch_clears_only_saved_minimized_window_state(self) -> None:
        spec, clean, _patched = make_fixture()
        self.executable.write_bytes(clean)
        preferences = self.root / "device_prefs.json"
        unrelated = {"theme": "dark", "nested": [1, 2, 3]}
        document = {
            "desktop.window_state": json.dumps(
                {"x": 320, "y": 116, "maximized": True, "minimized": True},
                separators=(",", ":"),
            ),
            "unrelated": unrelated,
        }
        preferences.write_text(json.dumps(document, indent=2), encoding="utf-8")
        patcher = self.patcher(spec)

        result = patcher.patch()
        self.assertTrue(result.changed)
        self.assertIn("minimized-window state was cleared", result.message)
        updated = json.loads(preferences.read_text(encoding="utf-8"))
        window_state = json.loads(updated["desktop.window_state"])
        self.assertFalse(window_state["minimized"])
        self.assertTrue(window_state["maximized"])
        self.assertEqual(window_state["x"], 320)
        self.assertEqual(updated["unrelated"], unrelated)
        backup = preferences.with_name("device_prefs.json.before-phoenix-patcher")
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), document)

        second = patcher.patch()
        self.assertFalse(second.changed)
        self.assertNotIn("minimized-window state was cleared", second.message)

    def test_single_action_applies_and_removes_all_fixes(self) -> None:
        spec, clean, _patched = make_fixture()
        self.executable.write_bytes(clean)
        manager = Mock()
        patcher = PhoenixPatcher(
            self.executable,
            backup_dir=self.root / "backup",
            spec=spec,
            process_finder=lambda _path: (),
            notification_manager=manager,
        )

        patcher.patch()
        manager.enable.assert_called_once()
        patcher.patch()
        self.assertEqual(manager.enable.call_count, 2)
        patcher.restore()
        manager.disable.assert_called_once()

    def test_build_expiry_patch_applies_and_restores(self) -> None:
        spec, clean, _legacy, patched = make_multi_patch_fixture()
        self.executable.write_bytes(clean)
        patcher = self.patcher(spec)

        result = patcher.patch()
        self.assertTrue(result.changed)
        self.assertEqual(self.executable.read_bytes(), patched)
        self.assertEqual(result.inspection.sha256, spec.patched_sha256)

        self.assertFalse(patcher.patch().changed)
        restored = patcher.restore()
        self.assertTrue(restored.changed)
        self.assertEqual(self.executable.read_bytes(), clean)

    def test_legacy_patch_upgrades_and_restores(self) -> None:
        spec, clean, legacy, patched = make_multi_patch_fixture()
        self.executable.write_bytes(legacy)
        patcher = self.patcher(spec)
        patcher.backup_dir.mkdir(parents=True)
        patcher.backup_path.write_bytes(clean)

        self.assertEqual(patcher.inspect().state, PatchState.PATCHED)
        result = patcher.patch()
        self.assertTrue(result.changed)
        self.assertEqual(self.executable.read_bytes(), patched)
        self.assertEqual(patcher.backup_path.read_bytes(), clean)

        restored = patcher.restore()
        self.assertTrue(restored.changed)
        self.assertEqual(self.executable.read_bytes(), clean)

    def test_legacy_patch_can_be_restored_without_upgrading(self) -> None:
        spec, clean, legacy, _patched = make_multi_patch_fixture()
        self.executable.write_bytes(legacy)
        patcher = self.patcher(spec)
        patcher.backup_dir.mkdir(parents=True)
        patcher.backup_path.write_bytes(clean)

        result = patcher.restore()
        self.assertTrue(result.changed)
        self.assertEqual(self.executable.read_bytes(), clean)

    def test_unknown_build_is_never_modified(self) -> None:
        spec, clean, _patched = make_fixture()
        unknown = bytearray(clean)
        unknown[512] ^= 0xFF
        self.executable.write_bytes(unknown)
        before = self.executable.read_bytes()

        with self.assertRaises(UnsupportedBuildError):
            self.patcher(spec).patch()
        self.assertEqual(self.executable.read_bytes(), before)
        self.assertFalse(self.patcher(spec).backup_path.exists())

    def test_restore_refuses_updated_or_modified_exe(self) -> None:
        spec, clean, _patched = make_fixture()
        self.executable.write_bytes(clean)
        patcher = self.patcher(spec)
        patcher.patch()
        unknown = bytearray(self.executable.read_bytes())
        unknown[512] ^= 0xFF
        self.executable.write_bytes(unknown)
        before = self.executable.read_bytes()

        with self.assertRaises(UnsupportedBuildError):
            patcher.restore()
        self.assertEqual(self.executable.read_bytes(), before)

    def test_running_phoenix_blocks_changes(self) -> None:
        spec, clean, _patched = make_fixture()
        self.executable.write_bytes(clean)
        patcher = self.patcher(spec, process_finder=lambda _path: (1234,))

        with self.assertRaises(PhoenixRunningError):
            patcher.patch()
        self.assertEqual(self.executable.read_bytes(), clean)
        self.assertEqual(patcher.inspect().running_pids, (1234,))

    def test_missing_file_is_reported(self) -> None:
        spec, _clean, _patched = make_fixture()
        inspection = self.patcher(spec).inspect()
        self.assertEqual(inspection.state, PatchState.MISSING)
        self.assertIsNone(inspection.sha256)


if __name__ == "__main__":
    unittest.main()
