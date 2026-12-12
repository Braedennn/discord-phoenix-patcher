from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from phoenix_patcher.notification_cache import (
    AccountCache,
    PhoenixCacheMonitor,
    ToastMessage,
    read_status_from_preloaded_settings,
)
from phoenix_patcher.notifications import (
    ACTIVATION_SCHEME,
    NotificationError,
    WindowsToastSender,
    activate_notification,
    build_toast_xml,
    notification_activation_url,
)


def varint(value: int) -> bytes:
    encoded = bytearray()
    while value > 0x7F:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def field(number: int, value: bytes) -> bytes:
    return varint((number << 3) | 2) + varint(len(value)) + value


def settings_with_status(status: str) -> bytes:
    wrapped = field(1, status.encode())
    status_settings = field(1, wrapped)
    return field(11, status_settings)


class FakeToastProcess:
    def __init__(self, *responses: str) -> None:
        self.stdin = Mock()
        self.stdout = io.StringIO("".join(f"{response}\n" for response in responses))
        self.exited = False

    def poll(self):
        return 0 if self.exited else None

    def wait(self, timeout: float | None = None) -> int:
        self.exited = True
        return 0

    def terminate(self) -> None:
        self.exited = True

    def kill(self) -> None:
        self.exited = True


class PhoenixNotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "cache.sqlite"
        self.connection = sqlite3.connect(self.database)
        for table in (
            "messages",
            "channels",
            "channel_overwrites",
            "guilds",
            "members",
            "read_states",
            "user_guild_settings",
            "user_settings_proto",
        ):
            self.connection.execute(f"CREATE TABLE {table} (k TEXT PRIMARY KEY, v BLOB NOT NULL)")
        self.connection.commit()
        self.account = AccountCache("100", self.database)
        self.monitor = PhoenixCacheMonitor(self.account, self.root / "cursor.json")
        self.deliveries: list[ToastMessage] = []
        self.message_id = 1000
        self.set_status("online")
        self.put_json(
            "channels",
            f"{0:020d}:{200:020d}",
            {"id": "200", "type": 1, "recipients": []},
        )
        self.put_json(
            "channels",
            f"{300:020d}:{400:020d}",
            {"id": "400", "type": 0, "guild_id": "300", "name": "general"},
        )
        self.put_json(
            "guilds",
            f"{300:020d}",
            {
                "properties": {"id": "300", "name": "Test Guild", "owner_id": "999"},
                "roles": [
                    {"id": "300", "name": "@everyone", "permissions": str(1 << 17)},
                    {"id": "500", "name": "Members", "permissions": "0"},
                ],
            },
        )
        self.put_json(
            "members",
            f"{300:020d}:{100:020d}",
            {"user_id": "100", "roles": ["500"]},
        )
        self.put_json(
            "user_guild_settings",
            f"{0:020d}",
            {"muted": False, "channel_overrides": []},
        )
        self.put_json(
            "user_guild_settings",
            f"{300:020d}",
            {
                "muted": False,
                "suppress_everyone": False,
                "suppress_roles": False,
                "message_notifications": 1,
                "channel_overrides": [],
            },
        )
        self.monitor.baseline()

    def tearDown(self) -> None:
        self.connection.close()
        self.temporary.cleanup()

    def put_json(self, table: str, key: str, value: object) -> None:
        encoded = json.dumps(value).encode()
        self.connection.execute(
            f"INSERT OR REPLACE INTO {table} (k, v) VALUES (?, ?)", (key, encoded)
        )
        self.connection.commit()

    def set_status(self, status: str) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO user_settings_proto (k, v) VALUES (?, ?)",
            ("settings.preloaded", settings_with_status(status)),
        )
        self.connection.commit()

    def add_message(
        self,
        *,
        channel: str = "200",
        guild: str | None = None,
        author: str = "900",
        content: str = "Hello",
        mentions: list | None = None,
        roles: list | None = None,
        everyone: bool = False,
        author_roles: list[str] | None = None,
        ack: str | None = None,
        timestamp: str | None = None,
    ) -> str:
        self.message_id += 1
        message_id = str(self.message_id)
        message = {
            "id": message_id,
            "channel_id": channel,
            "author": {"id": author, "username": "test-user", "global_name": "Test User"},
            "content": content,
            "type": 0,
            "mentions": mentions or [],
            "mention_roles": roles or [],
            "mention_everyone": everyone,
            "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        }
        if guild:
            message["guild_id"] = guild
            message["member"] = {"roles": author_roles or []}
        self.put_json("messages", f"{channel}:{message_id}", message)
        if ack is not None:
            self.put_json(
                "read_states",
                f"{int(channel):020d}",
                {"ack_message_id": ack, "last_message_id": message_id},
            )
        return message_id

    def poll(self) -> int:
        return self.monitor.poll(self.deliveries.append)

    def test_baseline_ignores_history_and_formats_direct_message(self) -> None:
        self.add_message(content="Historical")
        self.monitor.baseline()
        self.assertEqual(self.poll(), 0)

        message_id = self.add_message(content="Hello <@100>", mentions=[{"id": "100", "global_name": "Me"}])
        self.assertEqual(self.poll(), 1)
        toast = self.deliveries[0]
        self.assertEqual(toast.title, "Test User")
        self.assertEqual(toast.body, "Hello @Me")
        self.assertEqual(toast.attribution, "Direct message")
        self.assertEqual(toast.launch_url, f"discord://-/channels/@me/200/{message_id}")

    def test_server_history_backfill_never_produces_toasts(self) -> None:
        historical = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        for _ in range(5):
            self.add_message(timestamp=historical)
        self.add_message(
            channel="400",
            guild="300",
            mentions=[{"id": "100"}],
            timestamp=historical,
        )
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.deliveries, [])

        self.add_message(content="Actually new")
        self.assertEqual(self.poll(), 1)
        self.assertEqual(self.deliveries[0].body, "Actually new")

    def test_idle_suppression_consumes_backlog_without_replay(self) -> None:
        self.add_message(content="Arrived while idle")
        self.assertEqual(self.monitor.poll(self.deliveries.append, suppress=True), 0)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.deliveries, [])

        self.add_message(content="Arrived after resume")
        self.assertEqual(self.poll(), 1)
        self.assertEqual(self.deliveries[0].body, "Arrived after resume")

    def test_dnd_suppresses_messages_permanently(self) -> None:
        self.set_status("dnd")
        self.add_message()
        self.assertEqual(self.poll(), 0)
        self.set_status("online")
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.deliveries, [])

    def test_guild_direct_role_and_everyone_mentions(self) -> None:
        self.add_message(channel="400", guild="300", content="No mention")
        self.add_message(
            channel="400",
            guild="300",
            content="Hi <@100>",
            mentions=[{"id": "100", "global_name": "Me"}],
        )
        self.add_message(channel="400", guild="300", content="Role <@&500>", roles=["500"])
        self.add_message(channel="400", guild="300", content="@here", everyone=True)
        self.assertEqual(self.poll(), 3)
        self.assertEqual(self.deliveries[0].body, "Hi @Me")
        self.assertEqual(self.deliveries[1].body, "Role @Members")
        self.assertTrue(all(item.attribution == "Test Guild · #general" for item in self.deliveries))
        self.assertEqual(self.poll(), 0)

    def test_ineffective_everyone_mentions_never_produce_toasts(self) -> None:
        overwrite_key = f"{300:020d}:{400:020d}"
        self.put_json(
            "channel_overwrites",
            overwrite_key,
            [{"id": "300", "type": 0, "allow": "0", "deny": str(1 << 17)}],
        )
        self.add_message(channel="400", guild="300", content="@everyone", everyone=True)
        self.assertEqual(self.poll(), 0)

        self.put_json(
            "guilds",
            f"{300:020d}",
            {
                "properties": {"id": "300", "name": "Test Guild", "owner_id": "999"},
                "roles": [
                    {"id": "300", "name": "@everyone", "permissions": "0"},
                    {"id": "500", "name": "Members", "permissions": "0"},
                ],
            },
        )
        self.put_json("channel_overwrites", overwrite_key, [])
        self.add_message(channel="400", guild="300", content="@here", everyone=True)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.deliveries, [])

    def test_everyone_role_member_owner_and_administrator_allows_are_preserved(self) -> None:
        self.put_json(
            "channel_overwrites",
            f"{300:020d}:{400:020d}",
            [
                {"id": "300", "type": 0, "allow": "0", "deny": str(1 << 17)},
                {"id": "500", "type": 0, "allow": str(1 << 17), "deny": "0"},
                {"id": "900", "type": 1, "allow": str(1 << 17), "deny": "0"},
            ],
        )
        self.add_message(channel="400", guild="300", content="Role allow", everyone=True, author_roles=["500"])
        self.add_message(channel="400", guild="300", content="Member allow", everyone=True)

        self.put_json(
            "guilds",
            f"{300:020d}",
            {
                "properties": {"id": "300", "name": "Test Guild", "owner_id": "999"},
                "roles": [
                    {"id": "300", "name": "@everyone", "permissions": "0"},
                    {"id": "500", "name": "Members", "permissions": "0"},
                    {"id": "600", "name": "Admin", "permissions": str(1 << 3)},
                ],
            },
        )
        self.add_message(channel="400", guild="300", content="Admin allow", everyone=True, author_roles=["600"])
        self.add_message(channel="400", guild="300", content="Owner allow", everyone=True, author="999")

        self.assertEqual(self.poll(), 4)
        self.assertEqual(
            [toast.body for toast in self.deliveries],
            ["Role allow", "Member allow", "Admin allow", "Owner allow"],
        )

    def test_self_read_muted_and_suppressed_messages_are_ignored(self) -> None:
        self.add_message(author="100")
        read_message = self.add_message()
        self.add_message(ack=read_message)
        self.put_json(
            "user_guild_settings",
            f"{0:020d}",
            {
                "muted": False,
                "channel_overrides": [{"channel_id": "200", "muted": True}],
            },
        )
        self.add_message()
        self.put_json(
            "user_guild_settings",
            f"{300:020d}",
            {
                "muted": False,
                "suppress_everyone": True,
                "suppress_roles": True,
                "message_notifications": 1,
                "channel_overrides": [],
            },
        )
        self.add_message(channel="400", guild="300", everyone=True)
        self.add_message(channel="400", guild="300", roles=["500"])
        self.assertEqual(self.poll(), 0)

    def test_direct_mention_survives_no_messages_setting(self) -> None:
        self.put_json(
            "user_guild_settings",
            f"{300:020d}",
            {
                "muted": False,
                "suppress_everyone": False,
                "suppress_roles": False,
                "message_notifications": 2,
                "channel_overrides": [],
            },
        )
        self.add_message(channel="400", guild="300", everyone=True)
        self.add_message(channel="400", guild="300", mentions=[{"id": "100"}])
        self.assertEqual(self.poll(), 1)

    def test_status_parser_rejects_malformed_protobuf(self) -> None:
        self.assertIsNone(read_status_from_preloaded_settings(b"\xff\xff"))
        self.assertEqual(read_status_from_preloaded_settings(settings_with_status("idle")), "idle")

    def test_toast_xml_escapes_content_and_preserves_deep_link(self) -> None:
        message = ToastMessage(
            "A <B> & C",
            "5 < 7 & 9 > 3",
            "Test · #general",
            "discord://-/channels/300/400/1001",
        )
        root = ET.fromstring(build_toast_xml(message))
        texts = root.findall("./visual/binding/text")
        self.assertEqual(texts[0].text, "A <B> & C")
        self.assertEqual(texts[1].text, "5 < 7 & 9 > 3")
        activation = urlsplit(root.get("launch"))
        self.assertEqual(activation.scheme, ACTIVATION_SCHEME)
        self.assertEqual(parse_qs(activation.query)["target"], [message.launch_url])
        self.assertNotEqual(activation.scheme, "discord")
        audio = root.find("audio")
        self.assertIsNotNone(audio)
        self.assertEqual(audio.get("silent"), "true")
        self.assertIsNone(audio.get("src"))

    def test_sender_reuses_worker_and_plays_discord_wav_asynchronously(self) -> None:
        import winsound

        sound = self.root / "discord-message.wav"
        sound.write_bytes(b"test")
        message = ToastMessage("Title", "Body", "Attribution", None)
        process = FakeToastProcess("READY", "OK", "OK")
        with (
            patch("phoenix_patcher.notifications.subprocess.Popen", return_value=process) as popen,
            patch("winsound.PlaySound") as play_sound,
        ):
            sender = WindowsToastSender(sound)
            sender.prepare()
            sender.send(message)
            sender.send(message)
            sender.close()

            popen.assert_called_once()
            self.assertEqual(process.stdin.write.call_count, 2)
            self.assertEqual(play_sound.call_count, 2)
            play_sound.assert_called_with(
                str(sound),
                winsound.SND_FILENAME | winsound.SND_NODEFAULT | winsound.SND_ASYNC,
            )

    def test_sender_restarts_a_failed_worker(self) -> None:
        sound = self.root / "discord-message.wav"
        sound.write_bytes(b"test")
        message = ToastMessage("Title", "Body", "Attribution", None)
        failed = FakeToastProcess("READY", "ERROR")
        replacement = FakeToastProcess("READY", "OK")
        with (
            patch(
                "phoenix_patcher.notifications.subprocess.Popen",
                side_effect=(failed, replacement),
            ) as popen,
            patch("winsound.PlaySound"),
        ):
            sender = WindowsToastSender(sound)
            with self.assertRaises(NotificationError):
                sender.send(message)
            sender.send(message)
            sender.close()

            self.assertEqual(popen.call_count, 2)
            self.assertTrue(failed.exited)
            self.assertTrue(replacement.exited)

    def test_sender_requires_bundled_sound(self) -> None:
        message = ToastMessage("Title", "Body", "Attribution", None)
        with patch("phoenix_patcher.notifications.subprocess.Popen") as popen:
            with self.assertRaises(NotificationError):
                WindowsToastSender(self.root / "missing.wav").send(message)
            popen.assert_not_called()

    def test_activation_forwards_directly_to_phoenix_and_rejects_other_targets(self) -> None:
        executable = self.root / "Discord.exe"
        executable.write_bytes(b"test")
        destination = "discord://-/channels/300/400/1001"
        with patch("phoenix_patcher.notifications.subprocess.Popen") as popen:
            activate_notification(executable, notification_activation_url(destination))
            popen.assert_called_once()
            command = popen.call_args.args[0]
            self.assertEqual(command[0], str(executable))
            self.assertEqual(command[1:], ["--url", "--", destination])

        with patch("phoenix_patcher.notifications.subprocess.Popen") as popen:
            for invalid in (destination, "phoenix-patcher://activate?target=https://example.com"):
                with self.assertRaises(NotificationError):
                    activate_notification(executable, invalid)
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
