"""
videohubdbbot - deep-link video/album delivery bot.

Album support:
- A videosdb record may select ONE message ID or MANY message IDs:
    channel_video_msg_id: 501
    channel_video_msg_ids: [501, 502, 503]
    channel_video_msg_ids: "501,502,503"
    channel_video_msg_ids: "501-503"
- When only ONE ID is selected, the bot always checks whether that
  message belongs to a Telegram media group (album):
    1. Saved album map in MongoDB (filled automatically whenever an
       album is posted in a channel where this bot is admin, and
       cached after every successful album check).
    2. Pyrogram/MTProto get_media_group, when API_ID + API_HASH are
       set in .env. This finds albums posted before the bot existed.
  If it is an album, the whole album is sent. If not, the single
  message is sent as before.
"""

import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv

from db import Database, VALID_BUTTON_STYLES

load_dotenv(override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("videohubdbbot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
MONGODB_DB = os.getenv("MONGODB_DB", "mo8022_bachelor2").strip()
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().lstrip("-").isdigit()
}
PORT = int(os.getenv("PORT", "8080"))
# Built-in auto-delete loop interval; 0 disables it (external
# cron only). External /api/cron still works either way.
try:
    AUTO_DELETE_INTERVAL_SECONDS = int(
        os.getenv("AUTO_DELETE_INTERVAL_SECONDS", "60")
    )
except ValueError:
    AUTO_DELETE_INTERVAL_SECONDS = 60
BASE_URL = (
    os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or f"http://localhost:{PORT}"
).rstrip("/")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook").strip() or "/webhook"
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

# Optional, only for album auto-check of OLD albums (posted before this
# bot was admin in the channel). Get them from https://my.telegram.org
API_ID = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in .env")
if not MONGODB_URI:
    raise RuntimeError("MONGODB_URI is missing in .env")
if not ADMIN_PASSWORD:
    logger.warning("ADMIN_PASSWORD is not set - admin panel API is disabled.")
if not CRON_SECRET:
    logger.warning("CRON_SECRET is not set - /api/cron is disabled.")
if not WEBHOOK_SECRET:
    logger.warning(
        "WEBHOOK_SECRET is not set - anyone could POST fake updates. Set it in .env."
    )
if not (API_ID and API_HASH):
    logger.info(
        "API_ID/API_HASH not set - album check uses the saved album map only. "
        "New albums posted while the bot is channel admin are saved automatically."
    )

db = Database(MONGODB_URI, MONGODB_DB)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)


# ---------- Message ID selection (one ID or many IDs) ----------

def parse_message_ids(raw: Any) -> List[int]:
    """Accept one ID or many IDs, in any common format.

    501                      -> [501]
    [501, 502, 503]          -> [501, 502, 503]
    "501,502,503"            -> [501, 502, 503]
    "501 502 503"            -> [501, 502, 503]
    "501-503"                -> [501, 502, 503]
    "[501, 502]"             -> [501, 502]
    Result is deduplicated and sorted (copyMessages needs increasing IDs).
    """
    ids: List[int] = []
    if raw is None:
        return ids
    if isinstance(raw, bool):
        return ids
    if isinstance(raw, (int, float)):
        ids = [int(raw)]
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            ids.extend(parse_message_ids(item))
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ids
        if text.startswith("["):
            try:
                return parse_message_ids(json.loads(text))
            except Exception:
                pass
        for part in re.split(r"[,\s;]+", text):
            part = part.strip()
            if not part:
                continue
            range_match = re.fullmatch(r"(\d+)\s*[-:]\s*(\d+)", part)
            if range_match:
                start, end = int(range_match.group(1)), int(range_match.group(2))
                if end < start:
                    start, end = end, start
                if end - start > 99:
                    end = start + 99
                ids.extend(range(start, end + 1))
            elif part.isdigit():
                ids.append(int(part))
    return sorted({i for i in ids if i > 0})[:100]


def record_message_ids(video: Dict[str, Any]) -> List[int]:
    """Selected message IDs from a videosdb record (many-ID fields first)."""
    for field in (
        "channel_video_msg_ids",
        "channel_msg_ids",
        "message_ids",
        "msg_ids",
    ):
        ids = parse_message_ids(video.get(field))
        if ids:
            return ids
    for field in ("channel_video_msg_id", "channel_msg_id", "message_id", "msg_id"):
        ids = parse_message_ids(video.get(field))
        if ids:
            return ids
    return []


# ---------- Album auto-check (one ID -> full album?) ----------

_pyrogram_client = None
_pyrogram_lock = asyncio.Lock()


async def _get_pyrogram_client():
    """Lazy MTProto client (bot session), only if API_ID/API_HASH are set."""
    global _pyrogram_client
    if not (API_ID and API_HASH):
        return None
    if _pyrogram_client is not None:
        return _pyrogram_client
    async with _pyrogram_lock:
        if _pyrogram_client is not None:
            return _pyrogram_client
        try:
            from pyrogram import Client

            client = Client(
                name="videohubdbbot_album_check",
                api_id=int(API_ID),
                api_hash=API_HASH,
                bot_token=BOT_TOKEN,
                in_memory=True,
            )
            await client.start()
            _pyrogram_client = client
            logger.info("Pyrogram album check ready.")
            return client
        except Exception as e:
            logger.warning("Pyrogram album check unavailable: %s", e)
            return None


async def discover_album_ids(channel_id: Any, message_id: int) -> Optional[List[int]]:
    """Ask Telegram (MTProto) whether this message is part of an album.

    Returns the full album ID list, or None if it is not an album /
    the check is not available.
    """
    client = await _get_pyrogram_client()
    if client is None:
        return None
    try:
        messages = await client.get_media_group(channel_id, int(message_id))
    except ValueError:
        return None  # message does not belong to a media group
    except Exception as e:
        logger.warning(
            "Album check failed for chat=%s msg=%s: %s", channel_id, message_id, e
        )
        return None
    ids = sorted({int(m.id) for m in messages if getattr(m, "id", None)})
    if len(ids) < 2:
        return None
    media_group_id = None
    for m in messages:
        if getattr(m, "media_group_id", None):
            media_group_id = str(m.media_group_id)
            break
    try:
        await db.save_album(channel_id, ids, media_group_id)
    except Exception as e:
        logger.warning("Could not cache album %s: %s", ids, e)
    return ids


async def resolve_message_ids(
    channel_id: Any, selected_ids: List[int], album_auto_check: bool = True
) -> Tuple[List[int], bool]:
    """One selected ID -> always check album. Many IDs -> use as selected.

    Returns (message_ids_to_send, is_album).
    """
    if len(selected_ids) != 1:
        return selected_ids, len(selected_ids) > 1
    if not album_auto_check:
        return selected_ids, False
    single = selected_ids[0]
    # 1) Saved album map (fast, no extra API call)
    try:
        known = await db.get_album_message_ids(channel_id, single)
    except Exception as e:
        logger.warning("Album map lookup failed: %s", e)
        known = None
    if known:
        return known, True
    # 2) MTProto check (finds old albums), result is cached in the map
    found = await discover_album_ids(channel_id, single)
    if found:
        return found, True
    return selected_ids, False


# ---------- Album collector (new albums save themselves) ----------
# When an album is posted in a channel where this bot is admin, Telegram
# sends one channel_post update per album item, each with media_group_id.
# Collect them for a few seconds, then save the full ID list. After that,
# giving any one ID from that album sends the whole album - no API_ID needed.

_album_buffer: Dict[Tuple[int, str], set] = {}
_album_flush_tasks: Dict[Tuple[int, str], asyncio.Task] = {}


async def _flush_album(key: Tuple[int, str]) -> None:
    try:
        await asyncio.sleep(3)
        ids = sorted(_album_buffer.pop(key, set()))
        _album_flush_tasks.pop(key, None)
        if len(ids) > 1:
            channel_id, media_group_id = key
            merged = await db.save_album(channel_id, ids, media_group_id)
            logger.info(
                "Saved album chat=%s ids=%s", channel_id, merged
            )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Album save failed for %s: %s", key, e)


@router.channel_post(F.media_group_id)
async def collect_album_post(message: Message) -> None:
    if not message.media_group_id:
        return
    key = (message.chat.id, str(message.media_group_id))
    _album_buffer.setdefault(key, set()).add(message.message_id)
    old_task = _album_flush_tasks.get(key)
    if old_task and not old_task.done():
        old_task.cancel()
    _album_flush_tasks[key] = asyncio.create_task(_flush_album(key))


# ---------- Helper functions ----------

def make_button(
    text: str,
    url: Optional[str] = None,
    callback_data: Optional[str] = None,
    style: Optional[str] = None,
) -> InlineKeyboardButton:
    kwargs: Dict[str, Any] = {"text": text}
    if url:
        kwargs["url"] = url
    elif callback_data:
        kwargs["callback_data"] = callback_data
    clean_style = (style or "").strip().lower()
    if clean_style in VALID_BUTTON_STYLES:
        try:
            return InlineKeyboardButton(**kwargs, style=clean_style)
        except Exception:
            logger.warning(
                "Installed aiogram does not support button `style`; update to >=3.25.0."
            )
    return InlineKeyboardButton(**kwargs)


def build_inline_keyboard(
    buttons_config: List[Dict[str, Any]],
) -> Optional[InlineKeyboardMarkup]:
    if not buttons_config or not isinstance(buttons_config, list):
        return None
    rows_map: Dict[int, List[InlineKeyboardButton]] = {}
    for idx, btn in enumerate(buttons_config):
        if not isinstance(btn, dict):
            continue
        text = str(btn.get("text", "")).strip()
        url = str(btn.get("url", "")).strip()
        style = str(btn.get("style", "")).strip().lower()
        if not text or not url:
            continue
        try:
            row_idx = int(btn.get("row", idx))
        except Exception:
            row_idx = idx
        rows_map.setdefault(row_idx, []).append(
            make_button(text=text, url=url, style=style)
        )
    if not rows_map:
        return None
    keyboard = [rows_map[k] for k in sorted(rows_map.keys())]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def build_task_keyboard(
    tasks: List[Dict[str, Any]],
    unique_id: str,
    verify_style: str = "success",
) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for t in tasks:
        label = t.get("name") or "Join Task"
        url = t.get("url") or ""
        style = t.get("button_style") or ""
        if url:
            rows.append([make_button(text=f"📢 {label}", url=url, style=style)])
    rows.append(
        [make_button(text="✅ Verify", callback_data=f"verify:{unique_id}", style=verify_style)]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def normalize_chat_id(raw: Any) -> Any:
    s = str(raw).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


async def check_incomplete_tasks(user_id: int) -> List[Dict[str, Any]]:
    tasks = await db.get_active_tasks()
    missing: List[Dict[str, Any]] = []
    valid_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
        ChatMemberStatus.RESTRICTED,
    }
    for task in tasks:
        if task.get("type", "channel") == "custom":
            continue
        chat_id_raw = task.get("chat_id", "")
        if not chat_id_raw:
            continue
        chat_id = normalize_chat_id(chat_id_raw)
        try:
            member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            is_member = member.status in valid_statuses
            if member.status == ChatMemberStatus.RESTRICTED:
                is_member = bool(getattr(member, "is_member", False))
            if not is_member:
                missing.append(task)
        except Exception as e:
            logger.warning(
                "get_chat_member failed for task %s (%s): %s", task.get("id"), chat_id, e
            )
            missing.append(task)
    return missing


async def _deliver_video_locked(
    user_id: int, chat_id: int, unique_id: str
) -> Tuple[bool, str]:
    """Send the selected message(s). One ID is album-checked first.

    Called only through deliver_video(), which holds the per
    user+media lock so double taps cannot send duplicates.
    """
    video = await db.get_video_by_unique_id(unique_id)
    if not video:
        return False, "Video not found or expired link."

    channel_id_raw = video.get("channel_id")
    if channel_id_raw is None:
        return False, "This video record is missing channel ID."
    channel_id = normalize_chat_id(channel_id_raw)

    selected_ids = record_message_ids(video)
    if not selected_ids:
        return False, "This video record is missing message ID."

    custom_text = str(video.get("title_custom") or video.get("title") or "").strip()
    settings = await db.get_settings()
    send_mode = settings.get("send_mode", "copy")
    protect_content = bool(settings.get("protect_content", False))
    album_auto_check = bool(settings.get("album_auto_check", True))

    # One ID selected -> always check: album or single?
    message_ids, is_album = await resolve_message_ids(
        channel_id, selected_ids, album_auto_check=album_auto_check
    )

    # Rate limit: same media is not sent to the same user again
    # until the previous copy is auto-deleted from their chat.
    # A videochat row exists for exactly that window, so a pending
    # row (same unique_id, or same source channel message via a
    # different unique_id) blocks the resend.
    pending = await db.get_pending_videochat(
        user_id,
        unique_id,
        source_channel_id=channel_id,
        source_message_ids=selected_ids,
    )
    if pending:
        delay_minutes = int(settings.get("auto_delete_minutes", 30))
        sent_at = _doc_time(pending)
        if sent_at:
            delete_at = sent_at + timedelta(minutes=delay_minutes)
            remaining = (
                delete_at - datetime.now(timezone.utc)
            ).total_seconds()
        else:
            remaining = delay_minutes * 60
        if remaining > 60:
            wait_text = f"about {int(remaining // 60) + 1} minutes"
        elif remaining > 0:
            wait_text = "about 1 minute"
        else:
            wait_text = "a moment (deleting now)"
        return False, (
            "⏳ <b>This video is already in your chat above.</b>\n"
            "The same video will not be sent again until it is "
            f"auto-deleted (wait {wait_text}).\n"
            "Please watch it from above, then open the link again "
            "after it is deleted."
        )

    try:
        sent_ids: List[int] = []
        if len(message_ids) == 1:
            # Single message (checked: not an album, or album check off)
            caption = html.escape(custom_text)[:1024] if custom_text else None
            if send_mode == "forward":
                sent = await bot.forward_message(
                    chat_id=chat_id,
                    from_chat_id=channel_id,
                    message_id=message_ids[0],
                    protect_content=protect_content,
                )
                sent_ids.append(sent.message_id)
                if custom_text:
                    title_msg = await bot.send_message(
                        chat_id=chat_id,
                        text=html.escape(custom_text),
                        protect_content=protect_content,
                    )
                    sent_ids.append(title_msg.message_id)
            else:
                copied = await bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=channel_id,
                    message_id=message_ids[0],
                    caption=caption,
                    parse_mode=ParseMode.HTML if caption else None,
                    protect_content=protect_content,
                )
                sent_ids.append(copied.message_id)
        else:
            # Album / many selected IDs: send together, grouping is kept.
            if send_mode == "forward":
                sent_list = await bot.forward_messages(
                    chat_id=chat_id,
                    from_chat_id=channel_id,
                    message_ids=message_ids,
                    protect_content=protect_content,
                )
            else:
                sent_list = await bot.copy_messages(
                    chat_id=chat_id,
                    from_chat_id=channel_id,
                    message_ids=message_ids,
                    protect_content=protect_content,
                    remove_caption=bool(custom_text),
                )
            sent_ids.extend(m.message_id for m in sent_list)
            if custom_text:
                title_msg = await bot.send_message(
                    chat_id=chat_id,
                    text=html.escape(custom_text),
                    protect_content=protect_content,
                )
                sent_ids.append(title_msg.message_id)

        if not sent_ids:
            return False, "Could not send: message(s) not found in the channel."

        # Track every sent message so auto-delete removes the full
        # album, and so the same media is rate-limited for this user
        # until those messages are deleted from the chat.
        for sent_id in sent_ids:
            await db.add_videochat(
                user_id=user_id,
                chat_id=chat_id,
                message_id=sent_id,
                unique_id=unique_id,
                source_channel_id=channel_id,
                source_message_ids=message_ids,
            )
        kind = "Album" if is_album else "Video"
        return True, f"{kind} sent successfully ({len(sent_ids)} message(s))."
    except TelegramForbiddenError:
        await db.set_user_blocked(user_id, True)
        return False, "Bot is blocked by the user."
    except TelegramBadRequest as e:
        logger.error("Failed to deliver %s ids=%s: %s", unique_id, message_ids, e)
        return False, f"Could not send video: {e}"
    except Exception as e:
        logger.exception("Unexpected error delivering %s", unique_id)
        return False, f"Unexpected error: {e}"


# One lock per (user, media): a double tap, a repeated link open, or
# two Verify clicks at the same moment queue up instead of both
# passing the pending check and sending the same media twice. The
# second one then sees the pending videochat row and is rate-limited.
_delivery_locks: Dict[Tuple[int, str], asyncio.Lock] = {}
_delivery_lock_refs: Dict[Tuple[int, str], int] = {}


async def deliver_video(
    user_id: int, chat_id: int, unique_id: str
) -> Tuple[bool, str]:
    key = (int(user_id), str(unique_id))
    lock = _delivery_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _delivery_locks[key] = lock
    _delivery_lock_refs[key] = _delivery_lock_refs.get(key, 0) + 1
    try:
        async with lock:
            return await _deliver_video_locked(user_id, chat_id, unique_id)
    finally:
        _delivery_lock_refs[key] -= 1
        if _delivery_lock_refs[key] <= 0:
            _delivery_lock_refs.pop(key, None)
            _delivery_locks.pop(key, None)


async def notify_admins_new_user(
    uid: int, username: str, full_name: str, start_arg: str = ""
) -> None:
    if not ADMIN_IDS:
        return
    try:
        total_users = await db.users.count_documents({})
    except Exception:
        total_users = 0
    safe_name = html.escape(full_name or "Unknown")
    uname_line = f"@{html.escape(username)}" if username else "<i>None</i>"
    src_line = f"<code>{html.escape(start_arg)}</code>" if start_arg else "Normal /start"
    text = (
        "<b>New User Joined</b>\n\n"
        f"<b>Name:</b> <a href=\"tg://user?id={uid}\">{safe_name}</a>\n"
        f"<b>Username:</b> {uname_line}\n"
        f"<b>UID:</b> <code>{uid}</code>\n"
        f"<b>Start:</b> {src_line}\n"
        f"<b>Total Users:</b> {total_users}"
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                chat_id=admin_id, text=text, disable_web_page_preview=True
            )
        except Exception as e:
            logger.warning("Failed to notify admin %s: %s", admin_id, e)


# ---------- Telegram handlers ----------

@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    await message.answer(
        f"<b>Admin Panel</b>\n{BASE_URL}/admin\n\n"
        "Broadcast: send /broadcast, then send or forward any message.",
        disable_web_page_preview=True,
    )


# ---------- Admin broadcast ----------
# Admin only, private chat only. Three ways to use it:
#   /broadcast            -> then send/forward anything (text, photo,
#                            video, audio, file, album, channel post)
#   /broadcast your text  -> sends that text
#   reply to a message with /broadcast -> sends that message
# The message is copied to every user in the DB (buttons kept).
# Anyone who blocked the bot (or deleted their account) is deleted
# from the DB. /cancel stops waiting, or stops a running broadcast.

_broadcast_waiting: Dict[int, Dict[str, Any]] = {}
_broadcast_running = False
_broadcast_cancel = False

_UNREACHABLE_PHRASES = (
    "bot was blocked",
    "blocked by the user",
    "user is deactivated",
    "chat not found",
    "can't initiate conversation",
    "cannot initiate conversation",
    "peer_id_invalid",
    "user_id_invalid",
)


def _is_private(message: Message) -> bool:
    chat_type = getattr(message.chat.type, "value", message.chat.type)
    return str(chat_type) == "private"


def _is_admin(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in ADMIN_IDS)


def _is_unreachable(error: Exception) -> bool:
    text = str(error).lower()
    return any(phrase in text for phrase in _UNREACHABLE_PHRASES)


async def _send_broadcast_one(uid: int, source: Dict[str, Any]) -> None:
    if source["kind"] == "text":
        try:
            await bot.send_message(chat_id=uid, text=source["text"])
        except TelegramBadRequest as e:
            # Admin text with a stray "<" etc: resend as plain text
            # instead of failing for every user.
            if "parse" in str(e).lower() or "entit" in str(e).lower():
                await bot.send_message(
                    chat_id=uid, text=source["text"], parse_mode=None
                )
            else:
                raise
        return
    message_ids = source["message_ids"]
    if len(message_ids) == 1:
        await bot.copy_message(
            chat_id=uid,
            from_chat_id=source["from_chat_id"],
            message_id=message_ids[0],
            reply_markup=source.get("reply_markup"),
        )
    else:
        await bot.copy_messages(
            chat_id=uid,
            from_chat_id=source["from_chat_id"],
            message_ids=message_ids,
        )


async def _edit_broadcast_status(
    chat_id: int, message_id: int, text: str
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text
        )
    except Exception:
        pass  # status edit is cosmetic; never break the broadcast


async def _run_broadcast(
    admin_id: int,
    status_chat_id: int,
    status_message_id: int,
    source: Dict[str, Any],
) -> None:
    global _broadcast_running, _broadcast_cancel
    sent = deleted = failed = done = 0
    total = 0
    stopped = False
    try:
        user_ids = await db.list_all_user_ids()
        total = len(user_ids)
        if total == 0:
            await _edit_broadcast_status(
                status_chat_id,
                status_message_id,
                "📢 Broadcast: no users in DB.",
            )
            return
        # Stay under Telegram's bulk limit (~30 msg/sec).
        per_user_delay = 0.05
        if source["kind"] == "copy" and len(source["message_ids"]) > 1:
            per_user_delay = max(0.05, 0.04 * len(source["message_ids"]))
        last_edit = time.monotonic()
        for uid in user_ids:
            if _broadcast_cancel:
                stopped = True
                break
            retries = 0
            while True:
                try:
                    await _send_broadcast_one(uid, source)
                    sent += 1
                    break
                except TelegramRetryAfter as e:
                    retries += 1
                    if retries > 3:
                        failed += 1
                        break
                    await asyncio.sleep(float(e.retry_after) + 1)
                except (TelegramForbiddenError, TelegramBadRequest) as e:
                    if _is_unreachable(e):
                        # Blocked the bot / account gone: delete from DB.
                        try:
                            await db.delete_user(uid)
                            deleted += 1
                            logger.info(
                                "Broadcast: deleted unreachable user %s (%s)",
                                uid,
                                e,
                            )
                        except Exception:
                            logger.exception(
                                "Broadcast: could not delete user %s", uid
                            )
                            failed += 1
                    else:
                        failed += 1
                        logger.warning(
                            "Broadcast to %s failed: %s", uid, e
                        )
                    break
                except Exception as e:
                    failed += 1
                    logger.warning("Broadcast to %s failed: %s", uid, e)
                    break
            done += 1
            if done % 20 == 0 or time.monotonic() - last_edit >= 4:
                last_edit = time.monotonic()
                await _edit_broadcast_status(
                    status_chat_id,
                    status_message_id,
                    f"📢 Broadcasting... {done}/{total}\n"
                    f"✅ Sent: {sent}\n"
                    f"🗑 Deleted (blocked): {deleted}\n"
                    f"❌ Failed: {failed}",
                )
            await asyncio.sleep(per_user_delay)
        title = "⏹ Broadcast stopped" if stopped else "✅ Broadcast done"
        await _edit_broadcast_status(
            status_chat_id,
            status_message_id,
            f"{title}\n"
            f"👥 Total users: {total}\n"
            f"✅ Sent: {sent}\n"
            f"🗑 Deleted (blocked/deactivated): {deleted}\n"
            f"❌ Failed: {failed}",
        )
    except Exception as e:
        logger.exception("Broadcast crashed")
        await _edit_broadcast_status(
            status_chat_id,
            status_message_id,
            f"❌ Broadcast error: {e}\n"
            f"Sent: {sent}, Deleted: {deleted}, Failed: {failed}",
        )
    finally:
        _broadcast_running = False
        _broadcast_cancel = False


async def _begin_broadcast(admin_id: int, source: Dict[str, Any]) -> bool:
    """Start one broadcast in the background. False if one is running."""
    global _broadcast_running, _broadcast_cancel
    if _broadcast_running:
        await bot.send_message(
            chat_id=admin_id,
            text="📢 A broadcast is already running. "
            "Send /cancel to stop it, then try again.",
        )
        return False
    _broadcast_running = True
    _broadcast_cancel = False
    try:
        status = await bot.send_message(
            chat_id=admin_id, text="📢 Broadcast started..."
        )
    except Exception:
        _broadcast_running = False
        raise
    asyncio.create_task(
        _run_broadcast(admin_id, status.chat.id, status.message_id, source)
    )
    return True


def _copy_source(message: Message) -> Dict[str, Any]:
    return {
        "kind": "copy",
        "from_chat_id": message.chat.id,
        "message_ids": [message.message_id],
        "reply_markup": message.reply_markup,
    }


@router.message(Command("broadcast", "brodcast"))
async def cmd_broadcast(message: Message, command: CommandObject) -> None:
    if not _is_admin(message):
        return
    if not _is_private(message):
        await message.answer("Use /broadcast in private chat with the bot.")
        return
    admin_id = message.from_user.id
    if _broadcast_running:
        await message.answer(
            "📢 A broadcast is already running. "
            "Send /cancel to stop it, then try again."
        )
        return
    _broadcast_waiting.pop(admin_id, None)
    if message.reply_to_message:
        await _begin_broadcast(admin_id, _copy_source(message.reply_to_message))
        return
    text = (command.args or "").strip()
    if text:
        await _begin_broadcast(admin_id, {"kind": "text", "text": text})
        return
    _broadcast_waiting[admin_id] = {
        "mode": "waiting",
        "expires": time.monotonic() + 300,
    }
    await message.answer(
        "📢 <b>Broadcast mode ON</b>\n\n"
        "Now send or forward anything: text, photo, video, audio, "
        "file, album, or a channel post.\n"
        "It will be sent to <b>all users</b>. Users who blocked "
        "the bot will be deleted from DB.\n\n"
        "Album takes ~3 seconds to start (collecting all items).\n"
        "Send /cancel to stop."
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    global _broadcast_cancel
    if not _is_admin(message) or not _is_private(message):
        return
    admin_id = message.from_user.id
    state = _broadcast_waiting.pop(admin_id, None)
    if state:
        task = state.get("task")
        if task and not task.done():
            task.cancel()
        await message.answer("Broadcast cancelled.")
    elif _broadcast_running:
        _broadcast_cancel = True
        await message.answer("⏹ Stopping broadcast...")
    else:
        await message.answer("Nothing to cancel.")


def _broadcast_input_filter(message: Message) -> bool:
    if not _is_admin(message) or not _is_private(message):
        return False
    if message.text and message.text.startswith("/"):
        return False  # commands are handled by their own handlers
    state = _broadcast_waiting.get(message.from_user.id)
    if not state:
        return False
    if state.get("mode") == "waiting" and time.monotonic() > state.get(
        "expires", 0
    ):
        _broadcast_waiting.pop(message.from_user.id, None)
        return False
    return True


async def _flush_broadcast_album(admin_id: int, group_id: str) -> None:
    # Album items arrive as separate messages; wait until they stop
    # coming, then broadcast the whole album together.
    await asyncio.sleep(3)
    state = _broadcast_waiting.get(admin_id)
    if not state or state.get("mode") != "album":
        return
    if state.get("group") != group_id:
        return
    _broadcast_waiting.pop(admin_id, None)
    messages = sorted(state["messages"], key=lambda m: m.message_id)
    await _begin_broadcast(
        admin_id,
        {
            "kind": "copy",
            "from_chat_id": messages[0].chat.id,
            "message_ids": [m.message_id for m in messages],
            "reply_markup": None,
        },
    )


@router.message(_broadcast_input_filter)
async def broadcast_input(message: Message) -> None:
    admin_id = message.from_user.id
    state = _broadcast_waiting.get(admin_id)
    if not state:
        return
    if state.get("mode") == "album":
        if message.media_group_id != state.get("group"):
            await message.answer("📦 Album collecting, wait a moment...")
            return
        state["messages"].append(message)
    elif message.media_group_id:
        state = {
            "mode": "album",
            "group": message.media_group_id,
            "messages": [message],
        }
        _broadcast_waiting[admin_id] = state
    else:
        _broadcast_waiting.pop(admin_id, None)
        await _begin_broadcast(admin_id, _copy_source(message))
        return
    # (Re)start the album collecting timer.
    old_task = state.get("task")
    if old_task and not old_task.done():
        old_task.cancel()
    state["task"] = asyncio.create_task(
        _flush_broadcast_album(admin_id, state["group"])
    )


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    if not message.from_user:
        return
    uid = message.from_user.id
    chat_id = message.chat.id
    uname = message.from_user.username or ""
    fname = message.from_user.full_name or ""

    user_doc, is_new = await db.upsert_user(uid, username=uname, full_name=fname)
    if user_doc.get("is_blocked"):
        return

    settings = await db.get_settings()
    unique_id = (command.args or "").strip()

    if is_new and settings.get("notify_admin_new_user", True):
        asyncio.create_task(notify_admins_new_user(uid, uname, fname, unique_id))

    if not unique_id:
        kb = build_inline_keyboard(settings.get("start_buttons", []))
        await message.answer(
            settings.get("start_msg", "Welcome!"),
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return

    active_tasks = await db.get_active_tasks()
    if active_tasks:
        missing = await check_incomplete_tasks(uid)
        if missing:
            kb = build_task_keyboard(
                active_tasks,
                unique_id,
                verify_style=settings.get("verify_button_style", "success"),
            )
            await message.answer(
                "<b>Please join all channels/groups below and click Verify to get your video.</b>",
                reply_markup=kb,
            )
            return

    ok, info = await deliver_video(uid, chat_id, unique_id)
    if not ok:
        await message.answer(info)


@router.callback_query(F.data.startswith("verify:"))
async def cb_verify(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    uid = callback.from_user.id
    chat_id = callback.message.chat.id

    await db.upsert_user(
        uid,
        username=callback.from_user.username or "",
        full_name=callback.from_user.full_name or "",
    )
    if await db.is_user_blocked(uid):
        await callback.answer("You are blocked from using this bot.", show_alert=True)
        return

    unique_id = (callback.data or "").split("verify:", 1)[1].strip()
    missing = await check_incomplete_tasks(uid)
    if missing:
        names = ", ".join(t.get("name", "Task") for t in missing[:3])
        await callback.answer(f"Please join first: {names}", show_alert=True)
        return

    await callback.answer("Verified! Sending your video...")
    try:
        await callback.message.delete()
    except Exception:
        pass

    ok, info = await deliver_video(uid, chat_id, unique_id)
    if not ok:
        await bot.send_message(chat_id=chat_id, text=info)


# ---------- Auto-delete cron ----------
# How deletion really works, and what each result means:
# - deleted: media removed from the user chat. Batch delete also
#   counts messages the user had already deleted themselves, because
#   Telegram silently skips missing ones in deleteMessages - either
#   way the media is gone from the chat, which is the goal.
# - already_gone: Telegram said "message to delete not found"
#   (user deleted it / cleared the chat first). Goal achieved.
# - blocked: user blocked the bot or deleted their account. Telegram
#   will not let the bot delete anything in that chat, ever. The
#   user is removed from the DB (same rule as broadcast).
# - cannot_delete_too_old: Telegram only lets a bot delete messages
#   sent less than 48 hours ago. Older media can never be deleted
#   by the bot, so the queue row is dropped instead of retrying.
# - retry_scheduled: temporary failure (network, Telegram server,
#   flood limit). The row STAYS in videochat with a backoff time
#   and is retried on later runs. It is only dropped after 6 tries
#   or when the 48-hour limit is about to pass (gave_up).
#
# For many users: rows are grouped by chat and deleted with
# deleteMessages (up to 100 messages per API call), chats run in
# parallel (8 at a time), and each run drains batches of 1000 rows
# for up to ~25 seconds. A built-in loop runs this every
# AUTO_DELETE_INTERVAL_SECONDS (default 60), so deletion does not
# depend on an external cron; /api/cron still works as a backup /
# wake-up ping, and overlapping runs are skipped, never doubled.

_cleanup_lock = asyncio.Lock()
_cleanup_task: Optional[asyncio.Task] = None

_DELETE_BACKOFF_MINUTES = (1, 5, 15, 30, 60, 120)
_DELETE_MAX_ATTEMPTS = 6
_DELETE_AGE_LIMIT = timedelta(hours=48)


def _doc_time(doc: Dict[str, Any]) -> Optional[datetime]:
    ts = doc.get("timestamp")
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _classify_delete_error(error: Exception) -> str:
    text = str(error).lower()
    if "message to delete not found" in text or "message not found" in text:
        return "already_gone"
    if "can't be deleted" in text or "cannot be deleted" in text:
        return "cannot_delete"
    if isinstance(error, TelegramForbiddenError) or _is_unreachable(error):
        return "blocked"
    if "bot was kicked" in text or "bot is not a member" in text:
        return "blocked"
    return "retry"


async def _schedule_delete_retry(
    doc: Dict[str, Any],
    counters: Dict[str, int],
    error: Exception,
    now: datetime,
) -> bool:
    """Keep the row for a later retry. True = drop the row instead."""
    attempts = int(doc.get("attempts") or 0) + 1
    backoff = _DELETE_BACKOFF_MINUTES[
        min(attempts - 1, len(_DELETE_BACKOFF_MINUTES) - 1)
    ]
    next_retry = now + timedelta(minutes=backoff)
    sent_at = _doc_time(doc)
    if attempts >= _DELETE_MAX_ATTEMPTS or (
        sent_at and next_retry >= sent_at + _DELETE_AGE_LIMIT
    ):
        counters["gave_up"] += 1
        logger.warning(
            "Auto-delete gave up chat=%s msg=%s after %s tries: %s",
            doc.get("chat_id"),
            doc.get("message_id"),
            attempts,
            error,
        )
        return True
    await db.mark_videochat_retry(doc["_id"], attempts, next_retry, str(error))
    counters["retry_scheduled"] += 1
    return False


async def _process_delete_chat(
    chat_id: int,
    docs: List[Dict[str, Any]],
    counters: Dict[str, int],
    notify_chats: Dict[int, int],
    blocked_chats: set,
    now: datetime,
) -> None:
    drop_ids: List[Any] = []
    pending: List[Dict[str, Any]] = []
    for doc in docs:
        try:
            msg_id = int(doc.get("message_id"))
        except (TypeError, ValueError):
            msg_id = 0
        if msg_id <= 0:
            counters["invalid_records"] += 1
            drop_ids.append(doc["_id"])
            continue
        sent_at = _doc_time(doc)
        if sent_at and now - sent_at >= _DELETE_AGE_LIMIT:
            counters["cannot_delete_too_old"] += 1
            drop_ids.append(doc["_id"])
            continue
        doc["_msg_id"] = msg_id
        pending.append(doc)

    chat_blocked = False
    removed_users: set = set()

    async def handle_blocked(doc: Dict[str, Any]) -> None:
        nonlocal chat_blocked
        chat_blocked = True
        blocked_chats.add(chat_id)
        counters["blocked_messages"] += 1
        drop_ids.append(doc["_id"])
        uid = doc.get("user_id")
        if uid and int(uid) not in removed_users:
            removed_users.add(int(uid))
            try:
                if await db.delete_user(int(uid)):
                    counters["blocked_users_removed"] += 1
            except Exception:
                logger.exception("Could not remove blocked user %s", uid)

    for start in range(0, len(pending), 100):
        chunk = pending[start : start + 100]
        if chat_blocked:
            for doc in chunk:
                counters["blocked_messages"] += 1
                drop_ids.append(doc["_id"])
            continue
        # Fast path: one API call deletes up to 100 messages.
        batch_error: Optional[Exception] = None
        for attempt in range(2):
            try:
                await bot.delete_messages(
                    chat_id=chat_id,
                    message_ids=[d["_msg_id"] for d in chunk],
                )
                batch_error = None
                break
            except TelegramRetryAfter as e:
                if attempt == 0 and e.retry_after <= 10:
                    await asyncio.sleep(float(e.retry_after) + 1)
                    continue
                batch_error = e
                break
            except Exception as e:
                batch_error = e
                break
        if batch_error is None:
            counters["deleted"] += len(chunk)
            for doc in chunk:
                drop_ids.append(doc["_id"])
                if doc.get("user_id"):
                    notify_chats[int(doc["user_id"])] = chat_id
            continue
        if isinstance(batch_error, TelegramRetryAfter):
            # Flood limit: keep every row, retry after the wait.
            for doc in chunk:
                if await _schedule_delete_retry(
                    doc, counters, batch_error, now
                ):
                    drop_ids.append(doc["_id"])
            continue
        # Slow path: delete one by one so each failure is classified
        # exactly (already gone / blocked / too old / retry).
        for doc in chunk:
            if chat_blocked:
                counters["blocked_messages"] += 1
                drop_ids.append(doc["_id"])
                continue
            error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    await bot.delete_message(
                        chat_id=chat_id, message_id=doc["_msg_id"]
                    )
                    error = None
                    break
                except TelegramRetryAfter as e:
                    if attempt == 0 and e.retry_after <= 10:
                        await asyncio.sleep(float(e.retry_after) + 1)
                        continue
                    error = e
                    break
                except Exception as e:
                    error = e
                    break
            if error is None:
                counters["deleted"] += 1
                drop_ids.append(doc["_id"])
                if doc.get("user_id"):
                    notify_chats[int(doc["user_id"])] = chat_id
                continue
            kind = _classify_delete_error(error)
            if kind == "already_gone":
                counters["already_gone"] += 1
                drop_ids.append(doc["_id"])
            elif kind == "cannot_delete":
                counters["cannot_delete_too_old"] += 1
                drop_ids.append(doc["_id"])
            elif kind == "blocked":
                await handle_blocked(doc)
            elif await _schedule_delete_retry(doc, counters, error, now):
                drop_ids.append(doc["_id"])

    if drop_ids:
        await db.delete_videochat_by_ids(drop_ids)


async def run_cleanup_cron() -> Dict[str, Any]:
    if _cleanup_lock.locked():
        return {
            "ok": True,
            "already_running": True,
            "checked": 0,
            "deleted": 0,
            "failed_or_missing": 0,
            "notifications_sent": 0,
            "ran_at": datetime.now(timezone.utc).isoformat(),
        }
    async with _cleanup_lock:
        settings = await db.get_settings()
        delay_minutes = int(settings.get("auto_delete_minutes", 30))
        cooldown_minutes = int(
            settings.get("delete_alert_cooldown_minutes", 60)
        )
        delete_msg = settings.get("delete_msg", "Your video has been deleted.")
        delete_kb = build_inline_keyboard(settings.get("delete_buttons", []))

        counters = {
            "deleted": 0,
            "already_gone": 0,
            "blocked_messages": 0,
            "blocked_users_removed": 0,
            "cannot_delete_too_old": 0,
            "retry_scheduled": 0,
            "gave_up": 0,
            "invalid_records": 0,
        }
        notify_chats: Dict[int, int] = {}
        blocked_chats: set = set()
        checked = 0
        started = time.monotonic()

        # Drain the backlog in batches; the next run (built-in loop
        # every minute, or external cron) continues where this stops.
        while time.monotonic() - started < 25:
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(minutes=delay_minutes)
            expired_docs = await db.get_expired_videochat(
                cutoff, limit=1000, now=now
            )
            if not expired_docs:
                break
            checked += len(expired_docs)
            by_chat: Dict[int, List[Dict[str, Any]]] = {}
            invalid_ids: List[Any] = []
            for doc in expired_docs:
                try:
                    chat_id = int(doc.get("chat_id"))
                except (TypeError, ValueError):
                    chat_id = 0
                if chat_id == 0:
                    counters["invalid_records"] += 1
                    invalid_ids.append(doc["_id"])
                else:
                    by_chat.setdefault(chat_id, []).append(doc)
            if invalid_ids:
                await db.delete_videochat_by_ids(invalid_ids)

            semaphore = asyncio.Semaphore(8)

            async def process(chat_id: int, docs: List[Dict[str, Any]]) -> None:
                async with semaphore:
                    await _process_delete_chat(
                        chat_id, docs, counters, notify_chats,
                        blocked_chats, now,
                    )

            results = await asyncio.gather(
                *(process(cid, docs) for cid, docs in by_chat.items()),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.exception(
                        "Auto-delete chat processing failed: %s", result
                    )
            if len(expired_docs) < 1000:
                break

        # Notify only users whose media was actually deleted in this
        # run (not failed/blocked ones), at most once per cooldown.
        notified_count = 0
        if delete_msg and notify_chats:
            notify_semaphore = asyncio.Semaphore(8)

            async def notify(uid: int, chat_id: int) -> None:
                nonlocal notified_count
                if chat_id in blocked_chats:
                    return
                async with notify_semaphore:
                    try:
                        if not await db.can_send_delete_alert(
                            uid, cooldown_minutes
                        ):
                            return
                        await bot.send_message(
                            chat_id=chat_id,
                            text=delete_msg,
                            reply_markup=delete_kb,
                            disable_web_page_preview=True,
                        )
                        await db.mark_delete_alert_sent(uid)
                        notified_count += 1
                    except TelegramForbiddenError:
                        try:
                            if await db.delete_user(uid):
                                counters["blocked_users_removed"] += 1
                        except Exception:
                            logger.exception(
                                "Could not remove blocked user %s", uid
                            )
                    except Exception as e:
                        logger.warning(
                            "Failed delete_msg to chat=%s: %s", chat_id, e
                        )

            await asyncio.gather(
                *(notify(uid, cid) for uid, cid in notify_chats.items()),
                return_exceptions=True,
            )

        now = datetime.now(timezone.utc)
        remaining = await db.count_expired_videochat(
            now - timedelta(minutes=delay_minutes), now=now
        )
        failed_or_missing = (
            counters["already_gone"]
            + counters["blocked_messages"]
            + counters["cannot_delete_too_old"]
            + counters["retry_scheduled"]
            + counters["gave_up"]
            + counters["invalid_records"]
        )
        result = {
            "ok": True,
            "checked": checked,
            "deleted": counters["deleted"],
            "already_gone": counters["already_gone"],
            "blocked_messages": counters["blocked_messages"],
            "blocked_users_removed": counters["blocked_users_removed"],
            "cannot_delete_too_old": counters["cannot_delete_too_old"],
            "retry_scheduled": counters["retry_scheduled"],
            "gave_up": counters["gave_up"],
            "invalid_records": counters["invalid_records"],
            # Kept for old dashboards: everything not deleted by us.
            # Most of it is already_gone (user deleted it first),
            # which is fine - the media is not in the chat anymore.
            "failed_or_missing": failed_or_missing,
            "notifications_sent": notified_count,
            "remaining_expired": remaining,
            "auto_delete_minutes": delay_minutes,
            "delete_alert_cooldown_minutes": cooldown_minutes,
            "ran_at": now.isoformat(),
        }
        if checked:
            logger.info("Auto-delete run: %s", result)
        return result


async def _cleanup_loop() -> None:
    """Built-in auto-delete loop, so no external cron is required."""
    while True:
        try:
            await run_cleanup_cron()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Auto-delete loop run failed")
        await asyncio.sleep(AUTO_DELETE_INTERVAL_SECONDS)


# ---------- Web server (health, cron, admin panel) ----------

def check_admin_auth(request: web.Request) -> bool:
    import hmac

    provided = (
        request.headers.get("X-Admin-Password") or request.query.get("password") or ""
    ).strip()
    return bool(ADMIN_PASSWORD) and hmac.compare_digest(provided, ADMIN_PASSWORD)


def unauthorized() -> web.Response:
    return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "running",
            "bot": "videohubdbbot",
            "mode": "webhook",
            "album_auto_check": True,
            "pyrogram_album_check": bool(API_ID and API_HASH),
        }
    )


async def handle_cron(request: web.Request) -> web.Response:
    import hmac

    key = request.query.get("key", "").strip()
    if not CRON_SECRET or not hmac.compare_digest(key, CRON_SECRET):
        return unauthorized()
    return web.json_response(await run_cleanup_cron())


async def handle_admin_page(request: web.Request) -> web.Response:
    html_path = Path(__file__).parent / "templates" / "admin.html"
    if not html_path.exists():
        return web.Response(text="admin.html missing", status=500)
    return web.Response(
        text=html_path.read_text(encoding="utf-8"), content_type="text/html"
    )


async def api_admin_stats(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    cron_url = f"{BASE_URL}/api/cron?key={CRON_SECRET}" if CRON_SECRET else ""
    return web.json_response(
        {
            "ok": True,
            "stats": await db.get_stats(),
            "cron_url": cron_url,
            "pyrogram_album_check": bool(API_ID and API_HASH),
        }
    )


async def api_admin_list_albums(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    return web.json_response({"ok": True, "albums": await db.list_albums(limit=200)})


async def api_admin_check_album(request: web.Request) -> web.Response:
    """Admin tool: give channel ID + one message ID, see album or single."""
    if not check_admin_auth(request):
        return unauthorized()
    try:
        p = await request.json()
        channel_id = normalize_chat_id(p.get("channel_id", ""))
        selected = parse_message_ids(p.get("message_ids", p.get("message_id")))
    except Exception:
        return web.json_response({"ok": False, "error": "Bad request"}, status=400)
    if not channel_id or not selected:
        return web.json_response(
            {"ok": False, "error": "channel_id and message_id are required"},
            status=400,
        )
    message_ids, is_album = await resolve_message_ids(
        channel_id, selected, album_auto_check=True
    )
    return web.json_response(
        {
            "ok": True,
            "channel_id": str(channel_id),
            "selected_ids": selected,
            "message_ids": message_ids,
            "is_album": is_album,
            "count": len(message_ids),
            "pyrogram_album_check": bool(API_ID and API_HASH),
        }
    )


async def api_admin_get_settings(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    s = await db.get_settings()
    s.pop("_id", None)
    return web.json_response({"ok": True, "settings": s})


async def api_admin_update_settings(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    try:
        payload = await request.json()
        updated = await db.update_settings(payload)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    updated.pop("_id", None)
    return web.json_response({"ok": True, "settings": updated})


async def api_admin_list_tasks(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    return web.json_response({"ok": True, "tasks": await db.list_tasks()})


async def api_admin_create_task(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    try:
        p = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
    if not p.get("name") or not p.get("url"):
        return web.json_response(
            {"ok": False, "error": "name and url are required"}, status=400
        )
    task = await db.create_task(
        name=p["name"],
        url=p["url"],
        task_type=p.get("type", "channel"),
        chat_id=p.get("chat_id", ""),
        is_active=p.get("is_active", True),
        button_style=p.get("button_style", ""),
    )
    return web.json_response({"ok": True, "task": task})


async def api_admin_update_task(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    try:
        task_id = int(request.match_info["task_id"])
        p = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Bad request"}, status=400)
    task = await db.update_task(task_id, p)
    if not task:
        return web.json_response({"ok": False, "error": "Task not found"}, status=404)
    return web.json_response({"ok": True, "task": task})


async def api_admin_delete_task(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    try:
        task_id = int(request.match_info["task_id"])
    except Exception:
        return web.json_response({"ok": False, "error": "Bad task id"}, status=400)
    return web.json_response({"ok": await db.delete_task(task_id)})


async def api_admin_list_users(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    users = await db.list_users(limit=200, search=request.query.get("search", ""))
    return web.json_response({"ok": True, "users": users})


async def api_admin_toggle_block(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    try:
        uid = int(request.match_info["uid"])
        p = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Bad request"}, status=400)
    blocked = bool(p.get("is_blocked", False))
    ok = await db.set_user_blocked(uid, blocked)
    return web.json_response({"ok": ok, "uid": uid, "is_blocked": blocked})


async def api_admin_list_videochat(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    return web.json_response(
        {"ok": True, "videochat": await db.list_videochat(limit=200)}
    )


async def api_admin_run_cron(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return unauthorized()
    return web.json_response(await run_cleanup_cron())


async def on_startup(app: web.Application) -> None:
    global _cleanup_task
    await db.init_indexes()
    if AUTO_DELETE_INTERVAL_SECONDS > 0 and (
        _cleanup_task is None or _cleanup_task.done()
    ):
        _cleanup_task = asyncio.create_task(_cleanup_loop())
        logger.info(
            "Built-in auto-delete loop every %ss",
            AUTO_DELETE_INTERVAL_SECONDS,
        )
    webhook_url = f"{BASE_URL}{WEBHOOK_PATH}"
    if webhook_url.startswith("https://"):
        await bot.set_webhook(
            url=webhook_url,
            secret_token=WEBHOOK_SECRET or None,
            # Includes channel_post, so new albums are saved automatically.
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
        logger.info("Webhook set to %s", webhook_url)
    else:
        logger.warning(
            "BASE_URL (%s) is not HTTPS - skipping set_webhook. "
            "Set BASE_URL to your Render/ngrok HTTPS URL.",
            BASE_URL,
        )


async def on_shutdown(app: web.Application) -> None:
    global _pyrogram_client, _cleanup_task
    if _cleanup_task is not None and not _cleanup_task.done():
        _cleanup_task.cancel()
        _cleanup_task = None
    if _pyrogram_client is not None:
        try:
            await _pyrogram_client.stop()
        except Exception:
            pass
        _pyrogram_client = None
    await bot.session.close()
    await db.close()


def create_web_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/api/cron", handle_cron)
    app.router.add_get("/admin", handle_admin_page)
    app.router.add_get("/api/admin/stats", api_admin_stats)
    app.router.add_get("/api/admin/settings", api_admin_get_settings)
    app.router.add_post("/api/admin/settings", api_admin_update_settings)
    app.router.add_get("/api/admin/tasks", api_admin_list_tasks)
    app.router.add_post("/api/admin/tasks", api_admin_create_task)
    app.router.add_put("/api/admin/tasks/{task_id}", api_admin_update_task)
    app.router.add_delete("/api/admin/tasks/{task_id}", api_admin_delete_task)
    app.router.add_get("/api/admin/users", api_admin_list_users)
    app.router.add_post("/api/admin/users/{uid}/block", api_admin_toggle_block)
    app.router.add_get("/api/admin/videochat", api_admin_list_videochat)
    app.router.add_post("/api/admin/cron/run", api_admin_run_cron)
    app.router.add_get("/api/admin/albums", api_admin_list_albums)
    app.router.add_post("/api/admin/album/check", api_admin_check_album)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET or None
    )
    webhook_handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    logger.info("Starting videohubdbbot WEBHOOK on port %s (%s)", PORT, WEBHOOK_PATH)
    web.run_app(create_web_app(), host="0.0.0.0", port=PORT)
