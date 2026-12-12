# Discord Phoenix Patcher

**A polished, one-click Windows utility that keeps Discord Phoenix working the way it should.**

Apply persistent access-gate and build-expiry fixes, restore mention and direct-message desktop notifications with DND suppression, and repair minimized-at-launch behavior through one carefully verified workflow.

<p align="center">
  <a href="https://github.com/Braedennn/discord-phoenix-patcher/releases/latest">
    <img alt="Download Phoenix Patcher" src="https://img.shields.io/badge/Download-Phoenix_Patcher-8b5cf6?style=for-the-badge&logo=windows&logoColor=white">
  </a>
  <img alt="Platform" src="https://img.shields.io/badge/Windows_10%2F11-64--bit-151a23?style=for-the-badge">
  <img alt="License" src="https://img.shields.io/badge/License-MIT-151a23?style=for-the-badge">
</p>

<p align="center">
  <img src="docs/assets/phoenix-patcher-ui.png" alt="Phoenix Patcher for Discord Phoenix on Windows" width="880">
</p>

## Download and use

1. Download **[PhoenixPatcher.exe](https://github.com/Braedennn/discord-phoenix-patcher/releases/latest/download/PhoenixPatcher.exe)** from the latest release.
2. Close Discord Phoenix completely, including its system-tray icon.
3. Open `PhoenixPatcher.exe`. The default installation is detected automatically.
4. Click **Apply fixes**.
5. Launch Phoenix normally. No patcher window or manual setup is needed next time.

The executable is not code-signed, so Windows SmartScreen may ask for confirmation. Allow approximately 500 MB of free space for the verified original-executable backup.

## What the fix includes

- **Persistent access repair** — a minimal three-byte on-disk patch for the supported native Phoenix build. It survives application and Windows restarts.
- **Build-expiry removal** — the native expiry check always returns the normal valid state, preventing both the blocking **Build expired** screen and advance warnings to update to a newer build. The supported Phoenix build remains usable without changing its version or build date.
- **Desktop notifications** — fresh, unread direct messages, group DMs, direct mentions, role mentions, and effective `@everyone` / `@here` mentions produce native Windows toasts with Discord's classic message ping. Server and channel permissions are resolved so mass-mention text that could not actually ping the channel is ignored. Do Not Disturb, active mutes, read messages, and your own messages are respected. Messages loaded from server history are never toasted, and messages received while the PC has been idle for at least 60 seconds are discarded instead of replaying a toast backlog on resume. A persistent toast worker, immediate asynchronous sound playback, and 0.5-second cache polling keep delivery fast and synchronized.
- **Normal launch restoration** — clears Phoenix's saved minimized-window flag without discarding the rest of your window layout.
- **Automatic discovery** — finds the standard Phoenix installation and also supports a custom `Discord.exe` path.
- **Safe restore** — restores the exact original executable, disables the notification companion, and removes its startup registration.

Everything is applied through **Apply fixes**. There are no separate notification settings to configure.

## Safety and privacy

- The exact clean build is identified by file size and SHA-256 before any write.
- A full original `Discord.exe` is backed up and hash-verified before patching.
- The resulting patched executable must match the expected SHA-256.
- Unknown, modified, or newer Phoenix builds are rejected rather than patched with stale offsets.
- Phoenix must be fully closed before its executable can be changed.
- Patching and reapplying are idempotent; restoring refuses to overwrite an unknown executable.
- The notification companion reads Phoenix's local SQLite cache **read-only**. It does not read `accounts.json`, copy tokens, or open another Discord session.
- Message bodies are not written to logs. Only a database cursor and non-content service health state are stored.
- Toasts are delivered locally through Windows' built-in notification platform. Their generic Windows audio is disabled, and the companion plays the bundled Discord message sound once per toast.
- Toast clicks use a private `phoenix-patcher://` activation handler that forwards the exact channel/message destination directly to Phoenix. The system-wide `discord://` association is never changed.

The three-byte executable modification invalidates Phoenix's original Authenticode signature. The signed original remains in the verified backup.

### Local files

```text
%LOCALAPPDATA%\DiscordPhoenix\patcher-backups\F4186CF28CB5289C\
%LOCALAPPDATA%\DiscordPhoenix\patcher-notifications\
```

The notification companion registers only the current user's `PhoenixNotifications` startup value and the private `phoenix-patcher://` activation handler. **Restore original** disables the companion and removes both registrations.

## Supported Phoenix build

| Property | Value |
| --- | --- |
| Version | `0.1.0.2208` |
| Executable size | `518,388,664` bytes |
| Clean SHA-256 | `F4186CF28CB5289C0E6764DE11EEF8F91CB205B72284050582AA29B3C0E5CA33` |
| Current patched SHA-256 | `03F3F33A75A088FCCD6CAF1D86923BF35A6D1ED07DFD72816BED04186066BB67` |
| v1.1.3 patched SHA-256 | `4E3E6A433C059171FBABBE9E25AD1EE000F7713499FE08C0494CD9B7F9B59215` |
| Access-gate patch | `0x49B3DFB`: `55 56 57` → `B0 02 C3` (`mov al, 2; ret`) |
| Build-expiry patch | `0x7FE5B60`: `0F B6 42 11 48 83 F8 03` → `31 C0 89 01 48 89 C8 C3` (return the valid expiry state) |

Phoenix `0.1.0.2208` is a native Rust/GPUI application, not an Electron/ASAR build. **Apply fixes** upgrades both clean and v1.1.3-patched executables, reuses the verified clean backup, and verifies the final hash. **Restore original** works from either patched generation. A Phoenix update can replace `Discord.exe`; this release deliberately refuses unknown updated binaries.

## Restore

Close Phoenix completely, open the patcher, and click **Restore original**. The patcher verifies the patched input, restores the original bytes, verifies the clean hash, and disables the notification companion.

## Command line

The GUI executable and source module support the same primary commands:

```powershell
# Inspect without changing anything
python -m phoenix_patcher status

# Auto-detect, back up, and apply every fix
python -m phoenix_patcher patch

# Apply every fix, then launch Phoenix
python -m phoenix_patcher patch --launch

# Clear only a saved minimized-at-launch state
python -m phoenix_patcher fix-window

# Restore the original and disable the companion
python -m phoenix_patcher restore

# Launch Phoenix
python -m phoenix_patcher launch

# Use a non-default installation
python -m phoenix_patcher --path "D:\DiscordPhoenix\app\Discord.exe" status

# Machine-readable status
python -m phoenix_patcher --json status
```

## Build from source

Requirements: 64-bit Windows, Python 3.10+, and Tkinter (included with the standard Windows Python installer).

```powershell
git clone https://github.com/Braedennn/discord-phoenix-patcher.git
cd discord-phoenix-patcher
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-build.txt
.\build.ps1
```

The build script runs the full test suite, compiles the Python modules, and writes the standalone application to `dist\PhoenixPatcher.exe`.

Run tests separately with:

```powershell
python -m unittest discover -s tests -v
```

## Source layout

```text
phoenix_patcher/
  cli.py                  Command-line interface
  core.py                 Discovery, verification, backup, patch, and restore
  gui.py                  Desktop interface
  notification_cache.py   Read-only message, status, and mention processing
  notifications.py        Toast delivery and companion lifecycle
assets/                   Application branding and notification audio
docs/assets/              Documentation screenshot
packaging/                Executable icon and version metadata
tests/                    Synthetic regression tests
PhoenixPatcher.spec       Reproducible PyInstaller configuration
build.ps1                 Test and build workflow
```

## License

Released under the [MIT License](LICENSE).
