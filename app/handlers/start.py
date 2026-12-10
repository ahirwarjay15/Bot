"""Start command, Force Sub gate, and single/batch deeplink delivery."""
import logging
import hashlib
import html
import asyncio
import random
import time
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from aiogram import Router,F
from aiogram.filters import CommandStart
from aiogram.filters.command import CommandObject
from aiogram.types import Message,InlineKeyboardMarkup,InlineKeyboardButton,CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.dispatcher.event.bases import SkipHandler
from app.config import Settings
from app.database.files import FileRepository
from app.services.delivery import deliver_reference,deliver_batch,claim_delivery_request,finish_delivery_request
from app.services.permissions import is_owner_or_moderator
from app.services.text_format import normalize_telegram_text
from app.services.bot_identity import get_bot_identity
router=Router(name="start");log=logging.getLogger(__name__)


def build_start_markup(cfg: dict):
    """Build fixed button pairs (1+2, 3+4) and keep About on the last row."""
    rows = []
    for first, second in ((1, 2), (3, 4)):
        row = []
        for index in (first, second):
            button_url = cfg.get(f"button{index}_url", cfg.get("button_url", "") if index == 1 else "")
            button_text = cfg.get(f"button{index}_text", cfg.get("button_text", "") if index == 1 else "")
            parsed = urlparse(button_url or "")
            enabled = cfg.get(f"button{index}_enabled", cfg.get("button_enabled", False) if index == 1 else False)
            if enabled and button_text and parsed.scheme in ("http", "https") and parsed.netloc:
                row.append(InlineKeyboardButton(text=button_text, url=button_url))
        if row:
            rows.append(row)
    if cfg.get("about_enabled", True):
        rows.append([InlineKeyboardButton(text="ᴀʙᴏᴜᴛ", callback_data="start:about")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

def ensure_default_quote_format(raw_text, kind):
    """Repair legacy persisted defaults so old MongoDB values render the intended Telegram quotes."""
    text = str(raw_text or "")
    if kind == "start" and "<blockquote>" not in text:
        hello = "<b><i>✨ ʜᴇʟʟᴏ {mention}</i></b>"
        body = "ɪ'm ᴀ ᴘᴇʀᴍᴀɴᴇɴᴛ ꜰɪʟᴇ ꜱᴛᴏʀᴇ ʙᴏᴛ ʙʏ <b><i>{anime}</i></b>."
        if text.startswith(hello + "\\n\\n" + body):
            text = text.replace(hello, "<blockquote>" + hello + "</blockquote>", 1)
    elif kind == "force_join" and "<blockquote>" not in text:
        first = "<b><i>⚡ ʜᴇʏ {mention},</i></b>"
        second = "<i>ᴘʟᴇᴀsᴇ ᴊᴏɪɴ ᴀʟʟ <b><i>ʀᴇǫᴜɪʀᴇᴅ ᴄʜᴀɴɴᴇʟs</i></b> ᴛᴏ ᴜɴʟᴏᴄᴋ ᴀᴄᴄᴇss!</i>"
        third = "<i>ᴛᴀᴘ </i><b>『 ᴠᴇʀɪғʏ ᴀɢᴀɪɴ 』</b><i> ᴀғᴛᴇʀ ᴊᴏɪɴɪɴɢ ᴛᴏ ᴠᴇʀɪғʏ.</i>"
        legacy_first = "⚡ ʜᴇʏ {mention}, ᴘʟᴇᴀsᴇ ᴊᴏɪɴ ᴀʟʟ ʀᴇQᴜɪʀᴇᴅ ᴄʜᴀɴɴᴇʟꜱ ᴛᴏ ᴜɴʟᴏᴄᴋ ᴀᴄᴄᴇss!"
        legacy_second = "ᴛᴀᴘ <b>『 ♻️ 𝐓ʀʏ 𝐀ɢᴀɪɴ 』</b> ᴀғᴛᴇʀ ᴊᴏɪɴɪɴɢ ᴛᴏ ᴠᴇʀɪғʏ."
        if text == legacy_first + "\\n\\n" + legacy_second:
            text = "<blockquote>" + first + "</blockquote>\\n<blockquote>" + second + "</blockquote>\\n<blockquote>" + third + "</blockquote>"
    return text


def render_common_variables(raw_text, user, bot):
    """Render shared message variables as Telegram HTML without nesting links."""
    text = str(raw_text or "")
    username = getattr(bot, "username", None)
    bot_name = html.escape(getattr(bot, "full_name", None) or getattr(bot, "first_name", None) or "Bot")
    bot_mention = f'<a href="https://t.me/{html.escape(username)}">{bot_name}</a>' if username else bot_name
    values = {
        "{bot_mention}": bot_mention,
        "{bot_name}": bot_name,
        "{bot}": bot_mention,
        "{user_mention}": user.mention_html(),
        "{user}": user.mention_html(),
        "{first_name}": html.escape(user.first_name or ""),
        "{last_name}": html.escape(user.last_name or ""),
        "{owner}": '<a href="https://t.me/lexxiowner">Lexi</a>',
        "{anime}": '<a href="https://t.me/lexianime">Lexi Anime</a>',
        "{hindi_anime}": '<a href="https://t.me/lexianimehindi">Lexi Anime Hindi</a>',
        "{mention}": user.mention_html(),
    }
    for token, replacement in values.items():
        text = text.replace(token, replacement)
    return text


def _join_signature(channels: list[str]) -> str:
    """Create a stable signature for a configured Force Sub channel set."""
    return hashlib.sha256(",".join(sorted(c.strip() for c in channels if c.strip())).encode()).hexdigest()


async def effective_force_join_channels(database, settings, cfg: dict | None = None) -> list[str]:
    cfg = cfg or await database.db.settings.find_one({"key": "force_join"})
    configured = cfg.get("channels") if cfg is not None else None
    # Keep environment defaults until an admin explicitly edits the channel list.
    # Once channels_override is set, an empty list is an intentional "no channels".
    if cfg is not None and cfg.get("channels_override") is True and isinstance(configured, list):
        raw_channels = configured
    else:
        raw_channels = configured if isinstance(configured, list) and configured else settings.force_join_channels
    channels = []
    for raw in raw_channels:
        channel = str(raw).strip()
        if channel.lower().startswith(("https://t.me/", "http://t.me/", "https://telegram.me/", "http://telegram.me/", "t.me/", "telegram.me/")):
            parsed_channel = urlparse(channel if "://" in channel else "https://" + channel)
            channel = "@" + parsed_channel.path.strip("/").split("/", 1)[0].lstrip("@")
        elif channel.startswith("@"):
            channel = channel.split("/", 1)[0]
        elif channel.startswith("tg://resolve?domain="):
            channel = "@" + channel.split("domain=", 1)[1].split("&", 1)[0]
        if channel:
            channels.append(channel)
    return channels

DEFAULT_ANIMATION_FRAMES = ["<i>Cʜᴇᴄᴋɪɴɢ.</i>", "<i>Cʜᴇᴄᴋɪɴɢ..</i>", "<i>Cʜᴇᴄᴋɪɴɢ...</i>"]

def animation_frame_text(frame: str) -> str:
    """Render a saved frame while preserving Telegram HTML formatting."""
    import re
    frame_text = str(frame or "")
    if not re.search(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler|tg-emoji|a)\b|&(?:amp|lt|gt|quot|#\d+|#x[0-9a-f]+);", frame_text, flags=re.IGNORECASE):
        frame_text = html.escape(frame_text)
    return frame_text

def normalize_animation_config(cfg: dict | None) -> dict:
    """Migrate legacy settings and enforce current frame and speed rules."""
    normalized = dict(cfg or {})
    frames = normalized.get("frames")
    frames = [str(frame) for frame in frames if str(frame).strip()] if isinstance(frames, list) else []
    # Legacy prefix-based configs used a five-frame default cycle. Preserve
    # valid modern 1-6 frame configurations, but migrate incomplete legacy ones.
    if not 1 <= len(frames) <= 6 or ("prefix" in normalized and len(frames) < 4):
        frames = list(DEFAULT_ANIMATION_FRAMES)
    normalized["frames"] = frames[:6]
    mode = normalized.get("mode")
    if mode in ("new_message", "message"): mode = "message"
    elif mode in ("force_join_poster", "poster"): mode = "poster"
    elif mode == "disabled": mode = "disabled"
    elif "enabled" in normalized: mode = "poster" if normalized.get("enabled") else "disabled"
    else: mode = "message"
    normalized["mode"] = mode
    normalized["enabled"] = mode != "disabled"
    try: speed = float(normalized.get("speed", 0.25))
    except (TypeError, ValueError): speed = 0.25
    normalized["speed"] = min(1.0, max(0.20, speed))
    normalized.pop("prefix", None)
    normalized.pop("prefix_enabled", None)
    normalized.pop("frames_enabled", None)
    return normalized

def force_join_media_items(cfg: dict) -> list[dict]:
    """Return valid Force Sub media entries, including legacy single-poster settings."""
    items = cfg.get("media_items")
    if isinstance(items, list):
        return [
            item for item in items[:10]
            if isinstance(item, dict) and item.get("file_id")
            and item.get("type") in {"animation", "photo"}
        ]
    if cfg.get("poster_file_id"):
        return [{"type": "animation", "file_id": cfg["poster_file_id"]}]
    if cfg.get("poster_photo_id"):
        return [{"type": "photo", "file_id": cfg["poster_photo_id"]}]
    return []


def select_force_join_media(cfg: dict) -> dict | None:
    """Pick one already-loaded Force Sub media entry for this prompt lifecycle."""
    items = force_join_media_items(cfg)
    return random.choice(items) if items else None


async def load_gate_settings(db) -> tuple[dict, dict, dict]:
    """Fetch Force Sub, animation, and all channel settings in one MongoDB read."""
    rows = await db.settings.find({
        "key": {"$in": ["force_join", "animation", "force_join_channel"]}
    }).to_list(length=None)
    force_cfg = next((row for row in rows if row.get("key") == "force_join"), {})
    raw_animation = next((row for row in rows if row.get("key") == "animation"), {})
    channel_configs = {
        str(row.get("channel")): row
        for row in rows
        if row.get("key") == "force_join_channel" and row.get("channel") is not None
    }
    animation_cfg = normalize_animation_config(raw_animation)
    persisted_keys = ("frames", "speed", "mode", "enabled")
    legacy_keys = ("prefix", "prefix_enabled", "frames_enabled")
    if any(raw_animation.get(key) != animation_cfg.get(key) for key in persisted_keys) or any(
        key in raw_animation for key in legacy_keys
    ):
        await db.settings.update_one(
            {"key": "animation"},
            {
                "$set": {key: animation_cfg[key] for key in persisted_keys},
                "$unset": {key: "" for key in legacy_keys},
            },
            upsert=True,
        )
    return force_cfg, animation_cfg, channel_configs


async def load_force_join_invite_links(db, channels: list[str]) -> dict:
    """Fetch all saved non-expiring invite links for a channel set in one query."""
    if not channels:
        return {}
    rows = await db.force_join_links.find({
        "channel": {"$in": list(dict.fromkeys(channels))},
        "invite_link": {"$exists": True},
        "expires_at": {"$exists": False},
    }).to_list(length=None)
    return {str(row.get("channel")): row for row in rows}


async def load_animation_config(db) -> dict:
    """Load and persist migrated animation defaults once."""
    raw = await db.settings.find_one({"key": "animation"}) or {}
    normalized = normalize_animation_config(raw)
    persisted_keys = ("frames", "speed", "mode", "enabled")
    legacy_keys = ("prefix", "prefix_enabled", "frames_enabled")
    if any(raw.get(key) != normalized.get(key) for key in persisted_keys) or any(key in raw for key in legacy_keys):
        await db.settings.update_one({"key": "animation"}, {"$set": {key: normalized[key] for key in persisted_keys}, "$unset": {key: "" for key in legacy_keys}}, upsert=True)
    return normalized

def force_join_button_label(channel_cfg: dict, position: int) -> str:
    """Use a saved custom label or number the visible missing-channel list."""
    custom = str(channel_cfg.get("button_text") or "").strip()
    return (custom or f"Join {position}")[:64]


def build_force_join_channel_button(
    channel_cfg: dict, position: int, target: str | None, channel: str | None = None
):
    """Always render the channel; retry URL resolution on tap if it is not ready yet."""
    label = force_join_button_label(channel_cfg, position)
    if target:
        return InlineKeyboardButton(text=label, url=target)
    if channel:
        return InlineKeyboardButton(text=label, callback_data=f"forcejoin:repair:{channel}")
    return None


def build_force_join_other_link_buttons(other_links: list, missing_count: int) -> list:
    """Render unverified optional links only while at least one required chat is pending."""
    if missing_count < 1 or not isinstance(other_links, list):
        return []
    buttons = []
    for index, item in enumerate(other_links):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        custom = str(item.get("button_text") or "").strip()
        label = (custom or f"Join {missing_count + index + 1}")[:64]
        buttons.append(InlineKeyboardButton(text=label, url=url))
    return buttons


async def _retire_legacy_force_join_links(bot, db, channel: str) -> None:
    """Revoke and remove old expiring invites after a stable link is saved."""
    cursor = db.force_join_links.find({
        "channel": channel,
        "expires_at": {"$exists": True},
    })
    async for record in cursor:
        link = record.get("invite_link")
        chat_id = record.get("chat_id")
        if link and chat_id is not None:
            try:
                await bot.revoke_chat_invite_link(
                    chat_id=int(chat_id), invite_link=link
                )
            except TelegramAPIError as exc:
                # Expired/revoked links are already unusable; other failures remain
                # recorded so a later startup can retry the revocation.
                message = str(exc).lower()
                if not any(term in message for term in (
                    "invite link is invalid", "invite link has expired",
                    "invite link was revoked", "invite link is revoked",
                    "already revoked", "already expired",
                )):
                    log.warning("Could not revoke retired Force Sub invite for %s", channel, exc_info=True)
                    continue
        await db.force_join_links.delete_one({"_id": record["_id"]})


async def ensure_force_join_link(bot, db, channel: str, channel_cfg: dict) -> bool:
    """Ensure a stable Force Sub URL exists; reuse cached metadata on later startups."""
    legacy = await db.force_join_links.find_one({
        "channel": channel,
        "expires_at": {"$exists": True},
    })
    has_legacy_settings = bool(
        channel_cfg.get("expires_at") or channel_cfg.get("refresh_at")
        or channel_cfg.get("link_mode")
    )
    if (
        channel_cfg.get("metadata_cached_at")
        and channel_cfg.get("button_url")
        and not legacy
        and not has_legacy_settings
    ):
        return True
    chat_arg = int(channel) if channel.lstrip("-").isdigit() else channel
    try:
        chat = await bot.get_chat(chat_arg)
    except (ValueError, TelegramAPIError):
        log.warning("Could not resolve Force Sub chat %r", channel, exc_info=True)
        return False

    mode = channel_cfg.get("mode", "normal" if getattr(chat, "username", None) else "join_request")
    if mode not in {"normal", "join_request"}:
        mode = "normal" if getattr(chat, "username", None) else "join_request"

    if getattr(chat, "username", None):
        target = f"https://t.me/{chat.username}"
    else:
        existing = await db.force_join_links.find_one({
            "channel": channel,
            "invite_link": {"$exists": True},
            "expires_at": {"$exists": False},
            "mode": mode,
        })
        target = existing.get("invite_link") if existing else None
        if not target:
            try:
                invite = await bot.create_chat_invite_link(
                    chat_id=int(chat.id),
                    creates_join_request=(mode == "join_request"),
                )
                target = invite.invite_link
            except TelegramAPIError:
                log.warning("Could not create stable Force Sub invite for %s", channel, exc_info=True)
                return False
            try:
                await db.force_join_links.insert_one({
                    "channel": channel,
                    "chat_id": int(chat.id),
                    "invite_link": target,
                    "mode": mode,
                    "created_at": datetime.now(timezone.utc),
                })
            except Exception:
                # If persistence fails, revoke the newly-created orphan invite.
                try:
                    await bot.revoke_chat_invite_link(
                        chat_id=int(chat.id), invite_link=target
                    )
                except TelegramAPIError:
                    log.warning("Could not revoke untracked Force Sub invite", exc_info=True)
                raise

    await db.settings.update_one(
        {"key": "force_join_channel", "channel": channel},
        {"$set": {
            "key": "force_join_channel",
            "channel": channel,
            "button_url": target,
            "channel_title": chat.title or getattr(chat, "full_name", None) or str(chat.id),
            "chat_type": chat.type,
            "mode": mode,
            "metadata_cached_at": datetime.now(timezone.utc),
        }, "$unset": {"link_mode": "", "refresh_at": "", "expires_at": ""}},
        upsert=True,
    )
    await _retire_legacy_force_join_links(bot, db, channel)
    return True


async def resolve_force_join_button_target(bot, db, channel: str, channel_cfg: dict, user_id: int | None = None, saved_links: dict | None = None) -> str | None:
    """Return a public URL or a persisted non-expiring private invite."""
    target = channel_cfg.get("button_url")
    if target and not target.startswith("https://t.me/+"):
        return target
    if saved_links is None:
        saved = await db.force_join_links.find_one({
            "channel": channel,
            "invite_link": {"$exists": True},
            "expires_at": {"$exists": False},
        })
    else:
        saved = saved_links.get(channel)
    if saved and saved.get("invite_link"):
        if not target or target == saved["invite_link"]:
            return saved["invite_link"]
    return None


def _is_private_chat(chat) -> bool:
    """Return true for private channels and groups without a public username."""
    chat_type = getattr(chat, "type", None)
    return chat_type in ("channel", "group", "supergroup") and not getattr(chat, "username", None)


def _is_member_status(member) -> bool:
    """Normalize membership checks for Telegram ChatMember objects."""
    status = getattr(member, "status", member)
    return status in ("creator", "administrator", "member") or (
        status == "restricted" and getattr(member, "is_member", False)
    )


async def cleanup_expired_pending_join_requests(db, now=None) -> int:
    """Remove expired user entries; called exclusively by the 04:00 cleanup worker."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=15)
    result = await db.pending_join_requests.update_many(
        {"users.t": {"$lte": cutoff}},
        [{
            "$set": {
                "users": {
                    "$filter": {
                        "input": {"$ifNull": ["$users", []]},
                        "as": "entry",
                        "cond": {"$gt": ["$$entry.t", cutoff]},
                    }
                }
            }
        }],
    )
    await db.pending_join_requests.delete_many({"users": {"$size": 0}})
    return int(getattr(result, "modified_count", 0))


async def cleanup_pending_join_requests_for_channel(
    bot, db, channel: str, known_chat_ids: set[int] | None = None
) -> int:
    """Revoke this chat's tracked invite, then remove its pending-request object."""
    channel_key = str(channel).strip()
    links = await db.force_join_links.find({"channel": channel_key}).to_list(length=None)
    channel_cfg = await db.settings.find_one({
        "key": "force_join_channel", "channel": channel_key
    }) or {}
    chat_ids = {int(value) for value in (known_chat_ids or set()) if value is not None}
    if channel_key.lstrip("-").isdigit():
        chat_ids.add(int(channel_key))
    chat_ids.update(
        int(link["chat_id"]) for link in links if link.get("chat_id") is not None
    )
    if not chat_ids:
        try:
            chat = await bot.get_chat(channel_key)
            chat_ids.add(int(chat.id))
        except (ValueError, TelegramAPIError):
            log.warning("Could not resolve removed Force Sub chat %r", channel_key)
    
    invite_pairs = {
        (int(link["chat_id"]), str(link["invite_link"]))
        for link in links
        if link.get("chat_id") is not None and link.get("invite_link")
    }
    configured_url = str(channel_cfg.get("button_url") or "")
    if chat_ids and configured_url.startswith("https://t.me/+"):
        invite_pairs.add((next(iter(chat_ids)), configured_url))

    revoke_failed = False
    for chat_id, invite_link in invite_pairs:
        try:
            await bot.revoke_chat_invite_link(
                chat_id=chat_id, invite_link=invite_link
            )
        except TelegramAPIError as exc:
            message = str(exc).lower()
            already_unusable = any(term in message for term in (
                "invite link is invalid", "invite link has expired",
                "invite link was revoked", "invite link is revoked",
                "already revoked", "already expired",
            ))
            if not already_unusable:
                revoke_failed = True
                log.warning(
                    "Could not revoke removed Force Sub invite for chat %s; keeping its link record for retry",
                    chat_id, exc_info=True,
                )

    # Keep failed revocation records so a later operator retry still has the URL.
    if not revoke_failed:
        await db.force_join_links.delete_many({"channel": channel_key})
    if chat_ids:
        await db.pending_join_requests.delete_many({"_id": {"$in": sorted(chat_ids)}})
    else:
        log.warning("No Telegram chat ID resolved for removed Force Sub chat %r; pending object could not be identified", channel_key)
    await db.settings.delete_one({
        "key": "force_join_channel", "channel": channel_key
    })
    return len(chat_ids)


def _pending_request_is_recent(pending: dict | None, now=None, max_age_seconds: int = 15 * 24 * 60 * 60) -> bool:
    """Only honor a compact-format request entry for up to 15 days."""
    requested_at = (pending or {}).get("t")
    if not isinstance(requested_at, datetime):
        return False
    now = now or datetime.now(timezone.utc)
    if requested_at.tzinfo is None:
        requested_at = requested_at.replace(tzinfo=timezone.utc)
    age = (now - requested_at.astimezone(timezone.utc)).total_seconds()
    return 0 <= age < max_age_seconds


async def join_status(bot, user_id: int, channels: list[str], db=None, channel_configs: dict | None = None) -> list[str]:
    """Check memberships concurrently and batch all pending-request reads into one query."""
    async def load_channel_configs() -> dict:
        if channel_configs is not None:
            return channel_configs
        if db is None or not channels:
            return {}
        rows = await db.settings.find({
            "key": "force_join_channel",
            "channel": {"$in": list(dict.fromkeys(
                channel.strip() for channel in channels if channel.strip()
            ))},
        }).to_list(length=None)
        return {str(config.get("channel")): config for config in rows}

    configs_task = asyncio.create_task(load_channel_configs())

    async def check_channel(raw: str):
        channel = raw.strip()
        if not channel:
            return None, None
        try:
            chat_arg = int(channel) if channel.lstrip("-").isdigit() else channel
            member, configs_by_channel = await asyncio.gather(
                bot.get_chat_member(chat_id=chat_arg, user_id=user_id),
                configs_task,
            )
            if _is_member_status(member):
                return None, None

            channel_cfg = configs_by_channel.get(channel)
            mode = (channel_cfg or {}).get("mode", "join_request")
            if mode == "join_request" and db is not None:
                chat = await bot.get_chat(chat_arg)
                if _is_private_chat(chat):
                    return channel, int(chat.id)
            return channel, None
        except TelegramAPIError:
            # Fail closed: Telegram API failures must not bypass Force Sub.
            return channel, None

    checked = await asyncio.gather(*(check_channel(channel) for channel in channels))
    pending_chat_ids = sorted({
        chat_id for channel, chat_id in checked if channel and chat_id is not None
    })
    accepted_pending_chat_ids = set()
    if pending_chat_ids:
        cursor = db.pending_join_requests.find(
            {"_id": {"$in": pending_chat_ids}, "users.id": int(user_id)},
            {"_id": 1, "users.$": 1},
        )
        async for record in cursor:
            entries = record.get("users", [])
            pending_user = next(
                (entry for entry in entries if int(entry.get("id", 0)) == int(user_id)),
                None,
            )
            if _pending_request_is_recent(pending_user):
                accepted_pending_chat_ids.add(int(record["_id"]))

    return [
        channel for channel, chat_id in checked
        if channel and (chat_id is None or chat_id not in accepted_pending_chat_ids)
    ]


# Active text-animation tasks are process-local; file/gate state itself remains in MongoDB.
_gate_animation_tasks: dict[tuple[int, str], tuple[asyncio.Task, int | None]] = {}
_gate_animation_stop_events: dict[tuple[int, str], asyncio.Event] = {}
_gate_animation_cycle_events: dict[tuple[int, str], asyncio.Event] = {}
_forcejoin_locks: dict[tuple[int, str], asyncio.Lock] = {}


async def _cancel_gate_animation(bot, user_id: int, payload: str,
                                 delete_separate: bool = True) -> int | None:
    key = (user_id, payload)
    entry = _gate_animation_tasks.get(key)
    stop_event = _gate_animation_stop_events.get(key)
    if stop_event:
        stop_event.set()
    if not entry:
        _gate_animation_stop_events.pop(key, None)
        return None
    task, separate_message_id = entry
    # Wake the animation immediately if it is sleeping. If a Telegram edit is
    # already in flight, let that one request finish before the final message
    # edit/delete so an old animation frame cannot overwrite the final state.
    if not task.done():
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.debug("Force Sub animation task ended during shutdown", exc_info=True)
    latest = _gate_animation_tasks.get(key)
    if latest and latest[0] is task:
        separate_message_id = latest[1]
        _gate_animation_tasks.pop(key, None)
    _gate_animation_stop_events.pop(key, None)
    if separate_message_id and delete_separate:
        async def cleanup_animation_message():
            try:
                await bot.delete_message(user_id, separate_message_id)
            except TelegramAPIError:
                pass
        asyncio.create_task(cleanup_animation_message())
    return separate_message_id


async def _animate_gate(bot, user_id: int, payload: str, gate_message: Message,
                        base_text: str, markup: InlineKeyboardMarkup, cfg: dict,
                        separate_message_id: int | None, animation_only: bool = False,
                        stop_event: asyncio.Event | None = None,
                        cycle_event: asyncio.Event | None = None):
    frames = cfg.get("frames")
    if not isinstance(frames, list) or not 1 <= len(frames) <= 6: frames = list(DEFAULT_ANIMATION_FRAMES)
    frames = [str(frame) for frame in frames]
    try: speed = float(cfg.get("speed", 0.25))
    except (TypeError, ValueError): speed = 0.25
    speed = min(1.0, max(0.20, speed))
    mode = cfg.get("mode", "poster")
    target_id = separate_message_id if mode == "message" else gate_message.message_id
    frame_index = 0
    frame_updates = 0
    # A single configured frame is a static display: do not repeatedly edit the same text.
    if len(frames) == 1:
        if cycle_event:
            cycle_event.set()
        return
    key = (user_id, payload)
    next_beat = time.monotonic() + speed
    key = (user_id, payload)
    try:
        while True:
            if stop_event and stop_event.is_set():
                break
            delay = max(0.0, next_beat - time.monotonic())
            if stop_event:
                # Event-driven wait means shutdown never waits for a frame beat.
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                if stop_event.is_set():
                    break
            else:
                await asyncio.sleep(delay)
            # Re-check immediately before issuing an edit. Verification may
            # have completed while the timer was waking up.
            if stop_event and stop_event.is_set():
                break
            frame_index = (frame_index + 1) % len(frames)
            animated = animation_frame_text(frames[frame_index])
            while True:
                try:
                    content = animated if animation_only else f"{base_text}\n\n{animated}"
                    if mode == "message":
                        # New Message mode also edits the same frame message;
                        # both animation modes must update frames in place.
                        await bot.edit_message_text(
                            chat_id=user_id, message_id=target_id,
                            text=content, parse_mode="HTML", reply_markup=markup,
                        )
                    else:
                        # Force Sub Poster mode must animate the SAME poster.
                        # Telegram's API does not let bots suppress its Edited label.
                        if gate_message.animation or gate_message.photo or gate_message.document:
                            await bot.edit_message_caption(
                                chat_id=user_id, message_id=target_id,
                                caption=content, parse_mode="HTML", reply_markup=markup,
                            )
                        else:
                            await bot.edit_message_text(
                                chat_id=user_id, message_id=target_id,
                                text=content, parse_mode="HTML", reply_markup=markup,
                            )
                    current = _gate_animation_tasks.get(key)
                    running_task = asyncio.current_task()
                    if current and current[0] is running_task:
                        _gate_animation_tasks[key] = (
                            running_task, target_id if mode == "message" else None
                        )
                    frame_updates += 1
                    if cycle_event and frame_updates >= len(frames) - 1:
                        cycle_event.set()
                except TelegramRetryAfter as exc:
                    retry_delay = max(speed, float(exc.retry_after))
                    if stop_event:
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=retry_delay)
                        except asyncio.TimeoutError:
                            pass
                        if stop_event.is_set():
                            return
                    else:
                        await asyncio.sleep(retry_delay)
                    next_beat = time.monotonic()
                    continue
                except TelegramBadRequest as exc:
                    if "message is not modified" not in str(exc).lower():
                        log.debug("Force Sub animation edit rejected", exc_info=True)
                        return
                except TelegramAPIError:
                    log.debug("Force Sub animation stopped because its message could not be edited", exc_info=True)
                    return
                break
            # Keep a fixed beat when requests are fast; avoid catch-up bursts when
            # Telegram takes longer than one configured interval.
            next_beat += speed
            if next_beat <= time.monotonic():
                next_beat = time.monotonic() + speed
    finally:
        # Never hold Force Join processing until the cycle timeout if animation
        # stopped early because Telegram rejected an edit or the task was stopped.
        if cycle_event:
            cycle_event.set()
        if _gate_animation_stop_events.get(key) is stop_event:
            _gate_animation_stop_events.pop(key, None)


async def _start_gate_animation(bot, user_id: int, payload: str, gate_message: Message,
                                base_text: str, markup: InlineKeyboardMarkup, cfg: dict,
                                animation_only: bool = False, wait_for_cycle: bool = False):
    if not cfg.get("enabled") or cfg.get("mode") == "disabled":
        return
    await _cancel_gate_animation(bot, user_id, payload)
    mode = cfg.get("mode", "poster")
    separate_id = None
    if mode == "message":
        frames = cfg.get("frames")
        if not isinstance(frames, list) or not 1 <= len(frames) <= 6: frames = list(DEFAULT_ANIMATION_FRAMES)
        first = animation_frame_text(frames[0])
        try:
            animation_message = await bot.send_message(user_id, first, parse_mode="HTML")
            separate_id = animation_message.message_id
        except TelegramAPIError:
            log.warning("Could not send separate Force Sub animation", exc_info=True)
            return
    stop_event = asyncio.Event()
    cycle_event = asyncio.Event()
    task = asyncio.create_task(
        _animate_gate(
            bot, user_id, payload, gate_message, base_text, markup, cfg,
            separate_id, animation_only, stop_event, cycle_event,
        )
    )
    key = (user_id, payload)
    _gate_animation_stop_events[key] = stop_event
    _gate_animation_cycle_events[key] = cycle_event
    _gate_animation_tasks[key] = (task, separate_id)
    if wait_for_cycle and mode == "message":
        await cycle_event.wait()


async def _wait_for_gate_animation_minimum_cycle(user_id: int, payload: str, mode: str) -> None:
    """Message mode waits for one cycle; poster mode never has a minimum-cycle delay."""
    if mode != "message":
        return
    cycle_event = _gate_animation_cycle_events.get((user_id, payload))
    if cycle_event:
        await cycle_event.wait()


async def gate_or_prompt(message:Message,payload:str,settings,database,bot, *, verify_button: bool = True)->bool:
    user=message.from_user
    if not user or user.id==settings.owner_id or await is_owner_or_moderator(database.db,user.id,settings):
        return False
    cfg, animation_cfg, channel_configs = await load_gate_settings(database.db)
    channels = await effective_force_join_channels(database, settings, cfg)
    if not channels:
        return False
    cfg["_selected_force_join_media"] = select_force_join_media(cfg)

    animation_enabled = bool(animation_cfg.get("enabled"))
    animation_mode = animation_cfg.get("mode", "poster")
    animation_post = None

    # Deeplink entry performs a membership check too, so show the configured
    # animation during that check rather than only after the user taps Verify.
    if animation_enabled:
        if animation_mode == "message":
            await _start_gate_animation(bot, user.id, payload, message, "", InlineKeyboardMarkup(inline_keyboard=[]), animation_cfg)
        else:
            frames = animation_cfg.get("frames")
            if not isinstance(frames, list) or not 1 <= len(frames) <= 6: frames = list(DEFAULT_ANIMATION_FRAMES)
            first = animation_frame_text(frames[0])
            try:
                selected_media = cfg.get("_selected_force_join_media")
                if selected_media and selected_media.get("type") == "animation":
                    animation_post = await bot.send_animation(
                        user.id, selected_media["file_id"],
                        caption=first, parse_mode="HTML",
                    )
                elif selected_media and selected_media.get("type") == "photo":
                    animation_post = await bot.send_photo(
                        user.id, selected_media["file_id"],
                        caption=first, parse_mode="HTML",
                    )
                else:
                    animation_post = None
                # Poster mode updates frames in the configured poster caption, never a separate text message.
                if animation_post:
                    await _start_gate_animation(
                        bot, user.id, payload, animation_post, "",
                        InlineKeyboardMarkup(inline_keyboard=[]), animation_cfg,
                        animation_only=True,
                    )
            except TelegramAPIError:
                log.warning("Could not create Force Sub animation poster during deeplink check", exc_info=True)
                animation_post = None

    missing = await join_status(bot, user.id, channels, database.db, channel_configs=channel_configs)
    # The stop helper below lets the current visible cycle finish.
    if not missing:
        await _cancel_gate_animation(bot, user.id, payload)
        if animation_post:
            try:
                await animation_post.delete()
            except TelegramAPIError:
                pass
        return False

    join_buttons = []
    channel_cfgs = [channel_configs.get(channel) or {} for channel in missing]
    saved_links = await load_force_join_invite_links(database.db, missing)
    targets = await asyncio.gather(*(
        resolve_force_join_button_target(
            bot, database.db, channel, channel_cfg, user.id, saved_links=saved_links
        )
        for channel, channel_cfg in zip(missing, channel_cfgs)
    ))
    for index, (channel, channel_cfg, target) in enumerate(zip(missing, channel_cfgs, targets)):
        button = build_force_join_channel_button(channel_cfg, index + 1, target, channel)
        if button:
            join_buttons.append(button)
    # Other Links are optional destinations, never part of join_status or verification.
    # They are visible only while at least one real Force Sub chat remains pending.
    join_buttons.extend(build_force_join_other_link_buttons(cfg.get("other_links"), len(missing)))
    rows = [join_buttons[i:i+2] for i in range(0, len(join_buttons), 2)]
    if verify_button:
        rows.append([InlineKeyboardButton(text=cfg.get("verify_text") or "♻️ 𝐓ʀʏ 𝐀ɢᴀɪɴ", callback_data=f"forcejoin:check:{payload}")])
    raw_text = ensure_default_quote_format(cfg.get("message") or "<blockquote><b><i>⚡ ʜᴇʏ {mention},</i></b></blockquote>\n\n<blockquote><i>ᴘʟᴇᴀsᴇ ᴊᴏɪɴ ᴀʟʟ <b><i>ʀᴇǫᴜɪʀᴇᴅ ᴄʜᴀɴɴᴇʟs</i></b> ᴛᴏ ᴜɴʟᴏᴄᴋ ᴀᴄᴄᴇss!</i></blockquote>\n<blockquote><i>ᴛᴀᴘ <b>『 𝐓ʀʏ 𝐀ɢᴀɪɴ 』</b> ᴀғᴛᴇʀ ᴊᴏɪɴɪɴɢ ᴛᴏ ᴠᴇʀɪғʏ.</i></blockquote>", "force_join")
    me = await get_bot_identity(bot)
    rendered = render_common_variables(raw_text, user, me).replace("{remaining_count}", str(len(missing)))
    markup = InlineKeyboardMarkup(inline_keyboard=rows)

    # Let Force Join checks and invite-link resolution run alongside the animation.
    # Only Message mode has a minimum cycle; Poster mode proceeds as soon as the work is ready.
    if animation_enabled:
        await _wait_for_gate_animation_minimum_cycle(user.id, payload, animation_mode)
    separate_animation_id = None
    if animation_enabled:
        separate_animation_id = await _cancel_gate_animation(
            bot, user.id, payload, delete_separate=(animation_mode != "message")
        )
    if animation_enabled and animation_mode == "poster" and animation_post:
        # Reuse the animated poster as the final Force Join post; only its caption/buttons change.
        await _edit_force_join_post(animation_post, rendered, markup)
        return True
    if animation_enabled and animation_mode == "message":
        # Publish the final Force Sub post and remove the last animation frame concurrently.
        async def delete_message_animation():
            if separate_animation_id:
                try:
                    await bot.delete_message(chat_id=user.id, message_id=separate_animation_id)
                except TelegramAPIError:
                    pass
        await asyncio.gather(
            _send_force_join_post(bot, user.id, cfg, rendered, markup),
            delete_message_animation(),
        )
        return True
    new_post = await _send_force_join_post(bot, user.id, cfg, rendered, markup)
    if separate_animation_id:
        try:
            await bot.delete_message(chat_id=user.id, message_id=separate_animation_id)
        except TelegramAPIError:
            pass
    return True

async def send_file_animation(bot, db, user_id: int) -> None:
    """Show and immediately clear the configured blink before file delivery."""
    msg = None
    try:
        cfg = await load_animation_config(db)
        text = str(cfg.get("file_animation_text") or "").strip()
        if not text:
            return
        msg = await bot.send_message(user_id, text, parse_mode="HTML")
        # Keep the blink brief, then remove it before sending the file.
        await asyncio.sleep(0.025)
    except TelegramAPIError:
        log.warning("Blink send failed; continuing delivery", exc_info=True)
    finally:
        if msg:
            try:
                await msg.delete()
            except TelegramAPIError:
                log.debug("Blink delete failed; continuing delivery", exc_info=True)




async def _cleanup_previous_file_collection(bot, state: FSMContext, fallback_chat_id: int) -> None:
    """Remove an older /file collection only after the replacement post is sent."""
    current = await state.get_state()
    if not current or not current.startswith("FileStates:"):
        return
    data = await state.get_data()
    await state.clear()
    for chat_id, message_id in (
        (data.get("prompt_chat_id", fallback_chat_id), data.get("prompt_message_id")),
        (data.get("panel_chat_id", fallback_chat_id), data.get("panel_message_id")),
    ):
        if not chat_id or not message_id:
            continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            log.debug("Could not remove previous file collection UI", exc_info=True)

async def delete_start_command_after(message: Message, db, *, delay: bool = True) -> None:
    """Let the destination post appear, then delete /start after one configured beat."""
    try:
        if delay:
            cfg = await load_animation_config(db)
            await asyncio.sleep(cfg["speed"])
        await message.delete()
    except Exception:
        log.debug("Could not delay/delete the incoming /start command", exc_info=True)


async def deliver_payload(bot,database,settings,user_id:int,payload:str,record:dict,request_key:str|None=None):
    me=await get_bot_identity(bot);link=f"https://t.me/{me.username}?start={payload}"
    # Batch records contain ordered IDs; only external-source batches store "chat".
    ids = record.get("id")
    if (isinstance(ids, list) and len(ids) > 1) or isinstance(record.get("source_message_id"), list) or isinstance(ids, dict) or (isinstance(ids, str) and "," in ids):
        record = {**record, "_source_chat_id": record.get("chat") or settings.source_channel_id}
        return await deliver_batch(bot,database.db,user_id=user_id,batch=record,deeplink=link,request_key=request_key)
    # Old batch records remain readable during the transition.
    if isinstance(record.get("items"), list):
        normalized=[]
        for item in record["items"]:
            normalized.append({
                "source_chat_id": item.get("source_chat_id") or settings.source_channel_id,
                "source_message_id": item["source_message_id"],
                **({"reply_markup": item["reply_markup"]} if item.get("reply_markup") else {}),
            })
        return await deliver_batch(bot,database.db,user_id=user_id,batch={**record,"items":normalized},deeplink=link,request_key=request_key)
    return await deliver_reference(bot,database.db,settings,user_id=user_id,file_doc=record,deeplink=link,request_key=request_key)

@router.message(CommandStart())
async def start_command(message:Message,command:CommandObject,settings:Settings,database,bot,state: FSMContext):
    user=message.from_user
    if not user:return
    repo=FileRepository(database.db)
    if not await repo.save_user(user):return
    payload=command.args or ""
    if payload:
        # Public start links contain only the 22-character token. The first seven
        # characters are the Deepcode; the remaining characters keep the URL
        # opaque without adding visible file/batch/deepcode prefixes.
        record = await repo.get_file(payload[:7]) if len(payload) == 22 and payload.isalnum() else None
        if not record:
            await message.answer("<i>This link is invalid or has expired.</i>", parse_mode="HTML")
            await _cleanup_previous_file_collection(bot, state, message.chat.id)
            await delete_start_command_after(message, database.db)
            return
        if await gate_or_prompt(message,payload,settings,database,bot):
            await _cleanup_previous_file_collection(bot, state, message.chat.id)
            await delete_start_command_after(message, database.db)
            return
        auto_delete_cfg = await database.db.settings.find_one({"key": "auto_delete", "enabled": True})
        request_key = f"start:{user.id}:{message.message_id}" if auto_delete_cfg else None
        if request_key and not await claim_delivery_request(database.db, request_key, user.id, payload):
            await delete_start_command_after(message, database.db)
            return
        success = False
        try:
            # Flash and clear the blink before delivering the file/batch.
            await send_file_animation(bot, database.db, message.chat.id)
            result=await deliver_payload(bot,database,settings,message.chat.id,payload,record,request_key=request_key)
            is_batch = isinstance(record.get("items"), list) or (isinstance(record.get("id"), list) and len(record.get("id")) > 1) or isinstance(record.get("id"), dict) or isinstance(record.get("source_message_id"), list) or (isinstance(record.get("id"), str) and "," in record.get("id"))
            if is_batch and result[0]==0:
                await message.answer("<i><i>None of the batch files could be delivered.</i> The source messages may be unavailable.</i>", parse_mode="HTML")
            elif is_batch and result[1]:
                log.warning("Batch delivery partial: %s delivered, %s failed",*result)
            elif not is_batch and result[0] == 0:
                await message.answer("<i>This file is currently unavailable. The source message may have been deleted or become inaccessible.</i>", parse_mode="HTML")
            success = result[0] > 0
        except TelegramAPIError:
            log.exception("Delivery failed for %s",payload);await message.answer("This file is currently unavailable. Please contact the bot owner.")
        except Exception:
            log.exception("Unexpected delivery failure for %s", payload)
            await message.answer("<i><i>Delivery failed due to a temporary error.</i> Please try the link again.</i>", parse_mode="HTML")
        finally:
            # The blink has already appeared before delivery.
            await _cleanup_previous_file_collection(bot, state, message.chat.id)
            await delete_start_command_after(message, database.db, delay=False)
            if request_key:
                try: await finish_delivery_request(database.db, request_key, success)
                except Exception: log.exception("Could not update delivery request status")
        return
    if await is_owner_or_moderator(database.db,user.id,settings):
        await delete_start_command_after(message, database.db)
        return
    # Plain /start checks Force Sub first; this prompt intentionally has no Verify button.
    if await gate_or_prompt(message, "", settings, database, bot, verify_button=False):
        await _cleanup_previous_file_collection(bot, state, message.chat.id)
        await delete_start_command_after(message, database.db)
        return
    cfg=await database.db.settings.find_one({"key":"start_message"}) or {}
    if cfg.get("enabled", True):
        markup = build_start_markup(cfg)
        default_start_text = (
            "<b>✨ ʜᴇʟʟᴏ</b> <i>{mention}</i>\n\n"
            "ɪ'm {bot_mention} ꜰɪʟᴇ ʙᴏᴛ ʙʏ <b><a href=\"https://t.me/lexianime\">Lexi Anime</a></b>.\n"
            "⚡ ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴅɪꜱᴄᴏᴠᴇʀ ᴍᴏʀᴇ ᴅᴇᴛᴀɪʟꜱ!"
        )
        raw_text = normalize_telegram_text(ensure_default_quote_format(cfg.get("text") or default_start_text, "start"))
        me = await get_bot_identity(message.bot)
        text = render_common_variables(raw_text, user, me)
        # Normal /start stays static; animated frames are reserved for Force Sub prompts.
        if cfg.get("poster_file_id"):
            await message.answer_animation(cfg["poster_file_id"], caption=text, reply_markup=markup, parse_mode="HTML")
        elif cfg.get("poster_photo_id"):
            await message.answer_photo(cfg["poster_photo_id"], caption=text, reply_markup=markup, parse_mode="HTML")
        else:
            await message.answer(text, reply_markup=markup, parse_mode="HTML")
    await _cleanup_previous_file_collection(bot, state, message.chat.id)
    await delete_start_command_after(message, database.db)

@router.message(F.text.startswith("/"))
async def invalid_command_for_users(message: Message, settings: Settings, database):
    """Send Invalid Message for user commands other than /start; keep admin commands working."""
    user = message.from_user
    if not user:
        raise SkipHandler
    command = (message.text or "").split(maxsplit=1)[0].split("@", 1)[0].lower()
    if command == "/start":
        raise SkipHandler
    if await is_owner_or_moderator(database.db, user.id, settings):
        raise SkipHandler
    # Reuse the same response logic as ordinary non-command messages.
    from app.handlers.misc import invalid_post
    await invalid_post(message, settings, database)


@router.callback_query(F.data == "afterdelete:remove")
async def delete_after_delete_post(query: CallbackQuery):
    """Delete only the After Delete post that owns this callback button."""
    if not query.message:
        await query.answer()
        return
    await query.answer()
    try:
        await query.message.delete()
    except TelegramAPIError:
        log.debug("Could not delete After Delete post from callback", exc_info=True)


@router.callback_query(F.data == "start:about")
async def start_about(query: CallbackQuery, database):
    await query.answer()
    if not query.from_user or await FileRepository(database.db).is_banned(query.from_user.id):
        return
    cfg = await database.db.settings.find_one({"key": "start_message"}) or {}
    if not cfg.get("enabled", True) or not cfg.get("about_enabled", True) or not query.message:
        return
    me = await get_bot_identity(query.bot)
    from app.handlers.about import DEFAULT_ABOUT
    rendered = render_common_variables(DEFAULT_ABOUT, query.from_user, me)
    back_markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❮❮ ʙᴀᴄᴋ", callback_data="start:about_back")]])
    # Keep the original Start post and switch its content in place.
    try:
        if query.message.photo or query.message.animation or query.message.document:
            await query.message.edit_caption(
                caption=rendered, parse_mode="HTML", reply_markup=back_markup,
            )
        else:
            await query.message.edit_text(
                rendered, parse_mode="HTML", reply_markup=back_markup,
                link_preview_options={"is_disabled": True},
            )
    except TelegramAPIError:
        log.warning("Could not edit Start post into About", exc_info=True)

@router.callback_query(F.data == "start:about_back")
async def start_about_back(query: CallbackQuery, settings: Settings, database):
    await query.answer()
    user = query.from_user
    msg = query.message
    if not user or not msg or await FileRepository(database.db).is_banned(user.id):
        return
    cfg = await database.db.settings.find_one({"key": "start_message"}) or {}
    if not cfg.get("enabled", True):
        return
    me = await get_bot_identity(query.bot)
    markup = build_start_markup(cfg)
    raw = cfg.get("text") or '<b>✨ ʜᴇʟʟᴏ</b> <i>{mention}</i>\n\nɪ\'m {bot_mention} ꜰɪʟᴇ ʙᴏᴛ ʙʏ <b><a href="https://t.me/lexianime">Lexi Anime</a></b>.\n⚡ ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴅɪꜱᴄᴏᴠᴇʀ ᴍᴏʀᴇ ᴅᴇᴛᴀɪʟꜱ!'
    rendered = render_common_variables(raw, user, me)
    # Restore the Start content on the same message.
    try:
        if msg.photo or msg.animation or msg.document:
            await msg.edit_caption(
                caption=rendered, parse_mode="HTML", reply_markup=markup,
            )
        else:
            await msg.edit_text(
                rendered, parse_mode="HTML", reply_markup=markup,
            )
    except TelegramAPIError:
        log.warning("Could not edit About post back to Start", exc_info=True)

@router.chat_join_request()
async def remember_pending_join_request(event, database):
    # One compact document per chat; refresh an existing user's timestamp atomically.
    chat_id = int(event.chat.id)
    user_id = int(event.from_user.id)
    requested_at = datetime.now(timezone.utc)
    await database.db.pending_join_requests.update_one(
        {"_id": chat_id},
        [{
            "$set": {
                "users": {
                    "$concatArrays": [
                        {
                            "$filter": {
                                "input": {"$ifNull": ["$users", []]},
                                "as": "entry",
                                "cond": {"$ne": ["$$entry.id", user_id]},
                            }
                        },
                        [{"id": user_id, "t": requested_at}],
                    ]
                }
            }
        }],
        upsert=True,
    )

@router.chat_member()
async def clear_accepted_private_join_request(event, database):
    """Remove a user's entry only when a private-chat request becomes membership."""
    if not _is_private_chat(event.chat):
        return
    if _is_member_status(event.old_chat_member) or not _is_member_status(event.new_chat_member):
        return
    chat_id = int(event.chat.id)
    await database.db.pending_join_requests.update_one(
        {"_id": chat_id},
        {"$pull": {"users": {"id": int(event.new_chat_member.user.id)}}},
    )
    await database.db.pending_join_requests.delete_one(
        {"_id": chat_id, "users": {"$size": 0}}
    )


async def _send_force_join_post(bot, user_id: int, cfg: dict, text: str, markup: InlineKeyboardMarkup):
    """Send a replacement Force Sub post before removing the previous one."""
    try:
        media = cfg.get("_selected_force_join_media") or select_force_join_media(cfg)
        # Keep legacy single-poster settings available as a final verification fallback.
        if not media and cfg.get("poster_file_id"):
            media = {"type": "animation", "file_id": cfg["poster_file_id"]}
        elif not media and cfg.get("poster_photo_id"):
            media = {"type": "photo", "file_id": cfg["poster_photo_id"]}
        if media and media.get("type") == "animation":
            return await bot.send_animation(user_id, media["file_id"], caption=text, reply_markup=markup, parse_mode="HTML")
        if media and media.get("type") == "photo":
            return await bot.send_photo(user_id, media["file_id"], caption=text, reply_markup=markup, parse_mode="HTML")
        return await bot.send_message(user_id, text, reply_markup=markup, parse_mode="HTML")
    except TelegramAPIError:
        log.warning("Configured Force Sub poster could not be sent; using text post", exc_info=True)
        return await bot.send_message(user_id, text, reply_markup=markup, parse_mode="HTML")


async def _edit_force_join_post(message: Message, text: str, markup: InlineKeyboardMarkup) -> bool:
    """Edit the existing poster in place to show only channels still needing a join."""
    try:
        if message.animation or message.photo or message.document:
            await message.edit_caption(caption=text, reply_markup=markup, parse_mode="HTML")
        else:
            await message.edit_text(text=text, reply_markup=markup, parse_mode="HTML")
        return True
    except TelegramAPIError:
        log.warning("Could not edit animation poster into Force Sub prompt", exc_info=True)
        return False

@router.callback_query(F.data.startswith("forcejoin:repair:"))
async def forcejoin_repair_link(query: CallbackQuery, database):
    """Retry resolving a real join URL and replace the temporary callback button."""
    if not query.message or not query.message.reply_markup:
        await query.answer()
        return
    channel = query.data.split(":", 2)[2]
    channel_cfg = await database.db.settings.find_one(
        {"key": "force_join_channel", "channel": channel}
    ) or {}
    if not await ensure_force_join_link(query.bot, database.db, channel, channel_cfg):
        await query.answer("Could not prepare this channel link. Please try again.", show_alert=True)
        return
    channel_cfg = await database.db.settings.find_one(
        {"key": "force_join_channel", "channel": channel}
    ) or channel_cfg
    target = await resolve_force_join_button_target(query.bot, database.db, channel, channel_cfg, query.from_user.id)
    if target:
        rows = []
        for row in query.message.reply_markup.inline_keyboard:
            updated_row = []
            for button in row:
                if button.callback_data == query.data:
                    updated_row.append(InlineKeyboardButton(text=button.text, url=target))
                else:
                    updated_row.append(button)
            rows.append(updated_row)
        try:
            await query.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        except TelegramAPIError:
            log.warning("Could not replace repaired Force Sub URL button", exc_info=True)
    await query.answer()


@router.callback_query(F.data.startswith("forcejoin:check:"))
async def forcejoin_check(query: CallbackQuery, settings: Settings, database, bot):
    if not query.from_user:
        await query.answer()
        return
    payload = query.data.split(":", 2)[2]
    key = (query.from_user.id, payload)
    lock = _forcejoin_locks.setdefault(key, asyncio.Lock())
    if lock.locked():
        await query.answer("ᴠᴇʀɪꜰʏɪɴɢ...", show_alert=False)
        return
    async with lock:
        try:
            await _forcejoin_check_impl(query, settings, database, bot)
        finally:
            if _forcejoin_locks.get(key) is lock:
                _forcejoin_locks.pop(key, None)


async def _forcejoin_check_impl(query: CallbackQuery, settings: Settings, database, bot):
    await query.answer()
    payload=query.data.split(":",2)[2]
    if not query.from_user or await FileRepository(database.db).is_banned(query.from_user.id):
        return

    user_id = query.from_user.id
    old_post = query.message
    # Stop animation without waiting for its frame/request to finish.
    await _cancel_gate_animation(bot, user_id, payload, delete_separate=False)
    # Load independent settings concurrently so the Verify animation can start sooner.
    force_cfg, animation_cfg, channel_configs = await load_gate_settings(database.db)
    channels = await effective_force_join_channels(database, settings, force_cfg)
    force_cfg["_selected_force_join_media"] = select_force_join_media(force_cfg)
    force_sub_enabled = bool(channels)
    if force_cfg.get("enabled") != force_sub_enabled:
        await database.db.settings.update_one(
            {"key": "force_join"}, {"$set": {"enabled": force_sub_enabled}}, upsert=True
        )
    animation_enabled = bool(animation_cfg.get("enabled"))
    animation_mode = animation_cfg.get("mode", "poster")
    animation_post = None

    # In poster mode, the configured Force Sub media must remain visible during
    # verification. Editing a text-only old post would otherwise silently skip it.
    if old_post and animation_enabled:
        if animation_mode == "message":
            await _start_gate_animation(
                bot, user_id, payload, old_post, "",
                InlineKeyboardMarkup(inline_keyboard=[]), animation_cfg,
            )
        else:
            frames = animation_cfg.get("frames")
            if not isinstance(frames, list) or not 1 <= len(frames) <= 6: frames = list(DEFAULT_ANIMATION_FRAMES)
            first = animation_frame_text(frames[0])
            empty_markup = InlineKeyboardMarkup(inline_keyboard=[])
            try:
                selected_media = force_cfg.get("_selected_force_join_media")
                if selected_media and selected_media.get("type") == "animation":
                    animation_post = await bot.send_animation(
                        user_id, selected_media["file_id"],
                        caption=first, parse_mode="HTML",
                    )
                elif selected_media and selected_media.get("type") == "photo":
                    animation_post = await bot.send_photo(
                        user_id, selected_media["file_id"],
                        caption=first, parse_mode="HTML",
                    )
                else:
                    animation_post = None
                # Poster mode updates frames in this same media caption, never a separate text message.
                if animation_post:
                    await _start_gate_animation(
                        bot, user_id, payload, animation_post, "", empty_markup,
                        animation_cfg, animation_only=True,
                    )
            except TelegramAPIError:
                log.warning("Could not create Force Sub animation poster", exc_info=True)
                animation_post = None

    missing = [] if await is_owner_or_moderator(database.db, user_id, settings) else await join_status(
        bot, user_id, channels, database.db, channel_configs=channel_configs
    )
    if missing:
        join_buttons = []
        channel_cfgs = [channel_configs.get(channel) or {} for channel in missing]
        # Resolve all saved private invite URLs with one collection query.
        saved_links = await load_force_join_invite_links(database.db, missing)
        targets = await asyncio.gather(*(
            resolve_force_join_button_target(
                bot, database.db, channel, channel_cfg, user_id, saved_links=saved_links
            )
            for channel, channel_cfg in zip(missing, channel_cfgs)
        ))
        for index, (channel, channel_cfg, target) in enumerate(zip(missing, channel_cfgs, targets)):
            button = build_force_join_channel_button(channel_cfg, index + 1, target, channel)
            if button:
                join_buttons.append(button)
        # Keep optional Other Links visible while any required Force Sub chat is pending.
        join_buttons.extend(build_force_join_other_link_buttons(force_cfg.get("other_links"), len(missing)))
        rows = [join_buttons[i:i+2] for i in range(0, len(join_buttons), 2)]
        rows.append([InlineKeyboardButton(text=force_cfg.get("verify_text") or "♻️ 𝐕ᴇʀɪғʏ 𝐀ɢᴀɪɴ", callback_data=f"forcejoin:check:{payload}")])
        me = await get_bot_identity(bot)
        raw_text = ensure_default_quote_format(force_cfg.get("message") or "<blockquote><b><i>⚡ ʜᴇʏ {mention},</i></b></blockquote>\n\n<blockquote><i>ᴘʟᴇᴀsᴇ ᴊᴏɪɴ ᴀʟʟ <b><i>ʀᴇǫᴜɪʀᴇᴅ ᴄʜᴀɴɴᴇʟs</i></b> ᴛᴏ ᴜɴʟᴏᴄᴋ ᴀᴄᴄᴇss!</i></blockquote>\n<blockquote><i>ᴛᴀᴘ </i><b>『 ᴠᴇʀɪғʏ ᴀɢᴀɪɴ 』</b><i> ᴀғᴛᴇʀ ᴊᴏɪɴɪɴɢ ᴛᴏ ᴠᴇʀɪғʏ.</i></blockquote>", "force_join")
        rendered = render_common_variables(normalize_telegram_text(raw_text), query.from_user, me).replace("{remaining_count}", str(len(missing)))
        markup = InlineKeyboardMarkup(inline_keyboard=rows)

        # Wait only for Message mode's minimum cycle, after verification work has run.
        # Poster mode has no minimum-cycle limit and is replaced immediately when ready.
        if animation_enabled:
            await _wait_for_gate_animation_minimum_cycle(user_id, payload, animation_mode)
        # Stop the animation, then edit its poster in place with the current
        # remaining-channel buttons and configured Force Sub message.
        if animation_mode == "message":
            separate_animation_id = await _cancel_gate_animation(
                bot, user_id, payload, delete_separate=False
            )
        else:
            separate_animation_id = await _cancel_gate_animation(bot, user_id, payload)
        if animation_enabled and animation_mode == "poster" and animation_post:
            # The same animated poster becomes the final Force Join post.
            await _edit_force_join_post(animation_post, rendered, markup)
            if old_post and old_post.message_id != animation_post.message_id:
                try:
                    await old_post.delete()
                except TelegramAPIError:
                    pass
            return

        if animation_enabled and animation_mode == "message":
            # Publish the final Force Sub post and remove the animation frame concurrently.
            async def delete_message_animation():
                if separate_animation_id:
                    try:
                        await bot.delete_message(chat_id=user_id, message_id=separate_animation_id)
                    except TelegramAPIError:
                        pass
            new_post, _ = await asyncio.gather(
                _send_force_join_post(bot, user_id, force_cfg, rendered, markup),
                delete_message_animation(),
            )
            if old_post and old_post.message_id != new_post.message_id:
                try:
                    await old_post.delete()
                except TelegramAPIError:
                    pass
            return

        new_post = await _send_force_join_post(bot, user_id, force_cfg, rendered, markup)
        if animation_post and animation_post.message_id != new_post.message_id:
            try:
                await animation_post.delete()
            except TelegramAPIError:
                pass
        if separate_animation_id:
            try:
                await bot.delete_message(chat_id=user_id, message_id=separate_animation_id)
            except TelegramAPIError:
                pass
        if old_post and old_post.message_id != new_post.message_id:
            try:
                await old_post.delete()
            except TelegramAPIError:
                pass
        return

    # Verification succeeded: Message mode completes its minimum cycle; Poster mode does not wait.
    # Then remove the Force Sub prompt before sending the requested file or batch item.
    if animation_enabled:
        await _wait_for_gate_animation_minimum_cycle(user_id, payload, animation_mode)
    separate_animation_id = await _cancel_gate_animation(
        bot, user_id, payload, delete_separate=False
    )
    if animation_post and animation_post.message_id != (old_post.message_id if old_post else None):
        try:
            await animation_post.delete()
        except TelegramAPIError:
            log.info("Could not remove Force Sub verification animation")
    repo = FileRepository(database.db)
    # Files and batches share the same collection and Deepcode lookup.
    record = await repo.get_file(payload[:7]) if len(payload) == 22 and payload.isalnum() else None
    if not record:
        if old_post:
            try: await old_post.delete()
            except TelegramAPIError: pass
        await bot.send_message(user_id,"<i>This link is invalid or has expired.</i>", parse_mode="HTML")
        return
    request_anchor = old_post.message_id if old_post else query.id
    request_key = f"forcejoin:{user_id}:{request_anchor}:{payload}"
    if not await claim_delivery_request(database.db, request_key, user_id, payload):
        return
    # Delete the Force Sub post first. Await this API call before beginning delivery,
    # so the verification prompt cannot appear after the file in normal operation.
    if old_post:
        try:
            await old_post.delete()
        except TelegramAPIError:
            log.warning("Could not remove Force Sub post before delivery", exc_info=True)
    if separate_animation_id:
        try:
            await bot.delete_message(chat_id=user_id, message_id=separate_animation_id)
        except TelegramAPIError:
            pass
    success = False
    try:
        # Show and clear the blink before the file/batch is sent.
        await send_file_animation(bot, database.db, user_id)
        result=await deliver_payload(bot,database,settings,user_id,payload,record,request_key=request_key)
        is_batch = isinstance(record.get("items"), list)
        if is_batch and result[0]==0:
            await bot.send_message(user_id,"<i>None of the batch files could be delivered.</i>", parse_mode="HTML")
        elif not is_batch and result[0] == 0:
            await bot.send_message(user_id,"<i>This file is currently unavailable. The source message may have been deleted or become inaccessible.</i>", parse_mode="HTML")
        success = result[0] > 0
    except TelegramAPIError:
        log.exception("Delivery after Force Sub failed")
        await bot.send_message(user_id,"<i>File delivery failed. Contact the owner.</i>", parse_mode="HTML")
    except Exception:
        log.exception("Unexpected delivery failure after Force Sub")
        await bot.send_message(user_id,"<i>Delivery failed due to a temporary error.</i>", parse_mode="HTML")
    finally:
        try: await finish_delivery_request(database.db, request_key, success)
        except Exception: log.exception("Could not update Force Sub delivery request status")

