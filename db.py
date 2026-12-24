import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from pymongo import AsyncMongoClient, ReturnDocument


def sanitize_mongo_uri(uri: str) -> str:
    """Escape username/password in a MongoDB URI without double-encoding.

    Keeps the full host list (replica sets: host1,host2,host3) intact.
    """
    if not uri or "://" not in uri:
        return uri
    scheme, rest = uri.split("://", 1)
    if "@" not in rest:
        return uri
    auth, host_part = rest.rsplit("@", 1)
    if ":" in auth:
        user, pwd = auth.split(":", 1)
        auth = f"{quote(unquote(user), safe='')}:{quote(unquote(pwd), safe='')}"
    else:
        auth = quote(unquote(auth), safe="")
    return f"{scheme}://{auth}@{host_part}"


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
    "delete_alert_cooldown_minutes": 60,
    "verify_button_style": "success",
    "protect_content": False,
    "send_mode": "copy",  # "copy" or "forward"
    "notify_admin_new_user": True,
    # Album support: when a single message ID is given, always check
    # whether it belongs to a media group/album before sending.
    "album_auto_check": True,
}


class Database:
    def __init__(self, uri: str, db_name: str):
        safe_uri = sanitize_mongo_uri(uri.strip())
        self.client: AsyncMongoClient = AsyncMongoClient(
            safe_uri, serverSelectionTimeoutMS=15000
        )
        self.db = self.client[db_name]

        # Existing collection (read-only)
        self.videosdb = self.db["videosdb"]

        # Bot collections
        self.users = self.db["videohubdbbot_users"]
        self.videochat = self.db["videochat"]
        self.tasks = self.db["task"]
        self.settings = self.db["videohubdbbot_settings"]
        self.counters = self.db["videohubdbbot_counters"]
        # Album map: one document per media group.
        # {channel_id, media_group_id, message_ids: [501, 502, 503], updated_at}
        # Lets any single album message ID resolve to the full album.
        self.albums = self.db["videohubdbbot_albums"]

    async def init_indexes(self) -> None:
        await self.users.create_index("uid", unique=True)
        await self.videochat.create_index("timestamp")
        await self.videochat.create_index(
            [("timestamp", 1), ("next_retry_at", 1)]
        )
        await self.videochat.create_index("user_id")
        await self.videochat.create_index([("user_id", 1), ("unique_id", 1)])
        await self.videochat.create_index(
            [("user_id", 1), ("source_channel_id", 1), ("source_message_ids", 1)]
        )
        await self.tasks.create_index("id", unique=True)
        await self.albums.create_index([("channel_id", 1), ("message_ids", 1)])
        await self.albums.create_index(
            [("channel_id", 1), ("media_group_id", 1)], unique=True, sparse=True
        )
        try:
            await self.videosdb.create_index("unique_id")
        except Exception:
            pass  # videosdb may be read-only for this user; lookup still works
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
            "album_auto_check",
        }
        clean = {k: v for k, v in updates.items() if k in allowed}
        if "auto_delete_minutes" in clean:
            clean["auto_delete_minutes"] = max(1, int(clean["auto_delete_minutes"]))
        if "delete_alert_cooldown_minutes" in clean:
            clean["delete_alert_cooldown_minutes"] = max(
                0, int(clean["delete_alert_cooldown_minutes"])
            )
        if "verify_button_style" in clean:
            st = str(clean["verify_button_style"]).strip().lower()
            clean["verify_button_style"] = st if st in VALID_BUTTON_STYLES else ""
        if "send_mode" in clean and clean["send_mode"] not in ("copy", "forward"):
            clean["send_mode"] = "copy"
        for flag in ("protect_content", "notify_admin_new_user", "album_auto_check"):
            if flag in clean:
                clean[flag] = bool(clean[flag])
        if clean:
            await self.settings.update_one(
                {"_id": "bot_config"}, {"$set": clean}, upsert=True
            )
        return await self.get_settings()

    # ---- Users ----
    async def upsert_user(
        self, uid: int, username: str = "", full_name: str = ""
    ) -> tuple[Dict[str, Any], bool]:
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
        try:
            await self.users.insert_one(doc)
        except Exception:
            # Concurrent /start created the user first.
            existing = await self.users.find_one({"uid": int(uid)})
            if existing:
                return existing, False
            raise
        return doc, True

    async def is_user_blocked(self, uid: int) -> bool:
        doc = await self.users.find_one({"uid": int(uid)}, {"is_blocked": 1})
        return bool(doc and doc.get("is_blocked"))

    async def set_user_blocked(self, uid: int, blocked: bool) -> bool:
        res = await self.users.update_one(
            {"uid": int(uid)}, {"$set": {"is_blocked": bool(blocked)}}
        )
        return res.matched_count > 0

    async def list_all_user_ids(self) -> List[int]:
        """Every user ID in the DB (broadcast recipients).

        Blocked-marked users are included on purpose: the broadcast
        tries them once, and anyone who really blocked the bot gets
        deleted by delete_user() instead of staying in the DB forever.
        """
        ids: List[int] = []
        seen = set()
        cursor = self.users.find({}, {"uid": 1})
        async for doc in cursor:
            try:
                uid = int(doc.get("uid"))
            except (TypeError, ValueError):
                continue
            if uid > 0 and uid not in seen:
                seen.add(uid)
                ids.append(uid)
        return ids

    async def delete_user(self, uid: int) -> bool:
        """Remove a user who blocked the bot / deleted their account.

        Also drops their pending auto-delete (videochat) records, so
        cron does not keep trying to delete messages in a chat the
        bot can no longer reach.
        """
        res = await self.users.delete_one({"uid": int(uid)})
        await self.videochat.delete_many({"user_id": int(uid)})
        return res.deleted_count > 0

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
                pattern = re.escape(s)
                query["$or"] = [
                    {"username": {"$regex": pattern, "$options": "i"}},
                    {"full_name": {"$regex": pattern, "$options": "i"}},
                ]
        cursor = self.users.find(query).sort("timestamp", -1).limit(limit)
        return [self._serialize(doc) async for doc in cursor]

    # ---- Videos (videosdb - read-only) ----
    async def get_video_by_unique_id(self, unique_id: str) -> Optional[Dict[str, Any]]:
        return await self.videosdb.find_one({"unique_id": str(unique_id).strip()})

    # ---- Albums (media groups) ----
    @staticmethod
    def _channel_key(channel_id: Any) -> str:
        return str(channel_id).strip()

    async def save_album(
        self,
        channel_id: Any,
        message_ids: List[int],
        media_group_id: Optional[str] = None,
    ) -> List[int]:
        """Remember that these message IDs form one album in this channel.

        Merges with any existing album document that shares an ID, so
        collecting items one by one (channel_post updates) builds the
        full album. Returns the merged, sorted ID list.
        """
        ids = sorted({int(i) for i in message_ids if int(i) > 0})
        if len(ids) < 2:
            return ids
        key = self._channel_key(channel_id)
        query: Dict[str, Any] = {"channel_id": key, "message_ids": {"$in": ids}}
        if media_group_id:
            query = {
                "channel_id": key,
                "$or": [
                    {"media_group_id": str(media_group_id)},
                    {"message_ids": {"$in": ids}},
                ],
            }
        existing = await self.albums.find_one(query)
        if existing:
            merged = sorted(set(existing.get("message_ids", [])) | set(ids))
            update: Dict[str, Any] = {
                "message_ids": merged,
                "updated_at": datetime.now(timezone.utc),
            }
            if media_group_id and not existing.get("media_group_id"):
                update["media_group_id"] = str(media_group_id)
            await self.albums.update_one({"_id": existing["_id"]}, {"$set": update})
            return merged
        doc: Dict[str, Any] = {
            "channel_id": key,
            "message_ids": ids,
            "updated_at": datetime.now(timezone.utc),
        }
        if media_group_id:
            doc["media_group_id"] = str(media_group_id)
        await self.albums.insert_one(doc)
        return ids

    async def get_album_message_ids(
        self, channel_id: Any, message_id: int
    ) -> Optional[List[int]]:
        """Full album ID list if this message belongs to a known album."""
        doc = await self.albums.find_one(
            {
                "channel_id": self._channel_key(channel_id),
                "message_ids": int(message_id),
            }
        )
        if not doc:
            return None
        ids = sorted({int(i) for i in doc.get("message_ids", [])})
        return ids if len(ids) > 1 else None

    async def list_albums(self, limit: int = 200) -> List[Dict[str, Any]]:
        cursor = self.albums.find({}).sort("updated_at", -1).limit(limit)
        return [self._serialize(doc) async for doc in cursor]

    # ---- Sent videos queue (videochat - row deleted on expiry) ----
    async def add_videochat(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        unique_id: str,
        source_channel_id: Any = None,
        source_message_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        new_id = await self.next_id("videochat")
        doc = {
            "id": new_id,
            "user_id": int(user_id),
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "unique_id": str(unique_id),
            # Source media identity, so the same media cannot be sent
            # to the same user again (even via a different unique_id
            # pointing at the same channel message) until this row is
            # auto-deleted from the chat.
            "source_channel_id": (
                str(source_channel_id) if source_channel_id is not None else None
            ),
            "source_message_ids": [int(i) for i in (source_message_ids or [])],
            "timestamp": datetime.now(timezone.utc),
            "attempts": 0,
        }
        await self.videochat.insert_one(doc)
        return doc

    async def get_pending_videochat(
        self,
        user_id: int,
        unique_id: str,
        source_channel_id: Any = None,
        source_message_ids: Optional[List[int]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Oldest not-yet-deleted copy of this media for this user.

        A row exists from the moment the media is sent until
        auto-delete removes it from the chat (or it is confirmed
        gone / blocked / too old), so a row here means: do not send
        the same media to this user again yet.
        """
        conditions: List[Dict[str, Any]] = [{"unique_id": str(unique_id)}]
        if source_channel_id is not None and source_message_ids:
            conditions.append(
                {
                    "source_channel_id": str(source_channel_id),
                    "source_message_ids": {
                        "$in": [int(i) for i in source_message_ids]
                    },
                }
            )
        cursor = (
            self.videochat.find(
                {"user_id": int(user_id), "$or": conditions}
            )
            .sort("timestamp", 1)
            .limit(1)
        )
        async for doc in cursor:
            return doc
        return None

    @staticmethod
    def _expired_query(
        cutoff: datetime, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Expired rows that are due now (retry backoff respected)."""
        now = now or datetime.now(timezone.utc)
        return {
            "timestamp": {"$lte": cutoff},
            "$or": [
                {"next_retry_at": {"$exists": False}},
                {"next_retry_at": None},
                {"next_retry_at": {"$lte": now}},
            ],
        }

    async def get_expired_videochat(
        self,
        cutoff: datetime,
        limit: int = 1000,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        cursor = (
            self.videochat.find(self._expired_query(cutoff, now))
            .sort("timestamp", 1)
            .limit(limit)
        )
        return [doc async for doc in cursor]

    async def count_expired_videochat(
        self, cutoff: datetime, now: Optional[datetime] = None
    ) -> int:
        return await self.videochat.count_documents(
            self._expired_query(cutoff, now)
        )

    async def delete_videochat_by_id(self, doc_id: Any) -> None:
        await self.videochat.delete_one({"_id": doc_id})

    async def delete_videochat_by_ids(self, doc_ids: List[Any]) -> None:
        if doc_ids:
            await self.videochat.delete_many({"_id": {"$in": list(doc_ids)}})

    async def mark_videochat_retry(
        self,
        doc_id: Any,
        attempts: int,
        next_retry_at: datetime,
        error: str,
    ) -> None:
        """Keep the row and retry later (transient delete failure)."""
        await self.videochat.update_one(
            {"_id": doc_id},
            {
                "$set": {
                    "attempts": int(attempts),
                    "next_retry_at": next_retry_at,
                    "last_error": str(error)[:300],
                }
            },
        )

    async def list_videochat(self, limit: int = 100) -> List[Dict[str, Any]]:
        cursor = self.videochat.find({}).sort("timestamp", -1).limit(limit)
        return [self._serialize(doc) async for doc in cursor]

    # ---- Tasks ----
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
            "name": str(name).strip(),
            "url": str(url).strip(),
            "type": clean_type,
            "chat_id": str(chat_id).strip(),
            "button_style": clean_style,
            "is_active": bool(is_active),
        }
        await self.tasks.insert_one(doc)
        return self._serialize(doc)

    async def update_task(
        self, task_id: int, updates: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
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
            doc = await self.tasks.find_one({"id": int(task_id)})
            return self._serialize(doc) if doc else None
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
        return {
            "total_users": await self.users.count_documents({}),
            "blocked_users": await self.users.count_documents({"is_blocked": True}),
            "pending_videos": await self.videochat.count_documents({}),
            "active_tasks": await self.tasks.count_documents({"is_active": True}),
            "total_videos": await self.videosdb.estimated_document_count(),
            "known_albums": await self.albums.count_documents({}),
        }

    @staticmethod
    def _serialize(doc: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in doc.items():
            if k == "_id":
                continue
            if isinstance(v, datetime):
                if v.tzinfo is None:
                    v = v.replace(tzinfo=timezone.utc)
                out[k] = v.astimezone(timezone.utc).isoformat()
            else:
                out[k] = v
        return out

    async def close(self) -> None:
        await self.client.close()
