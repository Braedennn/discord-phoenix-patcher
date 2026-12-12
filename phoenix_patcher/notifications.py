from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import logging
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .core import (
    PatcherError,
    _atomic_json_write,
    discover_executable,
    find_running_instances,
    sha256_file,
)
from .notification_cache import (
    AccountCache,
    CacheError,
    PhoenixCacheMonitor,
    ToastMessage,
    discover_account_cache,
)

AUTOSTART_VALUE = "PhoenixNotifications"
APP_USER_MODEL_ID = "com.discord.libdiscord"
ACTIVATION_SCHEME = "phoenix-patcher"
NOTIFICATION_SOUND_NAME = "discord-message.wav"
DESKTOP_IDLE_TIMEOUT_SECONDS = 60
NOTIFICATION_POLL_INTERVAL_SECONDS = 0.5


def desktop_is_idle(timeout_seconds: int = DESKTOP_IDLE_TIMEOUT_SECONDS) -> bool:
    if sys.platform != "win32":
        return False

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = ctypes.c_bool
        kernel32.GetTickCount.restype = ctypes.c_uint
        info = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO), dwTime=0)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return False
        idle_milliseconds = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
        return idle_milliseconds >= timeout_seconds * 1000
    except (AttributeError, OSError, ValueError):
        return False


def bundled_notification_sound() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "assets" / NOTIFICATION_SOUND_NAME


class NotificationError(PatcherError):
    pass


@dataclass(frozen=True)
class NotificationStatus:
    enabled: bool
    autostart: bool
    running_pids: tuple[int, ...]
    companion_path: Path
    data_dir: Path
    heartbeat: str | None
    last_error: str | None
    notified_count: int


def notification_activation_url(launch_url: str) -> str:
    return f"{ACTIVATION_SCHEME}://activate?{urlencode({'target': launch_url})}"


def activate_notification(executable: Path, activation_url: str) -> None:
    """Forward a validated notification destination directly to Phoenix."""
    parsed = urlsplit(activation_url)
    targets = parse_qs(parsed.query).get("target", [])
    target = targets[0] if len(targets) == 1 else ""
    if (
        parsed.scheme != ACTIVATION_SCHEME
        or parsed.netloc != "activate"
        or not target.startswith("discord://-/channels/")
    ):
        raise NotificationError("The notification activation link is invalid.")
    channel_parts = target.removeprefix("discord://-/channels/").split("/")
    if (
        len(channel_parts) != 3
        or channel_parts[0] != "@me" and not channel_parts[0].isdigit()
        or not channel_parts[1].isdigit()
        or not channel_parts[2].isdigit()
    ):
        raise NotificationError("The notification destination is invalid.")
    if not executable.is_file():
        raise NotificationError(f"Phoenix was not found at {executable}")
    subprocess.Popen(
        [str(executable), "--url", "--", target],
        cwd=str(executable.parent),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def build_toast_xml(message: ToastMessage) -> bytes:
    toast = ET.Element("toast", {"duration": "short"})
    if message.launch_url:
        toast.set("activationType", "protocol")
        toast.set("launch", notification_activation_url(message.launch_url))
    visual = ET.SubElement(toast, "visual")
    binding = ET.SubElement(visual, "binding", {"template": "ToastGeneric"})
    ET.SubElement(binding, "text").text = message.title
    ET.SubElement(binding, "text").text = message.body
    if message.attribution:
        ET.SubElement(binding, "text", {"placement": "attribution"}).text = message.attribution
    # Windows only supports packaged ms-appx audio for unpackaged WinRT toasts.
    # Keep the toast silent and play the bundled Discord WAV through the companion.
    ET.SubElement(toast, "audio", {"silent": "true"})
    return ET.tostring(toast, encoding="utf-8", xml_declaration=True)


class WindowsToastSender:
    """Reuse one WinRT toast worker and play each Discord sound without blocking it."""

    def __init__(self, sound_path: Path | None = None) -> None:
        self.sound_path = sound_path or bundled_notification_sound()
        self._process: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()

    @staticmethod
    def _read_output(stream, responses: queue.Queue[str | None]) -> None:
        try:
            for line in stream:
                responses.put(line.rstrip("\r\n"))
        finally:
            responses.put(None)

    def _wait_locked(self, expected: str) -> None:
        if self._responses is None:
            raise NotificationError("The Windows toast worker is not available.")
        deadline = time.monotonic() + 20
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NotificationError("The Windows toast worker timed out.")
            try:
                response = self._responses.get(timeout=remaining)
            except queue.Empty as error:
                raise NotificationError("The Windows toast worker timed out.") from error
            if response is None:
                raise NotificationError("The Windows toast worker exited unexpectedly.")
            response = response.strip()
            if response == expected:
                return
            if response == "ERROR":
                raise NotificationError("Windows rejected the toast notification.")

    def _start_locked(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self._close_locked()
        script = f"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] | Out-Null
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APP_USER_MODEL_ID}')
[Console]::Out.WriteLine('READY')
[Console]::Out.Flush()
while (($line = [Console]::In.ReadLine()) -ne $null) {{
    try {{
        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
        $xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)))
        $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
        $notifier.Show($toast)
        [Console]::Out.WriteLine('OK')
    }} catch {{
        [Console]::Out.WriteLine('ERROR')
    }}
    [Console]::Out.Flush()
}}
"""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        powershell = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        try:
            process = subprocess.Popen(
                [
                    str(powershell),
                    "-NoProfile",
                    "-NonInteractive",
                    "-EncodedCommand",
                    encoded,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            raise NotificationError(f"Could not start the Windows toast worker: {error}") from error
        responses: queue.Queue[str | None] = queue.Queue()
        self._process = process
        self._responses = responses
        self._reader = threading.Thread(
            target=self._read_output,
            args=(process.stdout, responses),
            name="phoenix-toast-worker-output",
            daemon=True,
        )
        self._reader.start()
        try:
            self._wait_locked("READY")
        except NotificationError:
            self._close_locked()
            raise

    def _close_locked(self) -> None:
        process = self._process
        reader = self._reader
        self._process = None
        self._responses = None
        self._reader = None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        try:
            if process.poll() is None:
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
        if reader is not None and reader.is_alive():
            reader.join(timeout=1)

    def prepare(self) -> None:
        if sys.platform != "win32":
            raise NotificationError("Windows toast notifications require Windows.")
        with self._lock:
            self._start_locked()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def send(self, message: ToastMessage) -> None:
        if not self.sound_path.is_file():
            raise NotificationError(f"Discord notification sound was not found at {self.sound_path}")
        payload = base64.b64encode(build_toast_xml(message)).decode("ascii")
        self.prepare()
        with self._lock:
            process = self._process
            if process is None or process.stdin is None:
                raise NotificationError("The Windows toast worker is not available.")
            try:
                process.stdin.write(payload + "\n")
                process.stdin.flush()
            except OSError as error:
                self._close_locked()
                raise NotificationError(f"Could not submit the Windows toast: {error}") from error

            import winsound

            try:
                # Start playback alongside WinRT submission; do not serialize the two.
                winsound.PlaySound(
                    str(self.sound_path),
                    winsound.SND_FILENAME | winsound.SND_NODEFAULT | winsound.SND_ASYNC,
                )
            except RuntimeError as error:
                self._close_locked()
                raise NotificationError(f"Could not play the Discord notification sound: {error}") from error
            try:
                self._wait_locked("OK")
            except NotificationError:
                self._close_locked()
                raise


class NotificationManager:
    def __init__(self, install_root: Path, phoenix_executable: Path | None = None) -> None:
        self.install_root = install_root.expanduser().absolute()
        self.phoenix_executable = (
            phoenix_executable.expanduser().absolute()
            if phoenix_executable
            else self.install_root / "app" / "Discord.exe"
        )
        self.data_dir = self.install_root / "patcher-notifications"
        self.companion_path = self.data_dir / "PhoenixNotifications.exe"
        self.sound_path = self.data_dir / NOTIFICATION_SOUND_NAME
        self.config_path = self.data_dir / "config.json"
        self.state_path = self.data_dir / "cursor.json"
        self.runtime_path = self.data_dir / "service.json"
        self.log_path = self.data_dir / "notifications.log"

    def _config(self) -> dict:
        try:
            value = json.loads(self.config_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def enabled(self) -> bool:
        return self._config().get("enabled") is True

    def _write_enabled(self, enabled: bool) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _atomic_json_write(
            self.config_path,
            {
                "enabled": enabled,
                "scope": "mentions_and_dms",
                "poll_interval_seconds": NOTIFICATION_POLL_INTERVAL_SECONDS,
            },
        )

    def _runtime(self) -> dict:
        try:
            value = json.loads(self.runtime_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _pid_exists(pid: int) -> bool:
        if pid <= 0 or sys.platform != "win32":
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True

    def _running_pids(self, runtime: dict) -> tuple[int, ...]:
        if self.companion_path.is_file() and sys.platform == "win32":
            try:
                running = find_running_instances(self.companion_path)
                if running:
                    return running
            except PatcherError:
                pass
        try:
            pid = int(runtime.get("pid", 0))
            heartbeat = datetime.fromisoformat(str(runtime.get("heartbeat", "")))
            age = abs((datetime.now(timezone.utc) - heartbeat).total_seconds())
        except (TypeError, ValueError):
            return ()
        return (pid,) if age <= 15 and self._pid_exists(pid) else ()

    def _autostart_enabled(self) -> bool:
        if sys.platform != "win32":
            return False
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_READ,
            ) as key:
                value, _kind = winreg.QueryValueEx(key, AUTOSTART_VALUE)
                return bool(value)
        except FileNotFoundError:
            return False
        except OSError as error:
            raise NotificationError(f"Could not read notification startup registration: {error}")

    def status(self) -> NotificationStatus:
        runtime = self._runtime()
        try:
            count = max(0, int(runtime.get("notified_count", 0)))
        except (TypeError, ValueError):
            count = 0
        return NotificationStatus(
            enabled=self.enabled(),
            autostart=self._autostart_enabled(),
            running_pids=self._running_pids(runtime),
            companion_path=self.companion_path,
            data_dir=self.data_dir,
            heartbeat=str(runtime.get("heartbeat")) if runtime.get("heartbeat") else None,
            last_error=str(runtime.get("last_error")) if runtime.get("last_error") else None,
            notified_count=count,
        )

    def _command(self, mode: str = "notifications-run") -> list[str]:
        executable = Path(sys.executable).absolute()
        if getattr(sys, "frozen", False):
            return [
                str(self.companion_path),
                "--path",
                str(self.phoenix_executable),
                mode,
            ]
        pythonw = executable.with_name("pythonw.exe")
        interpreter = pythonw if pythonw.is_file() else executable
        entry = Path(__file__).resolve().parent.parent / "PhoenixPatcher.py"
        return [
            str(interpreter),
            str(entry),
            "--path",
            str(self.phoenix_executable),
            mode,
        ]

    def _set_autostart(self) -> None:
        if sys.platform != "win32":
            raise NotificationError("Notification startup registration requires Windows.")
        import winreg

        command = subprocess.list2cmdline(self._command())
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, AUTOSTART_VALUE, 0, winreg.REG_SZ, command)

    @staticmethod
    def _remove_autostart() -> None:
        if sys.platform != "win32":
            return
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.DeleteValue(key, AUTOSTART_VALUE)
        except FileNotFoundError:
            pass

    def _set_activation_handler(self) -> None:
        if sys.platform != "win32":
            raise NotificationError("Notification activation requires Windows.")
        import winreg

        root = rf"Software\Classes\{ACTIVATION_SCHEME}"
        command = subprocess.list2cmdline(self._command("notifications-activate")) + ' "%1"'
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, root, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, None, 0, winreg.REG_SZ, "URL:Phoenix Patcher notification")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, root + r"\shell\open\command", 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, None, 0, winreg.REG_SZ, command)

    @staticmethod
    def _remove_activation_handler() -> None:
        if sys.platform != "win32":
            return
        import winreg

        root = rf"Software\Classes\{ACTIVATION_SCHEME}"
        for path in (
            root + r"\shell\open\command",
            root + r"\shell\open",
            root + r"\shell",
            root,
        ):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
            except FileNotFoundError:
                pass

    def _install_sound(self) -> None:
        source = bundled_notification_sound()
        if not source.is_file():
            raise NotificationError(f"Bundled Discord notification sound is missing: {source}")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.sound_path.is_file() and sha256_file(source) == sha256_file(self.sound_path):
            return
        temporary = self.data_dir / f"{NOTIFICATION_SOUND_NAME}.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copy2(source, temporary)
            if sha256_file(source) != sha256_file(temporary):
                raise NotificationError("The installed Discord notification sound failed verification.")
            os.replace(temporary, self.sound_path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _install_companion(self) -> None:
        if not getattr(sys, "frozen", False):
            return
        source = Path(sys.executable).absolute()
        if source == self.companion_path.absolute():
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.companion_path.is_file() and sha256_file(source) == sha256_file(self.companion_path):
            return
        if self._running_pids(self._runtime()):
            self._write_enabled(False)
            if not self._wait_for_stop(6):
                raise NotificationError(
                    "The existing notification companion did not exit; close it and retry."
                )
        temporary = self.data_dir / f"PhoenixNotifications.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copy2(source, temporary)
            if sha256_file(source) != sha256_file(temporary):
                raise NotificationError("The installed notification companion failed verification.")
            os.replace(temporary, self.companion_path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _wait_for_stop(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._running_pids(self._runtime()):
                return True
            time.sleep(0.2)
        return not self._running_pids(self._runtime())

    def _start(self) -> None:
        command = self._command()
        with open(os.devnull, "r+b") as null:
            subprocess.Popen(
                command,
                cwd=str(self.install_root),
                stdin=null,
                stdout=null,
                stderr=null,
                close_fds=True,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                ),
            )

    def enable(self) -> NotificationStatus:
        discover_account_cache(self.install_root)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._install_sound()
        self._install_companion()
        self._write_enabled(True)
        try:
            self._set_activation_handler()
            self._set_autostart()
            if not self._running_pids(self._runtime()):
                self._start()
        except Exception:
            self._write_enabled(False)
            self._remove_autostart()
            self._remove_activation_handler()
            raise
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status = self.status()
            if status.running_pids:
                return status
            time.sleep(0.2)
        raise NotificationError(
            f"The notification companion did not report a healthy start. See {self.log_path}"
        )

    def disable(self) -> NotificationStatus:
        self._write_enabled(False)
        self._remove_autostart()
        self._remove_activation_handler()
        self._wait_for_stop(5)
        return self.status()

    def test_toast(self) -> None:
        sender = WindowsToastSender(self.sound_path)
        try:
            sender.send(
                ToastMessage(
                    "Phoenix Notifications",
                    "Test successful — new mentions and direct messages will appear here.",
                    "DND remains suppressed",
                    None,
                )
            )
        finally:
            sender.close()


class NotificationService:
    def __init__(self, manager: NotificationManager) -> None:
        self.manager = manager
        self.stop_event = threading.Event()
        self.notified_count = 0
        self._kernel32 = None
        self.logger = logging.getLogger("phoenix.notifications")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

    def _configure_logging(self) -> None:
        if self.logger.handlers:
            return
        self.manager.data_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            self.manager.log_path, maxBytes=256_000, backupCount=1, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.logger.addHandler(handler)

    def _write_runtime(self, state: str, error: str | None = None) -> None:
        _atomic_json_write(
            self.manager.runtime_path,
            {
                "pid": os.getpid(),
                "state": state,
                "heartbeat": datetime.now(timezone.utc).isoformat(),
                "notified_count": self.notified_count,
                "last_error": error,
            },
        )

    def _acquire_mutex(self) -> int | None:
        if sys.platform != "win32":
            return None
        identity = str(self.manager.install_root).casefold().encode("utf-8")
        suffix = hashlib.sha256(identity).hexdigest()[:20]
        name = "Local\\PhoenixNotifications-" + suffix
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        self._kernel32 = kernel32
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            raise NotificationError(f"Could not create the notification mutex ({ctypes.get_last_error()}).")
        if ctypes.get_last_error() == 183:
            kernel32.CloseHandle(handle)
            return None
        return handle

    def run(self) -> int:
        if not self.manager.enabled():
            return 0
        self._configure_logging()
        handle = self._acquire_mutex()
        if handle is None and sys.platform == "win32":
            return 0
        account: AccountCache | None = None
        monitor: PhoenixCacheMonitor | None = None
        sender = WindowsToastSender(self.manager.sound_path)
        last_error: str | None = None
        last_heartbeat = 0.0
        try:
            self.logger.info("Notification companion started")
            self._write_runtime("starting")
            while self.manager.enabled() and not self.stop_event.is_set():
                try:
                    if account is None or monitor is None:
                        account = discover_account_cache(self.manager.install_root)
                        monitor = PhoenixCacheMonitor(account, self.manager.state_path)
                        monitor.baseline()
                        self.logger.info("Watching the Phoenix message cache")
                    sender.prepare()
                    delivered = monitor.poll(sender.send, suppress=desktop_is_idle())
                    self.notified_count += delivered
                    if (
                        delivered
                        or last_error is not None
                        or time.monotonic() - last_heartbeat >= 5
                    ):
                        self._write_runtime("running")
                        last_heartbeat = time.monotonic()
                    last_error = None
                except (OSError, CacheError, NotificationError, ValueError, sqlite3.Error) as error:
                    error_text = str(error)
                    if error_text != last_error:
                        self.logger.error("%s", error_text)
                    last_error = error_text
                    self._write_runtime("waiting" if account is None else "degraded", last_error)
                    last_heartbeat = time.monotonic()
                    if isinstance(error, (OSError, sqlite3.Error)):
                        account = None
                        monitor = None
                self.stop_event.wait(NOTIFICATION_POLL_INTERVAL_SECONDS)
        except Exception as error:
            last_error = str(error)
            self.logger.exception("Notification companion stopped unexpectedly")
            self._write_runtime("error", last_error)
            return 1
        finally:
            sender.close()
            self.logger.info("Notification companion stopped")
            try:
                self._write_runtime("stopped", last_error)
            except OSError:
                pass
            if handle is not None and self._kernel32 is not None:
                self._kernel32.CloseHandle(handle)
            for handler in list(self.logger.handlers):
                handler.close()
                self.logger.removeHandler(handler)
        return 0


def run_service(executable: Path | None = None) -> int:
    executable = (executable or discover_executable()).absolute()
    install_root = (
        executable.parent.parent if executable.parent.name.lower() == "app" else executable.parent
    )
    return NotificationService(NotificationManager(install_root, executable)).run()
