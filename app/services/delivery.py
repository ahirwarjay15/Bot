"""Delivery services, durable batch progress, and expiry worker."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, MessageEntity

log = logging.getLogger(__name__)
DEFAULT_NOTICE = "<blockquote><b><i>Tʜɪs ғɪʟᴇ ᴡɪʟʟ ʙᴇ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ ᴅᴇʟᴇᴛᴇᴅ ɪɴ 5 ᴍɪɴᴜᴛᴇs.\nMᴀᴋᴇ sᴜʀᴇ ᴛᴏ sᴀᴠᴇ ɪᴛ ʙᴇғᴏʀᴇ ɪᴛ ɢᴇᴛs ᴅᴇʟᴇᴛᴇᴅ..!</i></b></blockquote>"


def _now():
    return datetime.now(timezone.utc)


def _as_utc_aware(value):
    """MongoDB may decode UTC datetimes as naive; normalize before comparison."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def claim_delivery_request(db, request_key: str, user_id: int, payload: str) -> bool:
    try:
        await db.delivery_requests.insert_one({
            "request_key": request_key, "user_id": user_id, "payload": payload,
            "status": "processing", "created_at": _now(), "updated_at": _now(),
        })
        return True
    except Exception as exc:
        if getattr(exc, "code", None) != 11000:
            raise
        existing = await db.delivery_requests.find_one({"request_key": request_key})
        if not existing or existing.get("status") in ("processing", "done"):
            return False
        result = await db.delivery_requests.update_one(
            {"request_key": request_key, "status": "failed"},
            {"$set": {"status": "processing", "updated_at": _now(), "last_retry_at": _now()}},
        )
        return bool(result.modified_count)


async def finish_delivery_request(db, request_key: str, success: bool):
    # Request deduplication is only needed while the delivery is running.
    await db.delivery_requests.delete_one({"request_key": request_key})


async def delete_scheduled_messages(bot: Bot, user_id: int, message_ids: list[int]) -> None:
    """Delete up to 100 scheduled messages per Telegram API request."""
    unique_ids = list(dict.fromkeys(int(mid) for mid in message_ids if mid is not None))
    for offset in range(0, len(unique_ids), 100):
        chunk = unique_ids[offset:offset + 100]
        try:
            await bot.delete_messages(chat_id=user_id, message_ids=chunk)
        except TelegramBadRequest as exc:
            if "message to delete not found" in str(exc).lower():
                continue
            raise
    return None


def _minutes(cfg):
    allowed = (2, 5, 10, 15, 30, 60, 180, 360, 720, 1440)
    try:
        value = int((cfg or {}).get("minutes", 5))
    except (TypeError, ValueError):
        return 10
    return value if value in allowed else 10


def format_notice(cfg, minutes, default_notice=DEFAULT_NOTICE):
    """Build the notice and preserve any saved Telegram formatting entities."""
    cfg = cfg or {}
    value = cfg.get("notice") or default_notice
    if minutes % 60 == 0 and minutes >= 60:
        hours = minutes // 60
        label = f"{hours} hour" if hours == 1 else f"{hours} hours"
    elif minutes < 60:
        label = f"{minutes} ᴍɪɴᴜᴛᴇs"
    else:
        label = f"{minutes // 60}h {minutes % 60}m"
    marker = "{auto_delete_time}"
    entity_data = cfg.get("notice_entities")
    custom = entity_data is not None
    entities = [dict(item) for item in entity_data] if custom else []
    def units(text):
        return len(text.encode("utf-16-le")) // 2
    positions, cursor = [], 0
    while True:
        pos = value.find(marker, cursor)
        if pos < 0:
            break
        positions.append(pos)
        cursor = pos + len(marker)
    text = value
    for pos in reversed(positions):
        start, old_len, new_len = units(value[:pos]), units(marker), units(label)
        end, delta = start + old_len, new_len - old_len
        for entity in entities:
            es = int(entity.get("offset", 0))
            ee = es + int(entity.get("length", 0))
            if es >= end:
                entity["offset"] = es + delta
            elif es <= start and ee >= end:
                entity["length"] = int(entity.get("length", 0)) + delta
            elif es < start < ee < end:
                entity["length"] = start - es
            elif start < es < end < ee:
                entity["offset"] = start + new_len
                entity["length"] = ee - end
        text = text[:pos] + label + text[pos + len(marker):]
        value = value[:pos] + label + value[pos + len(marker):]
    return text, [MessageEntity.model_validate(item) for item in entities], custom


def _notice(cfg, minutes):
    return format_notice(cfg, minutes)[0]


def _compact_buttons_markup(buttons):
    """Build a keyboard from flat button rows: message_id|row|column|text|URL|color."""
    if not isinstance(buttons, list) or not buttons:
        return None
    rows = {}
    seen_buttons = set()
    for entry in buttons:
        if not isinstance(entry, str):
            continue
        parts = entry.split("|", 5)
        if len(parts) != 6:
            continue
        _, row_raw, col_raw, text, url, color = parts
        try:
            row_index, column_index = int(row_raw), int(col_raw)
        except (TypeError, ValueError):
            continue
        if row_index < 1 or column_index < 0 or not text or not url:
            continue
        identity = (row_index, column_index, text, url, color.upper())
        if identity in seen_buttons:
            continue
        seen_buttons.add(identity)
        button = {"text": text, "url": url}
        style = {"D": "danger", "S": "success", "P": "primary"}.get(color.upper())
        if style:
            button["style"] = style
        rows.setdefault(row_index, []).append((column_index, button))
    keyboard = [
        [button for _, button in sorted(rows[row_index], key=lambda pair: pair[0])]
        for row_index in sorted(rows)
    ]
    return {"inline_keyboard": keyboard} if keyboard else None


def _stored_message_ids(raw_ids):
    """Read stored IDs preserving repeated selections and their original order."""
    if isinstance(raw_ids, str):
        return [int(part.strip()) for part in raw_ids.split(",") if part.strip().isdigit()]
    if isinstance(raw_ids, list):
        return [int(part) for part in raw_ids]
    if isinstance(raw_ids, dict):
        return [int(value) for value in raw_ids.values()]
    if raw_ids is None:
        return []
    return [int(raw_ids)]


async def deliver_reference(bot: Bot, db, settings, *, user_id: int, file_doc: dict, deeplink: str, request_key: str | None = None):
    """Use compact records while resolving the fixed source channel at runtime."""
    source_chat_id = file_doc.get("chat") or file_doc.get("source_chat_id") or getattr(settings, "source_channel_id", None)
    if not source_chat_id:
        log.error("Source channel is missing for compact file record")
        return (0, 1)
    stored_ids = _stored_message_ids(file_doc.get("id", file_doc.get("source_message_id")))
    message_id = stored_ids[0] if stored_ids else file_doc.get("source_message_id")
    item = {"source_chat_id": source_chat_id, "source_message_id": message_id}
    markup_data = file_doc.get("reply_markup")
    button_data = file_doc.get("buttons")
    if isinstance(button_data, list):
        saved_markup = _compact_buttons_markup([
            entry for entry in button_data
            if isinstance(entry, str) and entry.split("|", 1)[0] == str(message_id)
        ])
        if saved_markup:
            markup_data = saved_markup
    if markup_data:
        item["reply_markup"] = markup_data
    return await deliver_batch(
        bot, db, user_id=user_id, batch={"batch_id": None, "items": [item]},
        deeplink=deeplink, request_key=request_key,
    )

async def deliver_batch(bot: Bot, db, *, user_id: int, batch: dict, deeplink: str, request_key: str | None = None):
    """Deliver directly; persist only message IDs and expiry metadata when Auto Delete is on."""
    items = list(batch.get("items", []))
    if not items and (
        isinstance(batch.get("source_message_id"), list)
        or isinstance(batch.get("id"), dict)
        or (isinstance(batch.get("id"), list) and len(batch.get("id")) > 1)
        or (isinstance(batch.get("id"), str) and "," in batch.get("id"))
    ):
        channel_id = batch.get("chat") or batch.get("source_chat_id") or batch.get("_source_chat_id")
        raw_ids = _stored_message_ids(batch.get("id", batch.get("source_message_id")))
        compact_buttons = batch.get("buttons") if isinstance(batch.get("buttons"), list) else []
        items = []
        for mid in raw_ids:
            item = {"source_chat_id": channel_id, "source_message_id": int(mid)}
            markup_data = _compact_buttons_markup([
                entry for entry in compact_buttons
                if isinstance(entry, str) and entry.split("|", 1)[0] == str(mid)
            ])
            if markup_data:
                item["reply_markup"] = markup_data
            items.append(item)
    if not items:
        return (0, 0)

    # Read all delivery-related settings in one database round-trip.
    settings_by_key = {}
    async for setting in db.settings.find({"$or": [
        {"key": "auto_delete", "enabled": True},
        {"key": "after_delete", "enabled": True},
        {"key": "custom_buttons"},
    ]}):
        settings_by_key[setting["key"]] = setting
    auto = settings_by_key.get("auto_delete")
    task_key = None
    deadline = None
    minutes = None
    if auto:
        minutes = _minutes(auto)
        deadline = None
        expiry_suffix = request_key or f"{user_id}:{token_urlsafe(12)}"
        task_key = f"batch-expiry:{expiry_suffix}"
        after_cfg = settings_by_key.get("after_delete") or {}
        task = {
            "user_id": user_id,
            "message_ids": [],
            "deadline": None,
            "deeplink": deeplink,
            "status": "delivering",
            "updated_at": _now(),
            "messages_deleted": False,
            "after_delete_attempted": False,
            "after_delete_snapshot": {
                "enabled": bool(after_cfg),
                "text": after_cfg.get("text") or "",
                "button_text": after_cfg.get("button_text") or "",
                "callback_button_enabled": bool(after_cfg.get("callback_button_enabled", False)),
                "callback_button_text": after_cfg.get("callback_button_text") or "",
            },
            "request_key": task_key,
        }
        # This is the only persistent delivery record for new deliveries: the
        # IDs to delete, destination chat, deadline, and minimal retry metadata.
        await db.tasks.update_one(
            {"request_key": task_key}, {"$setOnInsert": task}, upsert=True
        )

    custom_cfg = settings_by_key.get("custom_buttons") or {}
    custom_buttons = custom_cfg.get("buttons", [])
    is_batch = (
        (isinstance(batch.get("items"), list) and bool(batch.get("file_key")))
        or isinstance(batch.get("source_message_id"), list)
        or isinstance(batch.get("id"), dict)
        or (isinstance(batch.get("id"), list) and len(batch.get("id")) > 1)
        or (isinstance(batch.get("id"), str) and "," in batch.get("id"))
    )
    # Original supported URL buttons take priority. Custom buttons are only a fallback.
    valid_custom_buttons = [
        InlineKeyboardButton(text=str(button.get("text", "")), url=str(button.get("url", "")))
        for button in custom_buttons[:2]
        if button.get("text") and button.get("url")
    ]
    batch_markup_data = (
        InlineKeyboardMarkup(inline_keyboard=[valid_custom_buttons]).model_dump(
            mode="json", exclude_none=True
        )
        if valid_custom_buttons else None
    )
    sent_count = failed_count = 0
    # Send batch messages sequentially in the exact order stored in the batch.
    async def _deliver_one(item):
        markup_data = item.get("reply_markup")
        if not markup_data and valid_custom_buttons:
            markup_data = InlineKeyboardMarkup(inline_keyboard=[valid_custom_buttons]).model_dump(
                mode="json", exclude_none=True
            )
        markup = None
        if markup_data:
            try:
                markup = InlineKeyboardMarkup.model_validate(markup_data)
            except (ValueError, TypeError):
                log.warning("Invalid inline buttons for source message %s",
                            item["source_message_id"], exc_info=True)
        try:
            sent = await bot.copy_message(
                chat_id=user_id,
                from_chat_id=item["source_chat_id"],
                message_id=item["source_message_id"],
                reply_markup=markup,
            )
            if task_key:
                await db.tasks.update_one(
                    {"request_key": task_key},
                    {"$push": {"message_ids": sent.message_id}, "$set": {"updated_at": _now()}},
                )
            return (1, 0)
        except TelegramAPIError as exc:
            log.warning("Delivery item %s failed for user %s: %s",
                        item.get("source_message_id"), user_id, type(exc).__name__)
            return (0, 1)

    results = []
    for item in items:
        results.append(await _deliver_one(item))
    sent_count = sum(sent for sent, _ in results)
    failed_count = sum(failed for _, failed in results)

    if task_key:
        if sent_count == 0:
            await db.tasks.delete_one({"request_key": task_key})
        else:
            # Timer starts after delivery; while sending, this record cannot expire.
            deadline = _now() + timedelta(minutes=minutes)
            # Keep notice text/entities/buttons in settings, not in the task record.
            notice_text, notice_entities, custom_format = format_notice(auto, minutes)
            notice_buttons = [
                InlineKeyboardButton(
                    text=str(auto.get(f"button{i}_text", "")),
                    url=str(auto.get(f"button{i}_url", "")),
                )
                for i in (1, 2)
                if auto.get(f"button{i}_enabled", False)
                and auto.get(f"button{i}_text")
                and str(auto.get(f"button{i}_url", "")).startswith(("http://", "https://"))
            ]
            notice_markup = InlineKeyboardMarkup(inline_keyboard=[notice_buttons]) if notice_buttons else None
            try:
                if custom_format:
                    alert = await bot.send_message(
                        user_id, notice_text, entities=notice_entities,
                        parse_mode=None, reply_markup=notice_markup,
                    )
                else:
                    alert = await bot.send_message(
                        user_id, notice_text, parse_mode="HTML", reply_markup=notice_markup
                    )
                await db.tasks.update_one(
                    {"request_key": task_key},
                    {"$set": {"notice_message_id": alert.message_id}},
                )
            except TelegramAPIError:
                log.warning("Auto-delete notice could not be sent; file delivery remains successful", exc_info=True)
            await db.tasks.update_one(
                {"request_key": task_key, "status": "delivering"},
                {"$set": {"status": "pending", "deadline": deadline, "updated_at": _now()}},
            )

    return (sent_count, failed_count)


async def retry_exhausted_auto_delete_tasks(db, previous_day_start, current_day_start) -> int:
    """Requeue only tasks exhausted during the previous IST calendar day."""
    result = await db.tasks.update_many(
        {
            "status": "failed",
            "retry_count": {"$gte": 3},
            "exhausted_at": {"$gte": previous_day_start, "$lt": current_day_start},
        },
        {
            "$set": {
                "status": "pending",
                "deadline": _now(),
                "final_retry_at": _now(),
            },
            "$unset": {"claimed_at": ""},
        },
    )
    return result.modified_count


async def _watch_pending_delivery_tasks(db, wake_event: asyncio.Event, ready_event: asyncio.Event):
    """Wait for new pending tasks without periodic MongoDB polling."""
    pipeline = [{"$match": {"$or": [
        {"operationType": "insert", "fullDocument.status": "pending"},
        {"operationType": "replace", "fullDocument.status": "pending"},
        {"operationType": "update", "updateDescription.updatedFields.status": "pending"},
    ]}}]
    async with await db.tasks.watch(
        pipeline=pipeline, max_await_time_ms=600_000
    ) as stream:
        ready_event.set()
        async for _change in stream:
            wake_event.set()


async def run_task_worker(bot: Bot, db, poll_seconds: int = 60):
    # Recover interrupted deliveries once on startup using bulk operations.
    now = _now()
    stale_before = now - timedelta(minutes=10)
    stale_delivering = {
        "status": "delivering",
        "$or": [
            {"updated_at": {"$lte": stale_before}},
            {"updated_at": {"$exists": False}, "created_at": {"$lte": stale_before}},
        ],
    }
    await db.tasks.update_many(
        {**stale_delivering, "message_ids": {"$exists": True, "$ne": []}},
        {"$set": {"status": "pending", "deadline": now, "updated_at": now}},
    )
    await db.tasks.delete_many({"$and": [stale_delivering, {"$or": [
        {"message_ids": {"$exists": False}}, {"message_ids": None}, {"message_ids": []},
    ]}]})
    # A worker may stop after claiming a due task. Re-queue those claims once
    # at startup; overdue deadlines are then handled immediately by the scheduler.
    await db.tasks.update_many(
        {"status": "processing"},
        {"$set": {"status": "pending", "deadline": now, "updated_at": now},
         "$unset": {"claimed_at": ""}},
    )

    wake_event = asyncio.Event()
    ready_event = asyncio.Event()
    watcher = asyncio.create_task(_watch_pending_delivery_tasks(db, wake_event, ready_event))
    watcher.add_done_callback(lambda _task: (wake_event.set(), ready_event.set()))
    await ready_event.wait()
    if watcher.done():
        watcher.result()
        raise RuntimeError("Delivery task change stream stopped during startup")
    try:
        while True:
            wake_event.clear()
            if watcher.done():
                watcher.result()
                raise RuntimeError("Delivery task change stream stopped unexpectedly")
            now = _now()
            # Sleep until the earliest persisted deadline. New tasks created by the
            # polling process wake this worker through the MongoDB change stream;
            # an idle worker performs no periodic task-discovery queries.
            next_task = await db.tasks.find_one(
                {"status": "pending", "deadline": {"$exists": True}},
                sort=[("deadline", 1)],
                projection={"deadline": 1},
            )
            deadline = _as_utc_aware((next_task or {}).get("deadline"))
            if deadline is None or deadline > now:
                timeout = None if deadline is None else max(0.1, (deadline - now).total_seconds())
                try:
                    if timeout is None:
                        await wake_event.wait()
                    else:
                        await asyncio.wait_for(wake_event.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
                if watcher.done():
                    watcher.result()
                    raise RuntimeError("Delivery task change stream stopped unexpectedly")
                continue
    
            # One indexed query loads all currently due tasks in a batch.
            async for task in db.tasks.find({"status": "pending", "deadline": {"$lte": now}}).sort("deadline", 1).limit(100):
                claimed = await db.tasks.update_one({"_id": task["_id"], "status": "pending"}, {"$set": {"status": "processing", "claimed_at": _now()}})
                if not claimed.modified_count:
                    continue
                try:
                    # Expiry tasks represent deliveries already scheduled while Auto Delete
                    # was enabled. Turning the setting off affects future deliveries only;
                    # it must not silently cancel existing expiries.
                    if not task.get("messages_deleted", False):
                        try:
                            await delete_scheduled_messages(
                                bot, task["user_id"], task.get("message_ids", [])
                            )
                        except TelegramAPIError:
                            log.warning(
                                "Could not bulk-delete messages for user %s; task will retry",
                                task["user_id"], exc_info=True,
                            )
                            raise RuntimeError(
                                "Bulk message deletion failed; retrying expiry task"
                            )
                        await db.tasks.update_one(
                            {"_id": task["_id"]},
                            {"$set": {"messages_deleted": True}},
                        )
                    # Use the per-delivery snapshot so disabling or editing the
                    # feature cannot change work that was already scheduled.
                    if "after_delete_snapshot" in task:
                        after = task.get("after_delete_snapshot") or {}
                        after = after if after.get("enabled") else None
                    else:
                        # Backward compatibility for tasks created before snapshots existed.
                        after = await db.settings.find_one({"key": "after_delete", "enabled": True})
                    notice_id = task.get("notice_message_id")
                    if after and not task.get("after_delete_attempted", False):
                        text = after.get("text") or "<blockquote><i>ʏᴏᴜʀ ғɪʟᴇ ʜᴀs ʙᴇᴇɴ sᴜᴄᴄᴇssғᴜʟʟʏ ᴅᴇʟᴇᴛᴇᴅ! ✅\nᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ʀᴇsᴛᴏʀᴇ ʏᴏᴜʀ ғɪʟᴇ.</i></blockquote>"
                        link = task.get("deeplink")
                        after_buttons = []
                        if link:
                            after_buttons.append(InlineKeyboardButton(
                                text=after.get("button_text") or "↻ ʀᴇsᴛᴏʀᴇ ғɪʟᴇ ɴᴏᴡ!",
                                url=link,
                            ))
                        if after.get("callback_button_enabled") and after.get("callback_button_text"):
                            after_buttons.append(InlineKeyboardButton(
                                text=after["callback_button_text"],
                                callback_data="afterdelete:remove",
                            ))
                        markup = InlineKeyboardMarkup(inline_keyboard=[after_buttons]) if after_buttons else None
                        try:
                            if notice_id:
                                await bot.edit_message_text(chat_id=task["user_id"], message_id=notice_id, text=text, reply_markup=markup, parse_mode="HTML")
                            else:
                                await bot.send_message(task["user_id"], text, reply_markup=markup, parse_mode="HTML")
                        except TelegramAPIError:
                            # Retry every Telegram failure uniformly; even permanent
                            # errors get the requested three scheduled retries.
                            log.exception("After-delete replacement failed; expiry task will retry")
                            raise
                        else:
                            await db.tasks.update_one({"_id": task["_id"]}, {"$set": {"after_delete_attempted": True}})
                    elif not after and notice_id:
                        try:
                            await bot.delete_message(task["user_id"], notice_id)
                        except TelegramAPIError:
                            log.info("Could not delete auto-delete notice %s for user %s", notice_id, task["user_id"])
                    await db.tasks.update_one({"_id": task["_id"]}, {"$set": {"status": "done", "finished_at": _now()}})
                    # Once expiry is complete, discard temporary delivery progress and IDs.
                    # Keep user/file/batch source records untouched.
                    expiry_key = task.get("request_key")
                    if expiry_key:
                        delivery_key = expiry_key.removeprefix("batch-expiry:")
                        # Batch delivery queue was removed; Auto Delete uses tasks only.
                        await db.delivery_requests.delete_one({"request_key": delivery_key, "status": "done"})
                    await db.tasks.delete_one({"_id": task["_id"], "status": "done"})
                except Exception:
                    retry_count = int(task.get("retry_count", 0) or 0)
                    if retry_count < 3:
                        retry_count += 1
                        retry_at = _now() + timedelta(minutes=1)
                        log.exception(
                            "Expiry task failed; scheduling retry %s/3 in 1 minute",
                            retry_count,
                        )
                        await db.tasks.update_one(
                            {"_id": task["_id"]},
                            {"$set": {
                                "status": "pending",
                                "retry_count": retry_count,
                                "deadline": retry_at,
                                "last_error_at": _now(),
                            }, "$unset": {"claimed_at": ""}},
                        )
                    elif task.get("final_retry_at") is not None:
                        log.exception(
                            "Final 04:00 Auto Delete retry failed; deleting exhausted task %s",
                            task.get("request_key") or task.get("_id"),
                        )
                        await db.tasks.delete_one({"_id": task["_id"]})
                    else:
                        exhausted_at = _now()
                        log.exception(
                            "Expiry task exhausted 3 retries; retaining task for the next 04:00 final attempt: %s",
                            task.get("request_key") or task.get("_id"),
                        )
                        await db.tasks.update_one(
                            {"_id": task["_id"]},
                            {"$set": {
                                "status": "failed",
                                "retry_count": 3,
                                "exhausted_at": exhausted_at,
                                "last_error_at": exhausted_at,
                            }, "$unset": {"claimed_at": "", "deadline": ""}},
                        )
            # Loop immediately to find the next scheduled deadline; idle waits above.
    
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
