import ast
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import types
from unittest.mock import patch

# Isolate test suite from any placeholder DATABASE_URL in local .env
os.environ["DATABASE_URL"] = "sqlite://"

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _install_lightweight_bot_stubs_if_missing() -> None:
    """Allow testing `bot.*` modules inside `app`'s `.venv` without installing PTB/psycopg."""
    try:
        import telegram  # noqa: F401
    except ModuleNotFoundError:
        tg = types.ModuleType("telegram")

        class InlineKeyboardButton:
            def __init__(self, text: str, callback_data: str = None, url: str = None):
                if callback_data is not None:
                    raw = callback_data.encode("utf-8")
                    assert len(raw) <= 64, f"callback_data > 64 bytes: {callback_data}"
                self.text = text
                self.callback_data = callback_data
                self.url = url

        class InlineKeyboardMarkup:
            def __init__(self, inline_keyboard):
                self.inline_keyboard = inline_keyboard

        class InputMediaPhoto:
            def __init__(self, media, caption=None, parse_mode=None):
                self.media = media
                self.caption = caption
                self.parse_mode = parse_mode

        class CallbackQuery:
            pass

        class Update:
            pass

        class BotCommand:
            def __init__(self, command, description):
                self.command = command
                self.description = description

        tg.InlineKeyboardButton = InlineKeyboardButton
        tg.InlineKeyboardMarkup = InlineKeyboardMarkup
        tg.InputMediaPhoto = InputMediaPhoto
        tg.CallbackQuery = CallbackQuery
        tg.Update = Update
        tg.BotCommand = BotCommand
        sys.modules["telegram"] = tg

        tg_const = types.ModuleType("telegram.constants")
        tg_const.ParseMode = types.SimpleNamespace(HTML="HTML")
        tg_const.ChatMemberStatus = types.SimpleNamespace(
            ADMINISTRATOR="administrator", OWNER="creator"
        )
        sys.modules["telegram.constants"] = tg_const

        tg_err = types.ModuleType("telegram.error")

        class TelegramError(Exception):
            pass

        class BadRequest(TelegramError):
            pass

        class RetryAfter(TelegramError):
            def __init__(self, retry_after: float):
                self.retry_after = retry_after

        tg_err.TelegramError = TelegramError
        tg_err.BadRequest = BadRequest
        tg_err.RetryAfter = RetryAfter
        sys.modules["telegram.error"] = tg_err

        tg_ext = types.ModuleType("telegram.ext")
        tg_ext.ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=object)
        tg_ext.JobQueue = object
        tg_ext.Application = object
        tg_ext.AIORateLimiter = object
        tg_ext.CommandHandler = object
        tg_ext.CallbackQueryHandler = object
        sys.modules["telegram.ext"] = tg_ext

    try:
        import psycopg  # noqa: F401
    except ModuleNotFoundError:
        pg = types.ModuleType("psycopg")
        pg.errors = types.SimpleNamespace(UndefinedTable=Exception)
        sys.modules["psycopg"] = pg
        pg_pool = types.ModuleType("psycopg_pool")
        pg_pool.AsyncConnectionPool = types.SimpleNamespace(check_connection=None)
        sys.modules["psycopg_pool"] = pg_pool

    try:
        import httpx  # noqa: F401
    except ModuleNotFoundError:
        hx = types.ModuleType("httpx")
        hx.AsyncClient = object
        sys.modules["httpx"] = hx

    try:
        import PIL  # noqa: F401
    except ModuleNotFoundError:
        pil = types.ModuleType("PIL")
        pil_img = types.ModuleType("PIL.Image")
        pil_draw = types.ModuleType("PIL.ImageDraw")
        pil_font = types.ModuleType("PIL.ImageFont")
        pil_img.Image = object
        pil_draw.ImageDraw = object
        pil_font.ImageFont = object
        pil.Image = pil_img
        pil.ImageDraw = pil_draw
        pil.ImageFont = pil_font
        sys.modules["PIL"] = pil
        sys.modules["PIL.Image"] = pil_img
        sys.modules["PIL.ImageDraw"] = pil_draw
        sys.modules["PIL.ImageFont"] = pil_font


def test_syntax_and_package_isolation() -> None:
    assert not (ROOT / "bot" / "Dockerfile").exists(), "bot/Dockerfile should be removed"
    assert not (ROOT / "bot" / "webhook_server.py").exists(), "webhook_server.py should be removed"

    for pkg_name, other_pkg in (("app", "bot"), ("bot", "app")):
        folder = ROOT / pkg_name
        for py_file in folder.rglob("*.py"):
            if "tests" in py_file.parts:
                continue
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(other_pkg), (
                            f"{py_file} cross-imports {alias.name}"
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(other_pkg), (
                        f"{py_file} cross-imports {node.module}"
                    )


def test_sql_parameterization_in_bot_db() -> None:
    source = (ROOT / "bot" / "db.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="bot/db.py")
    # Ensure no f-string inside conn.execute(...) interpolates anything except `where_sql`
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
        ):
            sql_arg = node.args[0]
            if isinstance(sql_arg, ast.JoinedStr):
                for val in sql_arg.values:
                    if isinstance(val, ast.FormattedValue):
                        assert isinstance(val.value, ast.Name) and val.value.id == "where_sql", (
                            f"Unsafe f-string interpolation in conn.execute: {ast.dump(val)}"
                        )


def test_render_direct_telegram_push_and_cutoff_idempotency() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.auth import get_system_settings_model
    from app.config import settings
    from app.database import Base
    from app.models import Match, MatchStatus, Team, User
    from app.routers.admin import (
        admin_generate_season_fixtures,
        admin_override_match,
        admin_update_settings,
    )
    from app.routers.matches import submit_match_score, verify_match_score
    from app.schemas import (
        AdminMatchOverrideIn,
        GenerateFixturesIn,
        MatchSubmitIn,
        MatchVerifyIn,
        PlayerStatIn,
        SystemSettingsUpdateIn,
    )
    from app.seed import hash_password, seed_initial_data
    from app.services import bot_webhook
    from app.services.scheduler import enforce_expired_match_deadlines
    from app.services.standings import calculate_standings

    _install_lightweight_bot_stubs_if_missing()
    from bot.db import compute_standings_from_records

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    bot_webhook.set_webhook_session_factory(Session)

    db = Session()
    seed_initial_data(db)

    admin = db.query(User).filter(User.is_admin == True).first()  # noqa: E712
    players = []
    for i in range(1, 7):
        u = User(
            name=f"Player {i}",
            efootball_username=f"p{i}_ef",
            hashed_password=hash_password("pass1234"),
            is_admin=False,
        )
        db.add(u)
        players.append(u)
    db.commit()
    for p in players:
        db.refresh(p)

    t1 = Team(season_id=1, name="Alpha FC", leader_id=players[0].id, player1_id=players[0].id, player2_id=players[1].id)
    t2 = Team(season_id=1, name="Beta United", leader_id=players[2].id, player1_id=players[2].id, player2_id=players[3].id)
    t3 = Team(season_id=1, name="Gamma City", leader_id=players[4].id, player1_id=players[4].id, player2_id=players[5].id)
    db.add_all([t1, t2, t3])
    db.commit()

    tg_calls = []
    next_msg_id = 100

    class DummyTgResp:
        def __init__(self, payload_obj):
            self._raw = json.dumps(payload_obj).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_tg_urlopen(req, timeout=20):
        nonlocal next_msg_id
        method = req.full_url.rsplit("/", 1)[-1]
        if method == "sendPhoto":
            raw_str = req.data.decode("utf-8", errors="ignore")
            tg_calls.append((method, {"caption": raw_str}))
            next_msg_id += 1
            return DummyTgResp({"ok": True, "result": {"message_id": next_msg_id}})
        body = json.loads(req.data.decode("utf-8"))
        tg_calls.append((method, body))
        if method == "sendMessage":
            next_msg_id += 1
            return DummyTgResp({"ok": True, "result": {"message_id": next_msg_id}})
        return DummyTgResp({"ok": True, "result": True})

    settings.TELEGRAM_BOT_TOKEN = "123456:TEST_TOKEN"
    settings.TELEGRAM_GROUP_CHAT_ID = "-10099887766"
    settings.APP_PUBLIC_URL = "https://pel.onrender.com"

    with patch("urllib.request.urlopen", side_effect=fake_tg_urlopen):
        # 1. Generate fixtures -> season_reset + MW1 scoreboard sent & pinned!
        admin_generate_season_fixtures(
            GenerateFixturesIn(round_robin_multiplier=2, matches_per_week=1),
            _admin=admin,
            db=db,
        )
        bot_webhook._executor.submit(lambda: None).result(timeout=5)
        methods = [m for m, _ in tg_calls]
        assert methods == ["sendMessage", "pinChatMessage"], methods
        assert "Matchweek 1 — Live Scoreboard" in tg_calls[0][1]["text"]

        # Link Player 3 (Away player) in bot_player_links to verify tg://user?id=... tagging
        mw1_match = db.query(Match).filter(Match.matchweek == 1).first()
        away_pid = mw1_match.away_team.player1_id
        home_pid = mw1_match.home_team.player1_id
        home_user = db.query(User).filter(User.id == home_pid).first()
        away_user = db.query(User).filter(User.id == away_pid).first()
        db.execute(
            text(
                "INSERT INTO bot_player_links (telegram_user_id, app_user_id, efootball_username) VALUES (777001, :uid, :ef)"
            ),
            {"uid": away_pid, "ef": away_user.efootball_username},
        )
        db.commit()

        # 2. Submit score -> sendMessage (with URL button + Away tag) + editMessageText (pinned board!)
        tg_calls.clear()
        submit_match_score(
            mw1_match.id,
            MatchSubmitIn(
                home_score=2,
                away_score=1,
                player_stats=[
                    PlayerStatIn(user_id=home_pid, total_points=1600, goals=2, assists=0)
                ],
            ),
            current_user=home_user,
            db=db,
        )
        bot_webhook._executor.submit(lambda: None).result(timeout=5)
        assert [m for m, _ in tg_calls] == ["sendMessage", "editMessageText"]
        assert "tg://user?id=777001" in tg_calls[0][1]["text"]
        assert "reply_markup" in tg_calls[0][1]

        # 3. Away disputes -> sendMessage + editMessageText
        tg_calls.clear()
        verify_match_score(
            mw1_match.id,
            MatchVerifyIn(action="dispute"),
            current_user=away_user,
            db=db,
        )
        bot_webhook._executor.submit(lambda: None).result(timeout=5)
        assert [m for m, _ in tg_calls] == ["sendMessage", "editMessageText"]
        assert "Disputed" in tg_calls[0][1]["text"]

        # 4. Admin overrides to ACCEPTED -> Official Match Result + MW1 Recap (1 match/week with 3 teams!)
        tg_calls.clear()
        admin_override_match(
            mw1_match.id,
            AdminMatchOverrideIn(
                home_score=2,
                away_score=1,
                status=MatchStatus.ACCEPTED,
                player_stats=[
                    PlayerStatIn(user_id=home_pid, total_points=1600, goals=2, assists=0)
                ],
            ),
            _admin=admin,
            db=db,
        )
        bot_webhook._executor.submit(lambda: None).result(timeout=5)
        sent_texts = [
            b.get("text") or b.get("caption", "")
            for m, b in tg_calls
            if m in ("sendMessage", "sendPhoto")
        ]
        assert any("Official Match Result" in t for t in sent_texts)
        assert any("Matchweek 1 Complete!" in t for t in sent_texts)

        # 5. Retroactive Admin override on already-ACCEPTED match -> "⚖️ Admin Score Override" & NO duplicate recap!
        tg_calls.clear()
        admin_override_match(
            mw1_match.id,
            AdminMatchOverrideIn(
                home_score=3,
                away_score=1,
                status=MatchStatus.ACCEPTED,
                player_stats=[
                    PlayerStatIn(user_id=home_pid, total_points=1750, goals=3, assists=0)
                ],
            ),
            _admin=admin,
            db=db,
        )
        bot_webhook._executor.submit(lambda: None).result(timeout=5)
        sent_texts = [b["text"] for m, b in tg_calls if m == "sendMessage"]
        assert len(sent_texts) == 1 and "Admin Score Override" in sent_texts[0]

        # 6. Test 5-tier H2H Standings Parity between `app` and `bot`
        app_rows = [r.model_dump() for r in calculate_standings(db)]
        teams_dicts = [
            {
                "id": t.id,
                "name": t.name,
                "leader_name": t.leader.name if t.leader else None,
                "player1": {"id": t.player1.id, "name": t.player1.name, "efootball_username": t.player1.efootball_username},
                "player2": {"id": t.player2.id, "name": t.player2.name, "efootball_username": t.player2.efootball_username},
            }
            for t in db.query(Team).all()
        ]
        official_dicts = [
            {
                "home_team_id": m.home_team_id,
                "away_team_id": m.away_team_id,
                "home_score": m.home_score,
                "away_score": m.away_score,
            }
            for m in db.query(Match).filter(Match.status.in_((MatchStatus.ACCEPTED, MatchStatus.AUTO_DRAWN))).all()
        ]
        bot_rows = compute_standings_from_records(teams_dicts, official_dicts)
        assert app_rows == bot_rows, f"Mismatch:\n{app_rows}\nvs\n{bot_rows}"

        # 7. Test Zero-Clash Idempotency when Bot Fallback updates DB while Render has cached settings!
        _ = get_system_settings_model(db)  # Warm Render's RAM cache at MW=1
        past_dt = datetime.now(timezone.utc) - timedelta(hours=1)
        future_dt = datetime.now(timezone.utc) + timedelta(days=5)
        for m in db.query(Match).all():
            if m.matchweek == 1:
                m.deadline = past_dt
            elif m.matchweek == 2:
                m.deadline = past_dt
                m.status = MatchStatus.AUTO_DRAWN  # Simulate Bot fallback already auto-drew MW2!
                m.home_score = 0
                m.away_score = 0
            else:
                m.deadline = future_dt
        # Simulate Bot fallback already advanced current_matchweek to 3 and recorded mw_3_started
        db.execute(text("UPDATE system_settings SET value = '3' WHERE key = 'current_matchweek'"))
        db.execute(text("INSERT INTO bot_announced_events (event_key) VALUES ('mw_3_started')"))
        db.commit()

        tg_calls.clear()
        count = enforce_expired_match_deadlines(db)
        bot_webhook._executor.submit(lambda: None).result(timeout=5)
        assert count == 0, f"Expected 0 duplicate auto-draws, got {count}"
        assert get_system_settings_model(db).current_matchweek == 3
        assert tg_calls == [], f"Expected 0 duplicate Telegram calls, got {tg_calls}"

        # 8. Admin changes cutoff time -> edits pinned scoreboard if present
        admin_update_settings(
            SystemSettingsUpdateIn(week_end_time_ist="22:00:00"),
            _admin=admin,
            db=db,
        )
        bot_webhook._executor.submit(lambda: None).result(timeout=5)

    settings.TELEGRAM_BOT_TOKEN = ""
    settings.TELEGRAM_GROUP_CHAT_ID = ""
    settings.APP_PUBLIC_URL = ""
    db.close()


def test_bot_formatters_callbacks_and_scheduler() -> None:
    _install_lightweight_bot_stubs_if_missing()

    from bot.db import PlayerLink
    from bot.formatters import (
        format_deadline_reminder,
        format_h2h_card,
        format_matchweek_recap,
        format_matchweek_scoreboard,
        format_mvp_card,
        format_my_fixtures,
        format_standings_table,
    )
    from bot.handlers.commands import (
        build_h2h_team_keyboard,
        build_unclaimed_link_keyboard,
        match_team_fuzzy,
    )
    from bot.jobs.reminders import schedule_matchweek_jobs

    standings_html = format_standings_table(
        [
            {
                "position": 1,
                "team_name": "Super Long Team Name FC",
                "played": 10,
                "won": 8,
                "drawn": 1,
                "lost": 1,
                "goal_difference": 14,
                "points": 25,
            }
        ]
    )
    for line in standings_html.split("<pre>")[1].split("</pre>")[0].splitlines():
        assert len(line) <= 38

    players = [
        {
            "user_id": i,
            "name": f"Player Number {i} <script>",
            "efootball_username": f"ef_very_long_username_number_{i}",
            "matches_played": 5,
            "total_points": i * 100,
            "goals": i % 4,
            "assists": i % 3,
            "avg_points": float(i * 20),
        }
        for i in range(1, 32)
    ]
    sys_cfg = {"track_points": True, "track_goals": True, "track_assists": True}
    mvp_html, mvp_kb = format_mvp_card(players, sys_cfg, tab="pts", page=0)
    assert mvp_kb is not None and len(mvp_kb.inline_keyboard) == 2
    for line in mvp_html.split("<pre>")[1].split("</pre>")[0].splitlines():
        assert len(line) <= 38

    kb_link = build_unclaimed_link_keyboard(9876543210, players, page=0)
    assert len(kb_link.inline_keyboard) > 0
    teams = [
        {"id": 1, "name": "Real Madrid 2v2"},
        {"id": 2, "name": "FC Barcelona 2v2"},
        {"id": 3, "name": "Manchester City"},
    ]
    kb_h2h = build_h2h_team_keyboard(9876543210, teams, step=2, team1_id=1)
    assert all("1:1" not in btn.callback_data for row in kb_h2h.inline_keyboard for btn in row)
    assert match_team_fuzzy("barca", teams)["id"] == 2

    links_map = {
        1: PlayerLink(
            telegram_user_id=555001,
            app_user_id=1,
            telegram_username=None,
            efootball_username="p1_ef",
            linked_at=datetime.now(timezone.utc),
        ),
        2: PlayerLink(
            telegram_user_id=555002,
            app_user_id=2,
            telegram_username="bob_tg",
            efootball_username="p2_ef",
            linked_at=datetime.now(timezone.utc),
        ),
    }
    now_utc = datetime.now(timezone.utc)
    dl_iso = (now_utc + timedelta(hours=30)).isoformat()
    sample_matches = [
        {
            "id": 10,
            "matchweek": 2,
            "home_team_id": 1,
            "home_team_name": "Real Madrid 2v2",
            "away_team_id": 2,
            "away_team_name": "FC Barcelona 2v2",
            "home_score": 0,
            "away_score": 0,
            "status": "auto_drawn",
            "deadline": dl_iso,
            "home_players": [{"id": 1, "name": "Alice", "efootball_username": "p1_ef"}],
            "away_players": [{"id": 2, "name": "Bob", "efootball_username": "p2_ef"}],
            "player_stats": [],
        }
    ]
    board = format_matchweek_scoreboard(2, sample_matches, links_map)
    assert 'tg://user?id=555001' in board

    # Verify /my uses plain message blocks and NEVER tags opponents
    my_txt = format_my_fixtures(2, sample_matches, 1, links_map)
    assert "FC Barcelona 2v2" in my_txt
    assert "Opponents:" in my_txt and "tg://user?id=" not in my_txt

    recap_all_draw = format_matchweek_recap(2, sample_matches, sys_cfg, links_map)
    assert "No decisive wins" in recap_all_draw
    assert "Player of the Week: <i>N/A</i>" in recap_all_draw
    assert "Top Scorer (Week): <i>N/A</i>" in recap_all_draw
    assert "Top Assister (Week): <i>N/A</i>" in recap_all_draw

    recap_with_stats = format_matchweek_recap(
        2,
        [
            {
                **sample_matches[0],
                "status": "accepted",
                "home_score": 3,
                "away_score": 1,
                "player_stats": [
                    {"user_id": 1, "user_name": "Alice", "efootball_username": "p1_ef", "total_points": 1500, "goals": 2, "assists": 1},
                    {"user_id": 2, "user_name": "Bob", "efootball_username": "p2_ef", "total_points": 1200, "goals": 1, "assists": 2},
                ],
            }
        ],
        sys_cfg,
        links_map,
    )
    assert "Top Scorer (Week): <a href=\"tg://user?id=555001\">Alice</a> (2)" in recap_with_stats
    assert "Top Assister (Week): <a href=\"tg://user?id=555002\">Bob</a> (2)" in recap_with_stats

    h2h_empty = format_h2h_card(teams[0], teams[1], sample_matches)
    assert "No official completed matches" in h2h_empty

    pending_and_sub = [
        {**sample_matches[0], "status": "pending"},
        {**sample_matches[0], "id": 11, "status": "submitted", "home_score": 2, "away_score": 1},
    ]
    rem_txt = format_deadline_reminder(2, "24 Hours", dl_iso, pending_and_sub, links_map)
    assert rem_txt is not None
    assert "Unplayed Matches" in rem_txt and "Awaiting Away Verification" in rem_txt

    class DummyJob:
        def __init__(self, name):
            self.name = name
            self.removed = False

        def schedule_removal(self):
            self.removed = True

    class DummyJobQueue:
        def __init__(self):
            self._jobs = []

        def jobs(self):
            return [j for j in self._jobs if not j.removed]

        def run_once(self, callback, when, name, data=None):
            job = DummyJob(name)
            self._jobs.append(job)
            return job

    jq = DummyJobQueue()
    # 30 hours left -> schedules -24h, -8.5h, and +5s wakeup
    assert schedule_matchweek_jobs(jq, 2, pending_and_sub, now_utc=now_utc) == 3
    # 10 hours left -> -24h already passed, so schedules -8.5h and +5s wakeup
    dl_10h = (now_utc + timedelta(hours=10)).isoformat()
    assert schedule_matchweek_jobs(
        jq, 2, [{**sample_matches[0], "status": "pending", "deadline": dl_10h}], now_utc=now_utc
    ) == 2
    assert any("8_5h" in j.name for j in jq.jobs())
    # 5 hours left -> -8.5h already passed, so schedules only +5s wakeup
    dl_5h = (now_utc + timedelta(hours=5)).isoformat()
    assert schedule_matchweek_jobs(
        jq, 2, [{**sample_matches[0], "status": "pending", "deadline": dl_5h}], now_utc=now_utc
    ) == 1

    # Post-cutoff sleep/wake catch-up detection
    from bot.jobs.reminders import has_unhandled_expired_cutoff

    dl_past = (now_utc - timedelta(minutes=15)).isoformat()
    assert has_unhandled_expired_cutoff(
        2, [{**sample_matches[0], "status": "pending", "deadline": dl_past}], now_utc=now_utc
    )
    assert has_unhandled_expired_cutoff(
        2,
        [
            {**sample_matches[0], "matchweek": 2, "status": "accepted", "deadline": dl_past},
            {**sample_matches[0], "matchweek": 3, "status": "pending", "deadline": dl_5h},
        ],
        now_utc=now_utc,
    )
    assert not has_unhandled_expired_cutoff(
        2, [{**sample_matches[0], "matchweek": 2, "status": "accepted", "deadline": dl_past}], now_utc=now_utc
    )


if __name__ == "__main__":
    test_syntax_and_package_isolation()
    test_sql_parameterization_in_bot_db()
    test_render_direct_telegram_push_and_cutoff_idempotency()
    test_bot_formatters_callbacks_and_scheduler()
    print("ALL RENDER + FADEHOST 24/7 BOT TESTS PASSED")
