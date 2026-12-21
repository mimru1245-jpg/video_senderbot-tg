# videohubdbbot

Telegram video distribution bot with task verification, `videosdb` lookup (`channel_id`, `channel_video_msg_id`, `title_custom`), button colors (`primary` / `success` / `danger`), 30-minute auto-delete cron (deleting expired rows from `videochat`), 1-hour per-user delete alert cooldown, new-user admin notifications, and a built-in web admin panel.

## Collections
- `videosdb` *(existing, read-only)*: reads `unique_id`, `channel_id`, `channel_video_msg_id`, `title_custom` (fallback `title`)
- `videohubdbbot_users`: `id`, `uid`, `username`, `full_name`, `is_blocked`, `timestamp`, `last_delete_alert_at`
- `videochat`: `id`, `user_id`, `chat_id`, `message_id`, `unique_id`, `timestamp` *(row is deleted when cron removes the video)*
- `task`: `id`, `name`, `url`, `type` (`channel` / `group` / `custom`), `chat_id`, `button_style`, `is_active`
- `videohubdbbot_settings`: start/delete messages & buttons (with colors), `auto_delete_minutes` (`30`), `delete_alert_cooldown_minutes` (`60`), `verify_button_style`, `protect_content`, `send_mode`, `notify_admin_new_user`

## Deploy on Render
1. Push this folder to a GitHub repo (`.gitignore` excludes `.env`).
2. On Render, create a **New Web Service** from the repo (or use **Blueprint** to load `render.yaml`).
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python bot.py`
   - **Health Check Path:** `/`
3. Add Environment Variables: `BOT_TOKEN`, `MONGODB_URI`, `MONGODB_DB`, `CRON_SECRET`, `ADMIN_PASSWORD`, `ADMIN_IDS`.
   - `BASE_URL` is auto-detected from Render's `RENDER_EXTERNAL_URL`.
4. After deploy, set an external cron (e.g. cron-job.org every 1–5 min) to hit:
   `https://<your-render-app>.onrender.com/api/cron?key=<CRON_SECRET>`

## Local Run (Windows PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python bot.py
```

## Notes
- Make the bot an **administrator** in every `channel` / `group` added under **Tasks**.
- Start a chat with the bot from every account in `ADMIN_IDS` so Telegram allows new-user notifications to be delivered.
