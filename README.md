# Discord Message Logger

A selfbot for a single Discord server. It sends deleted and edited messages to a
webhook, and mirrors one channel into a second webhook. Everything is managed
from a small terminal control panel.

> **Disclaimer:** selfbots automate a normal user account and violate Discord's
> Terms of Service. Use this on an account you are willing to lose, and only in
> servers where you have permission to log message content.

## Features

- **Deleted messages** — author, channel, timestamp, content, and attachments
  (re-uploaded when possible) posted as a webhook embed.
- **Edited messages** — before/after content plus the message link.
- **Live mirror** — every message in `bbg-general` is reposted through a second
  webhook with the original author name and avatar.
- **Channel recreation detection** — keeps working if `bbg-general` is deleted,
  renamed, or recreated.
- **Terminal control panel** — start, stop, restart, status, live logs, and edit
  every setting without touching the code.
- **Safe to publish** — tokens and webhook URLs live in `.env`, which is
  git-ignored and never printed in full by the terminal.

## Requirements

- Python 3.10 or newer
- The packages in `requirements.txt`

## Setup

```bash
git clone <your-repo-url>
cd discord-message-logger

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python terminal.py
```

On Windows you can also double-click `start.bat`.

### Creating the webhooks

You need two webhooks (or one, if you disable the mirror):

1. In Discord, open **Server Settings → Integrations → Webhooks**, or the
   destination channel's **Edit Channel → Integrations → Webhooks**.
2. Create a webhook, choose the destination channel, and copy its URL.
3. Repeat for the mirror destination.
4. Paste each URL into the terminal (options **8** and **9**).

A webhook URL is a credential: anyone who has it can post to that channel.

### First run

1. Start the terminal: `python terminal.py`
2. Use option **7** to paste your Discord token.
3. Use option **8** for the delete/edit webhook.
4. Use option **9** for the mirror webhook (or `-` to disable the mirror).
5. Use option **10** for the server ID, and **11** if you want to pin the mirror
   channel ID (otherwise it is detected by name).
6. Use option **16** to test the token, server access, and both webhooks.
7. Choose **1** to bring the logger online.
8. Choose **6** to follow the log until it says it is logged in.

The gateway connection usually takes 30–45 seconds. If the test reports
`404 Unknown Webhook`, the URL was deleted or copied incorrectly — create a new
webhook and paste it again.

## Terminal commands

| Command | Action |
| --- | --- |
| `python terminal.py` | Interactive menu |
| `python terminal.py start` | Start the logger in the background |
| `python terminal.py stop` | Stop the logger |
| `python terminal.py restart` | Restart the logger |
| `python terminal.py status` | Print status and masked config |
| `python terminal.py logs` | Print the last 40 log lines |
| `python terminal.py config` | Print masked configuration |
| `python terminal.py test` | Test the token, server access, and webhooks |

The logger runs detached: you can close the terminal and it keeps running.
Logs are written to `logs/logger.err.log` and `logs/logger.out.log`; the PID is
stored in `.runtime/logger.pid`.

## Configuration

All settings are read from `.env` in the project folder.

| Variable | Required | Description |
| --- | --- | --- |
| `DISCORD_TOKEN` | yes | Token of the account that watches the server |
| `WATCH_GUILD_ID` | yes | Server whose messages are logged |
| `WEBHOOK_URL` | yes | Webhook that receives deletion/edit embeds |
| `MIRROR_CHANNEL_ID` | no | Channel ID to mirror; empty means name-only detection |
| `MIRROR_CHANNEL_NAME` | no | Name to watch for, default `bbg-general` |
| `MIRROR_WEBHOOK_URL` | no | Webhook for mirrored messages; empty disables the mirror |

Copy `.env.example` to `.env` if you prefer to edit the file by hand.

## Security

**`.env` contains credentials. Keep it out of git.**

- `.gitignore` excludes `.env`, logs, and runtime files. Only `.env.example`
  (with blank values) is committed.
- The terminal masks tokens and webhook URLs and warns if `.env` is not ignored
  by git (option 13).
- Webhook URLs are credentials too: anyone with one can post to that channel.
- If a token or webhook leaks:
  1. Change the Discord account password to invalidate the token.
  2. Delete the leaked webhook and create a new one.
  3. Update `.env` and restart the logger.
- When publishing, push with git. Do **not** drag-and-drop the whole folder into
  GitHub's web uploader — it can include `.env` even when it is git-ignored.
- Never paste `.env` into issues, screenshots, or chat.

## Publishing safely

This folder is already a git repository with `.env` ignored.

```bash
git add .
git commit -m "Initial commit"
git remote add origin <your-repo-url>
git push -u origin main
```

Before the first push, run `git status` and confirm `.env` is not listed. The
included `SECURITY.md` explains how to rotate credentials if one leaks.

## Project layout

```
discord-message-logger/
├── logger.py          # the selfbot itself
├── terminal.py        # interactive control panel
├── start.bat          # Windows launcher
├── requirements.txt
├── .env.example       # committed template
├── .env               # local secrets (git-ignored)
├── .gitignore
├── logs/              # runtime logs (git-ignored)
└── .runtime/          # PID/state files (git-ignored)
```

## Notes and limits

- Attachment re-uploads are capped at 8 MB per file, 24 MB and 5 files per log
  entry.
- Webhook delivery retries on rate limits and server errors.
- The message cache is in memory and is empty after a restart; deletions of
  older messages cannot show their original content.
- The mirror intentionally drops embeds and forwards text, attachments, and
  stickers.

## License

MIT — see [LICENSE](LICENSE).
