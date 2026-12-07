from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

TOOL_VERSION = "1.1.4"
DEFAULT_EXECUTABLE = Path(os.environ.get("LOCALAPPDATA", "")) / "DiscordPhoenix" / "app" / "Discord.exe"


class PatchState(str, Enum):
    MISSING = "missing"
    CLEAN = "clean"
    PATCHED = "patched"
    UNKNOWN = "unknown"


class PatcherError(RuntimeError):
    pass


class PhoenixNotFoundError(PatcherError):
    pass


class UnsupportedBuildError(PatcherError):
    pass


class PhoenixRunningError(PatcherError):
    pass


class BackupError(PatcherError):
    pass


@dataclass(frozen=True)
class BytePatch:
    name: str
    offset: int
    original: bytes
    replacement: bytes

    def __post_init__(self) -> None:
        if len(self.original) != len(self.replacement):
            raise ValueError("Original and replacement byte sequences must have equal lengths")
        if not self.original:
            raise ValueError("A patch must contain at least one byte")
        if self.offset < 0:
            raise ValueError("Patch offset cannot be negative")


@dataclass(frozen=True)
class PatchSpec:
    build: str
    file_size: int
    offset: int
    original: bytes
    replacement: bytes
    clean_sha256: str
    patched_sha256: str
    additional_patches: tuple[BytePatch, ...] = ()
    legacy_patched_sha256: str | None = None

    def __post_init__(self) -> None:
        previous_end = -1
        for patch in sorted(self.patches, key=lambda item: item.offset):
            if patch.offset < previous_end:
                raise ValueError("Patch ranges cannot overlap")
            if patch.offset + len(patch.original) > self.file_size:
                raise ValueError("Patch range is outside the executable")
            previous_end = patch.offset + len(patch.original)

    @property
    def patches(self) -> tuple[BytePatch, ...]:
        access_gate = BytePatch("access_gate", self.offset, self.original, self.replacement)
        return (access_gate, *self.additional_patches)


PHOENIX_0_1_0_2208 = PatchSpec(
    build="0.1.0.2208",
    file_size=518_388_664,
    offset=0x49B3DFB,
    original=bytes.fromhex("55 56 57"),
    replacement=bytes.fromhex("B0 02 C3"),
    clean_sha256="F4186CF28CB5289C0E6764DE11EEF8F91CB205B72284050582AA29B3C0E5CA33",
    patched_sha256="03F3F33A75A088FCCD6CAF1D86923BF35A6D1ED07DFD72816BED04186066BB67",
    additional_patches=(
        BytePatch(
            name="build_expiry",
            offset=0x7FE5B60,
            original=bytes.fromhex("0F B6 42 11 48 83 F8 03"),
            replacement=bytes.fromhex("31 C0 89 01 48 89 C8 C3"),
        ),
    ),
    legacy_patched_sha256="4E3E6A433C059171FBABBE9E25AD1EE000F7713499FE08C0494CD9B7F9B59215",
)


@dataclass(frozen=True)
class Inspection:
    executable: Path
    state: PatchState
    size: int | None
    sha256: str | None
    running_pids: tuple[int, ...]
    backup_path: Path
    backup_valid: bool


@dataclass(frozen=True)
class PatchResult:
    changed: bool
    message: str
    inspection: Inspection


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _normalized_path(path: str | Path) -> str:
    value = str(path)
    if value.startswith("\\\\?\\"):
        value = value[4:]
    return os.path.normcase(os.path.abspath(value))


def find_running_instances(executable: Path) -> tuple[int, ...]:
    if sys.platform != "win32":
        return ()

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not snapshot or snapshot == invalid_handle:
        raise PatcherError(f"Could not enumerate processes (Win32 error {ctypes.get_last_error()})")

    target = _normalized_path(executable)
    matches: list[int] = []
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        success = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while success:
            if entry.szExeFile.lower() == executable.name.lower():
                process = kernel32.OpenProcess(0x1000, False, entry.th32ProcessID)
                if process:
                    try:
                        buffer = ctypes.create_unicode_buffer(32768)
                        length = wintypes.DWORD(len(buffer))
                        if kernel32.QueryFullProcessImageNameW(
                            process, 0, buffer, ctypes.byref(length)
                        ):
                            if _normalized_path(buffer.value) == target:
                                matches.append(entry.th32ProcessID)
                    finally:
                        kernel32.CloseHandle(process)
            success = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return tuple(sorted(matches))


def discover_executable() -> Path:
    candidates = [DEFAULT_EXECUTABLE]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "DiscordPhoenix" / "app" / "Discord.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    if DEFAULT_EXECUTABLE.is_file():
        return DEFAULT_EXECUTABLE
    raise PhoenixNotFoundError(
        "Discord Phoenix was not found. Select its app\\Discord.exe file manually."
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _atomic_bytes_write(path: Path, value: bytes) -> None:
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _atomic_json_write(path: Path, value: dict) -> None:
    _atomic_bytes_write(path, json.dumps(value, indent=2).encode("utf-8"))


class PhoenixPatcher:
    def __init__(
        self,
        executable: Path,
        backup_dir: Path | None = None,
        spec: PatchSpec = PHOENIX_0_1_0_2208,
        process_finder: Callable[[Path], tuple[int, ...]] = find_running_instances,
        notification_manager: object | None = None,
    ) -> None:
        self.executable = executable.expanduser().absolute()
        self.spec = spec
        self.install_root = (
            self.executable.parent.parent
            if self.executable.parent.name.lower() == "app"
            else self.executable.parent
        )
        self.device_prefs_path = self.install_root / "device_prefs.json"
        self.backup_dir = backup_dir or self.install_root / "patcher-backups" / spec.clean_sha256[:16]
        self.backup_path = self.backup_dir / "Discord.exe"
        self.manifest_path = self.backup_dir / "manifest.json"
        self._process_finder = process_finder
        self._notification_manager = notification_manager

    def _get_notification_manager(self):
        if self._notification_manager is None:
            from .notifications import NotificationManager

            self._notification_manager = NotificationManager(self.install_root, self.executable)
        return self._notification_manager

    def _enable_notification_fix(self) -> None:
        try:
            self._get_notification_manager().enable()
        except (OSError, PatcherError) as error:
            raise PatcherError(f"The additional application fixes could not be applied: {error}") from error

    def _disable_notification_fix(self) -> None:
        try:
            self._get_notification_manager().disable()
        except (OSError, PatcherError) as error:
            raise PatcherError(
                f"The original EXE was restored, but companion cleanup failed: {error}"
            ) from error

    def inspect(self) -> Inspection:
        running = self._process_finder(self.executable)
        if not self.executable.is_file():
            return Inspection(
                self.executable, PatchState.MISSING, None, None, running, self.backup_path, False
            )
        size = self.executable.stat().st_size
        digest = sha256_file(self.executable)
        if size == self.spec.file_size and digest == self.spec.clean_sha256:
            state = PatchState.CLEAN
        elif size == self.spec.file_size and digest in (
            self.spec.patched_sha256,
            self.spec.legacy_patched_sha256,
        ):
            state = PatchState.PATCHED
        else:
            state = PatchState.UNKNOWN
        return Inspection(
            self.executable,
            state,
            size,
            digest,
            running,
            self.backup_path,
            self._backup_is_valid(),
        )

    def _backup_is_valid(self) -> bool:
        return self.backup_path.is_file() and sha256_file(self.backup_path) == self.spec.clean_sha256

    def _ensure_not_running(self) -> None:
        pids = self._process_finder(self.executable)
        if pids:
            joined = ", ".join(str(pid) for pid in pids)
            raise PhoenixRunningError(
                f"Discord Phoenix is still running (PID {joined}). Exit it completely, including the system tray, then retry."
            )

    def _check_bytes(self, expected: bytes, *, offset: int | None = None) -> None:
        patch_offset = self.spec.offset if offset is None else offset
        with self.executable.open("rb") as handle:
            handle.seek(patch_offset)
            actual = handle.read(len(expected))
        if actual != expected:
            raise UnsupportedBuildError(
                f"Patch signature mismatch at 0x{patch_offset:X}; no bytes were changed."
            )

    def _write_patch_bytes(self, value: bytes, *, offset: int | None = None) -> None:
        patch_offset = self.spec.offset if offset is None else offset
        with self.executable.open("r+b") as handle:
            handle.seek(patch_offset)
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())

    def _create_backup(self) -> None:
        if not self._backup_is_valid():
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            temporary = self.backup_dir / f"Discord.exe.{uuid.uuid4().hex}.tmp"
            try:
                shutil.copy2(self.executable, temporary)
                if sha256_file(temporary) != self.spec.clean_sha256:
                    raise BackupError("The backup failed SHA-256 verification; Phoenix was not changed.")
                os.replace(temporary, self.backup_path)
            finally:
                if temporary.exists():
                    temporary.unlink()
        manifest = {
            "tool_version": TOOL_VERSION,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "build": self.spec.build,
            "executable": str(self.executable),
            "file_size": self.spec.file_size,
            "patch_offset": f"0x{self.spec.offset:X}",
            "original_bytes": self.spec.original.hex(),
            "replacement_bytes": self.spec.replacement.hex(),
            "additional_patches": [
                {
                    "name": patch.name,
                    "patch_offset": f"0x{patch.offset:X}",
                    "original_bytes": patch.original.hex(),
                    "replacement_bytes": patch.replacement.hex(),
                }
                for patch in self.spec.additional_patches
            ],
            "clean_sha256": self.spec.clean_sha256,
            "patched_sha256": self.spec.patched_sha256,
            "legacy_patched_sha256": self.spec.legacy_patched_sha256,
            "backup_file": self.backup_path.name,
        }
        _atomic_json_write(self.manifest_path, manifest)

    def fix_minimized_launch(self) -> bool:
        """Clear only Phoenix's saved minimized flag while Phoenix is closed."""
        self._ensure_not_running()
        if not self.device_prefs_path.is_file():
            return False
        original_text = self.device_prefs_path.read_bytes()
        try:
            document = json.loads(original_text.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PatcherError(f"Could not parse {self.device_prefs_path}: {error}")
        if not isinstance(document, dict):
            return False

        key = "desktop.window_state"
        saved = document.get(key)
        saved_as_string = isinstance(saved, str)
        try:
            window_state = json.loads(saved) if saved_as_string else saved
        except json.JSONDecodeError as error:
            raise PatcherError(f"Could not parse {key}: {error}")
        if not isinstance(window_state, dict) or window_state.get("minimized") is not True:
            return False

        window_state["minimized"] = False
        document[key] = (
            json.dumps(window_state, ensure_ascii=False, separators=(",", ":"))
            if saved_as_string
            else window_state
        )
        backup = self.device_prefs_path.with_name(
            f"{self.device_prefs_path.name}.before-phoenix-patcher"
        )
        if not backup.exists():
            _atomic_bytes_write(backup, original_text)
        encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if original_text.startswith(b"\xef\xbb\xbf"):
            encoded = b"\xef\xbb\xbf" + encoded
        _atomic_bytes_write(self.device_prefs_path, encoded)
        return True

    def _window_fix_message(self) -> str:
        try:
            if self.fix_minimized_launch():
                return " Saved minimized-window state was cleared."
        except (OSError, PatcherError) as error:
            return f" Window-state fix was skipped: {error}"
        return ""

    def patch(self) -> PatchResult:
        self._ensure_not_running()
        inspection = self.inspect()
        upgrading_legacy = (
            self.spec.legacy_patched_sha256 is not None
            and inspection.sha256 == self.spec.legacy_patched_sha256
        )
        if inspection.state == PatchState.PATCHED and not upgrading_legacy:
            message = "Phoenix fixes are applied and verified." + self._window_fix_message()
            self._enable_notification_fix()
            return PatchResult(False, message, inspection)
        if inspection.state == PatchState.MISSING:
            raise PhoenixNotFoundError(f"Executable not found: {self.executable}")
        if inspection.state not in (PatchState.CLEAN, PatchState.PATCHED):
            raise UnsupportedBuildError(
                "This EXE does not match the supported clean or patched build. "
                f"Supported build: {self.spec.build}. Actual SHA-256: {inspection.sha256}. No bytes were changed."
            )
        patches = self.spec.additional_patches if upgrading_legacy else self.spec.patches
        if not patches:
            raise UnsupportedBuildError("This patched EXE is not a recognized upgrade path.")
        for patch in patches:
            self._check_bytes(patch.original, offset=patch.offset)
        self._create_backup()
        attempted: list[BytePatch] = []
        try:
            for patch in patches:
                attempted.append(patch)
                self._write_patch_bytes(patch.replacement, offset=patch.offset)
            final = self.inspect()
            if final.state != PatchState.PATCHED or final.sha256 != self.spec.patched_sha256:
                raise PatcherError("Post-patch SHA-256 verification failed.")
        except Exception:
            for patch in reversed(attempted):
                try:
                    self._write_patch_bytes(patch.original, offset=patch.offset)
                except OSError:
                    pass
            raise
        message = f"Fixes applied permanently. Original backup: {self.backup_path}"
        message += self._window_fix_message()
        self._enable_notification_fix()
        return PatchResult(True, message, final)

    def restore(self) -> PatchResult:
        self._ensure_not_running()
        inspection = self.inspect()
        if inspection.state == PatchState.CLEAN:
            self._disable_notification_fix()
            return PatchResult(False, "Phoenix is already using the original clean EXE.", inspection)
        if inspection.state == PatchState.MISSING:
            raise PhoenixNotFoundError(f"Executable not found: {self.executable}")
        if inspection.state != PatchState.PATCHED:
            raise UnsupportedBuildError(
                "Restore refused: the current EXE is not the exact patched build. "
                "This protects a newer Phoenix update from being overwritten."
            )
        if not self._backup_is_valid():
            raise BackupError(f"A verified original backup is required but was not found at {self.backup_path}")
        restoring_legacy = inspection.sha256 == self.spec.legacy_patched_sha256
        patches = self.spec.patches[:1] if restoring_legacy else self.spec.patches
        for patch in patches:
            self._check_bytes(patch.replacement, offset=patch.offset)
        attempted: list[BytePatch] = []
        try:
            for patch in patches:
                attempted.append(patch)
                self._write_patch_bytes(patch.original, offset=patch.offset)
            final = self.inspect()
            if final.state != PatchState.CLEAN:
                raise PatcherError("Post-restore SHA-256 verification failed.")
        except Exception:
            for patch in reversed(attempted):
                try:
                    self._write_patch_bytes(patch.replacement, offset=patch.offset)
                except OSError:
                    pass
            raise
        self._disable_notification_fix()
        return PatchResult(True, "Original Phoenix EXE restored and verified.", final)

    def launch(self) -> None:
        if not self.executable.is_file():
            raise PhoenixNotFoundError(f"Executable not found: {self.executable}")
        if not self._process_finder(self.executable):
            try:
                self.fix_minimized_launch()
            except (OSError, PatcherError):
                pass
        subprocess.Popen([str(self.executable)], cwd=str(self.executable.parent))
