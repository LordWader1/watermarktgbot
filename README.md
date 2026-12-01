# 🎬 Telegram Video Watermark Bot

A high-performance, asynchronous Telegram bot built with **Pyrogram** and **FFmpeg** to seamlessly add custom watermarks to videos. Fully optimized for Heroku deployment with robust job queuing, premium subscriptions, daily rate limits, database support, and automated disk cleanup.

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://heroku.com/deploy?template=https://github.com/LordWader1/watermarktgbot)

## ✨ Features

- **⭐ Premium & Daily Quota System (New!):** Free users can process up to **3 videos per day** (automatically resetting at UTC midnight), while **Premium users** (30-day or 60-day stackable plans) enjoy **unlimited** daily usage.
- **🛠 Interactive Admin Control Panel (New!):** Manage your bot directly inside Telegram via `/admin` with inline buttons to grant 30d/60d premium, revoke access, inspect user quotas (via User ID or forwarded message), and monitor live stats.
- **🗑️ Auto-Delete System:** Keeps your bot and server clean by automatically deleting the user's original video and the bot's final output message after a configurable timer.
- **🎨 Custom Watermarking:** Burn text watermarks directly into videos with customizable text, position, font size, color, opacity, and moving watermark support.
- **⚡ Smart Job Queue:** Bounded async queue with per-user limits and queue-bypass protection to prevent server overload and crashes.
- **📊 Live Progress Tracking:** Dynamic, editing status messages showing real-time download, FFmpeg encoding, and upload ETA.
- **🗄️ Database Integration:** Built-in support for MongoDB (`Motor`) for production, with automatic fallback to `aiosqlite` for local testing.
- **🚀 Heroku Optimized:** Immediate local file cleanup after processing to prevent `R14 (Out of Memory)` and `Disk Full` errors. Gracefully handles dyno restarts mid-job.

## 🤖 Bot Commands

### User Commands
| Command | Description |
|---|---|
| `/start` | Start the bot and check basic usage info. |
| `/settings` | Customize watermark text, position, size, color, opacity, and movement. |
| `/cancel` | Cancel your active or queued watermarking jobs. |

### Admin Commands (`OWNER_ID` Only)
| Command | Description |
|---|---|
| `/admin` | Open the interactive Admin Control Panel (add/remove 30d & 60d premium, inspect user info, refresh stats). |
| `/stats` | View total users, active premium users, banned users, running/queued jobs, free disk space, and uptime. |
| `/addprem <user_id> [days]` | Grant or extend premium access (defaults to `30` days if omitted). |
| `/removeprem <user_id>` | Immediately revoke a user's premium access. |
| `/ban <user_id>` | Ban a user and cancel their active jobs. |
| `/unban <user_id>` | Unban a previously banned user. |
| `/broadcast` | Reply to any message with `/broadcast` to forward it to all registered users. |

## ⚙️ Environment Variables

Configure these settings in your `.env` file or Heroku Config Vars.

### Required Variables
| Variable | Description |
|---|---|
| `API_ID` | Your Telegram API ID from [my.telegram.org](https://my.telegram.org). |
| `API_HASH` | Your Telegram API Hash from [my.telegram.org](https://my.telegram.org). |
| `BOT_TOKEN` | Your Bot Token from [@BotFather](https://t.me/BotFather). |
| `OWNER_ID` | Your Telegram User ID for admin privileges. |

### Auto-Delete & Advanced Configuration (Optional)
| Variable | Default | Description |
|---|---|---|
| `AUTO_DELETE_TIME` | `600` | **Controls the Auto-Delete feature.** Set the time in seconds to wait before deleting processed videos (e.g., `600` = 10 mins, `1800` = 30 mins). Set to `0` to completely disable auto-delete. |
| `MONGO_URI` | `""` | MongoDB connection string. If left blank, the bot uses SQLite. |
| `MAX_CONCURRENT_JOBS` | `1` | Number of videos the bot will process simultaneously. |
| `MAX_USER_QUEUE` | `2` | Maximum number of videos a user can queue at once. |
| `MAX_FILE_SIZE` | `2147483648` | Maximum allowed file size in bytes (Default: 2 GiB). |
| `LOG_CHANNEL` | `0` | Chat ID of a channel/group where the bot logs completed jobs. |
| `FORCE_SUB_CHANNEL` | `""` | Channel username or ID to require users to join before using the bot. |

## 🚀 Local Installation

1. **Clone the repository:**
   ```bash
   git clone [https://github.com/LordWader1/watermarktgbot.git](https://github.com/LordWader1/watermarktgbot.git)
   cd watermarktgbot
