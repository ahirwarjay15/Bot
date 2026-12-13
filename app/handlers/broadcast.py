"""Durable, confirmed broadcast queue with restart-safe per-recipient progress."""
import asyncio
import logging
from secrets import token_urlsafe
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from pymongo.errors import BulkWriteError
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter as RetryAfter, TelegramForbiddenError
from app.config import Settings
from app.services.permissions import is_owner_or_moderator
from app.database.users import count_active_users
from app.services.bot_identity import get_bot_identity

router = Router(name="broadcast")
log = logging.getLogger(__name__)

def now():
    return datetime.now(timezone.utc)


def _eligible_broadcast_recipient_filter(job_id, current_time):
    """Claim only pending recipients whose Telegram retry delay has elapsed."""
    return {
        "job_id": job_id,
        "status": "pending",
        "$or": [
            {"retry_at": {"$exists": False}},
            {"retry_at": {"$lte": current_time}},
        ],
    }


def _retry_wait_seconds(retry_at, current_time):
    """Convert MongoDB's possibly-naive UTC datetime into a safe sleep duration."""
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    else:
        retry_at = retry_at.astimezone(timezone.utc)
    return max(0.1, (retry_at - current_time).total_seconds())


def format_broadcast_report(counts: dict[str, int]) -> str:
    """Show mutually exclusive outcomes for this broadcast and reconcile totals."""
    statuses = ("sent", "failed", "blocked", "unknown", "skipped_banned")
    normalized = {status: max(0, int(counts.get(status, 0))) for status in statuses}
    total = sum(normalized.values())
    return (
        f"<i>BROADCAST REPORT\nRecipients processed: {total}\n"
        f"Sent successfully: {normalized['sent']}\n"
        f"Failed: {normalized['failed']}\n"
        f"Blocked/unreachable in this broadcast: {normalized['blocked']}\n"
        f"Delivery unknown: {normalized['unknown']}\n"
        f"Skipped (banned during broadcast): {normalized['skipped_banned']}</i>"
    )


def confirmation_keyboard(draft_key: str) -> InlineKeyboardMarkup:
    """Only show the explicit confirm/cancel choices on broadcast confirmation."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ᴄᴏɴꜰɪʀᴍ", callback_data=f"broadcast:yes:{draft_key}"),
        InlineKeyboardButton(text="ᴄᴀɴᴄᴇʟ", callback_data=f"broadcast:no:{draft_key}"),
    ]])


def retry_failed_keyboard(job_id) -> InlineKeyboardMarkup:
    """Offer a retry for failed recipients only; successful/blocked users stay untouched."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ʀᴇᴛʀʏ ғᴀɪʟᴇᴅ ᴜsᴇʀs", callback_data=f"broadcast:retryfailed:{job_id}"),
    ]])

@router.message(F.pinned_message)
async def remove_bot_pin_service_message(message: Message):
    pinned = message.pinned_message
    if not pinned:
        return
    try:
        bot_user = await get_bot_identity(message.bot)
        if pinned.from_user and pinned.from_user.id == bot_user.id:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
    except TelegramAPIError:
        log.debug("Could not remove pin service message", exc_info=True)


@router.message(Command("broadcast", "pbroadcast"))
async def broadcast(message: Message, settings: Settings, database):
    if not message.from_user or not await is_owner_or_moderator(database.db, message.from_user.id, settings):
        return
    if not message.reply_to_message:
        await message.answer("<i>Reply to the message you want to broadcast, then send /broadcast.</i>", parse_mode="HTML")
        return
    admin_id = message.from_user.id
    active = await database.db.broadcast_drafts.find_one({"admin_id": admin_id, "status": {"$in": ["draft", "queued", "running"]}})
    if active:
        await message.answer("<i>You already have a pending broadcast draft or an active broadcast. Finish it before starting another.</i>", parse_mode="HTML")
        return
    source = message.reply_to_message
    command_name = (message.text or "").split()[0].split("@")[0].lstrip("/").lower()
    pin_after_send = command_name == "pbroadcast"
    recipients = await count_active_users(database.db)
    await database.db.broadcast_drafts.update_one(
        {"admin_id": admin_id},
        {"$set": {"admin_id": admin_id, "chat_id": source.chat.id, "message_id": source.message_id,
                  "reply_markup": (source.reply_markup.model_dump(mode="json", exclude_none=True)
                                   if source.reply_markup else None),
                  "pin_after_send": pin_after_send,
                  "created_at": now(), "draft_key": token_urlsafe(8), "status": "draft"}},
        upsert=True,
    )
    draft = await database.db.broadcast_drafts.find_one({"admin_id": admin_id, "status": "draft"})
    if not draft:
        await message.answer("<i>Could not create the broadcast draft. Please try again.</i>", parse_mode="HTML")
        return
    draft_key = draft["draft_key"]
    keyboard = confirmation_keyboard(draft_key)
    action = "broadcast and pin" if pin_after_send else "broadcast"
    await message.answer(f"<i>BROADCAST CONFIRMATION\nReview the message before sending it to users.\nAction: {action}\nRecipients: {recipients}</i>", reply_markup=keyboard, parse_mode="HTML")

@router.callback_query(F.data.startswith("broadcast:"))
async def confirm(query: CallbackQuery, settings: Settings, database):
    if not query.from_user or not await is_owner_or_moderator(database.db, query.from_user.id, settings):
        await query.answer("Not authorized.", show_alert=True)
        return
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    draft_key = parts[2] if len(parts) > 2 else ""
    admin_id = query.from_user.id
    if action == "retryfailed":
        try:
            job_id = ObjectId(draft_key)
        except Exception:
            await query.answer("Invalid retry request.", show_alert=True)
            return
        job = await database.db.broadcast_jobs.find_one({"_id": job_id, "admin_id": admin_id, "status": "retryable"})
        if not job:
            await query.answer("No failed recipients are waiting for retry.", show_alert=True)
            return
        changed = await database.db.broadcast_recipients.update_many(
            {"job_id": job_id, "status": "failed"},
            {"$set": {"status": "pending"}, "$inc": {"attempts": 1},
             "$unset": {"error": "", "finished_at": "", "retry_at": ""}},
        )
        if not changed.modified_count:
            await query.answer("No failed recipients are available to retry.", show_alert=True)
            return
        await database.db.broadcast_jobs.update_one(
            {"_id": job_id, "status": "retryable"},
            {"$set": {"status": "processing", "retry_started_at": now()}},
        )
        await query.answer(f"Retry queued for {changed.modified_count} failed users.")
        if query.message:
            await query.message.edit_reply_markup(reply_markup=None)
        return
    if action in ("no", "back"):
        deleted = await database.db.broadcast_drafts.delete_one({"admin_id": admin_id, "status": "draft", "draft_key": draft_key})
        if not deleted.deleted_count:
            await query.answer("This broadcast draft is no longer active.", show_alert=True)
            return
        await query.answer("Broadcast cancelled.")
        if query.message:
            await query.message.edit_text("<i>Broadcast cancelled.</i>" if action == "no" else "<i>Back. Draft cancelled.</i>", parse_mode="HTML")
        return
    draft = await database.db.broadcast_drafts.find_one_and_update(
        {"admin_id": admin_id, "status": "draft", "draft_key": draft_key},
        {"$set": {"status": "queued", "queued_at": now(),
                  "report_chat_id": query.message.chat.id if query.message else admin_id,
                  "report_message_id": query.message.message_id if query.message else None}},
        return_document=True,
    )
    if not draft:
        await query.answer("No pending broadcast draft, or it has already been queued.", show_alert=True)
        return
    # Create the durable job and acknowledge immediately. The worker loads recipients
    # asynchronously, so a large user database cannot make Telegram's callback time out.
    await database.db.broadcast_jobs.update_one(
        {"draft_id": draft["_id"]},
        {"$setOnInsert": {
            "draft_id": draft["_id"], "admin_id": admin_id, "source_chat_id": draft["chat_id"],
            "source_message_id": draft["message_id"], "reply_markup": draft.get("reply_markup"),
            "pin_after_send": bool(draft.get("pin_after_send", False)),
            "report_chat_id": draft.get("report_chat_id", admin_id),
            "report_message_id": draft.get("report_message_id"), "status": "preparing",
            "created_at": now(), "recipients_loaded": False,
        }},
        upsert=True,
    )
    await query.answer("Broadcast queued.")
    if query.message:
        await query.message.edit_text("<i>Broadcast queued.</i> You will receive the delivery report when it finishes.", parse_mode="HTML")

async def _watch_broadcast_changes(db, wake_event: asyncio.Event, ready_event: asyncio.Event):
    """Wake the worker for job creation and recipient progress; never poll for completion."""
    active_statuses = ["queued", "preparing", "pending", "processing", "reporting"]
    pipeline = [{"$match": {"$or": [
        {"ns.coll": {"$in": ["broadcast_jobs", "broadcast_drafts"]},
         "operationType": "insert", "fullDocument.status": {"$in": active_statuses}},
        {"ns.coll": {"$in": ["broadcast_jobs", "broadcast_drafts"]},
         "operationType": "replace", "fullDocument.status": {"$in": active_statuses}},
        {"ns.coll": {"$in": ["broadcast_jobs", "broadcast_drafts"]},
         "operationType": "update", "updateDescription.updatedFields.status": {"$in": active_statuses}},
        {"ns.coll": "broadcast_recipients",
         "operationType": {"$in": ["insert", "update", "replace", "delete"]}},
    ]}}]
    async with await db.watch(
        pipeline=pipeline, max_await_time_ms=600_000
    ) as stream:
        ready_event.set()
        async for _change in stream:
            wake_event.set()


async def _deliver_broadcast_recipient(bot, db, job: dict, recipient: dict):
    """Deliver one claimed recipient and persist its individual outcome."""
    uid = recipient["user_id"]
    try:
        markup_data = job.get("reply_markup")
        markup = InlineKeyboardMarkup.model_validate(markup_data) if markup_data else None
        copied = await bot.copy_message(
            chat_id=uid, from_chat_id=job["source_chat_id"],
            message_id=job["source_message_id"], reply_markup=markup,
        )
        if job.get("pin_after_send"):
            try:
                await bot.pin_chat_message(chat_id=uid, message_id=copied.message_id, disable_notification=True)
            except TelegramAPIError:
                # A pin failure should not mark a successfully delivered broadcast as failed.
                log.warning("Could not pin /pbroadcast message for user %s", uid, exc_info=True)
        await db.broadcast_recipients.update_one(
            {"_id": recipient["_id"]},
            {"$set": {"status": "sent", "finished_at": now()}},
        )
    except RetryAfter as exc:
        retry_at = now() + timedelta(seconds=max(0.0, float(exc.retry_after)) + 0.5)
        await db.broadcast_recipients.update_one(
            {"_id": recipient["_id"]},
            {"$set": {"status": "pending", "retry_at": retry_at}},
        )
    except TelegramForbiddenError:
        await db.broadcast_recipients.update_one(
            {"_id": recipient["_id"]},
            {"$set": {"status": "blocked", "finished_at": now()}},
        )
    except TelegramAPIError as exc:
        await db.broadcast_recipients.update_one(
            {"_id": recipient["_id"]},
            {"$set": {"status": "failed", "error": type(exc).__name__, "finished_at": now()}},
        )
    except Exception as exc:
        log.exception("Unexpected broadcast failure for user %s", uid)
        await db.broadcast_recipients.update_one(
            {"_id": recipient["_id"]},
            {"$set": {"status": "failed", "error": type(exc).__name__, "finished_at": now()}},
        )


async def run_broadcast_worker(bot, db, poll_seconds: int = 5):
    """Resume queued broadcasts without resetting recipients owned by a live worker."""
    # Only recover recipients whose send attempt has been stale for 10+ minutes.
    # A second worker starting must not mark another worker's active send as unknown.
    stale_before = now() - timedelta(minutes=10)
    await db.broadcast_recipients.update_many(
        {"status": "sending", "attempted_at": {"$lte": stale_before}},
        {"$set": {"status": "unknown", "error": "stale send recovered", "recovered_at": now()}},
    )
    wake_event = asyncio.Event()
    ready_event = asyncio.Event()
    watcher = asyncio.create_task(_watch_broadcast_changes(db, wake_event, ready_event))
    watcher.add_done_callback(lambda _task: (wake_event.set(), ready_event.set()))
    await ready_event.wait()
    if watcher.done():
        watcher.result()
        raise RuntimeError("Broadcast change stream stopped during startup")
    try:
        while True:
            wake_event.clear()
            if watcher.done():
                watcher.result()
                raise RuntimeError("Broadcast change stream stopped unexpectedly")
            # Recover the narrow crash window after a draft is marked queued but before its job is inserted.
            async for draft in db.broadcast_drafts.find({"status": "queued"}).limit(20):
                await db.broadcast_jobs.update_one(
                    {"draft_id": draft["_id"]},
                    {"$setOnInsert": {
                        "draft_id": draft["_id"], "admin_id": draft["admin_id"],
                        "source_chat_id": draft["chat_id"], "source_message_id": draft["message_id"],
                        "reply_markup": draft.get("reply_markup"),
                        "pin_after_send": bool(draft.get("pin_after_send", False)),
                        "report_chat_id": draft.get("report_chat_id", draft["admin_id"]),
                        "report_message_id": draft.get("report_message_id"),
                        "status": "preparing", "created_at": draft.get("queued_at", draft.get("created_at", now())),
                        "recipients_loaded": False,
                    }},
                    upsert=True,
                )
            job = await db.broadcast_jobs.find_one_and_update(
                {"status": {"$in": ["preparing", "pending", "processing"]}},
                {"$set": {"status": "processing", "worker_seen_at": now()}},
                sort=[("created_at", 1)],
            )
            if not job:
                # Stay idle until MongoDB reports a new queued broadcast.
                await wake_event.wait()
                if watcher.done():
                    watcher.result()
                    raise RuntimeError("Broadcast change stream stopped unexpectedly")
                continue
            job_id = job["_id"]
            if not job.get("recipients_loaded", False):
                loaded_count = 0
                batch = []
                async for bucket in db.users.find({}, {"id": 1}):
                    for user_id in str(bucket.get("id") or "").split(","):
                        if not user_id:
                            continue
                        batch.append({
                            "job_id": job_id,
                            "user_id": int(user_id),
                            "status": "pending",
                        })
                        loaded_count += 1
                        if len(batch) >= 1000:
                            try:
                                await db.broadcast_recipients.insert_many(batch, ordered=False)
                            except BulkWriteError:
                                # A worker restart may replay a partially loaded batch.
                                pass
                            batch.clear()
                if batch:
                    try:
                        await db.broadcast_recipients.insert_many(batch, ordered=False)
                    except BulkWriteError:
                        pass
                await db.broadcast_jobs.update_one(
                    {"_id": job_id},
                    {"$set": {
                        "recipients_loaded": True,
                        "recipient_count": loaded_count,
                        "status": "processing",
                    }},
                )
            # Claim a small batch atomically, then deliver it concurrently.
            # This keeps progress durable while avoiding one-user-at-a-time latency.
            batch_size = 10
            recipients = []
            for _ in range(batch_size):
                claim_time = now()
                recipient = await db.broadcast_recipients.find_one_and_update(
                    _eligible_broadcast_recipient_filter(job_id, claim_time),
                    {
                        "$set": {"status": "sending", "attempted_at": claim_time},
                        "$unset": {"retry_at": ""},
                    },
                    sort=[("user_id", 1)],
                )
                if not recipient:
                    break
                recipients.append(recipient)

            if not recipients:
                # A rate-limited recipient stays pending but must not be reclaimed
                # until Telegram's RetryAfter deadline has passed. Sleep until the
                # earliest deferred recipient instead of spinning MongoDB every 0.1s.
                retry_now = now()
                deferred = await db.broadcast_recipients.find_one(
                    {
                        "job_id": job_id,
                        "status": "pending",
                        "retry_at": {"$gt": retry_now},
                    },
                    sort=[("retry_at", 1)],
                    projection={"retry_at": 1},
                )
                if deferred:
                    await asyncio.sleep(_retry_wait_seconds(deferred["retry_at"], retry_now))
                    continue

                # A job can be observed by multiple workers. Wait for every claimed send
                # to finish and atomically claim report finalization exactly once.
                outstanding = await db.broadcast_recipients.count_documents(
                    {"job_id": job_id, "status": {"$in": ["pending", "sending"]}}
                )
                if outstanding:
                    # Recipient status changes (sent/failed/retry/skipped) wake this
                    # wait through the database change stream. No interval polling.
                    await wake_event.wait()
                    continue
                finalized = await db.broadcast_jobs.update_one(
                    {"_id": job_id, "status": {"$in": ["preparing", "pending", "processing"]}},
                    {"$set": {"status": "reporting", "reporting_at": now()}},
                )
                if not finalized.modified_count:
                    # Another worker already owns report finalization. Its job-state
                    # change is observed by the same change stream.
                    await wake_event.wait()
                    continue
                counts = {}
                for status in ("sent", "failed", "blocked", "unknown", "skipped_banned"):
                    counts[status] = await db.broadcast_recipients.count_documents({"job_id": job_id, "status": status})
                previous_counts = job.get("previous_counts") or {}
                combined_counts = {
                    status: int(previous_counts.get(status, 0)) + int(counts.get(status, 0))
                    for status in ("sent", "failed", "blocked", "unknown", "skipped_banned")
                }
                if previous_counts:
                    combined_counts["failed"] = int(counts.get("failed", 0))
                report = format_broadcast_report(combined_counts)
                retry_markup = retry_failed_keyboard(job_id) if counts.get("failed", 0) else None
                try:
                    if job.get("report_message_id"):
                        await bot.edit_message_text(report, chat_id=job["report_chat_id"], message_id=job["report_message_id"], parse_mode="HTML", reply_markup=retry_markup)
                    else:
                        await bot.send_message(job["report_chat_id"], report, parse_mode="HTML", reply_markup=retry_markup)
                except TelegramAPIError:
                    log.exception("Could not send broadcast report for job %s", job_id)
                await db.broadcast_drafts.delete_one({"_id": job["draft_id"]})
                if counts.get("failed", 0):
                    await db.broadcast_recipients.delete_many({"job_id": job_id, "status": {"$ne": "failed"}})
                    await db.broadcast_jobs.update_one(
                        {"_id": job_id},
                        {"$set": {"status": "retryable", "previous_counts": combined_counts,
                                  "failed_count": counts["failed"], "last_reported_at": now()}},
                    )
                else:
                    await db.broadcast_recipients.delete_many({"job_id": job_id})
                    await db.broadcast_jobs.delete_one({"_id": job_id})
                continue

            await asyncio.gather(
                *(_deliver_broadcast_recipient(bot, db, job, recipient) for recipient in recipients)
            )
    
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
