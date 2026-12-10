"""Owner/moderator administration, database export, ban controls, and stats popup."""
import json
from datetime import datetime, timezone
from bson import json_util
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile
from app.config import Settings
from app.services.permissions import is_owner, is_owner_or_moderator, is_banned
from app.database.users import count_user_totals, set_user_banned
from app.services.bot_commands import set_moderator_commands, set_user_commands

router = Router(name="admin")

@router.message(Command("ban"))
async def ban_user(message: Message, settings: Settings, database):
    if not message.from_user or not await is_owner_or_moderator(database.db, message.from_user.id, settings):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0:
        await message.answer("<i>Usage: /ban <code>TELEGRAM_USER_ID</code></i>", parse_mode="HTML")
        return
    uid = int(parts[1])
    if is_owner(uid, settings) or await database.db.moderators.find_one({"user_id": uid}):
        await message.answer("<i>Owners and moderators cannot be banned.</i>", parse_mode="HTML")
        return
    if not await set_user_banned(database.db, uid, True):
        await message.answer(f"<i>User <code>{uid}</code> is already banned.</i>", parse_mode="HTML")
        return
    await message.answer(f"<i>User <code>{uid}</code> has been banned.</i>", parse_mode="HTML")

@router.message(Command("unban"))
async def unban_user(message: Message, settings: Settings, database):
    if not message.from_user or not await is_owner_or_moderator(database.db, message.from_user.id, settings):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0:
        await message.answer("<i>Usage: /unban <code>TELEGRAM_USER_ID</code></i>", parse_mode="HTML")
        return
    uid = int(parts[1])
    if not await set_user_banned(database.db, uid, False):
        await message.answer("<i>That user is not currently banned.</i>", parse_mode="HTML")
        return
    await message.answer(f"<i>User <code>{uid}</code> has been unbanned.</i>", parse_mode="HTML")

@router.message(Command("addmod"))
async def add_mod(message: Message, settings: Settings, database):
    if not message.from_user or not is_owner(message.from_user.id, settings):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0:
        await message.answer("<i>Usage: /addmod <code>TELEGRAM_USER_ID</code></i>", parse_mode="HTML")
        return
    uid = int(parts[1])
    if is_owner(uid, settings):
        await message.answer("<i>The owner is not stored as a moderator.</i>", parse_mode="HTML")
        return
    if await is_banned(database.db, uid):
        await message.answer("<i>Unban this user before adding them as a moderator.</i>", parse_mode="HTML")
        return
    existing = await database.db.moderators.find_one({"user_id": uid})
    if existing:
        await message.answer("<i>This user is already a moderator.</i>", parse_mode="HTML")
        return
    if await database.db.moderators.count_documents({}) >= 3:
        await message.answer("<i>A maximum of 3 moderators is allowed.</i>", parse_mode="HTML")
        return
    await database.db.moderators.insert_one({"user_id": uid, "first_name": f"User {uid}"})
    try:
        await set_moderator_commands(message.bot, uid)
    except Exception:
        # The database role remains authoritative; startup will retry menu registration.
        pass
    await message.answer(f"<i>User <code>{uid}</code> was successfully added as a moderator.</i>", parse_mode="HTML")

@router.message(Command("delmod"))
async def del_mod(message: Message, settings: Settings, database):
    if not message.from_user or not is_owner(message.from_user.id, settings):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("<i>Usage: /delmod <code>TELEGRAM_USER_ID</code></i>", parse_mode="HTML")
        return
    uid = int(parts[1])
    result = await database.db.moderators.delete_one({"user_id": uid})
    if result.deleted_count:
        try:
            # Remove the old per-chat override so the user falls back to /start only.
            await set_user_commands(message.bot, uid)
        except Exception:
            pass
    await message.answer("<i>Moderator removed.</i>" if result.deleted_count else "<i>That user is not a moderator.</i>", parse_mode="HTML")

async def build_stats_text(bot, db):
    """Build the same stats content for /stats and Settings > Stats.

    Telegram delivery failures are broadcast outcomes, not a user statistic.
    """
    total, banned = await count_user_totals(db)
    return (
        f"⛦ Total Users: {total}\n"
        f"⛦ Banned Users: {banned}"
    )


@router.message(Command("stats"))
async def stats(message: Message, settings: Settings, database):
    if not message.from_user or not await is_owner_or_moderator(database.db, message.from_user.id, settings):
        return
    # Telegram popup alerts are only available for callback queries, not commands.
    # Keep /stats content identical to Settings > Stats.
    await message.answer(await build_stats_text(message.bot, database.db))
    try:
        await message.delete()
    except Exception:
        pass


@router.callback_query(F.data == "stats:show")
async def stats_show(query: CallbackQuery, settings: Settings, database):
    if not query.from_user or not await is_owner_or_moderator(database.db, query.from_user.id, settings):
        await query.answer("Not authorized.", show_alert=True)
        return
    await query.answer(await build_stats_text(query.bot, database.db), show_alert=True)


@router.callback_query(F.data == "stats:ok")
async def stats_ok(query: CallbackQuery, settings: Settings, database):
    if not query.from_user or not await is_owner_or_moderator(database.db, query.from_user.id, settings):
        await query.answer("Not authorized.", show_alert=True)
        return
    await query.answer(await build_stats_text(query.bot, database.db), show_alert=True)


async def _export_database_collections(message: Message, settings: Settings, database, *, files_only: bool = False):
    """Export selected MongoDB collections as numbered, valid Extended JSON TXT parts."""
    if not message.from_user or not is_owner(message.from_user.id, settings):
        return

    max_bytes = 25_000_000
    files = []
    document_count = 0
    collection_names = []
    exported_at = datetime.now(timezone.utc).isoformat()

    def start_part(part_number):
        prefix = {
            "database": database.db.name,
            "exported_at": exported_at,
            "part": part_number,
        }
        # Keep the collections object open while documents are streamed in.
        return bytearray(json.dumps(prefix, ensure_ascii=False).encode("utf-8")[:-1] + b', "collections": {')

    try:
        available_collection_names = await database.db.list_collection_names()
        collection_names = (
            ["files"] if "files" in available_collection_names else []
        ) if files_only else sorted(available_collection_names)
        output = start_part(1)
        part_number = 1
        part_documents = 0
        open_collection = None
        first_collection = True
        first_document = True

        async def finish_collection():
            nonlocal open_collection, first_document
            if open_collection is not None:
                output.extend(b']')
                open_collection = None
                first_document = True

        async def save_part():
            nonlocal output, part_number, part_documents, first_collection
            output.extend(b'}}')
            files.append((f"database_export_part_{part_number}.txt", bytes(output), part_documents))
            part_number += 1
            output = start_part(part_number)
            part_documents = 0
            first_collection = True

        for collection_name in collection_names:
            async for record in database.db[collection_name].find({}):
                encoded = json_util.dumps(
                    record, json_options=json_util.RELAXED_JSON_OPTIONS, ensure_ascii=False
                ).encode("utf-8")
                if len(encoded) + 512 > max_bytes:
                    await message.answer(
                        "A single document is larger than 25 MB, so it cannot fit within the 25 MB limit. "
                        "It cannot be exported as a valid JSON TXT part. No export was sent."
                    )
                    return

                if open_collection != collection_name:
                    await finish_collection()
                    collection_prefix = (
                        (b'' if first_collection else b',')
                        + b'\n    '
                        + json.dumps(collection_name, ensure_ascii=False).encode("utf-8")
                        + b': ['
                    )
                    output.extend(collection_prefix)
                    first_collection = False
                    open_collection = collection_name
                    first_document = True

                document_bytes = (b'' if first_document else b',') + b'\n      ' + encoded.replace(b'\n', b'\n      ')
                # Reserve room for closing brackets and the next collection metadata.
                if len(output) + len(document_bytes) + 32 > max_bytes:
                    await finish_collection()
                    await save_part()
                    collection_prefix = (
                        b'\n    '
                        + json.dumps(collection_name, ensure_ascii=False).encode("utf-8")
                        + b': ['
                    )
                    output.extend(collection_prefix)
                    first_collection = False
                    open_collection = collection_name
                    first_document = True
                    document_bytes = b'\n      ' + encoded.replace(b'\n', b'\n      ')

                output.extend(document_bytes)
                first_document = False
                part_documents += 1
                document_count += 1

            await finish_collection()

        if not files or part_documents or collection_names:
            await save_part()

        total_parts = len(files)
        for index, (filename, content, part_document_count) in enumerate(files, start=1):
            await message.answer_document(
                BufferedInputFile(content, filename=filename),
                caption=(
                    f"MongoDB export — Part {index}/{total_parts}\n"
                    f"Documents in this part: {part_document_count}"
                ),
            )
        await message.answer(
            "<i>Database export completed.\n"
            f"Collections: {len(collection_names)} | Documents: {document_count} | Files: {total_parts}</i>",
            parse_mode="HTML",
        )
    except Exception:
        # Do not expose database errors or credentials in chat.
        await message.answer("<i>Database export failed. Please check the bot logs and try again.</i>", parse_mode="HTML")


@router.message(Command("export"))
async def export_database(message: Message, settings: Settings, database):
    """Export every MongoDB collection, preserving the original /export behavior."""
    await _export_database_collections(message, settings, database)


@router.message(Command("exportfiles"))
async def export_files(message: Message, settings: Settings, database):
    """Export only documents stored in the files MongoDB collection."""
    await _export_database_collections(message, settings, database, files_only=True)
