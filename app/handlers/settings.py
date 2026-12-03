"""Blueprint-aligned inline settings pages with persistent MongoDB values."""
import html
from urllib.parse import urlparse
from datetime import datetime, timezone
from aiogram import Router, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, MessageEntity, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat, ReplyKeyboardRemove, ChatAdministratorRights
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.dispatcher.event.bases import SkipHandler
from app.config import Settings
from app.services.permissions import is_owner, is_owner_or_moderator, is_banned
from app.services.text_format import normalize_telegram_text
from app.services.links import shorten_url
from app.handlers.start import effective_force_join_channels, normalize_animation_config, ensure_force_join_link, cleanup_pending_join_requests_for_channel
from app.services.bot_identity import get_bot_identity

router = Router(name="settings")

def shortener_validation_error(exc: Exception, token: str) -> str:
    """Return useful provider diagnostics without echoing the submitted API token."""
    status = getattr(exc, "status", None)
    if status:
        return f"Provider returned HTTP {status}. Check the API endpoint and token."
    reason = str(exc).replace(token, "[hidden]").strip()
    if not reason:
        reason = type(exc).__name__
    return f"Provider validation failed: {reason[:160]}"


def normalize_http_url(raw: str) -> str | None:
    """Accept common URL forms while storing a canonical clickable URL."""
    value = str(raw or "").strip().strip("<>").strip()
    if not value:
        return None
    if value.startswith("@"):
        value = "https://t.me/" + value[1:]
    elif value.startswith(("t.me/", "telegram.me/", "www.")):
        value = "https://" + value
    elif "://" not in value:
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
        return None
    return value


def normalize_forcejoin_other_url(raw: str) -> str | None:
    """Normalize Telegram deep links and ordinary web links for Other Links."""
    value = str(raw or "").strip().strip("<>").strip()
    if value.startswith("tg://resolve?"):
        query = dict(
            part.split("=", 1) for part in value.split("?", 1)[1].split("&")
            if "=" in part
        )
        domain = query.get("domain")
        if domain:
            value = f"https://t.me/{domain}"
            if query.get("start"):
                value += f"?start={query['start']}"
    elif value.startswith("tg://join?"):
        query = dict(
            part.split("=", 1) for part in value.split("?", 1)[1].split("&")
            if "=" in part
        )
        invite = query.get("invite")
        if invite:
            value = f"https://t.me/+{invite}"
    return normalize_http_url(value)


def unicode_buttons(value: str) -> str:
    if str(value) == "📟 UPDATE CHANNEL":
        return str(value)
    table = str.maketrans({
        "A": "ᴀ", "B": "ʙ", "C": "ᴄ", "D": "ᴅ", "E": "ᴇ", "F": "ꜰ",
        "G": "ɢ", "H": "ʜ", "I": "ɪ", "J": "ᴊ", "K": "ᴋ", "L": "ʟ",
        "M": "ᴍ", "N": "ɴ", "O": "ᴏ", "P": "ᴘ", "Q": "ǫ", "R": "ʀ",
        "S": "ꜱ", "T": "ᴛ", "U": "ᴜ", "V": "ᴠ", "W": "ᴡ", "X": "x",
        "Y": "ʏ", "Z": "ᴢ",
    })
    return "".join(ch.translate(table) if ch.isascii() and ch.isalpha() else ch for ch in str(value))
AUTO_DELETE_MINUTES = (2, 5, 10, 15, 30, 60, 180, 360, 720, 1440)
DEFAULT_NOTICE = "<blockquote><b><i>Tʜɪs ғɪʟᴇ ᴡɪʟʟ ʙᴇ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ ᴅᴇʟᴇᴛᴇᴅ ɪɴ 5 ᴍɪɴᴜᴛᴇs.\nMᴀᴋᴇ sᴜʀᴇ ᴛᴏ sᴀᴠᴇ ɪᴛ ʙᴇғᴏʀᴇ ɪᴛ ɢᴇᴛs ᴅᴇʟᴇᴛᴇᴅ..!</i></b></blockquote>"
DEFAULT_START_TEXT = "<blockquote><b><i>✨ ʜᴇʟʟᴏ {mention}</i></b></blockquote>\n\nɪ'm ᴀ ᴘᴇʀᴍᴀɴᴇɴᴛ ꜰɪʟᴇ ꜱᴛᴏʀᴇ ʙᴏᴛ ʙʏ <b><i>{anime}</i></b>.\n⚡ ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴅɪꜱᴄᴏᴠᴇʀ ᴍᴏʀᴇ ᴅᴇᴛᴀɪʟꜱ!"
DEFAULT_AFTER_TEXT = "<blockquote><i>ʏᴏᴜʀ ғɪʟᴇ ʜᴀs ʙᴇᴇɴ sᴜᴄᴄᴇssғᴜʟʟʏ ᴅᴇʟᴇᴛᴇᴅ! ✅\nᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ʀᴇsᴛᴏʀᴇ ʏᴏᴜʀ ғɪʟᴇ.</i></blockquote>"
DEFAULT_AFTER_BUTTON = "↻ ʀᴇsᴛᴏʀᴇ ғɪʟᴇ ɴᴏᴡ!"
DEFAULT_INVALID = "<b><i>🚫 Do Not Send Unnecessary Messages to the Bot!</i></b>"
DEFAULT_FORCE_JOIN_MESSAGE = "<blockquote><b><i>⚡ ʜᴇʏ {mention},</i></b></blockquote>\n\n<blockquote><i>ᴘʟᴇᴀsᴇ ᴊᴏɪɴ ᴀʟʟ <b><i>ʀᴇǫᴜɪʀᴇᴅ ᴄʜᴀɴɴᴇʟs</i></b> ᴛᴏ ᴜɴʟᴏᴄᴋ ᴀᴄᴄᴇss!</i></blockquote>\n<blockquote><i>ᴛᴀᴘ </i><b>『 ᴠᴇʀɪғʏ ᴀɢᴀɪɴ 』</b><i> ᴀғᴛᴇʀ ᴊᴏɪɴɪɴɢ ᴛᴏ ᴠᴇʀɪғʏ.</i></blockquote>"


def formatted_input_text(message, fallback):
    """Preserve Telegram formatting entities as HTML for HTML-rendered bot messages."""
    html_text = getattr(message, "html_text", None)
    if html_text:
        return html_text.strip()
    return normalize_telegram_text(fallback).strip()


def plain_preview(value):
    """Convert saved HTML-formatted text to readable plain text for alert popups."""
    import re
    from html import unescape
    return unescape(re.sub(r"</?[^>]+>", "", str(value or ""))).strip()

class SettingInput(StatesGroup):
    waiting = State()

def force_join_mode_for_chat(chat) -> str:
    """Public usernames use the public link; private chats require join approval."""
    return "normal" if getattr(chat, "username", None) else "join_request"

def valid_button_text(value: str) -> bool:
    """Telegram inline keyboard button labels must contain 1 to 64 characters."""
    text = str(value or "").strip()
    return 1 <= len(text) <= 64


async def save_force_join_channel_label(bot, db, channel: str, label: str):
    """Save a label only on its channel and repair that channel's join URL if needed."""
    values = {"key": "force_join_channel", "channel": channel, "button_text": label}
    try:
        chat_arg = int(channel) if str(channel).lstrip("-").isdigit() else channel
        chat = await bot.get_chat(chat_arg)
        values.update({
            "channel_title": chat.title or str(chat.id),
            "chat_type": chat.type,
            "mode": force_join_mode_for_chat(chat),
            "metadata_cached_at": datetime.now(timezone.utc),
        })
        if chat.username:
            values["button_url"] = f"https://t.me/{chat.username}"
        else:
            # Keep the existing private-chat setup behaviour when the label is edited.
            invite = await bot.create_chat_invite_link(
                chat_id=chat.id, creates_join_request=True
            )
            values["button_url"] = invite.invite_link
    except TelegramAPIError:
        # Preserve the label update even if Telegram temporarily cannot resolve
        # the chat; a later edit can repair its URL.
        pass
    result = await db.settings.update_one(
        {"key": "force_join_channel", "channel": channel},
        {"$set": values},
        upsert=False,
    )
    if not getattr(result, "matched_count", 0):
        await db.settings.update_one(
            {"key": "force_join_channel", "channel": channel},
            {"$set": values},
            upsert=True,
        )

async def allowed(m, settings, database):
    return bool(m.from_user and await is_owner_or_moderator(database.db, m.from_user.id, settings))

async def patch(db, key, values, defaults=None):
    update = {"$set": {"key": key, **values}}
    if defaults:
        update["$setOnInsert"] = defaults
    await db.settings.update_one({"key": key, "channel": {"$exists": False}}, update, upsert=True)

def time_label(minutes: int) -> str:
    return f"{minutes // 60}h" if minutes >= 60 else f"{minutes}m"

def time_words(minutes: int) -> str:
    if minutes >= 60 and minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} ᴍɪɴᴜᴛᴇs"

def custom_button_settings_rows(buttons):
    """Render at most two configured custom buttons, one per row with its remove control."""
    rows = []
    for i, item in enumerate(buttons[:2]):
        rows.append([
            InlineKeyboardButton(text=str(item.get("text", f"Button {i+1}"))[:64], url=item.get("url")),
            InlineKeyboardButton(text="✖", callback_data=f"settings:custom_button_remove:{i}"),
        ])
    return rows


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=str(label) if str(data).startswith(("settings:forcejoin_channel:", "settings:forcejoin_other_item:")) else unicode_buttons(label),
                callback_data=data,
            )
            for label, data in row
        ]
        for row in rows
    ])

def format_settings_page(text: str) -> str:
    """Normalize a settings page: one underlined title, never a divider."""
    import re

    raw = str(text).replace("\u0332", "")
    lines = raw.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return ""

    heading = lines.pop(0).strip()
    # Strip old markup/decorations from title before applying one canonical style.
    heading = re.sub(r"</?(?:b|u|i)>", "", heading, flags=re.IGNORECASE)
    heading = heading.replace("_", "").strip()
    heading = " ".join(heading.split())
    # Drop any blank or divider-only lines directly beneath the title.
    while lines and (not lines[0].strip() or re.fullmatch(r"[_—\-\s]+", lines[0])):
        lines.pop(0)
    body = "\n".join(lines).rstrip()
    title = f"<b><u>{heading}</u></b>"
    if body and "<i>" not in body and "</i>" not in body:
        body = f"<i>{body}</i>"
    return title + (f"\n\n{body}" if body else "")

def format_input_prompt(prompt):
    """Italicize plain settings prompts and render {template_variables} as copyable code."""
    import re

    text = str(prompt or "")
    # Keep intentional Telegram HTML (especially <code> variables) intact,
    # while applying italic to the complete prompt without exposing raw tags.
    if "<" in text and ">" in text:
        if "<i>" in text.lower() and "</i>" in text.lower():
            return text
        return "<i>" + text + "</i>"
    text = html.escape(text)
    text = re.sub(
        r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda match: "<code>{" + match.group(1) + "}</code>",
        text,
    )
    return "<i>" + text + "</i>"


async def show_input_prompt(query, state, field, prompt, back_action, **extra):
    """Send a separate prompt; remember its ID so Back/Cancel can remove it."""
    if not query.message:
        return
    prompt_message = await query.message.answer(
        format_input_prompt(prompt),
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
    )
    await track_temporary_prompt(state, prompt_message)
    await state.set_state(SettingInput.waiting)
    await state.update_data(
        field=field,
        input_prompt_chat_id=prompt_message.chat.id,
        input_prompt_message_id=prompt_message.message_id,
        input_back_action=back_action,
        **extra,
    )


async def track_temporary_prompt(state, message):
    """Track standalone bot prompts so navigation can remove them."""
    data = await state.get_data()
    ids = list(data.get("temporary_prompt_ids", []))
    ids.append({"chat_id": message.chat.id, "message_id": message.message_id})
    await state.update_data(temporary_prompt_ids=ids)


async def tracked_answer(message, state, *args, **kwargs):
    """Send a settings-flow message and remember it for cleanup on page navigation."""
    if args and isinstance(args[0], str) and kwargs.get("parse_mode") is None:
        args = (format_input_prompt(args[0]), *args[1:])
        kwargs["parse_mode"] = "HTML"
    sent = await message.answer(*args, **kwargs)
    await track_temporary_prompt(state, sent)
    return sent


async def clear_state_preserving_prompts(state):
    """Clear the active input flow without losing messages to delete on navigation."""
    data = await state.get_data()
    prompt_ids = list(data.get("temporary_prompt_ids", []))
    await state.clear()
    if prompt_ids:
        await state.update_data(temporary_prompt_ids=prompt_ids)


async def remove_temporary_prompts(bot, data):
    """Delete standalone prompts associated with the current settings flow."""
    prompts = list(data.get("temporary_prompt_ids", []))
    prompt_chat = data.get("input_prompt_chat_id")
    prompt_message = data.get("input_prompt_message_id")
    if prompt_chat and prompt_message:
        prompts.append({"chat_id": prompt_chat, "message_id": prompt_message})
    seen = set()
    for prompt in prompts:
        chat_id, message_id = prompt.get("chat_id"), prompt.get("message_id")
        if not chat_id or not message_id or (chat_id, message_id) in seen:
            continue
        seen.add((chat_id, message_id))
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            pass


async def remove_input_prompt(bot, data):
    chat_id = data.get("input_prompt_chat_id")
    message_id = data.get("input_prompt_message_id")
    if chat_id and message_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            pass


async def refresh_media_parent_panel(bot, chat_id, message_id, kind, db, settings):
    """Return to the parent settings page after media is saved."""
    if not chat_id or not message_id:
        return
    if kind == "forcejoin_media":
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        items = forcejoin_media_items(cfg)
        rows = [
            [(f"MEDIA {i + 1}", f"settings:forcejoin_media_item:{i}")
             for i in range(start, min(start + 2, len(items)))]
            for start in range(0, len(items), 2)
        ]
        if len(items) < 10:
            rows.append([("✚ ADD", "settings:forcejoin_media_add")])
        rows.append([("❮❮ BACK", "settings:forcejoin")])
        text = "FORCE SUB MEDIA\\n\\nAdd or remove the image/GIF shown with the Force Sub message."
        markup = kb(rows)
    elif kind == "forcejoin":
        text, markup = await build_forcejoin_page(bot, db, settings)
    elif kind == "start":
        cfg = await db.settings.find_one({"key": "start_message"}) or {}
        text = "MEDIA\n\nInclude an image or GIF with your start message."
        media_rows = [[("✚ ADD", "settings:start_poster_add")]]
        if cfg.get("poster_file_id") or cfg.get("poster_photo_id"):
            media_rows[0].append(("REMOVE", "settings:start_poster_remove"))
        media_rows.append([("❮❮ BACK", "settings:start")])
        markup = kb(media_rows)
    elif kind == "invalid_media":
        cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
        text = "MEDIA\n\n<i>Include an image or GIF with your Invalid Message.</i>"
        media_rows = [[("✚ ADD", "settings:poster_add")]]
        if cfg.get("poster_file_id") or cfg.get("poster_photo_id"):
            media_rows[0].append(("REMOVE", "settings:poster_remove"))
        media_rows.append([("❮❮ BACK", "settings:invalid")])
        markup = kb(media_rows)
    else:
        cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
        caption = cfg.get("text")
        caption_status = "Default ✨" if not caption or caption == DEFAULT_INVALID else "Added ✅"
        media_status = "Added ✅" if cfg.get("poster_file_id") or cfg.get("poster_photo_id") else "None ❌"
        about_status = "Enabled ✅" if cfg.get("about_enabled", False) else "Disabled ❌"
        text = (
            "INVALID MESSAGE\n\n"
            "<i>Customize your bot's Invalid Message using the following options.</i>\n\n"
            f"<i>Caption: {caption_status}\nMedia: {media_status}\nAbout: {about_status}</i>"
        )
        markup = kb([
            [("CAPTION", "settings:invalid_text"), ("MEDIA", "settings:invalid_poster")],
            [("BUTTONS", "settings:invalid_button"), ("ABOUT", "settings:invalid_about_toggle")],
            [("❮❮ BACK", "settings:home")],
        ])
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=format_settings_page(text), parse_mode="HTML", reply_markup=markup,
            link_preview_options={"is_disabled": True},
        )
    except TelegramAPIError:
        try:
            await bot.send_message(
                chat_id=chat_id, text=format_settings_page(text), parse_mode="HTML",
                reply_markup=markup, link_preview_options={"is_disabled": True},
            )
        except TelegramAPIError:
            pass


async def finish_input_panel(message, state, title, back_action):
    """Delete the temporary input prompt; send success separately and keep the panel."""
    data = await state.get_data()
    await remove_input_prompt(message.bot, data)
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    await tracked_answer(message, state, f"<b><u>{title}</u></b>\n\nYour changes have been saved successfully.", parse_mode="HTML")


async def edit_page(query, text, keyboard):
    """Edit the current settings panel, returning the message that now owns it."""
    if not query.message:
        return None
    text = format_settings_page(text)
    try:
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML", link_preview_options={"is_disabled": True})
        return query.message
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return query.message
    except TelegramAPIError:
        pass
    # If Telegram refuses the edit, replace the panel and remove the previous
    # message. Return the replacement so multi-step flows store the correct ID.
    try:
        replacement = await query.message.answer(
            text, reply_markup=keyboard, parse_mode="HTML",
            link_preview_options={"is_disabled": True},
        )
    except TelegramAPIError:
        return query.message
    try:
        await query.message.delete()
    except TelegramAPIError:
        pass
    return replacement

async def render_home(query):
    me = await get_bot_identity(query.bot)
    # The bot name remains a clickable mention, while previews are disabled in edit_page.
    import html
    name = f'<a href="https://t.me/{me.username}">{html.escape(me.full_name)}</a>' if me.username else html.escape(me.full_name)
    await edit_page(query, f"CUSTOMIZE\n<i>✰ Name: {name}</i>\n\n<i>Configure Bot Settings Using the Buttons Below.</i>", kb([
        [("START", "settings:start"), ("FORCE SUB", "settings:forcejoin")],
        [("ANIMATION", "settings:forcejoin_animation"), ("AUTO DELETE", "settings:auto")],
        [("INVALID", "settings:invalid"), ("SHORTENER", "settings:shortener")],
        [("MODERATORS", "settings:mods"), ("STATS", "settings:stats")],
        [("CUSTOM BUTTON", "settings:custom_button")],
    ]))

async def build_forcejoin_page(bot, db, settings):
    cfg = await db.settings.find_one({"key": "force_join"}) or {}
    channels = await effective_force_join_channels(
        type("DatabaseView", (), {"db": db})(), settings, cfg
    )
    # Fetch all cached channel metadata in one MongoDB read. Opening this
    # panel never calls Telegram get_chat or queries channels one by one.
    channel_docs = await db.settings.find({
        "key": "force_join_channel",
        "channel": {"$in": channels[:10]},
    }).to_list(length=10)
    channel_map = {str(item.get("channel")): item for item in channel_docs}
    channel_buttons = []
    for i, channel in enumerate(channels[:10]):
        channel_cfg = channel_map.get(channel, {})
        label = (
            channel_cfg.get("channel_title")
            or channel_cfg.get("title")
            or channel.lstrip("@")
        )
        channel_buttons.append(((label or channel.lstrip("@"))[:64], f"settings:forcejoin_channel:{i}"))
    rows = [channel_buttons[i:i+2] for i in range(0, len(channel_buttons), 2)]
    other_links = cfg.get("other_links") if isinstance(cfg.get("other_links"), list) else []
    other_link_buttons = []
    for i, item in enumerate(other_links[:10]):
        if not isinstance(item, dict):
            continue
        label = str(item.get("button_text") or "Other")[:64]
        other_link_buttons.append((label, f"settings:forcejoin_other_item:{i}"))
    rows.extend(
        other_link_buttons[i:i+2]
        for i in range(0, len(other_link_buttons), 2)
    )
    if len(channels) < 10:
        rows.append([("✚ ADD", "settings:forcejoin_add")])
    # Force Sub is active exactly while at least one channel is configured.
    enabled = bool(channels)
    if cfg.get("enabled") != enabled:
        await db.settings.update_one(
            {"key": "force_join"},
            {"$set": {"enabled": enabled}},
            upsert=True,
        )
    rows.extend([
        [("CAPTION", "settings:forcejoin_message"), ("MEDIA", "settings:forcejoin_media")],
        [("VERIFY", "settings:forcejoin_verify_text")],
        [("❮❮ BACK", "settings:home")],
    ])
    text = ("FORCE SUB\n\n"
            f"Status: {'ENABLED ✅' if enabled else 'DISABLED ❌'}\n\n"
            "Users must verify the required channels before receiving files.\n\n"
            "You can add up to 10 force-sub channels.")
    return text, kb(rows)


def forcejoin_media_items(cfg: dict) -> list[dict]:
    """Read the new media list, while keeping the old single-poster fields compatible."""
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


async def render_forcejoin_media(query, db):
    cfg = await db.settings.find_one({"key": "force_join"}) or {}
    items = forcejoin_media_items(cfg)
    rows = [
        [(f"MEDIA {i + 1}", f"settings:forcejoin_media_item:{i}")
         for i in range(start, min(start + 2, len(items)))]
        for start in range(0, len(items), 2)
    ]
    if len(items) < 10:
        rows.append([("✚ ADD", "settings:forcejoin_media_add")])
    rows.append([("❮❮ BACK", "settings:forcejoin")])
    await edit_page(
        query,
        "FORCE SUB MEDIA\n\nAdd or remove the image/GIF shown with the Force Sub message.",
        kb(rows),
    )


async def render_forcejoin_media_item(query, db, index: int):
    cfg = await db.settings.find_one({"key": "force_join"}) or {}
    items = forcejoin_media_items(cfg)
    if not 0 <= index < len(items):
        await render_forcejoin_media(query, db)
        return
    number = index + 1
    await edit_page(
        query,
        f"FORCE SUB MEDIA {number}\n\n"
        f"<i>Replace or remove the image/GIF of Force Sub message Media {number}.</i>",
        kb([
            [("SHOW", f"settings:forcejoin_media_show:{index}")],
            [("REPLACE", f"settings:forcejoin_media_replace:{index}"),
             ("REMOVE", f"settings:forcejoin_media_remove:{index}")],
            [("❮❮ BACK", "settings:forcejoin_media")],
        ]),
    )


async def render_forcejoin(query, db, settings):
    text, markup = await build_forcejoin_page(query.bot, db, settings)
    await edit_page(query, text, markup)

async def render_forcejoin_message(query):
    await edit_page(query, "FORCE SUB CAPTION\nCustomize the caption shown to users who still need to join required channels.", kb([
        [("EDIT", "settings:forcejoin_message_edit"), ("SEE", "settings:forcejoin_message_see")],
        [("DEFAULT", "settings:forcejoin_message_default")],
        [("❮❮ BACK", "settings:forcejoin")],
    ]))


def invalid_caption_page_text():
    return "<b>CAPTION</b>\n\n<i>Customize and personalize bot's invalid message caption.</i>"


async def render_invalid_text(query):
    await edit_page(query, invalid_caption_page_text(), kb([
        [("EDIT", "settings:invalid_text_edit"), ("SEE", "settings:invalid_text_see")],
        [("DEFAULT", "settings:invalid_text_default")],
        [("❮❮ BACK", "settings:invalid")],
    ]))


def start_status_lines(cfg):
    caption = cfg.get("text")
    caption_is_default = not caption or caption == DEFAULT_START_TEXT
    return (
        "Default ✨" if caption_is_default else "Added ✅",
        "Added ✅" if cfg.get("poster_file_id") or cfg.get("poster_photo_id") else "None ❌",
        "Enabled ✅" if cfg.get("about_enabled", True) else "Disabled ❌",
    )


START_VARIABLES = (
    ("{mention}", "Mention the user"), ("{user_mention}", "Mention the user"),
    ("{user}", "Mention the user"), ("{first_name}", "User's first name"),
    ("{last_name}", "User's last name"), ("{bot_mention}", "Clickable bot mention"),
    ("{bot_name}", "Bot name"), ("{bot}", "Clickable bot mention"),
    ("{owner}", "Owner link"), ("{anime}", "Lexi Anime link"),
    ("{hindi_anime}", "Lexi Anime Hindi link"),
)
INVALID_VARIABLES = START_VARIABLES


def start_caption_page_text():
    return "<b>CAPTION</b>\n\n<i>Customize and personalize bot's start message caption.</i>"


async def render_start(query, db):
    cfg = await db.settings.find_one({"key": "start_message"}) or {}
    caption_status, media_status, about_status = start_status_lines(cfg)
    await db.settings.update_one({"key": "start_message"}, {"$set": {"enabled": True}}, upsert=True)
    text = (
        "START MESSAGE\n\nCustomize bot's start message using the following options.\n\n"
        f"Caption: {caption_status}\nMedia: {media_status}\nAbout: {about_status}"
    )
    await edit_page(query, text, kb([
        [("CAPTION", "settings:start_text"), ("MEDIA", "settings:start_poster")],
        [("BUTTONS", "settings:start_button"), ("ABOUT", "settings:start_about_toggle")],
        [("❮❮ BACK", "settings:home")],
    ]))


async def render_start_text(query):
    await edit_page(query, start_caption_page_text(), kb([
        [("EDIT", "settings:start_text_edit"), ("SEE", "settings:start_text_see")],
        [("DEFAULT", "settings:start_text_default")],
        [("❮❮ BACK", "settings:start")],
    ]))


async def render_start_button(query, db):
    cfg = await db.settings.find_one({"key": "start_message"}) or {}
    statuses = {
        str(i): ("ON ✅" if cfg.get(f"button{i}_enabled", cfg.get("button_enabled", False) if i == 1 else False) else "OFF ❌")
        for i in range(1, 5)
    }
    text = (
        "START BUTTONS\n\nCustomize buttons shown with your start message.\n\n"
        + "<i>" + "\n".join(f"Button {i}: {statuses[str(i)]}" for i in range(1, 5)) + "</i>"
    )
    await edit_page(query, text, kb([
        [(f"1 {statuses['1']}", "settings:start_button_toggle:1"), (f"2 {statuses['2']}", "settings:start_button_toggle:2")],
        [(f"3 {statuses['3']}", "settings:start_button_toggle:3"), (f"4 {statuses['4']}", "settings:start_button_toggle:4")],
        [("❮❮ BACK", "settings:start")],
    ]))
    return query.message


async def refresh_button_panel(bot, chat_id, message_id, db, kind):
    """Refresh the existing button-settings panel after text/link input."""
    if not chat_id or not message_id:
        return
    is_start = kind == "start"
    cfg = await db.settings.find_one({"key": "start_message" if is_start else "invalid_post"}) or {}
    status1 = "ON ✅" if cfg.get("button1_enabled", cfg.get("button_enabled", False) if is_start else bool(cfg.get("button_text") and cfg.get("button_url"))) else "OFF ❌"
    status2 = "ON ✅" if cfg.get("button2_enabled", False) else "OFF ❌"
    status3 = "ON ✅" if cfg.get("button3_enabled", False) else "OFF ❌"
    status4 = "ON ✅" if cfg.get("button4_enabled", False) else "OFF ❌"
    title = "START BUTTONS" if is_start else "INVALID MESSAGE BUTTONS"
    back = "settings:start" if is_start else "settings:invalid"
    prefix = "start" if is_start else "invalid"
    page_text = format_settings_page(
        f"{title}\n{'Customize buttons shown with your start message.' if is_start else 'Customize buttons shown with your Invalid Message.'}\n\n"
        f"Button 1: {status1}\nButton 2: {status2}\nButton 3: {status3}\nButton 4: {status4}"
    )
    keyboard = kb([
        [(f"1 {status1}", f"settings:{prefix}_button_toggle:1"), (f"2 {status2}", f"settings:{prefix}_button_toggle:2")],
        [(f"3 {status3}", f"settings:{prefix}_button_toggle:3"), (f"4 {status4}", f"settings:{prefix}_button_toggle:4")],
        [("❮❮ BACK", back)],
    ])
    try:
        # Keep the inline controls attached when refreshing the existing panel.
        # In particular, the BACK callback must remain available after saving text/link.
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=page_text,
            parse_mode="HTML",
            reply_markup=keyboard,
            link_preview_options={"is_disabled": True},
        )
    except TelegramAPIError:
        pass

async def render_start_poster(query, db):
    cfg = await db.settings.find_one({"key": "start_message"}) or {}
    media_buttons = [("✚ ADD", "settings:start_poster_add")]
    if cfg.get("poster_file_id") or cfg.get("poster_photo_id"):
        media_buttons.append(("REMOVE", "settings:start_poster_remove"))
    await edit_page(query, "MEDIA\n\nInclude an image or GIF with your start message.", kb([
        media_buttons,
        [("❮❮ BACK", "settings:start")],
    ]))


async def render_start_about(query, db):
    await render_start(query, db)

def _animation_mode_for_action(action: str) -> str:
    """Translate legacy animation mode action names to canonical values."""
def build_animation_page(cfg):
    """Render compact animation status and the remaining controls."""
    normalized = normalize_animation_config(cfg)
    # Frames are saved as Telegram HTML from Message.html_text. Keep valid formatting
    # tags intact so the settings page renders the frame instead of exposing tag source.
    frames_text = ", ".join(str(frame) for frame in normalized["frames"])
    speed = normalized["speed"]
    mode = normalized["mode"]
    status = {"disabled": "Disabled ❌", "message": "Message", "poster": "Poster"}.get(mode, "Disabled ❌")
    blink_status = "Enabled ✅" if normalized.get("file_animation_text") else "Disabled ❌"
    text = (
        "ANIMATION\n"
        "\n<i>Add a custom animation for the verification process.</i>"
        f"\n\n<i>Status: {status}\nFrames: {frames_text}\nSpeed: {speed:.2f}s per frame\nBlink: {blink_status}</i>"
    )
    markup = kb([
        [("FRAMES", "settings:animation_frames"), ("SPEED", "settings:animation_speed")],
        [("MODE", "settings:animation_mode_toggle"), ("BLINK", "settings:file_animation")],
        [("❮❮ BACK", "settings:home")],
    ])
    return text, markup

async def render_animation(query, db):
    raw = await db.settings.find_one({"key": "animation"}) or {}
    cfg = normalize_animation_config(raw)
    await db.settings.update_one(
        {"key": "animation"},
        {"$set": {key: cfg[key] for key in ("frames", "speed", "mode", "enabled")},
         "$unset": {"prefix": "", "prefix_enabled": "", "frames_enabled": ""}},
        upsert=True,
    )
    text, markup = build_animation_page(cfg)
    await edit_page(query, text, markup)

async def refresh_settings_panel(bot, chat_id, message_id, text, keyboard):
    """Refresh a saved settings panel or replace a stale/uneditable message."""
    if not chat_id or not message_id:
        return None
    page_text = format_settings_page(text)
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=page_text,
            parse_mode="HTML", reply_markup=keyboard,
            link_preview_options={"is_disabled": True},
        )
        return message_id
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return message_id
    except TelegramAPIError:
        pass
    try:
        replacement = await bot.send_message(
            chat_id=chat_id, text=page_text, parse_mode="HTML",
            reply_markup=keyboard, link_preview_options={"is_disabled": True},
        )
    except TelegramAPIError:
        return None
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramAPIError:
        pass
    return replacement.message_id


async def refresh_animation_panel(bot, chat_id, message_id, db):
    """Refresh the Animation panel, replacing it if Telegram refuses an edit."""
    if not chat_id or not message_id:
        return None
    cfg = await db.settings.find_one({"key": "animation"}) or {}
    text, markup = build_animation_page(cfg)
    page_text = format_settings_page(text)
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=page_text,
            parse_mode="HTML",
            reply_markup=markup,
            link_preview_options={"is_disabled": True},
        )
        return message_id
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return message_id
    except TelegramAPIError:
        pass

    # A stale/uneditable panel must not leave the user with a saved animation
    # but a page that still shows the old status. Send a refreshed replacement.
    try:
        replacement = await bot.send_message(
            chat_id=chat_id,
            text=page_text,
            parse_mode="HTML",
            reply_markup=markup,
            link_preview_options={"is_disabled": True},
        )
    except TelegramAPIError:
        return None
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramAPIError:
        pass
    return replacement.message_id

async def render_auto(query, db):
    cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
    minutes = int(cfg.get("minutes", 5))
    status = "ENABLED ✅" if cfg.get("enabled", False) else "DISABLED ❌"
    await edit_page(query, f"AUTO DELETE\nAutomatically delete delivered files and the auto-delete message after {time_label(minutes)}.\nStatus: {status}", kb([
        [("TIME", "settings:auto_time"), ("MESSAGE", "settings:auto_message")],
        [("ENABLE" if not cfg.get("enabled", False) else "DISABLE", "settings:auto_toggle"),
         ("AFTER DELETE", "settings:after")],
        [("❮❮ BACK", "settings:home")],
    ]))

async def render_auto_time(query, db):
    cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
    minutes = int(cfg.get("minutes", 5))
    label = time_label(minutes)
    await edit_page(query, f"AUTO DELETE TIME\nCurrent time: {label}\nTap below to change the auto-delete time.", kb([
        [("CHANGE TIME", "settings:auto_time_change")],
        [("❮❮ BACK", "settings:auto")],
    ]))

async def render_auto_message(query, db):
    cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
    await edit_page(query, "AUTO DELETE MESSAGE\nCustomize the message and buttons sent after file delivery.", kb([
        [("EDIT", "settings:auto_message_edit"), ("SEE", "settings:auto_message_see")],
        [("BUTTONS", "settings:auto_buttons"), ("DEFAULT", "settings:auto_message_default")],
        [("❮❮ BACK", "settings:auto")],
    ]))


async def render_auto_buttons(query, db):
    cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
    status1 = "ON ✅" if cfg.get("button1_enabled", False) else "OFF ❌"
    status2 = "ON ✅" if cfg.get("button2_enabled", False) else "OFF ❌"
    await edit_page(query, f"AUTO DELETE MESSAGE BUTTONS\nCustomize the two buttons shown with the auto-delete notice.\n\nButton 1: {status1}\nButton 2: {status2}", kb([
        [(f"1 {status1}", "settings:auto_button_toggle:1"), (f"2 {status2}", "settings:auto_button_toggle:2")],
        [("❮❮ BACK", "settings:auto_message")],
    ]))


async def refresh_auto_button_panel(bot, chat_id, message_id, db):
    if not chat_id or not message_id:
        return
    cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
    status1 = "ON ✅" if cfg.get("button1_enabled", False) else "OFF ❌"
    status2 = "ON ✅" if cfg.get("button2_enabled", False) else "OFF ❌"
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=format_settings_page(f"AUTO DELETE MESSAGE BUTTONS\nCustomize the two buttons shown with the auto-delete notice.\n\nButton 1: {status1}\nButton 2: {status2}"),
            parse_mode="HTML",
            reply_markup=kb([
                [(f"1 {status1}", "settings:auto_button_toggle:1"), (f"2 {status2}", "settings:auto_button_toggle:2")],
                [("❮❮ BACK", "settings:auto_message")],
            ]),
            link_preview_options={"is_disabled": True},
        )
    except TelegramAPIError:
        pass

def build_after_page(auto, after):
    enabled = bool(after.get("enabled", False) and auto.get("enabled", False))
    callback_status = "ON ✅" if after.get("callback_button_enabled", False) else "OFF ❌"
    text = (
        "AFTER DELETE\n"
        "Customize the message and button shown after delivered files are deleted.\n"
        f"Status: {'ENABLED ✅' if enabled else 'DISABLED ❌'}"
    )
    markup = kb([
        [("DISABLE" if enabled else "ENABLE", "settings:after_toggle"),
         ("CLEAR CALLBACK: " + callback_status, "settings:after_callback_toggle")],
        [("TEXT", "settings:after_text_message"), ("BUTTON", "settings:after_text_button")],
        [("❮❮ BACK", "settings:auto")],
    ])
    return text, markup


async def render_after(query, db):
    auto = await db.settings.find_one({"key": "auto_delete"}) or {}
    after = await db.settings.find_one({"key": "after_delete"}) or {}
    text, markup = build_after_page(auto, after)
    await edit_page(query, text, markup)

async def render_invalid(query, db):
    cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
    await db.settings.update_one({"key": "invalid_post"}, {"$set": {"enabled": True}}, upsert=True)
    caption = cfg.get("text")
    caption_status = "Default ✨" if not caption or caption == DEFAULT_INVALID else "Added ✅"
    media_status = "Added ✅" if cfg.get("poster_file_id") or cfg.get("poster_photo_id") else "None ❌"
    about_status = "Enabled ✅" if cfg.get("about_enabled", False) else "Disabled ❌"
    text = (
        "INVALID MESSAGE\n\n"
        "<i>Customize your bot's Invalid Message using the following options.</i>\n\n"
        f"<i>Caption: {caption_status}\nMedia: {media_status}\nAbout: {about_status}</i>"
    )
    await edit_page(query, text, kb([
        [("CAPTION", "settings:invalid_text"), ("MEDIA", "settings:invalid_poster")],
        [("BUTTONS", "settings:invalid_button"), ("ABOUT", "settings:invalid_about_toggle")],
        [("❮❮ BACK", "settings:home")],
    ]))

async def render_invalid_button(query, db):
    cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
    statuses = {
        str(i): ("ON ✅" if cfg.get(f"button{i}_enabled", bool(cfg.get("button_text") and cfg.get("button_url")) if i == 1 else False) else "OFF ❌")
        for i in range(1, 5)
    }
    text = (
        "INVALID MESSAGE BUTTONS\n\n"
        "<i>Customize buttons shown with your Invalid Message.</i>\n\n"
        + "\n".join(f"Button {i}: {statuses[str(i)]}" for i in range(1, 5))
    )
    await edit_page(query, text, kb([
        [(f"1 {statuses['1']}", "settings:invalid_button_toggle:1"), (f"2 {statuses['2']}", "settings:invalid_button_toggle:2")],
        [(f"3 {statuses['3']}", "settings:invalid_button_toggle:3"), (f"4 {statuses['4']}", "settings:invalid_button_toggle:4")],
        [("❮❮ BACK", "settings:invalid")],
    ]))
    return query.message


async def render_poster(query, db):
    cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
    media_buttons = [("✚ ADD", "settings:poster_add")]
    if cfg.get("poster_file_id") or cfg.get("poster_photo_id"):
        media_buttons.append(("REMOVE", "settings:poster_remove"))
    await edit_page(query, "MEDIA\n\n<i>Include an image or GIF with your Invalid Message.</i>", kb([
        media_buttons,
        [("❮❮ BACK", "settings:invalid")],
    ]))

async def render_about(query, db):
    cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
    await edit_page(query, f"ABOUT BUTTON\n\nChoose whether to show the About button with invalid items.\n\nStatus: {'ENABLED ✅' if cfg.get('about_enabled', False) else 'DISABLED ❌'}", kb([
        [("DISABLE" if cfg.get("about_enabled", False) else "ENABLE", "settings:invalid_about_toggle")],
        [("❮❮ BACK", "settings:invalid")],
    ]))

async def render_shortener(query, db):
    cfg = await db.settings.find_one({"key": "shortener", "enabled": True})
    if not cfg:
        await edit_page(query, "LINK SHORTENER\nAdd a shortener provider to shorten links.", kb([
            [("✚ ADD", "settings:shortener_add")], [("❮❮ BACK", "settings:home")],
        ]))
        return
    host = urlparse(cfg.get("url", "")).netloc or "Configured provider"
    token = cfg.get("token", "")
    masked = (token[:2] + "••••••" + token[-2:]) if len(token) > 4 else "••••••"
    await edit_page(query, f"LINK SHORTENER\nShortener: {host}\nShortener API: {masked}\nYou can now use /shortener to shorten links.", kb([
        [("REMOVE", "settings:shortener_remove")], [("❮❮ BACK", "settings:home")],
    ]))

async def render_custom_buttons(query, db):
    cfg = await db.settings.find_one({"key": "custom_buttons"}) or {}
    buttons = cfg.get("buttons", [])[:2]
    rows = custom_button_settings_rows(buttons)
    if len(buttons) < 2:
        rows.append([InlineKeyboardButton(text="✚", callback_data="settings:custom_button_add")])
    rows.append([InlineKeyboardButton(text="❮❮ BACK", callback_data="settings:home")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    await edit_page(query, "Custom Button:\n\nYou can add a custom buttons to your files.", markup)


async def render_mods(query, db):
    mods = await db.moderators.find({}).sort("user_id", 1).to_list(length=3)
    lines = [f"• {m.get('first_name') or ('User ' + str(m['user_id']))} — {m['user_id']}" for m in mods]
    rows = []
    if len(mods) < 3:
        rows.append([("✚ ADD", "settings:mod_add")])
    if mods:
        rows.append([("REMOVE", "settings:mod_remove")])
    rows.append([("❮❮ BACK", "settings:home")])
    await edit_page(query, "MODERATORS\nModerators can manage bot features, including broadcasting.\n\nModerators List\n" + ("\n".join(lines) if lines else "No moderators added."), kb(rows))

@router.message(Command("settings", "commands"))
async def settings_command(message: Message, settings: Settings, database):
    if not await allowed(message, settings, database):
        return
    me = await get_bot_identity(message.bot)
    name = f'<a href="https://t.me/{me.username}">{__import__("html").escape(me.full_name)}</a>' if me.username else __import__("html").escape(me.full_name)
    # Publish the replacement panel first; the previous panel is removed only
    # after Telegram confirms that the new panel was sent successfully.
    previous = await database.db.settings.find_one({"key": "settings_panel", "owner_id": message.from_user.id})
    panel = await message.answer(f"<b><u>CUSTOMIZE</u></b>\n\n<i>✰ Name: {name}</i>\n\n<i>Configure Bot Settings Using the Buttons Below.</i>", parse_mode="HTML", link_preview_options={"is_disabled": True}, reply_markup=kb([
        [("START", "settings:start"), ("FORCE SUB", "settings:forcejoin")],
        [("ANIMATION", "settings:forcejoin_animation"), ("AUTO DELETE", "settings:auto")],
        [("INVALID", "settings:invalid"), ("SHORTENER", "settings:shortener")],
        [("MODERATORS", "settings:mods"), ("STATS", "settings:stats")],
        [("CUSTOM BUTTON", "settings:custom_button")],
    ]))
    await database.db.settings.update_one(
        {"key": "settings_panel", "owner_id": message.from_user.id},
        {"$set": {"key": "settings_panel", "owner_id": message.from_user.id,
                  # The settings collection has a unique (key, channel) index.
                  # Namespace each owner's panel to avoid null-channel collisions.
                  "channel": f"settings_panel:{message.from_user.id}:{message.chat.id}",
                  "chat_id": message.chat.id, "message_id": panel.message_id,
                  "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    if previous:
        try:
            await message.bot.delete_message(
                chat_id=int(previous.get("chat_id", message.chat.id)),
                message_id=int(previous["message_id"]),
            )
        except (TelegramAPIError, KeyError, TypeError, ValueError):
            pass
    # Keep existing /settings command-message cleanup behaviour unchanged.
    try:
        await message.delete()
    except TelegramAPIError:
        pass

@router.callback_query(F.data.startswith("settings:"))
async def settings_callbacks(query: CallbackQuery, state: FSMContext, settings: Settings, database):
    if not query.from_user or not await is_owner_or_moderator(database.db, query.from_user.id, settings):
        await query.answer("Not authorized.", show_alert=True)
        return
    action = query.data.split(":", 1)[1]
    db = database.db
    pending = await state.get_data()
    # Leaving the chat-picker page must also dismiss its reply keyboard.
    if pending.get("field") == "forcejoin_wait_chat" and query.message:
        try:
            keyboard_removal = await query.message.answer(" ", reply_markup=ReplyKeyboardRemove())
            await keyboard_removal.delete()
        except TelegramAPIError:
            pass
    # Any inline navigation/control action supersedes the previous text-input
    # wait. Keep FSM data (some multi-step flows need it), but disarm the old
    # state before this callback optionally starts a new input flow.
    await state.set_state(None)
    # Every inline settings action removes tracked standalone prompts.
    await remove_temporary_prompts(query.bot, pending)
    await remove_input_prompt(query.bot, pending)
    await state.update_data(temporary_prompt_ids=[], input_prompt_chat_id=None, input_prompt_message_id=None)
    if action in {"home", "home_back", "start", "start_text", "start_button", "start_poster", "start_about",
                  "auto", "auto_time", "auto_message", "auto_buttons", "after", "after_text", "invalid", "invalid_text",
                  "invalid_button", "invalid_poster", "invalid_about", "forcejoin", "forcejoin_add",
                  "forcejoin_message", "forcejoin_media", "forcejoin_animation", "animation_mode",
                  "mods", "shortener", "custom_button"}:
        await clear_state_preserving_prompts(state)
    if action.startswith("forcejoin_mode:"):
        mode = action.split(":", 1)[1]
        if mode not in {"normal", "join_request"}:
            await query.answer("Invalid mode.", show_alert=True)
            return
        pending = await state.get_data()
        chat_id = pending.get("pending_forcejoin_chat_id")
        channel_id = pending.get("pending_forcejoin_channel_id")
        if not chat_id or not channel_id:
            await query.answer("Selection expired. Please add the chat again.", show_alert=True)
            return
        channels = await effective_force_join_channels(database, settings)
        if channel_id not in channels:
            channels.append(channel_id)
        await patch(db, "force_join", {
            "channels": channels,
            "channels_override": True,
            "enabled": bool(channels),
        })
        await db.settings.update_one(
            {"key": "force_join_channel", "channel": channel_id},
            {"$set": {
                "key": "force_join_channel",
                "channel": channel_id,
                "button_url": None,
                "channel_title": pending.get("pending_forcejoin_chat_title") or str(chat_id),
                "chat_type": pending.get("pending_forcejoin_chat_type"),
                "mode": mode,
                "metadata_cached_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
        channel_cfg = await db.settings.find_one(
            {"key": "force_join_channel", "channel": channel_id}
        ) or {}
        await ensure_force_join_link(query.bot, db, channel_id, channel_cfg)
        await remove_temporary_prompts(query.bot, pending)
        try:
            await query.bot.delete_message(
                chat_id=query.from_user.id,
                message_id=pending.get("pending_forcejoin_selected_message_id"),
            )
        except (TelegramAPIError, TypeError):
            pass
        try:
            keyboard_removal = await query.bot.send_message(
                chat_id=query.from_user.id, text=" ", reply_markup=ReplyKeyboardRemove()
            )
            await keyboard_removal.delete()
        except TelegramAPIError:
            pass
        if query.message:
            try:
                await query.message.delete()
            except TelegramAPIError:
                pass
        await state.clear()
        panel_chat_id = pending.get("pending_forcejoin_panel_chat_id")
        panel_message_id = pending.get("pending_forcejoin_panel_message_id")
        if panel_chat_id and panel_message_id:
            panel_text, panel_markup = await build_forcejoin_page(query.bot, db, settings)
            refreshed = await refresh_settings_panel(
                query.bot, panel_chat_id, panel_message_id, panel_text, panel_markup
            )
            if not refreshed:
                try:
                    await query.bot.send_message(
                        chat_id=query.from_user.id, text=panel_text, reply_markup=panel_markup
                    )
                except TelegramAPIError:
                    pass
        await query.answer("Access mode saved.")
        return
    if action in {"home", "home_back"}: await render_home(query)
    elif action == "forcejoin": await render_forcejoin(query, db, settings)
    elif action == "forcejoin_add":
        panel_message = await edit_page(query, "ADD FORCE SUB\n\n<i>Choose Group or Channel from the keyboard below.\nOr forward any message from the target Group/Channel here with its Forward tag.\n\nPublic chats use Normal Mode automatically; private chats use Join Request Mode automatically.</i>", kb([
            [("❮❮ BACK", "settings:forcejoin")],
        ]))
        if panel_message:
            await state.update_data(
                forcejoin_panel_chat_id=panel_message.chat.id,
                forcejoin_panel_message_id=panel_message.message_id,
            )
        if query.message:
            # Telegram requires a message to display a request-chat keyboard;
            # keep that carrier visually empty instead of adding another prompt.
            carrier = await tracked_answer(query.message, state,
                "<i>Select A Option Below 👇</i>",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[
                        [KeyboardButton(text="ᴄʜᴀɴɴᴇʟ", request_chat=KeyboardButtonRequestChat(request_id=5102, chat_is_channel=True, user_administrator_rights=ChatAdministratorRights(is_anonymous=False, can_manage_chat=True, can_delete_messages=False, can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False, can_change_info=False, can_invite_users=False, can_post_messages=False, can_edit_messages=False, can_pin_messages=False, can_manage_topics=False, can_post_stories=False, can_edit_stories=False, can_delete_stories=False, can_send_welcome_messages=False), request_title=True, request_username=True)),
                         KeyboardButton(text="ɢʀᴏᴜᴘ", request_chat=KeyboardButtonRequestChat(request_id=5101, chat_is_channel=False, user_administrator_rights=ChatAdministratorRights(is_anonymous=False, can_manage_chat=True, can_delete_messages=False, can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False, can_change_info=False, can_invite_users=False, can_post_messages=False, can_edit_messages=False, can_pin_messages=False, can_manage_topics=False, can_post_stories=False, can_edit_stories=False, can_delete_stories=False, can_send_welcome_messages=False), request_title=True, request_username=True))],
                        [KeyboardButton(text="ᴏᴛʜᴇʀ ʟɪɴᴋꜱ")],
                    ], resize_keyboard=True, one_time_keyboard=True,
                ),
            )
            await state.update_data(forcejoin_carrier_chat_id=carrier.chat.id, forcejoin_carrier_message_id=carrier.message_id)
        await state.set_state(SettingInput.waiting)
        await state.update_data(field="forcejoin_wait_chat")
    elif action == "forcejoin_join_request":
        await state.set_state(SettingInput.waiting)
        await state.update_data(field="forcejoin_wait_chat")
        if query.message:
            await tracked_answer(query.message, state, 
                "Choose Group or Channel below.",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[
                        [KeyboardButton(text="ᴄʜᴀɴɴᴇʟ", request_chat=KeyboardButtonRequestChat(request_id=5102, chat_is_channel=True, user_administrator_rights=ChatAdministratorRights(is_anonymous=False, can_manage_chat=True, can_delete_messages=False, can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False, can_change_info=False, can_invite_users=False, can_post_messages=False, can_edit_messages=False, can_pin_messages=False, can_manage_topics=False, can_post_stories=False, can_edit_stories=False, can_delete_stories=False, can_send_welcome_messages=False), request_title=True, request_username=True)),
                         KeyboardButton(text="ɢʀᴏᴜᴘ", request_chat=KeyboardButtonRequestChat(request_id=5101, chat_is_channel=False, user_administrator_rights=ChatAdministratorRights(is_anonymous=False, can_manage_chat=True, can_delete_messages=False, can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False, can_change_info=False, can_invite_users=False, can_post_messages=False, can_edit_messages=False, can_pin_messages=False, can_manage_topics=False, can_post_stories=False, can_edit_stories=False, can_delete_stories=False, can_send_welcome_messages=False), request_title=True, request_username=True))],
                        [KeyboardButton(text="ᴏᴛʜᴇʀ ʟɪɴᴋꜱ")],
                    ], resize_keyboard=True, one_time_keyboard=True,
                ),
            )
    elif action.startswith("forcejoin_channel:"):
        channels = await effective_force_join_channels(database, settings)
        index = int(action.split(":", 1)[1])
        if index < len(channels):
            channel = channels[index]
            cfg = await db.settings.find_one({"key": "force_join_channel", "channel": channel}) or {}
            channel_title = cfg.get("channel_title") or channel.lstrip("@")
            chat_type = cfg.get("chat_type")
            is_private = True
            try:
                chat_obj = await query.bot.get_chat(int(channel) if str(channel).lstrip("-").isdigit() else channel)
                channel_title = chat_obj.title or channel_title
                chat_type = chat_obj.type or chat_type
                is_private = not bool(chat_obj.username)
            except (TelegramAPIError, ValueError):
                # Retain saved chat type and infer public chats from @username keys.
                is_private = not str(channel).startswith("@")
            mode = cfg.get("mode", "normal")
            mode_label = "Request Mode" if mode in {"join_request", "request"} else "Normal Mode"
            chat_kind = "Group" if chat_type in {"group", "supergroup"} else "Channel"
            details = f"Chat: {html.escape(str(channel_title))}"
            if is_private:
                details += f"\nMode: {mode_label}"
            await edit_page(query, f"{chat_kind} SETTINGS\n\n{details}\n\nSelect an option below.", kb([
                [("BUTTON TEXT", f"settings:forcejoin_label:{index}"), ("REMOVE", f"settings:forcejoin_remove_one:{index}")],
                [("❮❮ BACK", "settings:forcejoin")],
            ]))
    elif action.startswith("forcejoin_label:"):
        channels = await effective_force_join_channels(database, settings)
        index = int(action.split(":", 1)[1])
        if index < len(channels):
            await state.set_state(SettingInput.waiting); await state.update_data(field="forcejoin_label", channel=channels[index])
            if query.message: await tracked_answer(query.message, state, "Send new button text for force-sub channel button.")
    elif action.startswith("forcejoin_remove_one:"):
        channels = await effective_force_join_channels(database, settings)
        index = int(action.split(":", 1)[1])
        if index < len(channels):
            channel = channels.pop(index)
            await patch(db, "force_join", {"channels": channels, "channels_override": True, "enabled": bool(channels)})
            await cleanup_pending_join_requests_for_channel(
                query.bot, db, channel
            )
        await render_forcejoin(query, db, settings)
    elif action.startswith("forcejoin_other_item:"):
        index = int(action.split(":", 1)[1])
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        links = cfg.get("other_links") if isinstance(cfg.get("other_links"), list) else []
        if 0 <= index < len(links) and isinstance(links[index], dict):
            item = links[index]
            label = str(item.get("button_text") or "Other")
            url = html.escape(str(item.get("url") or ""))
            await edit_page(query, f"OTHER LINK SETTINGS\n\nButton: {html.escape(label)}\nURL: <code>{url}</code>\n\nThis optional link is not verified by Force Sub.", kb([
                [("REMOVE", f"settings:forcejoin_other_remove:{index}")],
                [("❮❮ BACK", "settings:forcejoin")],
            ]))
    elif action == "forcejoin_other_links":
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        links = cfg.get("other_links") if isinstance(cfg.get("other_links"), list) else []
        rows = [[("✚ ADD LINK", "settings:forcejoin_other_add")]]
        for index, item in enumerate(links):
            if not isinstance(item, dict):
                continue
            label = str(item.get("button_text") or "Other")[:64]
            rows.append([(label, f"settings:forcejoin_other_remove:{index}")])
        rows.append([("❮❮ BACK", "settings:forcejoin")])
        await edit_page(query, "FORCE SUB OTHER LINKS\n\nAdd optional links shown only while at least one required chat is still pending. These links are never verified.", kb(rows))
    elif action == "forcejoin_other_add":
        await state.set_state(SettingInput.waiting)
        await state.update_data(
            field="forcejoin_other_label",
            forcejoin_panel_chat_id=query.message.chat.id if query.message else None,
            forcejoin_panel_message_id=query.message.message_id if query.message else None,
        )
        if query.message:
            await tracked_answer(
                query.message, state, "Send a custom button text, or choose DEFAULT to use Other.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="DEFAULT", callback_data="settings:forcejoin_other_default")]
                ]),
            )
    elif action == "forcejoin_other_default":
        pending = await state.get_data()
        await state.set_state(SettingInput.waiting)
        await state.update_data(
            field="forcejoin_other_link",
            forcejoin_other_button_text=None,
            forcejoin_panel_chat_id=pending.get("forcejoin_panel_chat_id"),
            forcejoin_panel_message_id=pending.get("forcejoin_panel_message_id"),
        )
        if query.message:
            await tracked_answer(query.message, state, "Send the Other Link URL.")
    elif action.startswith("forcejoin_other_remove:"):
        index = int(action.split(":", 1)[1])
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        links = cfg.get("other_links") if isinstance(cfg.get("other_links"), list) else []
        if 0 <= index < len(links):
            links.pop(index)
            await db.settings.update_one(
                {"key": "force_join"}, {"$set": {"other_links": links}}, upsert=True
            )
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        links = cfg.get("other_links") if isinstance(cfg.get("other_links"), list) else []
        rows = [[("✚ ADD LINK", "settings:forcejoin_other_add")]]
        for item_index, item in enumerate(links):
            if isinstance(item, dict):
                label = str(item.get("button_text") or "Other")[:64]
                rows.append([(label, f"settings:forcejoin_other_remove:{item_index}")])
        rows.append([("❮❮ BACK", "settings:forcejoin")])
        await edit_page(query, "FORCE SUB OTHER LINKS\n\nThese optional links are shown only while a required chat is pending.", kb(rows))
    elif action == "forcejoin_message": await render_forcejoin_message(query)
    elif action == "forcejoin_message_edit":
        await show_input_prompt(query, state, "forcejoin_message",
            "Send the Force Sub message. Telegram bold, italic, quotes and monospace formatting will be preserved.\n\n<code>{bot_mention}</code> — mention your bot\n<code>{mention}</code> — mention the user\n<code>{owner}</code> — owner link\n<code>{hindi_anime}</code> — Lexi Anime Hindi link\n<code>{remaining_count}</code> — remaining channels count",
            "forcejoin")
    elif action == "forcejoin_message_see":
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        me = await get_bot_identity(query.bot)
        preview = str(cfg.get("message") or DEFAULT_FORCE_JOIN_MESSAGE)
        user_label = query.from_user.full_name if query.from_user else "User"
        for token, replacement in {
            "{bot_mention}": me.full_name or me.username or "Bot",
            "{mention}": user_label, "{user_mention}": user_label, "{user}": user_label,
            "{owner}": "Lexi", "{hindi_anime}": "Lexi Anime Hindi", "{remaining_count}": "3",
        }.items():
            preview = preview.replace(token, replacement)
        await query.answer(plain_preview(preview)[:190], show_alert=True)
        return
    elif action == "forcejoin_message_default":
        await patch(db, "force_join", {"message": DEFAULT_FORCE_JOIN_MESSAGE}, {"enabled": False, "channels": [], })
        me = await get_bot_identity(query.bot)
        preview = DEFAULT_FORCE_JOIN_MESSAGE.replace("{mention}", query.from_user.full_name if query.from_user else "User").replace("{remaining_count}", "3")
        preview = preview.replace("{bot_mention}", me.full_name or me.username or "Bot")
        await query.answer("✅ Force Sub message restored to the recommended default.\n\n" + plain_preview(preview)[:130], show_alert=True)
        await render_forcejoin_message(query)
        return
    elif action == "forcejoin_media":
        await render_forcejoin_media(query, db)
    elif action == "forcejoin_media_add":
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        if len(forcejoin_media_items(cfg)) >= 10:
            await query.answer("Maximum 10 media items allowed.", show_alert=True)
            await render_forcejoin_media(query, db)
            return
        await state.set_state(SettingInput.waiting)
        await state.update_data(
            field="forcejoin_media",
            panel_chat_id=query.message.chat.id if query.message else None,
            panel_message_id=query.message.message_id if query.message else None,
            panel_kind="forcejoin_media",
        )
        if query.message:
            await tracked_answer(query.message, state, "Only GIFs and images are supported. Send the new force-sub poster here.")
    elif action.startswith("forcejoin_media_item:"):
        index = int(action.rsplit(":", 1)[1])
        await render_forcejoin_media_item(query, db, index)
    elif action.startswith("forcejoin_media_show:"):
        index = int(action.rsplit(":", 1)[1])
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        items = forcejoin_media_items(cfg)
        if not 0 <= index < len(items):
            await query.answer("This media item no longer exists.", show_alert=True)
            await render_forcejoin_media(query, db)
            return
        item = items[index]
        if query.message:
            if item["type"] == "animation":
                preview = await query.message.answer_animation(item["file_id"])
            else:
                preview = await query.message.answer_photo(item["file_id"])
            await track_temporary_prompt(state, preview)
    elif action.startswith("forcejoin_media_replace:"):
        index = int(action.rsplit(":", 1)[1])
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        items = forcejoin_media_items(cfg)
        if not 0 <= index < len(items):
            await query.answer("This media item no longer exists.", show_alert=True)
            await render_forcejoin_media(query, db)
            return
        number = index + 1
        await state.set_state(SettingInput.waiting)
        await state.update_data(
            field="forcejoin_media_replace", media_index=index,
            panel_chat_id=query.message.chat.id if query.message else None,
            panel_message_id=query.message.message_id if query.message else None,
            panel_kind="forcejoin_media",
        )
        if query.message:
            await tracked_answer(
                query.message, state,
                f"<i>Only GIFs and images are supported. Send the new Media {number}.</i>",
                parse_mode="HTML",
            )
    elif action.startswith("forcejoin_media_remove:"):
        index = int(action.rsplit(":", 1)[1])
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        items = forcejoin_media_items(cfg)
        if 0 <= index < len(items):
            items.pop(index)
            await db.settings.update_one(
                {"key": "force_join"},
                {"$set": {"media_items": items},
                 "$unset": {"poster_file_id": "", "poster_photo_id": ""}},
                upsert=True,
            )
            if query.message:
                await tracked_answer(
                    query.message, state,
                    f"<i>✨Media {index + 1} Removed successfully.</i>",
                    parse_mode="HTML",
                )
        await render_forcejoin_media(query, db)
    elif action == "forcejoin_verify_text":
        await state.set_state(SettingInput.waiting); await state.update_data(field="forcejoin_verify_text")
        if query.message: await tracked_answer(query.message, state, "Send your new verification button text.")
    elif action == "forcejoin_remove":
        channels = await effective_force_join_channels(database, settings)
        rows = [[(channel, f"settings:forcejoin_del:{i}")] for i, channel in enumerate(channels)]
        rows.append([("❮❮ BACK", "settings:forcejoin")])
        await edit_page(query, "REMOVE FORCE SUB CHANNEL\nSelect a channel to remove.", kb(rows))
    elif action.startswith("forcejoin_del:"):
        channels = await effective_force_join_channels(database, settings)
        index = int(action.split(":", 1)[1])
        if 0 <= index < len(channels):
            channel = channels.pop(index)
            await patch(db, "force_join", {"channels": channels, "channels_override": True, "enabled": bool(channels)})
            await cleanup_pending_join_requests_for_channel(
                query.bot, db, channel
            )
        await render_forcejoin(query, db, settings)
    elif action == "custom_button": await render_custom_buttons(query, db)
    elif action == "custom_button_add":
        cfg = await db.settings.find_one({"key": "custom_buttons"}) or {}
        if len(cfg.get("buttons", [])) >= 2:
            await query.answer("Maximum 2 custom buttons allowed.", show_alert=True)
            await render_custom_buttons(query, db)
            return
        await show_input_prompt(
            query, state, "custom_button_text",
            "Send the custom button text.", "custom_button",
            custom_panel_chat_id=query.message.chat.id if query.message else None,
            custom_panel_message_id=query.message.message_id if query.message else None,
        )
    elif action.startswith("custom_button_remove:"):
        index = int(action.rsplit(":", 1)[1])
        cfg = await db.settings.find_one({"key": "custom_buttons"}) or {}
        buttons = list(cfg.get("buttons", []))
        if 0 <= index < len(buttons):
            buttons.pop(index)
            await patch(db, "custom_buttons", {"buttons": buttons})
        await render_custom_buttons(query, db)
    elif action == "custom_button_unused":
        await query.answer("This button is a preview of the saved label.", show_alert=False)
    elif action == "start": await render_start(query, db)
    elif action == "start_text": await render_start_text(query)
    elif action == "start_text_edit":
        start_variables = "\n".join(
            f"<code>{html.escape(token)}</code><i> — {html.escape(description)}</i>"
            for token, description in START_VARIABLES
        )
        await show_input_prompt(
            query, state, "start_text",
            "<i>Send The New Caption text.</i>\n\n<i>Available variables (tap any code to copy):</i>\n" + start_variables,
            "start_text",
            panel_chat_id=query.message.chat.id if query.message else None,
            panel_message_id=query.message.message_id if query.message else None,
        )
    elif action == "start_text_see":
        import re
        from html import unescape
        cfg = await db.settings.find_one({"key": "start_message"}) or {}
        preview = normalize_telegram_text(cfg.get("text") or DEFAULT_START_TEXT)
        me = await get_bot_identity(query.bot)
        bot_label = me.full_name or me.username or "Bot"
        user_label = query.from_user.full_name or query.from_user.username or "User"
        values = {
            "{bot_mention}": bot_label, "{bot_name}": me.full_name or me.first_name or "Bot", "{bot}": bot_label,
            "{mention}": user_label, "{user_mention}": user_label, "{user}": user_label,
            "{first_name}": (query.from_user.first_name or "User") if query.from_user else "User",
            "{last_name}": (query.from_user.last_name or "") if query.from_user else "",
            "{owner}": "Lexi", "{hindi_anime}": "Lexi Anime Hindi", "{anime}": "Lexi Anime",
        }
        for token, replacement in values.items():
            preview = preview.replace(token, replacement)
        preview = plain_preview(preview)
        preview = re.sub(r"[*_`]", "", preview)
        await query.answer(preview[:190], show_alert=True)
        return
    elif action == "start_text_default":
        await patch(db, "start_message", {"text": DEFAULT_START_TEXT}, {"enabled": True})
        preview = plain_preview(DEFAULT_START_TEXT).replace("{user_mention}", query.from_user.full_name if query.from_user else "User")
        await query.answer("✨ Successfully Restored to default.", show_alert=True)
        await render_start_text(query)
        return
    elif action == "start_button":
        await state.update_data(button_panel_kind="start")
        panel = await render_start_button(query, db)
        if panel:
            await state.update_data(button_panel_chat_id=panel.chat.id, button_panel_message_id=panel.message_id)
    elif action.startswith("start_button_toggle:"):
        index = action.rsplit(":", 1)[1]
        cfg = await db.settings.find_one({"key": "start_message"}) or {}
        key = f"button{index}_enabled"
        enabled = cfg.get(key, cfg.get("button_enabled", False) if index == "1" else False)
        text_value = cfg.get(f"button{index}_text", cfg.get("button_text", "") if index == "1" else "")
        url_value = cfg.get(f"button{index}_url", cfg.get("button_url", "") if index == "1" else "")
        if enabled:
            unset_fields = {f"button{index}_text": "", f"button{index}_url": ""}
            if index == "1":
                unset_fields.update({"button_text": "", "button_url": "", "button_enabled": ""})
            await db.settings.update_one(
                {"key": "start_message"},
                {"$set": {key: False}, "$unset": unset_fields},
            )
            await render_start_button(query, db)
        else:
            await state.set_state(SettingInput.waiting)
            await state.update_data(field=f"start_button_{index}_text", button_index=index, panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="start")
            if query.message:
                await tracked_answer(query.message, state, f"Send text for Start Message Button {index}.")
    elif action in ("start_button_1", "start_button_2", "start_button_3", "start_button_4"):
        index = action.rsplit("_", 1)[1]
        await state.set_state(SettingInput.waiting); await state.update_data(field=f"start_button_{index}_text", button_index=index, panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="start")
        if query.message: await tracked_answer(query.message, state, f"Send text for Start Message Button {index}.")
    elif action in ("start_button_text", "start_button_link"):
        await state.set_state(SettingInput.waiting); await state.update_data(field="start_button_1_text" if action == "start_button_text" else "start_button_1_link", button_index="1", panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="start")
        if query.message: await tracked_answer(query.message, state, "Send text for Start Button 1." if action == "start_button_text" else "Now send the URL for Start Button 1.")
    elif action == "start_poster": await render_start_poster(query, db)
    elif action == "start_poster_add":
        await state.set_state(SettingInput.waiting); await state.update_data(field="start_poster", panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="start")
        if query.message: await tracked_answer(query.message, state, "Only GIFs and images are supported. Send the new start media here.")
    elif action == "start_poster_remove":
        await db.settings.update_one({"key": "start_message"}, {"$unset": {"poster_file_id": "", "poster_photo_id": ""}}, upsert=True)
        if query.message: await tracked_answer(query.message, state, "✨ Successfully removed your bot start poster.")
        await render_start_poster(query, db)
    elif action == "start_about":
        await render_start_about(query, db)
    elif action == "start_about_toggle":
        cfg = await db.settings.find_one({"key": "start_message"}) or {}
        await patch(db, "start_message", {"about_enabled": not cfg.get("about_enabled", True)}, {"enabled": True, "text": DEFAULT_START_TEXT})
        await render_start(query, db)
    elif action == "start_about_text":
        await render_start(query, db)
    elif action == "auto": await render_auto(query, db)
    elif action == "auto_toggle":
        cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
        turning_on = not cfg.get("enabled", False)
        if turning_on:
            await db.settings.update_one(
                {"key": "auto_delete", "channel": {"$exists": False}},
                {"$set": {"key": "auto_delete", "enabled": True, "minutes": 5, "notice": DEFAULT_NOTICE}},
                upsert=True,
            )
            # After Delete is a separate opt-in feature and stays OFF by default.
            await db.settings.update_one(
                {"key": "after_delete", "channel": {"$exists": False}},
                {"$set": {"key": "after_delete", "enabled": False, "text": DEFAULT_AFTER_TEXT, "button_text": DEFAULT_AFTER_BUTTON}},
                upsert=True,
            )
        else:
            # Preserve the After Delete behavior already scheduled for existing
            # deliveries before removing the feature settings.
            after_cfg = await db.settings.find_one({"key": "after_delete", "channel": {"$exists": False}}) or {}
            snapshot = {
                "enabled": bool(after_cfg.get("enabled", False)),
                "text": after_cfg.get("text") or DEFAULT_AFTER_TEXT,
                "button_text": after_cfg.get("button_text") or DEFAULT_AFTER_BUTTON,
                "callback_button_enabled": bool(after_cfg.get("callback_button_enabled", False)),
                "callback_button_text": after_cfg.get("callback_button_text") or "",
            }
            await db.tasks.update_many(
                {"status": {"$in": ["pending", "processing"]}, "after_delete_snapshot": {"$exists": False}},
                {"$set": {"after_delete_snapshot": snapshot}},
            )
            # Do not cancel pending tasks: they finish at their original deadlines.
            await db.settings.delete_one({"key": "auto_delete", "channel": {"$exists": False}})
            await db.settings.delete_one({"key": "after_delete", "channel": {"$exists": False}})
        await render_auto(query, db)
    elif action == "auto_time": await render_auto_time(query, db)
    elif action == "auto_time_change":
        cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
        current = int(cfg.get("minutes", 5))
        next_value = AUTO_DELETE_MINUTES[(AUTO_DELETE_MINUTES.index(current) + 1) % len(AUTO_DELETE_MINUTES)] if current in AUTO_DELETE_MINUTES else 2
        await patch(db, "auto_delete", {"minutes": next_value}, {"enabled": False, "notice": DEFAULT_NOTICE})
        await render_auto_time(query, db)
    elif action == "auto_message": await render_auto_message(query, db)
    elif action == "auto_buttons": await render_auto_buttons(query, db)
    elif action.startswith("auto_button_toggle:"):
        index = action.rsplit(":", 1)[1]
        cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
        key = f"button{index}_enabled"
        if cfg.get(key, False):
            await patch(db, "auto_delete", {key: False}, {"enabled": False, "minutes": 5, "notice": DEFAULT_NOTICE})
            await render_auto_buttons(query, db)
        else:
            await state.set_state(SettingInput.waiting)
            await state.update_data(field=f"auto_button_{index}_text", button_index=index, panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="auto")
            if query.message:
                await tracked_answer(query.message, state, f"Send text for Auto Delete Button {index}.")
    elif action == "auto_message_edit":
        await state.set_state(SettingInput.waiting); await state.update_data(field="auto_notice")
        if query.message: await tracked_answer(query.message, state, "Send your new auto-delete message. Use {auto_delete_time} to insert the timer.")
    elif action == "auto_message_see":
        import re
        from html import unescape
        cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
        from app.services.delivery import format_notice
        saved, _, is_custom = format_notice(cfg, int(cfg.get("minutes", 5)), default_notice=DEFAULT_NOTICE)
        # Match Start Message SEE: Telegram popup alerts are plain text and
        # have a short length limit, so strip formatting tags and show preview there.
        preview = unescape(re.sub(r"</?[^>]+>", "", str(saved)))
        await query.answer(preview[:190], show_alert=True)
        return
    elif action == "auto_message_default":
        await patch(db, "auto_delete", {"notice": DEFAULT_NOTICE}, {"enabled": False, "minutes": 5})
        await db.settings.update_one({"key": "auto_delete"}, {"$unset": {"notice_entities": ""}})
        cfg = await db.settings.find_one({"key": "auto_delete"}) or {}
        import re
        from html import unescape
        default_text = DEFAULT_NOTICE.replace("{auto_delete_time}", time_words(int(cfg.get("minutes", 5))))
        preview = unescape(re.sub(r"</?[^>]+>", "", default_text))
        # Match Start Message DEFAULT: show the restored default in the popup.
        await query.answer("✅ Default successfully set!\n\n" + preview[:145], show_alert=True)
        await render_auto_message(query, db)
        return
    elif action == "after": await render_after(query, db)
    elif action == "after_toggle":
        auto = await db.settings.find_one({"key": "auto_delete", "enabled": True})
        if not auto:
            if query.message: await tracked_answer(query.message, state, "After Delete only works when Auto Delete is enabled.")
            await render_after(query, db)
            return
        cfg = await db.settings.find_one({"key": "after_delete"}) or {}
        if cfg.get("enabled", False):
            snapshot = {
                "enabled": True,
                "text": cfg.get("text") or DEFAULT_AFTER_TEXT,
                "button_text": cfg.get("button_text") or DEFAULT_AFTER_BUTTON,
                "callback_button_enabled": bool(cfg.get("callback_button_enabled", False)),
                "callback_button_text": cfg.get("callback_button_text") or "",
            }
            await db.tasks.update_many(
                {"status": {"$in": ["pending", "processing"]}, "after_delete_snapshot": {"$exists": False}},
                {"$set": {"after_delete_snapshot": snapshot}},
            )
            await db.settings.delete_one({"key": "after_delete", "channel": {"$exists": False}})
        else:
            await db.settings.update_one(
                {"key": "after_delete", "channel": {"$exists": False}},
                {"$set": {"key": "after_delete", "enabled": True, "text": DEFAULT_AFTER_TEXT, "button_text": DEFAULT_AFTER_BUTTON}},
                upsert=True,
            )
        await render_after(query, db)
    elif action == "after_callback_toggle":
        cfg = await db.settings.find_one({"key": "after_delete", "channel": {"$exists": False}}) or {}
        if cfg.get("callback_button_enabled", False):
            # Turning OFF removes the saved callback label from the database.
            await db.settings.update_one(
                {"key": "after_delete", "channel": {"$exists": False}},
                {"$set": {"callback_button_enabled": False}, "$unset": {"callback_button_text": ""}},
            )
            await render_after(query, db)
        else:
            # Ask for a label; the feature turns ON only after the label is saved.
            await state.set_state(SettingInput.waiting)
            await state.update_data(
                field="after_callback_button_text",
                panel_chat_id=query.message.chat.id if query.message else None,
                panel_message_id=query.message.message_id if query.message else None,
            )
            if query.message:
                await tracked_answer(query.message, state, "Send the text for the After Delete callback button.")
    elif action == "after_text":
        # Keep old inline keyboards functional, but never show the removed submenu.
        await render_after(query, db)
    elif action in ("after_text_message", "after_text_button"):
        await state.set_state(SettingInput.waiting)
        await state.update_data(
            field=action,
            panel_chat_id=query.message.chat.id if query.message else None,
            panel_message_id=query.message.message_id if query.message else None,
        )
        if query.message:
            prompt = "Send the new After Delete message text." if action == "after_text_message" else "Send the new After Delete button text."
            await tracked_answer(query.message, state, prompt)
    elif action == "invalid": await render_invalid(query, db)
    elif action == "invalid_toggle":
        cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
        await patch(db, "invalid_post", {"enabled": not cfg.get("enabled", False)}, {"text": DEFAULT_INVALID, "about_enabled": False})
        await render_invalid(query, db)
    elif action == "invalid_text": await render_invalid_text(query)
    elif action == "invalid_text_edit":
        invalid_variables = "\n".join(
            f"<code>{html.escape(token)}</code><i> — {html.escape(description)}</i>"
            for token, description in INVALID_VARIABLES
        )
        await show_input_prompt(
            query, state, "invalid_text",
            "<i>Send The New Caption text.</i>\n\n<i>Available variables (tap any code to copy):</i>\n" + invalid_variables,
            "invalid_text",
            panel_chat_id=query.message.chat.id if query.message else None,
            panel_message_id=query.message.message_id if query.message else None,
        )
    elif action == "invalid_text_see":
        cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
        me = await get_bot_identity(query.bot)
        user = query.from_user
        preview = str(cfg.get("text") or DEFAULT_INVALID)
        values = {
            "{bot_mention}": me.full_name or me.username or "Bot",
            "{bot_name}": me.full_name or me.first_name or "Bot",
            "{bot}": me.full_name or me.username or "Bot",
            "{mention}": (user.full_name or user.username or "User") if user else "User",
            "{user_mention}": (user.full_name or user.username or "User") if user else "User",
            "{user}": (user.full_name or user.username or "User") if user else "User",
            "{first_name}": (user.first_name or "User") if user else "User",
            "{last_name}": (user.last_name or "") if user else "",
            "{owner}": "Lexi", "{anime}": "Lexi Anime", "{hindi_anime}": "Lexi Anime Hindi",
        }
        for token, replacement in values.items():
            preview = preview.replace(token, replacement)
        await query.answer(plain_preview(preview)[:190], show_alert=True)
        return
    elif action == "invalid_text_default":
        await patch(db, "invalid_post", {"text": DEFAULT_INVALID}, {"enabled": True, "about_enabled": False})
        await query.answer("✨ Successfully Restored to default.", show_alert=True)
        await render_invalid_text(query)
        return
    elif action == "invalid_button":
        await state.update_data(button_panel_kind="invalid")
        panel = await render_invalid_button(query, db)
        if panel:
            await state.update_data(button_panel_chat_id=panel.chat.id, button_panel_message_id=panel.message_id)
    elif action.startswith("invalid_button_toggle:"):
        index = action.rsplit(":", 1)[1]
        cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
        key = f"button{index}_enabled"
        enabled = cfg.get(key, bool(cfg.get("button_text") and cfg.get("button_url")) if index == "1" else False)
        if enabled:
            unset_fields = {f"button{index}_text": "", f"button{index}_url": ""}
            if index == "1":
                unset_fields.update({"button_text": "", "button_url": ""})
            await db.settings.update_one(
                {"key": "invalid_post"},
                {"$set": {key: False}, "$unset": {name: "" for name in unset_fields}},
                upsert=True,
            )
            await render_invalid_button(query, db)
        else:
            await state.set_state(SettingInput.waiting)
            await state.update_data(
                field=f"invalid_button_{index}_text", button_index=index,
                panel_chat_id=query.message.chat.id if query.message else None,
                panel_message_id=query.message.message_id if query.message else None,
                panel_kind="invalid",
            )
            if query.message:
                await tracked_answer(query.message, state, f"Send text for Invalid Message Button {index}.")
    elif action in ("invalid_button_1", "invalid_button_2", "invalid_button_3", "invalid_button_4"):
        index = action.rsplit("_", 1)[1]
        await state.set_state(SettingInput.waiting); await state.update_data(field=f"invalid_button_{index}_text", button_index=index, panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="invalid")
        if query.message: await tracked_answer(query.message, state, f"Send text for Invalid Button {index}.")
    elif action in ("invalid_button_text", "invalid_button_link"):
        await state.set_state(SettingInput.waiting); await state.update_data(field="invalid_button_1_text" if action == "invalid_button_text" else "invalid_button_1_link", button_index="1", panel_chat_id=query.message.chat.id if query.message else None, panel_message_id=query.message.message_id if query.message else None, panel_kind="invalid")
        if query.message: await tracked_answer(query.message, state, "Send text for Invalid Button 1." if action == "invalid_button_text" else "Now send the URL for Invalid Button 1.")
    elif action == "invalid_poster": await render_poster(query, db)
    elif action == "poster_add":
        await state.set_state(SettingInput.waiting)
        await state.update_data(
            field="poster", panel_chat_id=query.message.chat.id if query.message else None,
            panel_message_id=query.message.message_id if query.message else None, panel_kind="invalid_media",
        )
        if query.message:
            await tracked_answer(query.message, state, "Only GIFs and images are supported. Send the new Invalid Message media here.")
    elif action == "poster_remove":
        await db.settings.update_one(
            {"key": "invalid_post"},
            {"$unset": {"poster_file_id": "", "poster_photo_id": ""}},
            upsert=True,
        )
        if query.message:
            await tracked_answer(query.message, state, "✨ Successfully removed your bot Invalid Message poster.")
        await render_poster(query, db)
    elif action == "invalid_about": await render_about(query, db)
    elif action == "invalid_about_toggle":
        cfg = await db.settings.find_one({"key": "invalid_post"}) or {}
        await patch(db, "invalid_post", {"about_enabled": not cfg.get("about_enabled", False)}, {"enabled": False})
        await render_invalid(query, db)
    elif action == "forcejoin_animation":
        await render_animation(query, db)
    elif action == "file_animation":
        cfg = await db.settings.find_one({"key": "animation"}) or {}
        if cfg.get("file_animation_text"):
            await db.settings.update_one({"key": "animation"}, {"$unset": {"file_animation_text": ""}})
            await render_animation(query, db)
        else:
            await state.set_state(SettingInput.waiting)
            await state.update_data(field="file_animation_text", animation_panel_chat_id=query.message.chat.id if query.message else None, animation_panel_message_id=query.message.message_id if query.message else None)
            if query.message:
                await tracked_answer(query.message, state, "Send the Blink text. It will briefly appear before each file or batch delivery.")
    elif action == "animation_frames":
        await state.set_state(SettingInput.waiting)
        await state.update_data(field="animation_frames_collect", pending_frames=[], animation_panel_chat_id=query.message.chat.id if query.message else None, animation_panel_message_id=query.message.message_id if query.message else None)
        if query.message:
            await tracked_answer(query.message, state, "Send frame 1 of 6. Send at least 1 frame, then /done to save (maximum 6).")
    elif action == "animation_mode_toggle":
        cfg = normalize_animation_config(await db.settings.find_one({"key": "animation"}) or {})
        order = ("message", "poster", "disabled")
        current = cfg.get("mode", "disabled")
        next_mode = order[(order.index(current) + 1) % len(order)] if current in order else "message"
        await db.settings.update_one({"key": "animation"}, {"$set": {"mode": next_mode, "enabled": next_mode != "disabled"}, "$unset": {"prefix": "", "prefix_enabled": "", "frames_enabled": ""}}, upsert=True)
        await render_animation(query, db)
    elif action == "animation_speed":
        cfg = normalize_animation_config(await db.settings.find_one({"key": "animation"}) or {})
        speed = float(cfg.get("speed", 0.25))
        steps = int(round((speed - 0.20) / 0.05))
        next_speed = round(0.20 + ((steps + 1) % 17) * 0.05, 2)
        await db.settings.update_one({"key": "animation"}, {"$set": {"speed": next_speed}}, upsert=True)
        await render_animation(query, db)
    elif action == "animation_mode":
        await render_animation(query, db)
    elif action == "shortener": await render_shortener(query, db)
    elif action == "shortener_add":
        await state.set_state(SettingInput.waiting); await state.update_data(field="shortener_url")
        if query.message: await tracked_answer(query.message, state, "Send your shortener website URL here (for example https://gplinks.com). Compatible provider API endpoints are also accepted.")
    elif action == "shortener_remove":
        await db.settings.update_one({"key": "shortener"}, {"$set": {"enabled": False}, "$unset": {"token": ""}})
        await render_shortener(query, db)
    elif action == "mods": await render_mods(query, db)
    elif action == "mod_add":
        if not is_owner(query.from_user.id, settings):
            await query.answer("Only the owner can add moderators.", show_alert=True); return
        if await db.moderators.count_documents({}) >= 3:
            await query.answer("Maximum 3 moderators allowed.", show_alert=True); return
        await state.set_state(SettingInput.waiting); await state.update_data(field="mod_id")
        if query.message: await tracked_answer(query.message, state, "Please send the Telegram user ID of the new moderator.")
    elif action == "mod_remove":
        if not is_owner(query.from_user.id, settings):
            await query.answer("Only the owner can remove moderators.", show_alert=True); return
        mods = await db.moderators.find({}).sort("user_id", 1).to_list(length=3)
        rows = [[(m.get("first_name") or f"User {m['user_id']}", f"settings:mod_del:{m['user_id']}")] for m in mods]
        rows.append([("❮❮ BACK", "settings:mods")])
        await edit_page(query, "REMOVE MODERATOR\nSelect the moderator you want to remove.", kb(rows))
    elif action.startswith("mod_del:"):
        if not is_owner(query.from_user.id, settings):
            await query.answer("Only the owner can remove moderators.", show_alert=True); return
        uid = int(action.split(":", 1)[1])
        result = await db.moderators.delete_one({"user_id": uid})
        if query.message: await tracked_answer(query.message, state, "✨ Successfully removed moderator." if result.deleted_count else "Moderator not found.")
        await render_mods(query, db)
    elif action == "stats":
        from app.handlers.admin import build_stats_text
        await query.answer(await build_stats_text(query.bot, db), show_alert=True)
        return
    await query.answer()


@router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def handle_button_settings_reply_keyboard(message: Message, state: FSMContext, settings: Settings, database):
    if not message.from_user or not await is_owner_or_moderator(database.db, message.from_user.id, settings):
        raise SkipHandler
    value = (message.text or "").strip()
    data = await state.get_data()
    kind = data.get("button_panel_kind")
    if value == "❮❮ BACK" and kind in ("start", "invalid"):
        await remove_temporary_prompts(message.bot, data)
        await clear_state_preserving_prompts(state)
        # Return directly to the parent settings page while removing the reply keyboard.
        if kind == "start":
            parent_text = format_settings_page("START\nCustomize bot's start message using the following options.")
            parent_kb = kb([
                [("BUTTON", "settings:start_button"), ("CAPTION", "settings:start_text")],
                [("MEDIA", "settings:start_poster"), ("ABOUT", "settings:start_about")], [("❮❮ BACK", "settings:home")],
            ])
        else:
            parent_text = format_settings_page("INVALID\nSet a response for users who send normal messages to the bot.")
            parent_kb = kb([
                [("DISABLE/ENABLE", "settings:invalid_toggle")], [("TEXT", "settings:invalid_text"), ("BUTTON", "settings:invalid_button")],
                [("MEDIA", "settings:invalid_poster"), ("ABOUT", "settings:invalid_about_toggle")], [("❮❮ BACK", "settings:home")],
            ])
        parent = await message.answer(parent_text, parse_mode="HTML", reply_markup=ReplyKeyboardRemove(), link_preview_options={"is_disabled": True})
        try:
            await parent.edit_reply_markup(reply_markup=parent_kb)
        except TelegramAPIError:
            pass
        return
    if kind not in ("start", "invalid"):
        raise SkipHandler
    db = database.db
    is_start = kind == "start"
    cfg_key = "start_message" if is_start else "invalid_post"
    if value in ("1 ON ✅", "1 OFF ❌", "2 ON ✅", "2 OFF ❌", "3 ON ✅", "3 OFF ❌"):
        index = value[0]
        cfg = await db.settings.find_one({"key": cfg_key}) or {}
        key = f"button{index}_enabled"
        enabled = cfg.get(key, cfg.get("button_enabled", False) if index == "1" and is_start else bool(cfg.get("button_text") and cfg.get("button_url")) if index == "1" else False)
        if enabled:
            await patch(db, cfg_key, {key: False}, {"enabled": True, "text": DEFAULT_START_TEXT} if is_start else {"enabled": False})
            panel_data = await state.get_data()
            await send_button_settings_reply_panel(message, db, kind, panel_data.get("button_panel_chat_id"), panel_data.get("button_panel_message_id"))
        else:
            await state.set_state(SettingInput.waiting)
            await state.update_data(field=f"{kind}_button_{index}_text", button_index=index, panel_kind=kind)
            await tracked_answer(message, state, f"Send text for {'Start' if is_start else 'Invalid'} Button {index}.")
        return
    if value in ("1 BUTTON", "2 BUTTON"):
        index = value[0]
        await state.set_state(SettingInput.waiting)
        await state.update_data(field=f"{kind}_button_{index}_text", button_index=index, panel_kind=kind)
        await tracked_answer(message, state, f"Send text for {'Start' if is_start else 'Invalid'} Button {index}.")
        return

async def send_button_settings_reply_panel(message: Message, db, kind: str, panel_chat_id=None, panel_message_id=None):
    is_start = kind == "start"
    cfg = await db.settings.find_one({"key": "start_message" if is_start else "invalid_post"}) or {}
    status1 = "ON ✅" if cfg.get("button1_enabled", cfg.get("button_enabled", False) if is_start else bool(cfg.get("button_text") and cfg.get("button_url"))) else "OFF ❌"
    status2 = "ON ✅" if cfg.get("button2_enabled", False) else "OFF ❌"
    status3 = "ON ✅" if cfg.get("button3_enabled", False) else "OFF ❌"
    title = "START BUTTONS" if is_start else "INVALID BUTTONS"
    body = "Customize buttons shown with your start message." if is_start else "Customize buttons shown with invalid items."
    markup = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=unicode_buttons(f"1 {status1}")), KeyboardButton(text=unicode_buttons(f"2 {status2}"))], [KeyboardButton(text=unicode_buttons(f"3 {status3}"))], [KeyboardButton(text=unicode_buttons("❮❮ BACK"))]], resize_keyboard=True)
    page_text = format_settings_page(f"{title}\n{body}\n\nButton 1: {status1}\nButton 2: {status2}\nButton 3: {status3}")
    edited = False
    if panel_chat_id and panel_message_id:
        try:
            await message.bot.edit_message_text(chat_id=panel_chat_id, message_id=panel_message_id, text=page_text, parse_mode="HTML")
            edited = True
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                edited = True
        except TelegramAPIError:
            pass
    if not edited:
        await message.answer(page_text, parse_mode="HTML", reply_markup=markup)

@router.message(SettingInput.waiting, Command("cancel"))
async def cancel_setting_input(message: Message, state: FSMContext):
    pending = await state.get_data()
    back_action = pending.get("input_back_action") or "home"
    await remove_temporary_prompts(message.bot, pending)
    await remove_input_prompt(message.bot, pending)
    await clear_state_preserving_prompts(state)
    # Reply first; remove the user's command only after the cancellation UI exists.
    await tracked_answer(message, state,
        "Input cancelled. Use Back to return to settings.",
        reply_markup=kb([[("❮❮ BACK", f"settings:{back_action}")]]),
    )
    try:
        await message.delete()
    except TelegramAPIError:
        pass

@router.message(SettingInput.waiting)
async def receive_setting_input(message: Message, state: FSMContext, settings: Settings, database):
    data = await state.get_data()
    field = data.get("field")
    if message.text and message.text.startswith("/") and not (field == "animation_frames_collect" and message.text.split()[0].lower() == "/done"):
        raise SkipHandler
    if not message.from_user or not await is_owner_or_moderator(database.db, message.from_user.id, settings):
        return
    db = database.db
    value = (message.text or "").strip()

    button_label_fields = {
        "custom_button_text", "forcejoin_label", "forcejoin_verify_text",
        "start_button_text", "invalid_button_text", "after_text_button",
        "after_callback_button_text",
    }
    dynamic_button_label = (
        isinstance(field, str)
        and (field.startswith("start_button_") or field.startswith("invalid_button_"))
        and field.endswith("_text")
    )
    if field in button_label_fields or dynamic_button_label:
        if not valid_button_text(value):
            await tracked_answer(message, state, "Button text must be between 1 and 64 characters.")
            return

    if field in {"forcejoin_wait_chat", "forcejoin_wait_mode"} and value.casefold() == "cancel":
        pending = await state.get_data()
        panel_chat_id, panel_message_id = pending.get("forcejoin_panel_chat_id"), pending.get("forcejoin_panel_message_id")
        await remove_temporary_prompts(message.bot, pending)
        await remove_input_prompt(message.bot, pending)
        await clear_state_preserving_prompts(state)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        # Remove the reply keyboard without leaving a cancellation prompt behind.
        try:
            keyboard_removal = await message.answer(" ", reply_markup=ReplyKeyboardRemove())
            await keyboard_removal.delete()
        except TelegramAPIError:
            pass
        if panel_chat_id and panel_message_id:
            panel_text, panel_markup = await build_forcejoin_page(message.bot, db, settings)
            try:
                # The Add page is the existing settings panel: turn it back into
                # the Force Sub page so the newly added chat appears immediately.
                await message.bot.edit_message_text(
                    chat_id=panel_chat_id,
                    message_id=panel_message_id,
                    text=format_settings_page(panel_text),
                    parse_mode="HTML",
                    reply_markup=panel_markup,
                    link_preview_options={"is_disabled": True},
                )
            except TelegramAPIError:
                # If Telegram refuses the edit, replace the Add page rather than
                # leaving the user stranded on it.
                try:
                    replacement = await message.bot.send_message(
                        chat_id=panel_chat_id,
                        text=format_settings_page(panel_text),
                        parse_mode="HTML",
                        reply_markup=panel_markup,
                        link_preview_options={"is_disabled": True},
                    )
                    try:
                        await message.bot.delete_message(chat_id=panel_chat_id, message_id=panel_message_id)
                    except TelegramAPIError:
                        pass
                except TelegramAPIError:
                    pass
        return

    if field == "forcejoin_wait_chat":
        if value.casefold() == "other links":
            pending = await state.get_data()
            try:
                keyboard_removal = await message.answer(" ", reply_markup=ReplyKeyboardRemove())
                await keyboard_removal.delete()
            except TelegramAPIError:
                pass
            try:
                await message.delete()
            except TelegramAPIError:
                pass
            pending = await state.get_data()
            await state.set_state(SettingInput.waiting)
            await state.update_data(
                field="forcejoin_other_label",
                forcejoin_panel_chat_id=pending.get("forcejoin_panel_chat_id"),
                forcejoin_panel_message_id=pending.get("forcejoin_panel_message_id"),
            )
            await tracked_answer(
                message, state, "Send the button text, or choose DEFAULT for automatic Join numbering.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="DEFAULT", callback_data="settings:forcejoin_other_default")]
                ]),
            )
            return
        shared = getattr(message, "chat_shared", None)
        forwarded_origin = getattr(message, "forward_origin", None)
        forwarded_chat_id = None
        if forwarded_origin:
            # Telegram represents forwarded channel posts and group messages with
            # chat-bearing origins. User-to-user forwards intentionally do not qualify.
            origin_type = getattr(forwarded_origin, "type", None)
            if origin_type == "channel":
                forwarded_chat_id = getattr(getattr(forwarded_origin, "chat", None), "id", None)
            elif origin_type == "chat":
                forwarded_chat_id = getattr(getattr(forwarded_origin, "sender_chat", None), "id", None)
        if not shared and forwarded_chat_id is None:
            await tracked_answer(message, state, "Please use the Group/Channel buttons or forward a message from that Group/Channel with its Forward tag. Send /cancel to stop.")
            return
        if shared or forwarded_chat_id is not None:
            # Hide the reply keyboard as soon as Telegram returns the selected chat.
            try:
                keyboard_removal = await message.answer(" ", reply_markup=ReplyKeyboardRemove())
                await keyboard_removal.delete()
            except TelegramAPIError:
                pass
        # Remove the selection/forward message so the setup chat stays clean.
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        expected_type = None
        if shared:
            if shared.request_id not in (5101, 5102):
                await tracked_answer(message, state, "That chat selection expired. Open /settings → Force Sub → Add again.")
                await clear_state_preserving_prompts(state)
                return
            expected_type = "channel" if shared.request_id == 5102 else "group"
        me = await get_bot_identity(message.bot)
        try:
            chat = await message.bot.get_chat(shared.chat_id if shared else forwarded_chat_id)
            allowed_types = {"channel"} if expected_type == "channel" else {"group", "supergroup"} if expected_type == "group" else {"channel", "group", "supergroup"}
            if chat.type not in allowed_types:
                await tracked_answer(message, state, "Please forward a message from a Group or Channel, not a private user chat.")
                return
            bot_member = await message.bot.get_chat_member(chat.id, me.id)
            if bot_member.status not in ("administrator", "creator"):
                pending = await state.get_data()
                await remove_temporary_prompts(message.bot, pending)
                await remove_input_prompt(message.bot, pending)
                await clear_state_preserving_prompts(state)
                try:
                    keyboard_removal = await message.answer(" ", reply_markup=ReplyKeyboardRemove())
                    await keyboard_removal.delete()
                except TelegramAPIError:
                    pass
                panel_chat_id = pending.get("forcejoin_panel_chat_id")
                panel_message_id = pending.get("forcejoin_panel_message_id")
                if panel_chat_id and panel_message_id:
                    panel_text, panel_markup = await build_forcejoin_page(message.bot, db, settings)
                    try:
                        await message.bot.edit_message_text(chat_id=panel_chat_id, message_id=panel_message_id,
                            text=format_settings_page(panel_text), parse_mode="HTML", reply_markup=panel_markup,
                            link_preview_options={"is_disabled": True})
                    except TelegramAPIError:
                        pass
                await tracked_answer(message, state, "The bot is not an administrator in this chat. Setup cancelled.")
                return
            # Public chats use their public t.me link and do not need a new invite link.
            # Private chats need invite-link permission because they are added in Join Request mode.
            if not chat.username and bot_member.status != "creator" and not getattr(bot_member, "can_invite_users", False):
                await tracked_answer(message, state, "The bot is admin but lacks permission to create an approval-required invite link. Enable invite-link permission and try again.")
                await clear_state_preserving_prompts(state)
                return
        except TelegramAPIError:
            pending = await state.get_data()
            await remove_temporary_prompts(message.bot, pending)
            await remove_input_prompt(message.bot, pending)
            await clear_state_preserving_prompts(state)
            try:
                keyboard_removal = await message.answer(" ", reply_markup=ReplyKeyboardRemove())
                await keyboard_removal.delete()
            except TelegramAPIError:
                pass
            panel_chat_id = pending.get("forcejoin_panel_chat_id")
            panel_message_id = pending.get("forcejoin_panel_message_id")
            if panel_chat_id and panel_message_id:
                panel_text, panel_markup = await build_forcejoin_page(message.bot, db, settings)
                try:
                    await message.bot.edit_message_text(chat_id=panel_chat_id, message_id=panel_message_id,
                        text=format_settings_page(panel_text), parse_mode="HTML", reply_markup=panel_markup,
                        link_preview_options={"is_disabled": True})
                except TelegramAPIError:
                    pass
            await tracked_answer(message, state, "The bot cannot access this chat. Setup cancelled.")
            return
        await state.update_data(
            pending_chat_id=chat.id,
            pending_chat_title=chat.title or str(chat.id),
            pending_chat_type=chat.type,
            pending_chat_username=chat.username,
        )
        data = await state.get_data()
        channels = await effective_force_join_channels(database, settings)
        channel_id = str(chat.id)
        if channel_id in channels or (chat.username and "@" + chat.username in channels):
            await remove_temporary_prompts(message.bot, data)
            await clear_state_preserving_prompts(state)
            await tracked_answer(message, state, "That Force Sub chat is already configured.", reply_markup=ReplyKeyboardRemove())
            return
        if len(channels) >= 10:
            await remove_temporary_prompts(message.bot, data)
            await clear_state_preserving_prompts(state)
            await tracked_answer(message, state, "Maximum 10 Force Sub channels/groups are allowed.", reply_markup=ReplyKeyboardRemove())
            return
        # Public chats can always use their stable username URL. Private chats
        # require an explicit mode choice after selection.
        if not chat.username:
            await state.update_data(
                pending_forcejoin_chat_id=chat.id,
                pending_forcejoin_channel_id=channel_id,
                pending_forcejoin_chat_title=chat.title or str(chat.id),
                pending_forcejoin_chat_type=chat.type,
                pending_forcejoin_selected_message_id=message.message_id,
                pending_forcejoin_panel_chat_id=data.get("forcejoin_panel_chat_id"),
                pending_forcejoin_panel_message_id=data.get("forcejoin_panel_message_id"),
            )
            # Reuse module-level keyboard imports; local imports shadow names for the whole function.
            mode_text = f"Choose a mode for <b>{html.escape(chat.title or str(chat.id))}</b>:"
            mode_markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="ɴᴏʀᴍᴀʟ ᴍᴏᴅᴇ", callback_data="settings:forcejoin_mode:normal")],
                [InlineKeyboardButton(text="ʀᴇQᴜᴇꜱᴛ ᴍᴏᴅᴇ", callback_data="settings:forcejoin_mode:join_request")],
            ])
            carrier_chat_id = data.get("forcejoin_carrier_chat_id")
            carrier_message_id = data.get("forcejoin_carrier_message_id")
            edited_carrier = False
            if carrier_chat_id and carrier_message_id:
                try:
                    await message.bot.edit_message_text(chat_id=carrier_chat_id, message_id=carrier_message_id,
                        text=mode_text, parse_mode="HTML", reply_markup=mode_markup)
                    edited_carrier = True
                except TelegramAPIError:
                    pass
            if not edited_carrier:
                await tracked_answer(message, state, mode_text, parse_mode="HTML", reply_markup=mode_markup)
            await state.set_state(SettingInput.waiting)
            await state.update_data(field="forcejoin_wait_mode")
            return
        # Public chats use their stable username URL; mode selection remains private-only.
        pending = await state.update_data(
            pending_forcejoin_chat_id=chat.id,
            pending_forcejoin_channel_id=channel_id,
            pending_forcejoin_chat_title=chat.title or str(chat.id),
            pending_forcejoin_chat_type=chat.type,
            pending_forcejoin_selected_message_id=message.message_id,
            pending_forcejoin_access_mode="normal",
            pending_forcejoin_panel_chat_id=data.get("forcejoin_panel_chat_id"),
            pending_forcejoin_panel_message_id=data.get("forcejoin_panel_message_id"),
        )
        pending = await state.get_data()
        channels.append(channel_id)
        await patch(db, "force_join", {"channels": channels, "channels_override": True, "enabled": bool(channels)})
        await db.settings.update_one(
            {"key": "force_join_channel", "channel": channel_id},
            {"$set": {"key": "force_join_channel", "channel": channel_id,
                      "button_url": f"https://t.me/{chat.username}",
                      "channel_title": pending.get("pending_forcejoin_chat_title") or str(chat.id),
                      "chat_type": pending.get("pending_forcejoin_chat_type"),
                      "mode": "normal",
                      "metadata_cached_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
        await remove_temporary_prompts(message.bot, pending)
        try:
            await message.bot.delete_message(
                chat_id=message.chat.id,
                message_id=pending.get("pending_forcejoin_selected_message_id"),
            )
        except (TelegramAPIError, TypeError):
            pass
        try:
            keyboard_removal = await message.bot.send_message(
                chat_id=message.chat.id, text=" ", reply_markup=ReplyKeyboardRemove()
            )
            await keyboard_removal.delete()
        except TelegramAPIError:
            pass
        await state.clear()
        panel_chat_id = pending.get("pending_forcejoin_panel_chat_id")
        panel_message_id = pending.get("pending_forcejoin_panel_message_id")
        if panel_chat_id and panel_message_id:
            panel_text, panel_markup = await build_forcejoin_page(message.bot, db, settings)
            refreshed = await refresh_settings_panel(message.bot, panel_chat_id, panel_message_id, panel_text, panel_markup)
            if not refreshed:
                try:
                    await message.bot.send_message(
                        chat_id=message.from_user.id, text=panel_text, reply_markup=panel_markup
                    )
                except TelegramAPIError:
                    pass
        return

    if field == "custom_button_text":
        if not value or len(value) > 64:
            await tracked_answer(message, state, "Button text must be between 1 and 64 characters.")
            return
        data = await state.get_data()
        await state.update_data(custom_button_pending_text=value, field="custom_button_url")
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await remove_input_prompt(message.bot, data)
        prompt = await tracked_answer(message, state, "Now send the button URL (https://... or t.me/...).")
        await state.update_data(
            input_prompt_chat_id=prompt.chat.id,
            input_prompt_message_id=prompt.message_id,
        )
        return
    if field == "custom_button_url":
        normalized = normalize_http_url(value)
        if not normalized:
            await tracked_answer(message, state, "Please send a valid http/https URL.")
            return
        prev = await state.get_data()
        cfg = await db.settings.find_one({"key": "custom_buttons"}) or {}
        buttons = list(cfg.get("buttons", []))
        if len(buttons) >= 2:
            await tracked_answer(message, state, "Maximum 2 custom buttons allowed.")
            await clear_state_preserving_prompts(state)
            return
        buttons.append({"text": prev.get("custom_button_pending_text", ""), "url": normalized})
        await patch(db, "custom_buttons", {"buttons": buttons})
        await remove_input_prompt(message.bot, prev)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        # Refresh the original Custom Button panel in place after saving.
        panel_chat = prev.get("custom_panel_chat_id")
        panel_message = prev.get("custom_panel_message_id")
        if panel_chat and panel_message:
            current = buttons[:2]
            rows = []
            for i, item in enumerate(current):
                rows.append([
                    InlineKeyboardButton(text=str(item.get("text", f"Button {i+1}"))[:64], url=item.get("url")),
                    InlineKeyboardButton(text="✖", callback_data=f"settings:custom_button_remove:{i}"),
                ])
            if len(current) < 2:
                rows.append([InlineKeyboardButton(text="✚", callback_data="settings:custom_button_add")])
            rows.append([InlineKeyboardButton(text="❮❮ BACK", callback_data="settings:home")])
            await refresh_settings_panel(
                message.bot, panel_chat, panel_message,
                "Custom Button:\n\nYou can add a custom buttons to your files.",
                InlineKeyboardMarkup(inline_keyboard=rows),
            )
        await clear_state_preserving_prompts(state)
        return
    if field == "file_animation_text":
        if not message.text or not value:
            await tracked_answer(message, state, "Please send non-empty Blink text.")
            return
        panel_chat_id = data.get("animation_panel_chat_id")
        panel_message_id = data.get("animation_panel_message_id")
        await db.settings.update_one({"key": "animation"}, {"$set": {"file_animation_text": formatted_input_text(message, value)}}, upsert=True)
        await clear_state_preserving_prompts(state)
        await refresh_animation_panel(message.bot, panel_chat_id, panel_message_id, db)
        await tracked_answer(message, state, "✨ Blink text saved and enabled.")
        return
    if field == "animation_frames_collect":
        frames = list(data.get("pending_frames", []))
        if value.lower() == "/done":
            if len(frames) < 1:
                await tracked_answer(message, state, "At least 1 frame is required. Send a frame, then /done to save, or /cancel.")
                return
            animation_cfg = normalize_animation_config(await db.settings.find_one({"key": "animation"}) or {})
            await db.settings.update_one(
                {"key": "animation"},
                {"$set": {"key": "animation", "frames": frames, "speed": animation_cfg["speed"], "mode": animation_cfg["mode"], "enabled": animation_cfg["enabled"]},
                 "$unset": {"prefix": "", "prefix_enabled": "", "frames_enabled": ""}},
                upsert=True,
            )
            saved_cfg = normalize_animation_config(await db.settings.find_one({"key": "animation"}) or {})
            if saved_cfg.get("frames") != frames:
                await tracked_answer(message, state, "❌ Frames could not be verified in the database. Please retry.")
                return
            panel_chat_id = data.get("animation_panel_chat_id")
            panel_message_id = data.get("animation_panel_message_id")
            await clear_state_preserving_prompts(state)
            refreshed_id = await refresh_animation_panel(message.bot, panel_chat_id, panel_message_id, db)
            if not refreshed_id and panel_chat_id:
                text, markup = build_animation_page(saved_cfg)
                await message.bot.send_message(chat_id=panel_chat_id, text=format_settings_page(text), parse_mode="HTML", reply_markup=markup, link_preview_options={"is_disabled": True})
            await tracked_answer(message, state, f"✨ Saved {len(frames)} animation frames.")
            return
        if not message.text or not value:
            await tracked_answer(message, state, "Please send a non-empty text frame.")
            return
        if len(frames) >= 6:
            await tracked_answer(message, state, "Maximum 6 frames reached. Send /done to save them.")
            return
        frames.append(formatted_input_text(message, value))
        await state.update_data(field="animation_frames_collect", pending_frames=frames)
        # Remove the initial instruction and previous frame-status prompts so only
        # one current instruction remains visible during frame collection.
        for prompt_item in data.get("temporary_prompt_ids", []):
            if prompt_item.get("chat_id") == message.chat.id and prompt_item.get("message_id"):
                try:
                    await message.bot.delete_message(
                        chat_id=prompt_item["chat_id"],
                        message_id=prompt_item["message_id"],
                    )
                except TelegramAPIError:
                    pass
        status_prompt = await tracked_answer(
            message, state,
            f"Frame {len(frames)} received. Send another frame (up to 6), or /done to save. Minimum: 1 frame."
        )
        await state.update_data(animation_status_prompt_id=status_prompt.message_id)
        return
    if field == "forcejoin_other_label":
        if not valid_button_text(value):
            try:
                await message.delete()
            except TelegramAPIError:
                pass
            await tracked_answer(message, state, "Button text must be between 1 and 64 characters.")
            return
        pending = await state.get_data()
        await remove_temporary_prompts(message.bot, pending)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await state.update_data(field="forcejoin_other_link", forcejoin_other_button_text=value)
        prompt = await tracked_answer(message, state, "Send the Other Link URL.")
        await state.update_data(
            input_prompt_chat_id=prompt.chat.id,
            input_prompt_message_id=prompt.message_id,
        )
        return
    if field == "forcejoin_other_link":
        url = normalize_forcejoin_other_url(value)
        if not url:
            try:
                await message.delete()
            except TelegramAPIError:
                pass
            await tracked_answer(
                message, state,
                "Invalid link. Send a Telegram link (@username, t.me, telegram.me, tg://) or a valid HTTP(S) URL.",
            )
            return
        pending = await state.get_data()
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        links = cfg.get("other_links") if isinstance(cfg.get("other_links"), list) else []
        if len(links) >= 10:
            await tracked_answer(message, state, "Maximum 10 Other Links are allowed.")
            return
        item = {"url": url}
        if pending.get("forcejoin_other_button_text"):
            item["button_text"] = pending["forcejoin_other_button_text"]
        links.append(item)
        await db.settings.update_one(
            {"key": "force_join"}, {"$set": {"other_links": links}}, upsert=True
        )
        await remove_temporary_prompts(message.bot, pending)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        panel_chat_id = pending.get("forcejoin_panel_chat_id")
        panel_message_id = pending.get("forcejoin_panel_message_id")
        await clear_state_preserving_prompts(state)
        if panel_chat_id and panel_message_id:
            panel_text, panel_markup = await build_forcejoin_page(message.bot, db, settings)
            refreshed = await refresh_settings_panel(
                message.bot, panel_chat_id, panel_message_id, panel_text, panel_markup
            )
            if not refreshed:
                try:
                    await message.bot.send_message(
                        chat_id=message.from_user.id, text=panel_text, reply_markup=panel_markup
                    )
                except TelegramAPIError:
                    pass
        await tracked_answer(message, state, "✨ Other Link added successfully.")
        return
    if field == "forcejoin_label":
        if not value or len(value) > 64:
            await tracked_answer(message, state, "Button text must be between 1 and 64 characters.")
            return
        prev = await state.get_data()
        channel = prev.get("channel")
        if not channel:
            await tracked_answer(message, state, "Channel setting expired. Please reopen it.")
            await clear_state_preserving_prompts(state)
            return
        await save_force_join_channel_label(message.bot, db, channel, value)
        await clear_state_preserving_prompts(state)
        await tracked_answer(message, state, f"✨ Successfully updated button text for {channel} force-sub button.")
        return
    if field == "forcejoin_message":
        value = formatted_input_text(message, value)
        await patch(db, "force_join", {"message": value})
        await finish_input_panel(message, state, "FORCE SUB CAPTION", "forcejoin")
        await clear_state_preserving_prompts(state)
        return
    if field == "forcejoin_verify_text":
        await patch(db, "force_join", {"verify_text": value})
        await clear_state_preserving_prompts(state)
        await tracked_answer(message, state, "✨ Successfully updated verification button text.")
        return
    if field in {"forcejoin_media", "forcejoin_media_replace"}:
        if message.animation:
            media_item = {"type": "animation", "file_id": message.animation.file_id}
        elif message.photo:
            media_item = {"type": "photo", "file_id": message.photo[-1].file_id}
        else:
            await tracked_answer(message, state, "Only GIFs and images are supported. Send a photo or GIF.")
            return
        cfg = await db.settings.find_one({"key": "force_join"}) or {}
        items = forcejoin_media_items(cfg)
        replacing = field == "forcejoin_media_replace"
        if replacing:
            index = int(data.get("media_index", -1))
            if not 0 <= index < len(items):
                await clear_state_preserving_prompts(state)
                await tracked_answer(message, state, "This media item no longer exists. Please open Force Sub Media again.")
                return
            items[index] = media_item
        else:
            if len(items) >= 10:
                await clear_state_preserving_prompts(state)
                await tracked_answer(message, state, "Maximum 10 media items allowed.")
                return
            items.append(media_item)
        await db.settings.update_one(
            {"key": "force_join"},
            {"$set": {"media_items": items},
             "$unset": {"poster_file_id": "", "poster_photo_id": ""}},
            upsert=True,
        )
        await clear_state_preserving_prompts(state)
        await refresh_media_parent_panel(
            message.bot, data.get("panel_chat_id"), data.get("panel_message_id"),
            "forcejoin_media", db, settings,
        )
        if replacing:
            await tracked_answer(
                message, state,
                f"<i>✨Media {index + 1} Replaced successfully.</i>",
                parse_mode="HTML",
            )
        else:
            await tracked_answer(message, state, "✨ Force Sub media added successfully.")
        return
    if field == "forcejoin_channel":
        await clear_state_preserving_prompts(state)
        await tracked_answer(message, state, "Please add a Group or Channel using the chat-selection keyboard from /settings → Force Sub → Add.")
        return
    if field == "start_poster":
        if message.animation:
            await patch(db, "start_message", {"poster_file_id": message.animation.file_id, "poster_photo_id": None}, {"enabled": True})
        elif message.photo:
            await patch(db, "start_message", {"poster_photo_id": message.photo[-1].file_id, "poster_file_id": None}, {"enabled": True})
        else:
            await tracked_answer(message, state, "Only GIFs and images are supported. Send a photo or GIF.")
            return
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await state.clear()
        await refresh_media_parent_panel(message.bot, data.get("panel_chat_id"), data.get("panel_message_id"), "start", db, settings)
        await tracked_answer(message, state, "<i>✨ Start Message media added successfully.</i>", parse_mode="HTML")
        return
    if field == "poster":
        if message.animation:
            await patch(db, "invalid_post", {"poster_file_id": message.animation.file_id, "poster_photo_id": None}, {"enabled": False})
        elif message.photo:
            await patch(db, "invalid_post", {"poster_photo_id": message.photo[-1].file_id, "poster_file_id": None}, {"enabled": False})
        else:
            await tracked_answer(message, state, "Only GIFs and images are supported. Send a photo or GIF.")
            return
        await clear_state_preserving_prompts(state)
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await state.clear()
        await refresh_media_parent_panel(message.bot, data.get("panel_chat_id"), data.get("panel_message_id"), "invalid_media", db, settings)
        await tracked_answer(message, state, "<i>✨ Invalid Message media added successfully.</i>", parse_mode="HTML")
        return
    if not value:
        await tracked_answer(message, state, "Please send a non-empty value.")
        return
    if field.startswith("auto_button_") and field.endswith("_text"):
        index = field.split("_")[2]
        await state.update_data(button_text=value, field=f"auto_button_{index}_link")
        await tracked_answer(message, state, f"Now send the URL for Auto Delete Button {index}.")
        return
    if field.startswith("auto_button_") and field.endswith("_link"):
        normalized_url = normalize_http_url(value)
        if not normalized_url:
            await tracked_answer(message, state, "Button link must be a valid URL, e.g. example.com, t.me/channel, @channel, or https://example.com.")
            return
        index = field.split("_")[2]
        prev = await state.get_data()
        await patch(db, "auto_delete", {f"button{index}_text": prev.get("button_text", ""), f"button{index}_url": normalized_url, f"button{index}_enabled": True}, {"enabled": False, "minutes": 5, "notice": DEFAULT_NOTICE})
        await refresh_auto_button_panel(message.bot, prev.get("panel_chat_id"), prev.get("panel_message_id"), db)
        await clear_state_preserving_prompts(state)
        return
    if field.startswith("start_button_") and field.endswith("_text"):
        index = field.split("_")[2]
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await state.update_data(
            button_text=value,
            field=f"start_button_{index}_link",
            temporary_prompt_ids=[],
        )
        await tracked_answer(message, state, f"Now send the URL for Start Message Button {index}.")
        return
    if field.startswith("start_button_") and field.endswith("_link"):
        normalized_url = normalize_http_url(value)
        if not normalized_url:
            await tracked_answer(message, state, "Button link must be a valid URL, e.g. example.com, t.me/channel, @channel, or https://example.com.")
            return
        index = field.split("_")[2]
        prev = await state.get_data()
        await patch(db, "start_message", {f"button{index}_text": prev.get("button_text", ""), f"button{index}_url": normalized_url, f"button{index}_enabled": True}, {"enabled": True, "text": DEFAULT_START_TEXT})
        await remove_temporary_prompts(message.bot, prev)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await refresh_button_panel(message.bot, prev.get("panel_chat_id"), prev.get("panel_message_id"), db, "start")
        await state.clear()
        await tracked_answer(
            message, state,
            f"<i>✨ Start Message Button {index} added successfully.</i>",
            parse_mode="HTML",
        )
        return
    if field.startswith("invalid_button_") and field.endswith("_text"):
        index = field.split("_")[2]
        previous = await state.get_data()
        await remove_temporary_prompts(message.bot, previous)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await state.update_data(
            button_text=value, field=f"invalid_button_{index}_link",
            temporary_prompt_ids=[],
        )
        await tracked_answer(message, state, f"Now send the URL for Invalid Message Button {index}.")
        return
    if field.startswith("invalid_button_") and field.endswith("_link"):
        parsed = urlparse(value)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            await tracked_answer(message, state, "Please send a valid URL, e.g. https://example.com.")
            return
        index = field.split("_")[2]
        previous = await state.get_data()
        await patch(
            db, "invalid_post",
            {f"button{index}_text": previous.get("button_text", ""), f"button{index}_url": value, f"button{index}_enabled": True},
            {"enabled": True},
        )
        await remove_temporary_prompts(message.bot, previous)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await refresh_button_panel(message.bot, previous.get("panel_chat_id"), previous.get("panel_message_id"), db, "invalid")
        await state.clear()
        await tracked_answer(message, state, f"<i>✨ Invalid Message Button {index} added successfully.</i>", parse_mode="HTML")
        return
    if field == "start_text":
        value = formatted_input_text(message, value)
        await patch(db, "start_message", {"text": value}, {"enabled": True})
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        if data.get("panel_chat_id") and data.get("panel_message_id"):
            await refresh_settings_panel(
                message.bot, data["panel_chat_id"], data["panel_message_id"],
                start_caption_page_text(),
                kb([
                    [("EDIT", "settings:start_text_edit"), ("SEE", "settings:start_text_see")],
                    [("DEFAULT", "settings:start_text_default")],
                    [("❮❮ BACK", "settings:start")],
                ]),
            )
        await state.clear()
        await tracked_answer(
            message, state,
            "<i>✨ Successfully Updated New Start Message Caption.</i>",
            parse_mode="HTML",
        )
        return
    elif field == "start_button_text":
        await patch(db, "start_message", {"button_text": value, "button_enabled": True}, {"enabled": True, "text": DEFAULT_START_TEXT, "button_url": "", "about_enabled": True})
        await tracked_answer(message, state, "✨ Successfully updated start message button text.")
    elif field == "start_button_link":
        parsed = urlparse(value)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            await tracked_answer(message, state, "Button link must be a valid http/https URL.")
            return
        await patch(db, "start_message", {"button_url": value, "button_enabled": True}, {"enabled": True, "button_text": "", "button_url": ""})
        await tracked_answer(message, state, "✨ Successfully updated start message button link.")
    elif field == "auto_notice":
        # Telegram sends formatting as entities, not HTML/Markdown in message.text.
        # Save the original text and entities together so bold, mono, quotes,
        # links, spoilers and other Telegram formatting can be reproduced exactly.
        notice_text = message.text if message.text is not None else value
        notice_entities = [
            entity.model_dump(mode="json", exclude_none=True)
            for entity in (message.entities or [])
        ]
        await patch(
            db, "auto_delete",
            {"notice": notice_text, "notice_entities": notice_entities},
            {"enabled": False, "minutes": 5},
        )
        await tracked_answer(message, state, "✨ Auto-delete message updated successfully.")
    elif field in ("after_text_message", "after_text_button"):
        if field == "after_text_message":
            value = formatted_input_text(message, value)
            await patch(db, "after_delete", {"text": value}, {"enabled": False, "button_text": DEFAULT_AFTER_BUTTON})
            success_text = "✨ After Delete message text updated successfully."
        else:
            await patch(db, "after_delete", {"button_text": value}, {"enabled": False, "text": DEFAULT_AFTER_TEXT})
            success_text = "✨ After Delete button text updated successfully."
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await clear_state_preserving_prompts(state)
        auto = await db.settings.find_one({"key": "auto_delete"}) or {}
        after = await db.settings.find_one({"key": "after_delete"}) or {}
        page_text, page_markup = build_after_page(auto, after)
        await refresh_settings_panel(
            message.bot, data.get("panel_chat_id"), data.get("panel_message_id"),
            page_text, page_markup,
        )
        await tracked_answer(message, state, success_text)
        return
    elif field == "after_callback_button_text":
        await db.settings.update_one(
            {"key": "after_delete", "channel": {"$exists": False}},
            {"$set": {"key": "after_delete", "callback_button_text": value, "callback_button_enabled": True}},
            upsert=True,
        )
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        await clear_state_preserving_prompts(state)
        auto = await db.settings.find_one({"key": "auto_delete"}) or {}
        after = await db.settings.find_one({"key": "after_delete"}) or {}
        page_text, page_markup = build_after_page(auto, after)
        await refresh_settings_panel(
            message.bot, data.get("panel_chat_id"), data.get("panel_message_id"),
            page_text, page_markup,
        )
        await tracked_answer(message, state, "✨ After Delete callback button saved successfully.")
        return
    elif field == "invalid_text":
        value = formatted_input_text(message, value)
        await patch(db, "invalid_post", {"text": value}, {"enabled": True, "about_enabled": False})
        await remove_temporary_prompts(message.bot, data)
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        if data.get("panel_chat_id") and data.get("panel_message_id"):
            await refresh_settings_panel(
                message.bot, data["panel_chat_id"], data["panel_message_id"],
                invalid_caption_page_text(),
                kb([
                    [("EDIT", "settings:invalid_text_edit"), ("SEE", "settings:invalid_text_see")],
                    [("DEFAULT", "settings:invalid_text_default")],
                    [("❮❮ BACK", "settings:invalid")],
                ]),
            )
        await state.clear()
        await tracked_answer(message, state, "<i>✨ Successfully Updated New Invalid Message Caption.</i>", parse_mode="HTML")
        return
    elif field == "invalid_button_text":
        await state.update_data(button_text=value, field="invalid_button_link")
        await tracked_answer(message, state, "Send new button link for the invalid item.")
        return
    elif field == "invalid_button_link":
        parsed = urlparse(value)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            await tracked_answer(message, state, "Button link must be a valid http/https URL.")
            return
        prev = await state.get_data()
        values = {"button_url": value}
        if prev.get("button_text"): values["button_text"] = prev["button_text"]
        await patch(db, "invalid_post", values, {"enabled": False})
        await tracked_answer(message, state, "✨ Successfully updated invalid item button link.")
    elif field == "shortener_url":
        normalized_url = normalize_http_url(value)
        if not normalized_url:
            await tracked_answer(message, state, "Please send a valid shortener URL, e.g. example.com or https://example.com/api.")
            return
        await state.update_data(shortener_url=normalized_url, field="shortener_token")
        await tracked_answer(message, state, "Send your API token. It will be masked in settings and never logged.")
        return
    elif field == "shortener_token":
        prev = await state.get_data()
        try:
            await shorten_url(prev["shortener_url"], value, "https://example.com")
        except Exception as exc:
            await tracked_answer(message, state, shortener_validation_error(exc, value))
            return
        await patch(db, "shortener", {"enabled": True, "url": prev["shortener_url"], "token": value})
        await tracked_answer(message, state, f"✨ Successfully added {urlparse(prev['shortener_url']).netloc} as your link shortener provider.")
    elif field == "mod_id":
        if not value.isdigit() or int(value) <= 0:
            await tracked_answer(message, state, "Please send a valid numeric Telegram user ID.")
            return
        uid = int(value)
        if is_owner(uid, settings):
            await tracked_answer(message, state, "Owner is not stored as a moderator.")
            return
        if await is_banned(db, uid):
            await tracked_answer(message, state, "Unban this user before adding them as a moderator.")
            await clear_state_preserving_prompts(state); return
        if await db.moderators.find_one({"user_id": uid}):
            await tracked_answer(message, state, "This user is already a moderator.")
            await clear_state_preserving_prompts(state); return
        if await db.moderators.count_documents({}) >= 3:
            await tracked_answer(message, state, "Maximum 3 moderators allowed.")
            await clear_state_preserving_prompts(state); return
        name = f"User {uid}"
        await db.moderators.insert_one({"user_id": uid, "first_name": name})
        await tracked_answer(message, state, f"✨ Successfully added {name} as moderator.")
    else:
        await tracked_answer(message, state, "Unknown setting. Open /settings to try again.")
    await clear_state_preserving_prompts(state)

# Backwards-compatible command aliases for owners/moderators who prefer commands.
@router.message(Command("setstart"))
async def setstart(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)!=2 or p[1].lower() not in ("on","off"): await m.answer("Usage: /setstart on|off"); return
    await patch(database.db, "start_message", {"enabled": p[1].lower()=="on"}, {"text": DEFAULT_START_TEXT, "button_enabled": False, "button_text": "", "button_url": "", "about_enabled": True})
    await m.answer("Start setting updated.")

@router.message(Command("setstarttext"))
async def setstarttext(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)<2: await m.answer("Usage: /setstarttext TEXT"); return
    await patch(database.db, "start_message", {"text":p[1]}, {"enabled":True})
    await m.answer("Start message text updated.")

@router.message(Command("setinvalid"))
async def setinvalid(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)!=2 or p[1].lower() not in ("on","off"): await m.answer("Usage: /setinvalid on|off"); return
    await patch(database.db, "invalid_post", {"enabled":p[1].lower()=="on"}, {"text":DEFAULT_INVALID, "about_enabled": False})
    await m.answer("Invalid setting updated.")

@router.message(Command("setinvalidtext"))
async def setinvalidtext(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)<2: await m.answer("Usage: /setinvalidtext TEXT"); return
    await patch(database.db, "invalid_post", {"text":p[1]}, {"enabled":False})
    await m.answer("✨ Successfully updated your bot's invalid message text.")

@router.message(Command("setautodelete"))
async def setautodelete(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)!=2 or p[1].lower() not in ("on","off"): await m.answer("Usage: /setautodelete on|off"); return
    turning_on = p[1].lower() == "on"
    await patch(database.db, "auto_delete", {"enabled": turning_on}, {"minutes": 5, "notice": DEFAULT_NOTICE})
    if not turning_on:
        await patch(database.db, "after_delete", {"enabled": False}, {"text": DEFAULT_AFTER_TEXT, "button_text": DEFAULT_AFTER_BUTTON})
        await database.db.tasks.update_many(
            {"kind": "delete_delivery", "status": {"$in": ["pending", "processing"]}},
            {"$set": {"status": "cancelled", "cancelled_at": datetime.now(timezone.utc)}},
        )
    await m.answer("Auto Delete setting updated.")

@router.message(Command("setautodeletemin"))
async def setautodeletemin(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split()
    if len(p)!=2 or not p[1].isdigit() or int(p[1]) not in AUTO_DELETE_MINUTES:
        await m.answer("Choose one: 2, 5, 10, 15, 30, 60, 180, 360, 720, or 1440 minutes."); return
    await patch(database.db, "auto_delete", {"minutes":int(p[1])}, {"enabled":False,"notice":DEFAULT_NOTICE})
    await m.answer(f"✨ Auto-delete time changed to {time_label(int(p[1]))}.")

@router.message(Command("setnotice"))
async def setnotice(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)<2: await m.answer("Usage: /setnotice TEXT"); return
    await patch(database.db, "auto_delete", {"notice":p[1]}, {"enabled":False,"minutes":5})
    await m.answer("✨ Auto-delete message updated successfully.")

@router.message(Command("setafterdelete"))
async def setafterdelete(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)!=2 or p[1].lower() not in ("on","off"): await m.answer("Usage: /setafterdelete on|off"); return
    turning_on = p[1].lower() == "on"
    auto = await database.db.settings.find_one({"key": "auto_delete", "enabled": True})
    if turning_on and not auto:
        await patch(database.db, "after_delete", {"enabled": False}, {"text": DEFAULT_AFTER_TEXT, "button_text": DEFAULT_AFTER_BUTTON})
        await m.answer("Enable Auto Delete before enabling After Delete.")
        return
    await patch(database.db, "after_delete", {"enabled": turning_on}, {"text": DEFAULT_AFTER_TEXT, "button_text": DEFAULT_AFTER_BUTTON})
    await m.answer("After Delete setting updated.")

@router.message(Command("setafterdeletetext"))
async def setafterdeletetext(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)<2: await m.answer("Usage: /setafterdeletetext TEXT"); return
    await patch(database.db, "after_delete", {"text":p[1]}, {"enabled":False,"button_text":DEFAULT_AFTER_BUTTON})
    await m.answer("✨ After-delete message text updated successfully.")

@router.message(Command("setafterdeletebutton"))
async def setafterdeletebutton(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=1)
    if len(p)<2: await m.answer("Usage: /setafterdeletebutton BUTTON_TEXT"); return
    if not valid_button_text(p[1]):
        await m.answer("Button text must be between 1 and 64 characters.")
        return
    await patch(database.db, "after_delete", {"button_text":p[1]}, {"enabled":False,"text":DEFAULT_AFTER_TEXT})
    await m.answer("✨ After-delete button text updated successfully.")

@router.message(Command("setshortener"))
async def setshortener(m: Message, settings: Settings, database):
    if not await allowed(m, settings, database): return
    p=(m.text or "").split(maxsplit=2)
    if len(p)!=3: await m.answer("Usage: /setshortener API_URL API_TOKEN"); return
    parsed=urlparse(p[1])
    if parsed.scheme not in ("https","http") or not parsed.netloc: await m.answer("API URL must be a valid http/https URL."); return
    try:
        await shorten_url(p[1], p[2], "https://example.com")
    except Exception as exc:
        await m.answer(shortener_validation_error(exc, p[2]))
        return
    await patch(database.db, "shortener", {"enabled":True,"url":p[1],"token":p[2]})
    await m.answer(f"Shortener provider configured: {parsed.netloc}. API token is stored privately.")
