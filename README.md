# 🎬 Telegram Video Watermark Bot

A high-performance, asynchronous Telegram bot built with **Pyrogram** and **FFmpeg** to seamlessly add custom watermarks to videos. Fully optimized for Heroku deployment with robust job queuing, premium subscriptions, daily rate limits, database support, and automated disk cleanup.

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://heroku.com/deploy?template=https://github.com/LordWader1/watermarktgbot)

## ✨ Features

- **⭐ Premium & Configurable Normal User Limits:** Free users are subject to admin-configurable daily video limits (default `3/day`, resetting at UTC midnight), max file size, and queue limits, while **Premium users** enjoy **unlimited** daily usage and full limits.
- **📢 Dynamic Force-Subscribe:** Add or remove one or multiple Force-Sub channels directly from Telegram after deployment (plus optional Premium bypass), seeded from `FORCE_SUB_CHANNEL` if set.
- **🛠 Interactive Admin Control Panel:** Manage Force-Sub channels, Premium users (7d/30d/60d/365d/custom & active list), Normal User Limits, user bans/quotas, and live stats via `/admin` or slash commands.
- **🗑️ Auto-Delete System:** Keeps your bot and server clean by automatically deleting the user's original video and the bot's final output message after a configurable timer.
- **✏️ Rename Before Watermarking:** Prompts users for a custom output file name right after they send a video (with a one-tap **Keep Original Name** option) before downloading and watermarking begins.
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
| `/admin` / `/panel` | Open the interactive Admin Control Panel (Force-Sub, Premium, Normal User Limits, User Manager, Stats). |
| `/adminhelp` | Show the full admin command reference inside Telegram. |
| `/stats` | View total users, active premium users, banned users, Force-Sub channels, limits, and uptime. |
| `/fsub` | View Force-Sub status and active channels. |
| `/addfsub <@channel\|-100ID>` | Add a Force-Sub channel dynamically after deployment. |
| `/delfsub <@channel\|-100ID\|all>` | Remove a Force-Sub channel or clear all channels. |
| `/addprem <user_id\|@user> [days]` | Grant or extend premium access (defaults to `30` days if omitted). |
| `/removeprem <user_id\|@user>` | Immediately revoke a user's premium access. |
| `/premusers` | List active premium users and their expiry timestamps. |
| `/setlimit <count>` | Set normal users' daily video limit (`0` disables free tier). |
| `/setsize <mb>` | Set normal users' max file size in MB (`0` restores default `MAX_FILE_SIZE`). |
| `/setqueue <count>` | Set normal users' max concurrent queue (`0` restores default `MAX_USER_QUEUE`). |
| `/resetquota <user_id\|@user>` | Reset a user's daily used quota back to `0`. |
| `/userinfo <user_id\|@user>` | Inspect a user's plan, daily quota, total processed, and ban status. |
| `/ban <user_id\|@user>` | Ban a user and cancel their active jobs. |
| `/unban <user_id\|@user>` | Unban a previously banned user. |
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
