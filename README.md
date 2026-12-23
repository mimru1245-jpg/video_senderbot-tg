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
- Auto-delete: call `GET /api/cron?key=YOUR_CRON_SECRET` every 1 minute
  from cron-job.org or similar.
- Admin panel: `BASE_URL/admin` with `ADMIN_PASSWORD`. Animated dashboard,
  Albums tab with Album Checker (1 ID → full album) + saved albums list,
  settings with album auto-check toggle and live button preview,
  tasks, users, and video queue with auto-refresh.
