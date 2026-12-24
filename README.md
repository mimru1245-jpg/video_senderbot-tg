# videohubdbbot — album + multiple ID version

## What changed
- **Select many IDs:** a `videosdb` record can select multiple message IDs.
- **Select one ID:** the bot always checks whether that message is part of
  a Telegram media group (album). Album → whole album is sent.
  Not album → single message is sent, same as before.
- Every sent album item is tracked, so auto-delete removes the full album.

## How to select IDs in videosdb
Any one of these formats works:

```json
{ "unique_id": "abc1", "channel_id": -1001234567890, "channel_video_msg_id": 501 }
{ "unique_id": "abc2", "channel_id": -1001234567890, "channel_video_msg_ids": [501, 502, 503] }
{ "unique_id": "abc3", "channel_id": -1001234567890, "channel_video_msg_ids": "501,502,503" }
{ "unique_id": "abc4", "channel_id": -1001234567890, "channel_video_msg_ids": "501-503" }
```

- `abc1`: one ID → album auto-check runs.
- `abc2/abc3/abc4`: many IDs → sent together as one album/group.

## Album auto-check: how it knows
1. **New albums (no extra setup):** make this bot **admin in the channel**.
   When an album is posted, the bot saves all its message IDs in MongoDB
   (`videohubdbbot_albums`). After that, any one ID from that album
   sends the full album.
2. **Old albums (posted before the bot was admin):** set `API_ID` and
   `API_HASH` in `.env` (from https://my.telegram.org). The bot then asks
   Telegram via Pyrogram `get_media_group` and caches the result.
   Without API_ID/API_HASH, an unknown old album sends only the one ID.

Turn the check off anytime in admin settings: `"album_auto_check": false`.

## Run
```bash
pip install -r requirements.txt
cp .env.example .env   # fill real values, never share this file
python bot.py
```

- `BASE_URL` must be your public HTTPS URL (Render etc.) for the webhook.
- Auto-delete: built into the bot, runs every 60 seconds
  (`AUTO_DELETE_INTERVAL_SECONDS`, `0` = off). Calling
  `GET /api/cron?key=YOUR_CRON_SECRET` every 1-5 minutes from
  cron-job.org is now only a wake-up backup for sleeping hosts.
- Admin panel: `BASE_URL/admin` with `ADMIN_PASSWORD`. Light dashboard (plain solid background, no animation/blur),
  Albums tab with Album Checker (1 ID → full album) + saved albums list,
  settings with album auto-check toggle and live button preview,
  tasks, users, and video queue with auto-refresh.

## Admin broadcast

Admin IDs come from `ADMIN_IDS` in `.env` (comma separated). In private
chat with the bot, an admin can broadcast to **all users in the DB**:

- `/broadcast` → then send or forward anything: text, photo, video,
  audio, file, album, or a channel post. Album is collected for ~3
  seconds, then sent as one album.
- `/broadcast your text` → sends that text.
- Reply to any message with `/broadcast` → sends that message.
- `/brodcast` also works. `/cancel` stops waiting, or stops a running
  broadcast.

The message is copied to every user (inline buttons kept). Progress is
shown live: sent / deleted / failed. A user who blocked the bot or
deleted their account is **deleted from the DB** (user record + pending
auto-delete records), so the user list cleans itself every broadcast.
Protected-content posts cannot be copied by Telegram, so those count as
failed and nobody is deleted for them.

## Auto-delete result fields

- `deleted` — media removed from user chats (batch delete, up to 100
  messages per API call, chats in parallel). Includes messages the
  user had already deleted themselves; Telegram skips those silently.
- `already_gone` — Telegram said "message to delete not found"
  (user deleted it / cleared chat first). Media is gone, goal done.
- `blocked_messages` / `blocked_users_removed` — user blocked the bot
  or deleted their account; the bot can never delete in that chat,
  so the user is removed from the DB like in broadcast.
- `cannot_delete_too_old` — Telegram only allows deleting messages
  sent less than **48 hours** ago. Keep the bot running so media is
  deleted at `auto_delete_minutes`, long before that limit.
- `retry_scheduled` — temporary failure (network / Telegram server /
  flood limit). The row stays in `videochat` with backoff
  (1, 5, 15, 30, 60, 120 min) and retries automatically; dropped
  only after 6 tries (`gave_up`) or near the 48-hour limit.
- `remaining_expired` — expired rows still waiting after this run
  (backlog); the next minute's run continues draining it.
- `failed_or_missing` — old field: everything not deleted by the bot
  in this run. Most of it is normally `already_gone`, not a problem.
- `already_running: true` — another run (built-in loop / cron /
  admin button) is in progress; this call was skipped, not doubled.

## Same-media rate limit

The same media is **not sent to the same user again** until the
previous copy is auto-deleted from their chat. Opening the same link
again (or a different `unique_id` pointing at the same channel
message, or double-tapping Verify) gets a "already in your chat,
wait ~X minutes" reply instead of a duplicate. Once auto-delete
removes it, the link works again. Different media, and other users,
are not affected.
