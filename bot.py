import asyncio
import html
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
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
CRON_SECRET = os.getenv("CRON_SECRET", "change-me-secret").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
PORT = int(os.getenv("PORT", "8080"))
BASE_URL = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or f"http://localhost:{PORT}").rstrip("/")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook").strip() or "/webhook"
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in .env")
if not MONGODB_URI:
    raise RuntimeError("MONGODB_URI is missing in .env")

db = Database(MONGODB_URI, MONGODB_DB)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)


# ---------- Helper functions ----------

def make_button(
    text: str,
    url: Optional[str] = None,
    callback_data: Optional[str] = None,
    style: Optional[str] = None,
) -> InlineKeyboardButton:
    """
    Create an InlineKeyboardButton with optional Telegram Bot API style
    ('primary' = blue, 'success' = green, 'danger' = red).
    Falls back cleanly if an older aiogram version is installed.
    """
    kwargs: Dict[str, Any] = {"text": text}
    if url:
        kwargs["url"] = url
    elif callback_data:
        kwargs["callback_data"] = callback_data

    clean_style = (style or "").strip().lower()
    if clean_style in VALID_BUTTON_STYLES:
        try:
            return InlineKeyboardButton(**kwargs, style=clean_style)
        except TypeError:
            logger.warning("Installed aiogram does not support button `style`; update to >=3.25.0 for colors.")
    return InlineKeyboardButton(**kwargs)


def build_inline_keyboard(buttons_config: List[Dict[str, Any]]) -> Optional[InlineKeyboardMarkup]:
    """
    Build InlineKeyboardMarkup from a list of button dicts:
    [{"text": "Join Channel", "url": "https://t.me/...", "row": 0, "style": "primary"}]
    Supported styles: "primary" (blue), "success" (green), "danger" (red), or omit for default.
    """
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
        row_idx = int(btn.get("row", idx))
        rows_map.setdefault(row_idx, []).append(make_button(text=text, url=url, style=style))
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
    rows.append([make_button(text="✅ Verify", callback_data=f"verify:{unique_id}", style=verify_style)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def normalize_chat_id(raw: Any) -> Any:
    s = str(raw).strip()
    if s.startswith("-100") and s[1:].isdigit():
        return int(s)
    if s.lstrip("-").isdigit():
        return int(s)
    if s.startswith("@"):
        return s
    return s


async def check_incomplete_tasks(user_id: int) -> List[Dict[str, Any]]:
    """
    Returns list of active channel/group tasks the user has NOT joined yet.
    Custom tasks are shown on the prompt and treated as acknowledged when clicking Verify.
    """
    tasks = await db.get_active_tasks()
    missing: List[Dict[str, Any]] = []
    valid_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    for task in tasks:
        t_type = task.get("type", "channel")
        if t_type == "custom":
            continue
        chat_id_raw = task.get("chat_id", "")
        if not chat_id_raw:
            continue
        chat_id = normalize_chat_id(chat_id_raw)
        try:
            member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            if member.status not in valid_statuses:
                missing.append(task)
        except Exception as e:
            logger.warning("get_chat_member failed for task %s (%s): %s", task.get("id"), chat_id, e)
            missing.append(task)
    return missing


async def deliver_video(user_id: int, chat_id: int, unique_id: str) -> Tuple[bool, str]:
    """
    Reads `videosdb` by `unique_id`, extracts `channel_id`, `channel_video_msg_id`,
    and `title_custom` (fallback `title`), sends video, and saves into `videochat`.
    """
    video = await db.get_video_by_unique_id(unique_id)
    if not video:
        return False, "Video not found or expired link."

    channel_id_raw = video.get("channel_id")
    video_msg_id_raw = video.get("channel_video_msg_id")
    if channel_id_raw is None or video_msg_id_raw is None:
        return False, "This video record is missing channel or message ID."

    channel_id = normalize_chat_id(channel_id_raw)
    video_msg_id = int(video_msg_id_raw)
    custom_text = (video.get("title_custom") or video.get("title") or "").strip()

    settings = await db.get_settings()
    send_mode = settings.get("send_mode", "copy")
    protect_content = bool(settings.get("protect_content", False))

    try:
        if send_mode == "forward":
            sent = await bot.forward_message(
                chat_id=chat_id,
                from_chat_id=channel_id,
                message_id=video_msg_id,
                protect_content=protect_content,
            )
            sent_msg_id = sent.message_id
            if custom_text:
                await bot.send_message(
                    chat_id=chat_id,
                    text=custom_text,
                    protect_content=protect_content,
                )
        else:
            copied = await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=channel_id,
                message_id=video_msg_id,
                caption=custom_text if custom_text else None,
                parse_mode=ParseMode.HTML if custom_text else None,
                protect_content=protect_content,
            )
            sent_msg_id = copied.message_id

        # Save in videochat (no is_deleted column — row is deleted on cron expiry)
        await db.add_videochat(
            user_id=user_id,
            chat_id=chat_id,
            message_id=sent_msg_id,
            unique_id=unique_id,
        )
        return True, "Video sent successfully."
    except TelegramForbiddenError:
        await db.set_user_blocked(user_id, True)
        return False, "Bot is blocked by the user."
    except TelegramBadRequest as e:
        logger.error("Failed to deliver video %s: %s", unique_id, e)
        return False, f"Could not send video: {e}"
    except Exception as e:
        logger.exception("Unexpected error delivering video %s", unique_id)
        return False, f"Unexpected error: {e}"



async def notify_admins_new_user(
    uid: int,
    username: str,
    full_name: str,
    start_arg: str = "",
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
            await bot.send_message(chat_id=admin_id, text=text, disable_web_page_preview=True)
        except Exception as e:
            logger.warning("Failed to notify admin %s about new user %s: %s", admin_id, uid, e)

# ---------- Telegram Bot Handlers ----------

@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    await message.answer(
        f"<b>Admin Panel</b>\n{BASE_URL}/admin\n\n"
        f"<b>Cron URL</b>\n<code>{BASE_URL}/api/cron?key={CRON_SECRET}</code>",
        disable_web_page_preview=True,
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
        start_msg = settings.get("start_msg", "Welcome!")
        kb = build_inline_keyboard(settings.get("start_buttons", []))
        await message.answer(start_msg, reply_markup=kb, disable_web_page_preview=True)
        return

    # Deep-link /start <unique_id>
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

    unique_id = callback.data.split("verify:", 1)[1].strip()
    missing = await check_incomplete_tasks(uid)
    if missing:
        names = ", ".join(t.get("name", "Task") for t in missing[:3])
        await callback.answer(
            f"Please join first: {names}",
            show_alert=True,
        )
        return

    await callback.answer("Verified! Sending your video...")
    try:
        await callback.message.delete()
    except Exception:
        pass

    ok, info = await deliver_video(uid, chat_id, unique_id)
    if not ok:
        await bot.send_message(chat_id=chat_id, text=info)


# ---------- Cron Execution Logic ----------

async def run_cleanup_cron() -> Dict[str, Any]:
    settings = await db.get_settings()
    delay_minutes = int(settings.get("auto_delete_minutes", 30))
    cooldown_minutes = int(settings.get("delete_alert_cooldown_minutes", 60))
    delete_msg = settings.get("delete_msg", "Your video has been deleted.")
    delete_kb = build_inline_keyboard(settings.get("delete_buttons", []))

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=delay_minutes)
    expired_docs = await db.get_expired_videochat(cutoff)

    deleted_count = 0
    failed_count = 0
    notified_count = 0
    # Track which users had a video deleted in this run
    users_with_deletions: Dict[int, int] = {}  # user_id -> chat_id

    for doc in expired_docs:
        doc_id = doc["_id"]
        chat_id = doc.get("chat_id")
        msg_id = doc.get("message_id")
        user_id = doc.get("user_id")

        if chat_id and msg_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=int(msg_id))
                deleted_count += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=int(msg_id))
                    deleted_count += 1
                except Exception:
                    failed_count += 1
            except TelegramForbiddenError:
                failed_count += 1
                if user_id:
                    await db.set_user_blocked(int(user_id), True)
            except TelegramBadRequest as e:
                logger.info("delete_message skipped for chat=%s msg=%s: %s", chat_id, msg_id, e)
                failed_count += 1
            except Exception as e:
                logger.warning("delete_message error for chat=%s msg=%s: %s", chat_id, msg_id, e)
                failed_count += 1

        # Always remove the row from `videochat` once processed
        await db.delete_videochat_by_id(doc_id)

        if user_id and chat_id:
            users_with_deletions[int(user_id)] = int(chat_id)

    # Send at most 1 after-delete notification per user per cooldown window (default 60 min / 1 hour)
    if delete_msg:
        for uid, chat_id in users_with_deletions.items():
            try:
                if not await db.can_send_delete_alert(uid, cooldown_minutes):
                    continue
                await bot.send_message(
                    chat_id=chat_id,
                    text=delete_msg,
                    reply_markup=delete_kb,
                    disable_web_page_preview=True,
                )
                await db.mark_delete_alert_sent(uid)
                notified_count += 1
            except TelegramForbiddenError:
                await db.set_user_blocked(uid, True)
            except Exception as e:
                logger.warning("Failed sending delete_msg to chat=%s: %s", chat_id, e)

    return {
        "ok": True,
        "checked": len(expired_docs),
        "deleted": deleted_count,
        "failed_or_missing": failed_count,
        "notifications_sent": notified_count,
        "auto_delete_minutes": delay_minutes,
        "delete_alert_cooldown_minutes": cooldown_minutes,
        "ran_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------- aiohttp Web Server (Health, Cron, Admin Panel) ----------

def check_admin_auth(request: web.Request) -> bool:
    provided = (
        request.headers.get("X-Admin-Password")
        or request.query.get("password")
        or ""
    ).strip()
    return bool(ADMIN_PASSWORD) and provided == ADMIN_PASSWORD


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({"status": "running", "bot": "videohubdbbot", "mode": "webhook"})


async def handle_cron(request: web.Request) -> web.Response:
    key = request.query.get("key", "").strip()
    if not CRON_SECRET or key != CRON_SECRET:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    result = await run_cleanup_cron()
    return web.json_response(result)


async def handle_admin_page(request: web.Request) -> web.Response:
    html_path = Path(__file__).parent / "templates" / "admin.html"
    return web.Response(text=html_path.read_text(encoding="utf-8"), content_type="text/html")


async def api_admin_stats(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    stats = await db.get_stats()
    return web.json_response({"ok": True, "stats": stats, "cron_url": f"{BASE_URL}/api/cron?key={CRON_SECRET}"})


async def api_admin_get_settings(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    s = await db.get_settings()
    s.pop("_id", None)
    return web.json_response({"ok": True, "settings": s})


async def api_admin_update_settings(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    payload = await request.json()
    updated = await db.update_settings(payload)
    updated.pop("_id", None)
    return web.json_response({"ok": True, "settings": updated})


async def api_admin_list_tasks(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    tasks = await db.list_tasks()
    return web.json_response({"ok": True, "tasks": tasks})


async def api_admin_create_task(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    p = await request.json()
    if not p.get("name") or not p.get("url"):
        return web.json_response({"ok": False, "error": "name and url are required"}, status=400)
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
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    task_id = int(request.match_info["task_id"])
    p = await request.json()
    task = await db.update_task(task_id, p)
    if not task:
        return web.json_response({"ok": False, "error": "Task not found"}, status=404)
    return web.json_response({"ok": True, "task": task})


async def api_admin_delete_task(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    task_id = int(request.match_info["task_id"])
    deleted = await db.delete_task(task_id)
    return web.json_response({"ok": deleted})


async def api_admin_list_users(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    search = request.query.get("search", "")
    users = await db.list_users(limit=200, search=search)
    return web.json_response({"ok": True, "users": users})


async def api_admin_toggle_block(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    uid = int(request.match_info["uid"])
    p = await request.json()
    blocked = bool(p.get("is_blocked", False))
    ok = await db.set_user_blocked(uid, blocked)
    return web.json_response({"ok": ok, "uid": uid, "is_blocked": blocked})


async def api_admin_list_videochat(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    rows = await db.list_videochat(limit=200)
    return web.json_response({"ok": True, "videochat": rows})


async def api_admin_run_cron(request: web.Request) -> web.Response:
    if not check_admin_auth(request):
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    result = await run_cleanup_cron()
    return web.json_response(result)


async def on_startup(app: web.Application) -> None:
    await db.init_indexes()
    webhook_url = f"{BASE_URL}{WEBHOOK_PATH}"
    if webhook_url.startswith("https://"):
        await bot.set_webhook(
            url=webhook_url,
            secret_token=WEBHOOK_SECRET or None,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=True,
        )
        logger.info("Webhook set to %s", webhook_url)
    else:
        logger.warning(
            "BASE_URL (%s) is not HTTPS — skipping set_webhook. "
            "Set BASE_URL to your Render or ngrok HTTPS URL for Telegram webhooks.",
            BASE_URL,
        )


async def on_shutdown(app: web.Application) -> None:
    # Do not delete webhook on restart so Render redeploys don't lose updates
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

    # aiogram webhook handler (no polling)
    webhook_requests_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET or None,
    )
    webhook_requests_handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    logger.info("Starting videohubdbbot in WEBHOOK mode on port %s (%s)", PORT, WEBHOOK_PATH)
    web.run_app(create_web_app(), host="0.0.0.0", port=PORT)
