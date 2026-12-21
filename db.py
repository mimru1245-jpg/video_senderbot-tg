from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, unquote, urlsplit, urlunsplit

from pymongo import AsyncMongoClient, ReturnDocument


def sanitize_mongo_uri(uri: str) -> str:
    """Escape username/password in mongodb:// or mongodb+srv:// URIs without double-encoding."""
    if not uri or "://" not in uri:
        return uri
    parts = urlsplit(uri)
    if parts.username is None and parts.password is None:
        return uri
    user = quote_plus(unquote(parts.username), safe="") if parts.username is not None else ""
    if parts.password is not None:
        pwd = quote_plus(unquote(parts.password), safe="")
        auth = f"{user}:{pwd}@"
    else:
        auth = f"{user}@"
    host_port = parts.hostname or ""
    if parts.port:
        host_port = f"{host_port}:{parts.port}"
    return urlunsplit((parts.scheme, f"{auth}{host_port}", parts.path, parts.query, parts.fragment))


VALID_BUTTON_STYLES = ("primary", "success", "danger")


DEFAULT_SETTINGS: Dict[str, Any] = {
    "_id": "bot_config",
    "start_msg": (
        "<b>Welcome!</b>\n\n"
        "Use a valid video link to get your video.\n"
        "Videos are automatically deleted after <b>30 minutes</b>."
    ),
    "start_buttons": [],
    "delete_msg": (
        "Your video has been deleted after the time limit.\n"
        "You can open the link again anytime to watch it."
    ),
    "delete_buttons": [],
    "auto_delete_minutes": 30,
    "delete_alert_cooldown_minutes": 60,  # Max 1 after-delete notification per user per 60 minutes
    "verify_button_style": "success",  # default / primary / success / danger
    "protect_content": False,
    "send_mode": "copy",  # "copy" (recommended, attaches title_custom) or "forward"
    "notify_admin_new_user": True,
}


class Database:
    def __init__(self, uri: str, db_name: str):
        safe_uri = sanitize_mongo_uri(uri.strip())
        self.client: AsyncMongoClient = AsyncMongoClient(safe_uri)
        self.db = self.client[db_name]

        # Existing collection (read-only)
        self.videosdb = self.db["videosdb"]

        # Bot collections
        self.users = self.db["videohubdbbot_users"]
        self.videochat = self.db["videochat"]
        self.tasks = self.db["task"]
        self.settings = self.db["videohubdbbot_settings"]
        self.counters = self.db["videohubdbbot_counters"]

    async def init_indexes(self) -> None:
        await self.users.create_index("uid", unique=True)
        await self.videochat.create_index("timestamp")
        await self.videochat.create_index("user_id")
        await self.tasks.create_index("id", unique=True)
        existing = await self.settings.find_one({"_id": "bot_config"})
        if not existing:
            await self.settings.insert_one(dict(DEFAULT_SETTINGS))

    async def next_id(self, name: str) -> int:
        doc = await self.counters.find_one_and_update(
            {"_id": name},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc["seq"])

    # ---- Settings ----
    async def get_settings(self) -> Dict[str, Any]:
        doc = await self.settings.find_one({"_id": "bot_config"})
        if not doc:
            return dict(DEFAULT_SETTINGS)
        merged = dict(DEFAULT_SETTINGS)
        merged.update(doc)
        return merged

    async def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "start_msg",
            "start_buttons",
            "delete_msg",
            "delete_buttons",
            "auto_delete_minutes",
            "delete_alert_cooldown_minutes",
            "verify_button_style",
            "protect_content",
            "send_mode",
            "notify_admin_new_user",
        }
        clean = {k: v for k, v in updates.items() if k in allowed}
        if "auto_delete_minutes" in clean:
            clean["auto_delete_minutes"] = max(1, int(clean["auto_delete_minutes"]))
        if "delete_alert_cooldown_minutes" in clean:
            clean["delete_alert_cooldown_minutes"] = max(0, int(clean["delete_alert_cooldown_minutes"]))
        if "verify_button_style" in clean:
            st = str(clean["verify_button_style"]).strip().lower()
            clean["verify_button_style"] = st if st in VALID_BUTTON_STYLES else ""
        if "send_mode" in clean and clean["send_mode"] not in ("copy", "forward"):
            clean["send_mode"] = "copy"
        if "protect_content" in clean:
            clean["protect_content"] = bool(clean["protect_content"])
        if "notify_admin_new_user" in clean:
            clean["notify_admin_new_user"] = bool(clean["notify_admin_new_user"])

        await self.settings.update_one(
            {"_id": "bot_config"},
            {"$set": clean},
            upsert=True,
        )
        return await self.get_settings()

    # ---- Users (videohubdbbot_users) ----
    async def upsert_user(self, uid: int, username: str = "", full_name: str = "") -> tuple[Dict[str, Any], bool]:
        now = datetime.now(timezone.utc)
        clean_username = (username or "").lstrip("@").strip()
        clean_name = (full_name or "").strip()
        existing = await self.users.find_one({"uid": int(uid)})
        if existing:
            updates: Dict[str, Any] = {}
            if existing.get("username", "") != clean_username:
                updates["username"] = clean_username
            if clean_name and existing.get("full_name", "") != clean_name:
                updates["full_name"] = clean_name
            if updates:
                await self.users.update_one({"uid": int(uid)}, {"$set": updates})
                existing.update(updates)
            return existing, False
        new_id = await self.next_id("videohubdbbot_users")
        doc = {
            "id": new_id,
            "uid": int(uid),
            "username": clean_username,
            "full_name": clean_name,
            "is_blocked": False,
            "timestamp": now,
        }
        await self.users.insert_one(doc)
        return doc, True

    async def is_user_blocked(self, uid: int) -> bool:
        doc = await self.users.find_one({"uid": int(uid)}, {"is_blocked": 1})
        return bool(doc and doc.get("is_blocked"))

    async def set_user_blocked(self, uid: int, blocked: bool) -> bool:
        res = await self.users.update_one(
            {"uid": int(uid)},
            {"$set": {"is_blocked": bool(blocked)}},
        )
        return res.matched_count > 0

    async def can_send_delete_alert(self, uid: int, cooldown_minutes: int) -> bool:
        if cooldown_minutes <= 0:
            return True
        doc = await self.users.find_one({"uid": int(uid)}, {"last_delete_alert_at": 1})
        if not doc or not doc.get("last_delete_alert_at"):
            return True
        last_at = doc["last_delete_alert_at"]
        if last_at.tzinfo is None:
            last_at = last_at.replace(tzinfo=timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=cooldown_minutes)
        return last_at <= cutoff

    async def mark_delete_alert_sent(self, uid: int) -> None:
        await self.users.update_one(
            {"uid": int(uid)},
            {"$set": {"last_delete_alert_at": datetime.now(timezone.utc)}},
        )

    async def list_users(self, limit: int = 100, search: str = "") -> List[Dict[str, Any]]:
        query: Dict[str, Any] = {}
        if search.strip():
            s = search.strip().lstrip("@")
            if s.isdigit():
                query["uid"] = int(s)
            else:
                query["$or"] = [
                    {"username": {"$regex": s, "$options": "i"}},
                    {"full_name": {"$regex": s, "$options": "i"}},
                ]
        cursor = self.users.find(query).sort("timestamp", -1).limit(limit)
        return [self._serialize(doc) async for doc in cursor]

    # ---- Videos (videosdb - read-only) ----
    async def get_video_by_unique_id(self, unique_id: str) -> Optional[Dict[str, Any]]:
        return await self.videosdb.find_one({"unique_id": unique_id.strip()})

    # ---- Sent Videos Queue (videochat - row deleted on expiry) ----
    async def add_videochat(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        unique_id: str,
    ) -> Dict[str, Any]:
        new_id = await self.next_id("videochat")
        doc = {
            "id": new_id,
            "user_id": int(user_id),
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "unique_id": str(unique_id),
            "timestamp": datetime.now(timezone.utc),
        }
        await self.videochat.insert_one(doc)
        return doc

    async def get_expired_videochat(self, cutoff: datetime) -> List[Dict[str, Any]]:
        cursor = self.videochat.find({"timestamp": {"$lte": cutoff}}).sort("timestamp", 1)
        return [doc async for doc in cursor]

    async def delete_videochat_by_id(self, doc_id: Any) -> None:
        await self.videochat.delete_one({"_id": doc_id})

    async def list_videochat(self, limit: int = 100) -> List[Dict[str, Any]]:
        cursor = self.videochat.find({}).sort("timestamp", -1).limit(limit)
        return [self._serialize(doc) async for doc in cursor]

    # ---- Tasks (task) ----
    async def get_active_tasks(self) -> List[Dict[str, Any]]:
        cursor = self.tasks.find({"is_active": True}).sort("id", 1)
        return [doc async for doc in cursor]

    async def list_tasks(self) -> List[Dict[str, Any]]:
        cursor = self.tasks.find({}).sort("id", 1)
        return [self._serialize(doc) async for doc in cursor]

    async def create_task(
        self,
        name: str,
        url: str,
        task_type: str,
        chat_id: str = "",
        is_active: bool = True,
        button_style: str = "",
    ) -> Dict[str, Any]:
        new_id = await self.next_id("task")
        clean_type = task_type if task_type in ("channel", "group", "custom") else "channel"
        clean_style = str(button_style or "").strip().lower()
        if clean_style not in VALID_BUTTON_STYLES:
            clean_style = ""
        doc = {
            "id": new_id,
            "name": name.strip(),
            "url": url.strip(),
            "type": clean_type,
            "chat_id": str(chat_id).strip(),
            "button_style": clean_style,
            "is_active": bool(is_active),
        }
        await self.tasks.insert_one(doc)
        return self._serialize(doc)

    async def update_task(self, task_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {"name", "url", "type", "chat_id", "button_style", "is_active"}
        clean: Dict[str, Any] = {}
        for k, v in updates.items():
            if k not in allowed:
                continue
            if k == "type" and v not in ("channel", "group", "custom"):
                continue
            if k == "button_style":
                st = str(v or "").strip().lower()
                clean[k] = st if st in VALID_BUTTON_STYLES else ""
            elif k == "is_active":
                clean[k] = bool(v)
            else:
                clean[k] = str(v).strip()
        if not clean:
            return None
        doc = await self.tasks.find_one_and_update(
            {"id": int(task_id)},
            {"$set": clean},
            return_document=ReturnDocument.AFTER,
        )
        return self._serialize(doc) if doc else None

    async def delete_task(self, task_id: int) -> bool:
        res = await self.tasks.delete_one({"id": int(task_id)})
        return res.deleted_count > 0

    # ---- Stats ----
    async def get_stats(self) -> Dict[str, int]:
        total_users = await self.users.count_documents({})
        blocked_users = await self.users.count_documents({"is_blocked": True})
        pending_videos = await self.videochat.count_documents({})
        active_tasks = await self.tasks.count_documents({"is_active": True})
        total_videos = await self.videosdb.estimated_document_count()
        return {
            "total_users": total_users,
            "blocked_users": blocked_users,
            "pending_videos": pending_videos,
            "active_tasks": active_tasks,
            "total_videos": total_videos,
        }

    @staticmethod
    def _serialize(doc: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in doc.items():
            if k == "_id":
                continue
            if isinstance(v, datetime):
                out[k] = v.astimezone(timezone.utc).isoformat()
            else:
                out[k] = v
        return out

    async def close(self) -> None:
        await self.client.close()
