# 2v2 eFootball League — Telegram Group Bot Guide

## 1. Architecture & Request Flow

- **Web App (`app/` on Render Free):** Spins down after 15 mins of inactivity. When players or Admins use the website, Render is already awake and sends instant match/matchweek updates **directly to `api.telegram.org`** on an in-process Python `ThreadPoolExecutor(max_workers=1)`.
- **Telegram Bot (`bot/` on FadeHost Free `"Telegram bot"` Preset):** Runs **24/7 always-on** (`256 MB RAM, 0.25 vCPU`) via outbound `run_polling()` from GitHub (`bot/requirements.txt` + `bot/main.py`). No Docker or inbound port required.
- **Shared Database (NeonDB PostgreSQL):** Both services share the same NeonDB instance (`public.*` league tables + `bot.*` bot state tables), allowing NeonDB to scale to zero whenever idle.

```text
1. GROUP COMMANDS (<0.5s — Render stays ASLEEP!)
   [Telegram Group] <── getUpdates (24/7 long-polling) ──> [FadeHost 24/7 Bot (bot/)]
                                                              └── Parameterized SQL on NeonDB

2. WEB SCORE / ADMIN EVENTS (<0.3s — Render is ALREADY awake!)
   [Web User] ──> [FastAPI on Render (app/)] ──(reads/writes bot.* in NeonDB)──> POST api.telegram.org/bot<TOKEN>/...

3. 24/7 IST TIMERS & WEEKLY CUTOFF (-24h, -8.5h, +5s with DB Fallback)
   [FadeHost 24/7 Bot] ──> At -24h & -8.5h: reads NeonDB & posts IST Reminder
                       ──> At +5s: tries Render GET /api/matches (1 retry); if blocked (403) or down,
                           enforces 0-0 auto-draws & matchweek rollover directly in NeonDB!
```

---

## 2. Features & Exact Behavior

| Feature | Who Runs It | Data Source / DB Action | Telegram Behavior |
| --- | --- | --- | --- |
| **`/chatid`** | FadeHost Bot | None (Group Admins only; works with `TELEGRAM_GROUP_CHAT_ID=0`) | Replies with `TELEGRAM_GROUP_CHAT_ID=-100...` |
| **`/link`** *(no args)* | FadeHost Bot | Reads `public.users` + `bot.player_links` (works from Day 1 of Registration) | Sends 1 message with a caller-locked 2-column grid of unclaimed players; tapping inserts into `bot.player_links` and **edits that message in-place** |
| **`/link <username>`** | FadeHost Bot | Reads `public.users`, inserts into `bot.player_links` (1-to-1 + first-claim lock) | Sends confirmation tagging caller (`tg://user?id=...`) + player display name |
| **`/unlink`** | FadeHost Bot | Deletes from `bot.player_links` (self, or Admin via reply / username / `@handle`) | Sends confirmation |
| **`/my`** | FadeHost Bot | Reads `bot.player_links`, `public.system_settings`, `public.matches` | Sends cached **PNG fixture card** with plain-text opponent names (no ping), status, and IST deadline |
| **`/standings`** | FadeHost Bot | Reads `public.teams` + `public.matches` (`ACCEPTED` / `AUTO_DRAWN`) | Sends cached dark-mode **PNG table card** using the exact 5-tier H2H tie-breaker |
| **`/mvp`**, **`/topgoals`**, **`/topassists`** | FadeHost Bot | Reads `public.users` + `public.match_stats` + `public.system_settings` | Sends 1 cached **PNG leaderboard card** (`PTS/AVG`, `GOALS/G/M`, `ASSISTS/A/M`) with inline tabs + pagination; tapping **edits media in-place** |
| **`/h2h`** | FadeHost Bot | Reads `public.teams` → `public.matches` (`ACCEPTED`) | Caller-locked 2-tap team grid (or fuzzy `/h2h Team A vs Team B`) returning a cached **PNG Head-to-Head card** (W/D/L, Goals, H2H Top Scorer / Assister / Points, Recent Meetings) |
| **New Matchweek Scoreboard** | Render App *(or Bot fallback)* | Writes `mw_<N>_started` to `bot.announced_events` + `bot.matchweek_pins` | **Unpins** previous week's scoreboard, sends new Matchweek `N` scoreboard (tagging linked players), and **pins** silently |
| **Score Submitted / Accepted / Disputed / Override** | Render App *(on web click)* | Reads `bot.player_links` & `bot.matchweek_pins`, writes dedup key to `bot.announced_events` | Sends 1 feed card (`[ 🌐 Verify Score on Web App ]` button on submit/dispute; `⚖️ Admin Score Override` on retroactive edits) **AND edits the pinned scoreboard in-place** |
| **Matchweek Recap Card** | Render App *(or Bot fallback)* | Writes `mw_<N>_recap` to `bot.announced_events` | Sends **PNG Recap Card** (*Matches Played, Total Goals, Biggest Win, Player of the Week (`pts \| G \| A`), Top Scorer, Top Assister*) |
| **IST Reminders (`-24h`, `-8.5h`)** | FadeHost Bot *(24/7 timer)* | Reads `public.matches` + `bot.player_links`, writes `reminder_...` to `bot.announced_events` | Tags unplayed teams (`pending`) and Away teams (`submitted`) + Web App URL button |
| **Cutoff (`deadline + 5s`)** | FadeHost Bot *(24/7 timer)* | Requests Render `GET /api/matches` (1 retry); falls back to NeonDB if blocked/down | Enforces `0-0 AUTO_DRAWN`, advances `current_matchweek`, posts Recap + pins new Scoreboard, syncs next timers |

---

## 3. Code Changes Overview

### FastAPI App (`app/`)
- `app/config.py`, `.env.example` — Added `TELEGRAM_BOT_TOKEN`, `TELEGRAM_GROUP_CHAT_ID`, `APP_PUBLIC_URL`, `BOT_WEBHOOK_SECRET`.
- `app/auth.py`, `app/routers/{standings,teams,matches}.py` — Locked `/api/standings`, `/api/stats/leaderboard`, `/api/teams`, and `/api/matches` with `require_user_or_bot` (accepts user JWT or `X-Bot-Secret`). Added `PUT /api/auth/me` (`app/routers/auth.py`, `app/schemas.py`, `static/`) so players can update their display name and `efootball_username`.
- `app/serializers.py` — Shared `serialize_match` helper.
- `app/services/telegram_push.py` & `app/services/bot_webhook.py` — In-process FIFO `ThreadPoolExecutor` pushing formatted HTML cards directly to `api.telegram.org` using `bot.*` tables in NeonDB.
- `app/routers/{matches,admin}.py` & `app/services/scheduler.py` — Wired push triggers + cache clear at the start of `enforce_expired_match_deadlines()` for zero-clash cutoff idempotency.

### Standalone Bot (`bot/`)
- `bot/requirements.txt`, `bot/.env.example`, `bot/config.py` — Minimal 256 MB RAM dependencies (`python-telegram-bot[job-queue,rate-limiter]`, `httpx`, `psycopg[binary]`, `psycopg-pool`, `python-dotenv`, `tzdata`, `Pillow`).
- `bot/db.py` — Parameterized (`%s` SQLi-safe) NeonDB queries for `public.*` and `bot.*`, 5-tier H2H standings parity, and `enforce_cutoff_fallback()`.
- `bot/api_client.py` — Weekly Render wakeup (`GET /api/matches` with `X-Bot-Secret` and 1 retry).
- `bot/image_cards.py`, `bot/formatters.py`, `bot/handlers/{commands,callbacks}.py` — Group-locked commands, `/chatid`, caller-locked buttons, cached PNG cards (`/standings`, `/mvp`, `/h2h`, `/my`, Recap), and `/my` plain-text opponents.
- `bot/jobs/reminders.py`, `bot/main.py` — 24/7 `run_polling()`, startup & post-cutoff wakeup reconciliation, `-24h`/`-8.5h`/`+5s` IST timers, and 6-hour schedule sync.
- `bot/tests/test_suite.py` — Automated verification suite (`.\.venv\Scripts\python.exe bot\tests\test_suite.py`).

---

## 4. Environment Variables & Deployment

### A. FadeHost (`bot/` — `"Telegram bot"` Preset from GitHub)
- **Language:** `Python`
- **Branch:** `feature/telegram-bot` *(or `main` after merge)*
- **Build Command:** `pip install -r bot/requirements.txt`
- **Start Command:** `python bot/main.py`
- **Environment Variables:**
  ```env
  TELEGRAM_BOT_TOKEN=<from @BotFather>
  TELEGRAM_GROUP_CHAT_ID=0
  DATABASE_URL=<your-existing-neondb-postgresql-url>
  API_BASE_URL=https://efootball-league-latest.onrender.com
  APP_PUBLIC_URL=https://efootball-league-latest.onrender.com
  BOT_WEBHOOK_SECRET=<same-random-secret-as-render>
  ```
- **Setup:** Start the bot → add it to your group (with **Pin Messages** permission) → send `/chatid` as group admin → replace `TELEGRAM_GROUP_CHAT_ID=0` with the `-100...` ID and restart.

### B. Render (`app/` — Existing Free Web Service)
Add these Environment Variables on Render:
```env
TELEGRAM_BOT_TOKEN=<same-botfather-token>
TELEGRAM_GROUP_CHAT_ID=<same -100... group chat id>
APP_PUBLIC_URL=https://efootball-league-latest.onrender.com
BOT_WEBHOOK_SECRET=<same-random-secret-as-fadehost>
```
*(Why `APP_PUBLIC_URL` on Render? So when Render sends `match_submitted` / `match_disputed` directly to Telegram, it can attach the `[ 🌐 Verify Score on Web App ]` URL button pointing to your site.)*
