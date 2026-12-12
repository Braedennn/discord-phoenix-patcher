from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from .core import PatcherError, _atomic_json_write


class CacheError(PatcherError):
    pass


ADMINISTRATOR_PERMISSION = 1 << 3
MENTION_EVERYONE_PERMISSION = 1 << 17


@dataclass(frozen=True)
class AccountCache:
    user_id: str
    database: Path


@dataclass(frozen=True)
class ToastMessage:
    title: str
    body: str
    attribution: str
    launch_url: str | None


def discover_account_cache(install_root: Path) -> AccountCache:
    store = install_root / "store"
    session_path = install_root / "session.json"
    candidates: list[str] = []
    try:
        session = json.loads(session_path.read_text(encoding="utf-8-sig"))
        user_id = str(session.get("user_id", ""))
        if user_id.isdigit():
            candidates.append(user_id)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        pass
    if store.is_dir():
        candidates.extend(
            sorted(
                (
                    path.name
                    for path in store.iterdir()
                    if path.is_dir() and path.name.isdigit() and (path / "cache.sqlite").is_file()
                ),
                key=lambda name: (store / name / "cache.sqlite").stat().st_mtime,
                reverse=True,
            )
        )
    for user_id in dict.fromkeys(candidates):
        database = store / user_id / "cache.sqlite"
        if database.is_file():
            return AccountCache(user_id, database)
    raise CacheError("No signed-in Phoenix cache was found. Open Phoenix and sign in once, then retry.")


def _snowflake_key(value: object) -> str:
    return str(value).zfill(20)


def _decode_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    for _ in range(10):
        if offset >= len(data):
            raise CacheError("Truncated protobuf varint")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    raise CacheError("Invalid protobuf varint")


def _protobuf_fields(data: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    offset = 0
    while offset < len(data):
        key, offset = _decode_varint(data, offset)
        number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value: int | bytes
            value, offset = _decode_varint(data, offset)
        elif wire_type == 1:
            end = offset + 8
            if end > len(data):
                raise CacheError("Truncated fixed64 protobuf field")
            value = data[offset:end]
            offset = end
        elif wire_type == 2:
            length, offset = _decode_varint(data, offset)
            end = offset + length
            if end > len(data):
                raise CacheError("Truncated length-delimited protobuf field")
            value = data[offset:end]
            offset = end
        elif wire_type == 5:
            end = offset + 4
            if end > len(data):
                raise CacheError("Truncated fixed32 protobuf field")
            value = data[offset:end]
            offset = end
        else:
            raise CacheError(f"Unsupported protobuf wire type {wire_type}")
        yield number, wire_type, value


def read_status_from_preloaded_settings(data: bytes) -> str | None:
    """Read PreloadedUserSettings.status.status.value (fields 11/1/1)."""
    try:
        for number, wire_type, value in _protobuf_fields(data):
            if number != 11 or wire_type != 2 or not isinstance(value, bytes):
                continue
            for status_number, status_wire, status_value in _protobuf_fields(value):
                if status_number != 1 or status_wire != 2 or not isinstance(status_value, bytes):
                    continue
                for wrapped_number, wrapped_wire, wrapped_value in _protobuf_fields(status_value):
                    if wrapped_number == 1 and wrapped_wire == 2 and isinstance(wrapped_value, bytes):
                        return wrapped_value.decode("utf-8").casefold()
    except (CacheError, UnicodeDecodeError):
        return None
    return None


def _mute_is_active(settings: dict | None) -> bool:
    if not settings or settings.get("muted") is not True:
        return False
    config = settings.get("mute_config")
    end_time = config.get("end_time") if isinstance(config, dict) else None
    if not end_time:
        return True
    try:
        if isinstance(end_time, (int, float)):
            end = datetime.fromtimestamp(end_time / 1000, timezone.utc)
        else:
            end = datetime.fromisoformat(str(end_time).replace("Z", "+00:00"))
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
        return end > datetime.now(timezone.utc)
    except (ValueError, TypeError, OSError, OverflowError):
        return True


class CacheReader:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._json_cache: dict[tuple[str, str], dict | None] = {}
        self._overwrite_cache: dict[str, list[dict] | None] = {}

    def _json_value(self, table: str, key: str) -> dict | None:
        cache_key = (table, key)
        if cache_key in self._json_cache:
            return self._json_cache[cache_key]
        allowed = {
            "channels",
            "guilds",
            "members",
            "read_states",
            "user_guild_settings",
            "users",
        }
        if table not in allowed:
            raise ValueError("Unsupported cache table")
        row = self.connection.execute(f"SELECT v FROM {table} WHERE k = ?", (key,)).fetchone()
        result: dict | None = None
        if row:
            try:
                value = json.loads(bytes(row[0]).decode("utf-8"))
                if isinstance(value, dict):
                    result = value
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                pass
        self._json_cache[cache_key] = result
        return result

    def status(self) -> str | None:
        row = self.connection.execute(
            "SELECT v FROM user_settings_proto WHERE k = ?", ("settings.preloaded",)
        ).fetchone()
        return read_status_from_preloaded_settings(bytes(row[0])) if row else None

    def channel(self, channel_id: str, guild_id: str | None) -> dict | None:
        return self._json_value(
            "channels", f"{_snowflake_key(guild_id or 0)}:{_snowflake_key(channel_id)}"
        )

    def guild(self, guild_id: str) -> dict | None:
        return self._json_value("guilds", _snowflake_key(guild_id))

    def channel_overwrites(self, channel_id: str, guild_id: str) -> list[dict] | None:
        key = f"{_snowflake_key(guild_id)}:{_snowflake_key(channel_id)}"
        if key in self._overwrite_cache:
            return self._overwrite_cache[key]
        row = self.connection.execute("SELECT v FROM channel_overwrites WHERE k = ?", (key,)).fetchone()
        result: list[dict] | None = []
        if row:
            try:
                value = json.loads(bytes(row[0]).decode("utf-8"))
                if isinstance(value, list):
                    result = [item for item in value if isinstance(item, dict)]
                else:
                    result = None
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                result = None
        self._overwrite_cache[key] = result
        return result

    def member(self, guild_id: str, user_id: str) -> dict | None:
        return self._json_value(
            "members", f"{_snowflake_key(guild_id)}:{_snowflake_key(user_id)}"
        )

    def guild_settings(self, guild_id: str | None) -> dict | None:
        return self._json_value("user_guild_settings", _snowflake_key(guild_id or 0))

    def read_state(self, channel_id: str) -> dict | None:
        return self._json_value("read_states", _snowflake_key(channel_id))


def _permission_bits(value: object) -> int | None:
    try:
        result = int(value)  # Discord serializes permission bit sets as decimal strings.
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result >= 0 else None


def _author_can_mention_everyone(
    reader: CacheReader, message: dict, guild_id: str
) -> bool | None:
    """Resolve whether an @everyone/@here tag could actually notify the channel."""
    author = message.get("author") if isinstance(message.get("author"), dict) else {}
    author_id = str(author.get("id", ""))
    guild = reader.guild(guild_id)
    roles = (guild or {}).get("roles")
    if not author_id.isdigit() or not isinstance(roles, list):
        return None

    properties = (guild or {}).get("properties")
    owner_id = (guild or {}).get("owner_id")
    if isinstance(properties, dict):
        owner_id = properties.get("owner_id", owner_id)
    if owner_id is not None and str(owner_id) == author_id:
        return True

    role_map = {
        str(role.get("id")): role
        for role in roles
        if isinstance(role, dict) and role.get("id") is not None
    }
    everyone_role = role_map.get(guild_id)
    if everyone_role is None:
        return None
    permissions = _permission_bits(everyone_role.get("permissions"))
    if permissions is None:
        return None

    member = message.get("member") if isinstance(message.get("member"), dict) else None
    if member is None:
        member = reader.member(guild_id, author_id)
    if member is None or not isinstance(member.get("roles", []), list):
        return None
    member_roles = {str(role) for role in member.get("roles", [])}
    for role_id in member_roles:
        role = role_map.get(role_id)
        if role is None:
            continue
        role_permissions = _permission_bits(role.get("permissions"))
        if role_permissions is None:
            return None
        permissions |= role_permissions

    # Owners and Administrators bypass every channel overwrite.
    if permissions & ADMINISTRATOR_PERMISSION:
        return True
    overwrites = reader.channel_overwrites(str(message.get("channel_id", "")), guild_id)
    if overwrites is None:
        return None

    def apply(current: int, overwrite: dict) -> int | None:
        allow = _permission_bits(overwrite.get("allow", 0))
        deny = _permission_bits(overwrite.get("deny", 0))
        if allow is None or deny is None:
            return None
        return (current & ~deny) | allow

    role_allow = 0
    role_deny = 0
    member_overwrite = None
    for overwrite in overwrites:
        try:
            overwrite_type = int(overwrite.get("type", -1))
        except (TypeError, ValueError, OverflowError):
            continue
        overwrite_id = str(overwrite.get("id", ""))
        if overwrite_type == 0 and overwrite_id == guild_id:
            permissions = apply(permissions, overwrite)
            if permissions is None:
                return None
        elif overwrite_type == 0 and overwrite_id in member_roles:
            allow = _permission_bits(overwrite.get("allow", 0))
            deny = _permission_bits(overwrite.get("deny", 0))
            if allow is None or deny is None:
                return None
            role_allow |= allow
            role_deny |= deny
        elif overwrite_type == 1 and overwrite_id == author_id:
            member_overwrite = overwrite

    permissions = (permissions & ~role_deny) | role_allow
    if member_overwrite is not None:
        permissions = apply(permissions, member_overwrite)
        if permissions is None:
            return None
    return bool(permissions & MENTION_EVERYONE_PERMISSION)


def _message_timestamp(message: dict) -> datetime | None:
    value = message.get("timestamp")
    if not isinstance(value, str) or not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


class PhoenixCacheMonitor:
    """Detect newly cached messages and produce mention/DM toast descriptions."""

    MAX_TOASTS_PER_POLL = 20
    CLOCK_SKEW_ALLOWANCE = timedelta(seconds=30)

    def __init__(self, account: AccountCache, state_path: Path) -> None:
        self.account = account
        self.state_path = state_path
        self.last_rowid: int | None = None
        self._last_poll = datetime.now(timezone.utc)
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(state.get("last_rowid"), int):
                self.last_rowid = state["last_rowid"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            pass

    def _connect(self) -> sqlite3.Connection:
        database_uri = quote(self.account.database.absolute().as_posix(), safe="/:")
        connection = sqlite3.connect(
            f"file:{database_uri}?mode=ro", uri=True, timeout=2, check_same_thread=False
        )
        connection.text_factory = bytes
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 1500")
        return connection

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_json_write(self.state_path, {"last_rowid": self.last_rowid})

    def baseline(self) -> None:
        self._last_poll = datetime.now(timezone.utc)
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT COALESCE(MAX(rowid), 0) FROM messages").fetchone()
            self.last_rowid = int(row[0])
        self._save_state()

    def poll(self, deliver: Callable[[ToastMessage], None], *, suppress: bool = False) -> int:
        delivered = 0
        previous_poll = self._last_poll
        self._last_poll = datetime.now(timezone.utc)
        with closing(self._connect()) as connection:
            maximum = int(
                connection.execute("SELECT COALESCE(MAX(rowid), 0) FROM messages").fetchone()[0]
            )
            if self.last_rowid is None or maximum < self.last_rowid:
                self.last_rowid = maximum
                self._save_state()
                return 0
            if suppress:
                if maximum != self.last_rowid:
                    self.last_rowid = maximum
                    self._save_state()
                return 0
            rows = list(
                connection.execute(
                    "SELECT rowid, v FROM messages WHERE rowid > ? ORDER BY rowid LIMIT 500",
                    (self.last_rowid,),
                )
            )
            if not rows:
                return 0
            reader = CacheReader(connection)
            status = reader.status()
            try:
                for rowid, raw_message in rows:
                    self.last_rowid = int(rowid)
                    try:
                        message = json.loads(bytes(raw_message).decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(message, dict) or status == "dnd":
                        continue
                    toast = self._toast_for_message(reader, message, previous_poll)
                    if toast is not None:
                        deliver(toast)
                        delivered += 1
                        if delivered >= self.MAX_TOASTS_PER_POLL:
                            break
            finally:
                self._save_state()
        return delivered

    def _toast_for_message(
        self, reader: CacheReader, message: dict, not_before: datetime | None = None
    ) -> ToastMessage | None:
        if message.get("type", 0) not in (0, 19):
            return None
        if not_before is not None:
            timestamp = _message_timestamp(message)
            if timestamp is None or timestamp < not_before - self.CLOCK_SKEW_ALLOWANCE:
                return None
        message_id = str(message.get("id", ""))
        channel_id = str(message.get("channel_id", ""))
        author = message.get("author") if isinstance(message.get("author"), dict) else {}
        if not message_id.isdigit() or not channel_id.isdigit():
            return None
        if str(author.get("id", "")) == self.account.user_id:
            return None

        read_state = reader.read_state(channel_id)
        try:
            if read_state and int(read_state.get("ack_message_id", 0)) >= int(message_id):
                return None
        except (TypeError, ValueError):
            pass

        raw_guild_id = message.get("guild_id")
        guild_id = str(raw_guild_id) if raw_guild_id not in (None, "", 0) else None
        channel = reader.channel(channel_id, guild_id)
        if channel is None and guild_id is None:
            channel = reader.channel(channel_id, None)
        channel_type = channel.get("type") if channel else (1 if guild_id is None else 0)
        is_direct = guild_id is None or channel_type in (1, 3)
        settings = reader.guild_settings(None if is_direct else guild_id)
        override = None
        if settings:
            for candidate in settings.get("channel_overrides", []):
                if isinstance(candidate, dict) and str(candidate.get("channel_id")) == channel_id:
                    override = candidate
                    break
        if _mute_is_active(override) or (override is None and _mute_is_active(settings)):
            return None

        if is_direct:
            if override and override.get("message_notifications") == 2:
                return None
        else:
            mentions = message.get("mentions") or []
            mention_ids = {
                str(item.get("id")) for item in mentions if isinstance(item, dict)
            }
            direct_mention = self.account.user_id in mention_ids
            everyone_mention = message.get("mention_everyone") is True or bool(
                re.search(r"@(everyone|here)\b", str(message.get("content", "")))
            )
            member = reader.member(guild_id, self.account.user_id) if guild_id else None
            member_roles = {str(role) for role in (member or {}).get("roles", [])}
            mentioned_roles = {str(role) for role in message.get("mention_roles") or []}
            mentioned_roles.update(re.findall(r"<@&(\d+)>", str(message.get("content", ""))))
            role_mention = bool(member_roles & mentioned_roles)
            settings = settings or {}
            override = override or {}
            suppress_everyone = bool(
                override.get("suppress_everyone", settings.get("suppress_everyone"))
            )
            suppress_roles = bool(override.get("suppress_roles", settings.get("suppress_roles")))
            notification_level = override.get("message_notifications", 3)
            if notification_level == 3:
                notification_level = settings.get("message_notifications", 3)
            no_messages = notification_level == 2
            effective_everyone = (
                _author_can_mention_everyone(reader, message, guild_id)
                if everyone_mention
                else None
            )
            allowed_everyone = (
                everyone_mention
                and effective_everyone is not False
                and not suppress_everyone
                and not no_messages
            )
            allowed_role = role_mention and not suppress_roles and not no_messages
            if not (direct_mention or allowed_everyone or allowed_role):
                return None

        guild = reader.guild(guild_id) if guild_id else None
        guild_name = (guild or {}).get("properties", {}).get("name", "Server")
        channel_name = (channel or {}).get("name")
        if is_direct:
            attribution = (
                str(channel_name)
                if channel_type == 3 and channel_name
                else "Group direct message"
                if channel_type == 3
                else "Direct message"
            )
            launch_channel = "@me"
        else:
            attribution = f"{guild_name} · #{channel_name or 'channel'}"
            launch_channel = guild_id

        title = str(author.get("global_name") or author.get("username") or "New message")
        body = self._message_body(message, guild)
        launch_url = (
            f"discord://-/channels/{launch_channel}/{channel_id}/{message_id}"
            if launch_channel == "@me" or (launch_channel and launch_channel.isdigit())
            else None
        )
        return ToastMessage(title, body, attribution, launch_url)

    @staticmethod
    def _message_body(message: dict, guild: dict | None) -> str:
        content = str(message.get("content") or "")
        mention_names = {
            str(item.get("id")): str(item.get("global_name") or item.get("username") or "user")
            for item in message.get("mentions") or []
            if isinstance(item, dict)
        }
        content = re.sub(
            r"<@!?(\d+)>",
            lambda match: "@" + mention_names.get(match.group(1), "user"),
            content,
        )
        role_names = {
            str(role.get("id")): str(role.get("name", "role"))
            for role in (guild or {}).get("roles", [])
            if isinstance(role, dict)
        }
        content = re.sub(
            r"<@&(\d+)>", lambda match: "@" + role_names.get(match.group(1), "role"), content
        )
        content = re.sub(r"<#(\d+)>", r"#channel", content)
        content = "".join(character for character in content if character >= " " or character in "\n\t")
        content = content.strip()
        if not content:
            attachments = message.get("attachments")
            if attachments:
                content = "Sent an attachment" if len(attachments) == 1 else f"Sent {len(attachments)} attachments"
            elif message.get("sticker_items") or message.get("stickers"):
                content = "Sent a sticker"
            elif message.get("embeds"):
                content = "Sent an embed"
            else:
                content = "New message"
        return content[:397] + "…" if len(content) > 397 else content
