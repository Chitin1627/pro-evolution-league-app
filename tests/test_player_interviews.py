"""Unit & integration tests for post-match player interviews (app + commentary_bot)."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

# Isolate from local .env database URL before importing app modules
os.environ["DATABASE_URL"] = "sqlite://"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings as app_settings
from app.database import Base
from app.models import Match, MatchStat, MatchStatus, Season, SeasonPlayer, Team, User
from app.serializers import serialize_match
from app.services import bot_webhook, interview_push
from commentary_bot.config import QuietHoursConfig, Settings
from commentary_bot.db.state_store import InterviewRecord, MemoryStateStore
from commentary_bot.features.player_interview.context import (
    MatchPlayerContext,
    is_forfeit_match,
    select_interview_responders,
)
from commentary_bot.features.player_interview.listener import InterviewListener
from commentary_bot.features.player_interview.transcriber import TranscriptionResult


def _make_player(
    uid: int,
    name: str,
    side: str,
    pts: int,
    g: int,
    a: int,
    tg_id=None,
) -> MatchPlayerContext:
    return MatchPlayerContext(
        app_user_id=uid,
        name=name,
        efootball_username=f"{name.lower()}_ef",
        team_id=1 if side == "home" else 2,
        team_name="Home FC" if side == "home" else "Away FC",
        side=side,
        match_points=pts,
        match_goals=g,
        match_assists=a,
        telegram_user_id=tg_id,
        telegram_username=f"{name.lower()}_tg" if tg_id is not None else None,
    )


class _DummyStat:
    def __init__(self, pts: int, g: int, a: int) -> None:
        self.total_points = pts
        self.goals = g
        self.assists = a


class TestResponderSelection(unittest.TestCase):
    def test_decisive_match_picks_three_distinct_linked_players(self) -> None:
        players = [
            _make_player(1, "Alice", "home", pts=80, g=2, a=1, tg_id=101),
            _make_player(2, "Bob", "home", pts=55, g=1, a=0, tg_id=102),
            _make_player(3, "Carol", "away", pts=40, g=1, a=0, tg_id=103),
            _make_player(4, "Dave", "away", pts=25, g=0, a=0, tg_id=104),
        ]
        assigned = select_interview_responders(players, home_score=3, away_score=1)
        self.assertEqual(len(assigned), 3)
        self.assertEqual([r.role_slot for r in assigned], ["winner", "loser", "standout_or_underperformer"])
        self.assertEqual(assigned[0].player.name, "Alice")  # top winning performer
        self.assertEqual(assigned[1].player.name, "Dave")   # 0 G+A lowest pts loser
        self.assertEqual(len({r.player.app_user_id for r in assigned}), 3)

    def test_draw_match_picks_home_away_and_remaining_extreme(self) -> None:
        players = [
            _make_player(1, "HomeStar", "home", pts=78, g=2, a=0, tg_id=201),
            _make_player(2, "HomeQuiet", "home", pts=30, g=0, a=0, tg_id=202),
            _make_player(3, "AwayStar", "away", pts=75, g=1, a=1, tg_id=203),
            _make_player(4, "AwayAvg", "away", pts=55, g=1, a=0, tg_id=204),
        ]
        assigned = select_interview_responders(players, home_score=2, away_score=2)
        self.assertEqual([r.role_slot for r in assigned], ["home_rep", "away_rep", "standout_or_underperformer"])
        self.assertEqual(assigned[0].player.name, "HomeStar")
        self.assertEqual(assigned[1].player.name, "AwayStar")
        self.assertEqual(assigned[2].player.name, "HomeQuiet")  # sharpest diff from avg 59.5

    def test_partial_linked_players_assigns_all_three_to_linked(self) -> None:
        players = [
            _make_player(1, "Unlinked1", "home", pts=90, g=3, a=0, tg_id=None),
            _make_player(2, "LinkedHome", "home", pts=50, g=0, a=1, tg_id=302),
            _make_player(3, "LinkedAway", "away", pts=40, g=0, a=0, tg_id=303),
            _make_player(4, "Unlinked2", "away", pts=20, g=0, a=0, tg_id=None),
        ]
        assigned = select_interview_responders(players, home_score=3, away_score=0)
        self.assertEqual(len(assigned), 3)
        self.assertTrue(all(r.player.telegram_user_id is not None for r in assigned))

    def test_zero_linked_players_returns_empty(self) -> None:
        players = [
            _make_player(1, "P1", "home", pts=70, g=2, a=0, tg_id=None),
            _make_player(2, "P2", "home", pts=50, g=0, a=1, tg_id=None),
            _make_player(3, "P3", "away", pts=40, g=1, a=0, tg_id=None),
            _make_player(4, "P4", "away", pts=30, g=0, a=0, tg_id=None),
        ]
        self.assertEqual(select_interview_responders(players, home_score=2, away_score=1), [])

    def test_forfeit_detection(self) -> None:
        self.assertTrue(is_forfeit_match(3, 0, [_DummyStat(0, 0, 0) for _ in range(4)]))
        self.assertTrue(is_forfeit_match(0, 3, []))
        self.assertFalse(is_forfeit_match(3, 0, [_DummyStat(70, 2, 1), _DummyStat(50, 1, 0)]))
        self.assertFalse(is_forfeit_match(2, 2, [_DummyStat(0, 0, 0) for _ in range(4)]))


class TestAppInterviewPush(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS bot_player_links (
                        telegram_user_id   INTEGER PRIMARY KEY,
                        app_user_id        INTEGER UNIQUE NOT NULL,
                        telegram_username  TEXT,
                        efootball_username TEXT NOT NULL
                    )
                    """
                )
            )
            season = Season(season_number=1, name="Season 1", is_active=True)
            db.add(season)
            db.flush()

            users = [
                User(name="Pratyush", efootball_username="prat_ef", hashed_password="x", is_admin=False),
                User(name="Gaurav", efootball_username="gaurav_ef", hashed_password="x", is_admin=False),
                User(name="Rohan", efootball_username="rohan_ef", hashed_password="x", is_admin=False),
                User(name="Vikram", efootball_username="vikram_ef", hashed_password="x", is_admin=False),
            ]
            db.add_all(users)
            db.flush()
            for u in users:
                db.add(SeasonPlayer(season_id=season.id, user_id=u.id))

            t1 = Team(season_id=season.id, name="Alpha FC", player1_id=users[0].id, player2_id=users[1].id)
            t2 = Team(season_id=season.id, name="Beta FC", player1_id=users[2].id, player2_id=users[3].id)
            db.add_all([t1, t2])
            db.flush()

            # Prior H2H match (MW1)
            m1 = Match(
                season_id=season.id,
                matchweek=1,
                home_team_id=t2.id,
                away_team_id=t1.id,
                home_score=1,
                away_score=1,
                status=MatchStatus.ACCEPTED,
            )
            # Target accepted match (MW2)
            m2 = Match(
                season_id=season.id,
                matchweek=2,
                home_team_id=t1.id,
                away_team_id=t2.id,
                home_score=3,
                away_score=1,
                status=MatchStatus.ACCEPTED,
            )
            # Auto-drawn match (MW3) — should be skipped
            m3 = Match(
                season_id=season.id,
                matchweek=3,
                home_team_id=t1.id,
                away_team_id=t2.id,
                home_score=0,
                away_score=0,
                status=MatchStatus.AUTO_DRAWN,
            )
            db.add_all([m1, m2, m3])
            db.flush()

            for u, pts, g, a in (
                (users[0], 60, 1, 0),
                (users[1], 50, 0, 1),
                (users[2], 62, 1, 0),
                (users[3], 48, 0, 1),
            ):
                db.add(MatchStat(season_id=season.id, match_id=m1.id, user_id=u.id, total_points=pts, goals=g, assists=a))

            for u, pts, g, a in (
                (users[0], 85, 2, 1),
                (users[1], 55, 1, 0),
                (users[2], 45, 1, 0),
                (users[3], 22, 0, 0),
            ):
                db.add(MatchStat(season_id=season.id, match_id=m2.id, user_id=u.id, total_points=pts, goals=g, assists=a))

            for idx, u in enumerate(users, start=1):
                db.execute(
                    text(
                        "INSERT INTO bot_player_links (telegram_user_id, app_user_id, telegram_username, efootball_username) "
                        "VALUES (:tg, :uid, :tgu, :ef)"
                    ),
                    {"tg": 1000 + idx, "uid": u.id, "tgu": f"{u.name.lower()}_tg", "ef": u.efootball_username},
                )
            db.commit()

            self.season_id = season.id
            self.m2_id = m2.id
            self.m3_id = m3.id

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_context_and_dispatch_sends_three_tagged_messages_and_is_idempotent(self) -> None:
        with self.SessionLocal() as db:
            ctx = interview_push.build_match_interview_context(db, self.m2_id)
            self.assertIsNotNone(ctx)
            assert ctx is not None
            self.assertEqual(len(ctx["responders"]), 3)
            self.assertEqual(len(ctx["h2h_current_season"]), 1)
            self.assertEqual(ctx["standings"]["total_teams"], 2)
            self.assertTrue(all(p["is_newcomer"] is False for p in ctx["players"]))
            lb = ctx["leaderboard_watch"]
            self.assertEqual(lb["top_mvp"][0]["name"], "Pratyush")
            self.assertEqual(lb["top_scorers"][0]["name"], "Pratyush")
            ranks_by_name = {r["name"]: r for r in lb["match_players_ranks"]}
            self.assertEqual(ranks_by_name["Pratyush"]["mvp_rank"], 1)
            self.assertEqual(ranks_by_name["Pratyush"]["mvp_gap_to_1st"], 0)
            self.assertGreater(ranks_by_name["Vikram"]["mvp_gap_to_1st"], 0)
            self.assertEqual(ctx["responders"][0]["player"]["name"], "Pratyush")
            self.assertEqual(ctx["responders"][0]["player"]["telegram_user_id"], 1001)
            self.assertEqual(ctx["responders"][1]["player"]["name"], "Vikram")
            self.assertEqual(ctx["responders"][1]["player"]["telegram_user_id"], 1004)
            # AUTO_DRAWN match must be skipped
            self.assertIsNone(interview_push.build_match_interview_context(db, self.m3_id))

        sent_messages = []
        stored_rows = []
        fake_existing = set()

        def fake_sender(token, chat_id, text_html):
            mid = 500 + len(sent_messages)
            sent_messages.append((chat_id, text_html, mid))
            return mid

        def fake_has_existing(_conn, sid, mid):
            return (sid, mid) in fake_existing

        def fake_insert(_conn, rows):
            for r in rows:
                fake_existing.add((r["season_id"], r["match_id"]))
                stored_rows.append(r)

        def fake_gen(context, _api_keys):
            return (
                [
                    {"role_slot": r["role_slot"], "angle": "test_angle", "question": f"Question for {r['player']['name']}?"}
                    for r in context["responders"]
                ],
                "fake-gemini",
            )

        class _FakeConn:
            def close(self) -> None:
                pass

        with (
            patch.object(app_settings, "COMMENTARY_BOT_TOKEN", "fake-token"),
            patch.object(app_settings, "COMMENTARY_CHAT_ID", "-100999"),
            patch.object(app_settings, "STATE_DATABASE_URL", "postgresql://u:p@host/db"),
            patch.object(app_settings, "GEMINI_API_KEY", "fake-key"),
            patch("app.services.interview_push.time.sleep", return_value=None),
        ):
            ok1 = interview_push.dispatch_match_interview(
                self.m2_id,
                season_id=self.season_id,
                session_factory=self.SessionLocal,
                state_db_opener=lambda _url: _FakeConn(),
                has_existing_fn=fake_has_existing,
                insert_rows_fn=fake_insert,
                question_generator=fake_gen,
                message_sender=fake_sender,
            )
            self.assertTrue(ok1)
            self.assertEqual(len(sent_messages), 3)
            self.assertEqual(len(stored_rows), 3)
            self.assertIn('tg://user?id=1001', sent_messages[0][1])
            self.assertIn('tg://user?id=1004', sent_messages[1][1])
            self.assertEqual({r["telegram_message_id"] for r in stored_rows}, {500, 501, 502})

            # Second run must be idempotent (0 new messages)
            ok2 = interview_push.dispatch_match_interview(
                self.m2_id,
                season_id=self.season_id,
                session_factory=self.SessionLocal,
                state_db_opener=lambda _url: _FakeConn(),
                has_existing_fn=fake_has_existing,
                insert_rows_fn=fake_insert,
                question_generator=fake_gen,
                message_sender=fake_sender,
            )
            self.assertTrue(ok2)
            self.assertEqual(len(sent_messages), 3)

    def test_emit_match_accepted_triggers_interview_even_without_league_bot_push(self) -> None:
        with self.SessionLocal() as db:
            m2 = db.query(Match).filter(Match.id == self.m2_id).first()
            match_out = serialize_match(db, m2)
            with (
                patch("app.services.bot_webhook.is_telegram_push_configured", return_value=False),
                patch("app.services.bot_webhook.emit_match_interview") as mock_emit,
            ):
                bot_webhook.emit_match_accepted(db, match_out, is_update=False)
                mock_emit.assert_called_once_with(self.m2_id, season_id=self.season_id)

                mock_emit.reset_mock()
                bot_webhook.emit_match_accepted(db, match_out, is_update=True)
                mock_emit.assert_not_called()


class _FakeTelegramSender:
    def __init__(self) -> None:
        self.downloaded = []
        self.reactions = []

    async def download_file_bytes(self, file_id: str):
        self.downloaded.append(file_id)
        return b"fake-ogg-bytes", f"voice/{file_id}.oga"

    async def set_message_reaction(self, message_id: int, emoji: str = "🎙️") -> bool:
        self.reactions.append((message_id, emoji))
        return True


class _FakeTranscriber:
    def __init__(self) -> None:
        self.calls = 0

    async def transcribe_and_translate(self, audio_bytes: bytes, mime_type: str) -> TranscriptionResult:
        self.calls += 1
        return TranscriptionResult(
            transcript_original="Bhai match mast tha.",
            transcript_english="Bro, the match was awesome.",
            transcription_model="gemini-transcribe-1 (key #1)",
            translation_model="gemini-3.5-flash-lite (key #1)",
        )


class TestInterviewListener(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = Settings(
            telegram_bot_token="fake-token",
            telegram_chat_id=-100123456,
            league_database_url="postgresql://unused",
            state_database_url="postgresql://unused",
            gemini_api_keys={1: "fake-key"},
            tweet_card_image_override=None,
            trigger_on_boot=False,
            quiet_hours=QuietHoursConfig(enabled=True, start_hour_ist=2, end_hour_ist=8),
            global_min_gap_minutes=60,
            inactive_season_poll_hours=12.0,
        )
        self.store = MemoryStateStore()
        self.sender = _FakeTelegramSender()
        self.transcriber = _FakeTranscriber()
        self.listener = InterviewListener(
            settings=self.settings,
            state_store=self.store,
            telegram_sender=self.sender,  # type: ignore[arg-type]
            transcriber=self.transcriber,  # type: ignore[arg-type]
            config={"reply_window_hours": 168, "reaction_emoji": "🎙️"},
        )
        await self.store.save_interview_questions(
            [
                InterviewRecord(
                    season_id=1,
                    match_id=42,
                    matchweek=2,
                    question_index=1,
                    role_slot="winner",
                    home_team_id=1,
                    home_team_name="Alpha FC",
                    away_team_id=2,
                    away_team_name="Beta FC",
                    home_score=3,
                    away_score=1,
                    target_app_user_id=10,
                    target_player_name="Pratyush",
                    target_team_id=1,
                    target_team_name="Alpha FC",
                    target_telegram_user_id=1361847858,
                    target_telegram_username="Chitin1627",
                    question_text="Great brace — how did it feel?",
                    telegram_chat_id=-100123456,
                    telegram_message_id=9001,
                    asked_at=datetime.now(timezone.utc),
                )
            ]
        )

    async def test_rejects_wrong_user_and_untracked_and_accepts_tagged_user_once(self) -> None:
        # Wrong Telegram user replying to tracked question
        res_wrong = await self.listener.handle_message(
            {
                "message_id": 9010,
                "chat": {"id": -100123456},
                "from": {"id": 999999, "username": "intruder"},
                "reply_to_message": {"message_id": 9001},
                "voice": {"file_id": "f_wrong", "mime_type": "audio/ogg", "duration": 8},
            }
        )
        self.assertIsNone(res_wrong)
        self.assertEqual(self.transcriber.calls, 0)

        # Untracked message ID
        res_untracked = await self.listener.handle_message(
            {
                "message_id": 9011,
                "chat": {"id": -100123456},
                "from": {"id": 1361847858, "username": "Chitin1627"},
                "reply_to_message": {"message_id": 7777},
                "voice": {"file_id": "f_other", "mime_type": "audio/ogg", "duration": 5},
            }
        )
        self.assertIsNone(res_untracked)
        self.assertEqual(self.transcriber.calls, 0)

        # Authorized tagged user replying to question 9001
        res_ok = await self.listener.handle_message(
            {
                "message_id": 9012,
                "chat": {"id": -100123456},
                "from": {"id": 1361847858, "username": "Chitin1627"},
                "reply_to_message": {"message_id": 9001},
                "voice": {"file_id": "f_real", "mime_type": "audio/ogg", "duration": 12},
            }
        )
        self.assertEqual(res_ok, 1)
        self.assertEqual(self.transcriber.calls, 1)
        self.assertEqual(self.sender.reactions, [(9012, "🎙️")])

        saved = await self.store.get_interview_by_message_id(9001)
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved.status, "answered")
        self.assertEqual(saved.transcript_original, "Bhai match mast tha.")
        self.assertEqual(saved.transcript_english, "Bro, the match was awesome.")

        # Duplicate voice reply from the same user must be ignored
        res_dup = await self.listener.handle_message(
            {
                "message_id": 9013,
                "chat": {"id": -100123456},
                "from": {"id": 1361847858, "username": "Chitin1627"},
                "reply_to_message": {"message_id": 9001},
                "voice": {"file_id": "f_dup", "mime_type": "audio/ogg", "duration": 4},
            }
        )
        self.assertIsNone(res_dup)
        self.assertEqual(self.transcriber.calls, 1)

    async def test_expired_reply_window_ignored(self) -> None:
        await self.store.save_interview_questions(
            [
                InterviewRecord(
                    season_id=1,
                    match_id=43,
                    matchweek=1,
                    question_index=1,
                    role_slot="winner",
                    home_team_id=1,
                    home_team_name="Alpha FC",
                    away_team_id=2,
                    away_team_name="Beta FC",
                    home_score=2,
                    away_score=0,
                    target_app_user_id=10,
                    target_player_name="Pratyush",
                    target_team_id=1,
                    target_team_name="Alpha FC",
                    target_telegram_user_id=1361847858,
                    question_text="Old question?",
                    telegram_chat_id=-100123456,
                    telegram_message_id=9002,
                    asked_at=datetime.now(timezone.utc) - timedelta(hours=200),
                )
            ]
        )
        res = await self.listener.handle_message(
            {
                "message_id": 9020,
                "chat": {"id": -100123456},
                "from": {"id": 1361847858, "username": "Chitin1627"},
                "reply_to_message": {"message_id": 9002},
                "voice": {"file_id": "f_old", "mime_type": "audio/ogg", "duration": 5},
            }
        )
        self.assertIsNone(res)
        self.assertEqual(self.transcriber.calls, 0)


class TestHaterCentralInterviewIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_state_store_hater_central_usage_tracking_and_parser(self) -> None:
        from commentary_bot.features.hater_central.feature import HaterCentralFeature
        from commentary_bot.features.hater_central.parser import parse_llm_json
        from commentary_bot.features.hater_central.prompts import build_stage2_writer_brief

        # Startup validation of updated pipeline.yaml + persona.yaml
        HaterCentralFeature().validate_startup()

        store = MemoryStateStore()
        saved = await store.save_interview_questions(
            [
                InterviewRecord(
                    season_id=1,
                    match_id=223,
                    matchweek=5,
                    question_index=1,
                    role_slot="loser",
                    home_team_id=4,
                    home_team_name="NOT PAID ENOUGH",
                    away_team_id=1,
                    away_team_name="Galaxy11",
                    home_score=3,
                    away_score=1,
                    target_app_user_id=4,
                    target_player_name="gaurav",
                    target_team_id=1,
                    target_team_name="Galaxy11",
                    target_telegram_user_id=1326526651,
                    question_text="Masking a team collapse?",
                    telegram_message_id=1750,
                )
            ]
        )
        iv_id = saved[0].id
        assert iv_id is not None
        await store.record_interview_answer(
            iv_id,
            reply_message_id=1754,
            responder_telegram_user_id=1326526651,
            responder_telegram_username="GauravChanda",
            audio_file_id="f1",
            audio_mime_type="audio/ogg",
            audio_duration_sec=35,
            transcript_original="Hindi text",
            transcript_english="Show some respect to us, bro.",
            transcription_model="gemini-transcribe-1",
            translation_model="gemini-3.5-flash-lite",
        )

        unused_before = await store.get_recent_answered_interviews(
            season_id=1, limit=5, unused_by_hater_central_only=True
        )
        self.assertEqual(len(unused_before), 1)
        self.assertEqual(unused_before[0].id, iv_id)

        await store.mark_interviews_used_by_hater_central([iv_id])
        unused_after = await store.get_recent_answered_interviews(
            season_id=1, limit=5, unused_by_hater_central_only=True
        )
        self.assertEqual(unused_after, [])

        # Parser extracts used_interview_ids
        parsed = parse_llm_json(
            '{"scratchpad":"x","text":"Hater Central (@TheHaterCentral) · 3m\\nRoast text\\n💬 10 🔁 2 ❤️ 50",'
            '"primary_targets":["player:gaurav"],"focal_targets":["player:gaurav"],'
            '"slander_names":{"gaurav":"Cry-rav"},"angle":"interview_receipts",'
            '"format_style":"narrative_roast","used_interview_ids":[5, "invalid", 5]}',
            default_format="narrative_roast",
        )
        self.assertEqual(parsed.used_interview_ids, (5,))
        self.assertEqual(parsed.angle, "interview_receipts")

        # Stage 2 writer brief includes VERIFIED_PLAYER_INTERVIEW_QUOTES
        brief = build_stage2_writer_brief(
            current_matchweek=5,
            max_official_mw=5,
            candidate_leads=[],
            preferred_format="narrative_roast",
            excluded_targets=[],
            excluded_angles=[],
            recent_posts=[],
            recent_slander_names={},
            dossier=[],
            interview_quotes=[{"interview_id": iv_id, "player": "gaurav", "english_quote": "Show some respect to us, bro."}],
        )
        self.assertIn("<VERIFIED_PLAYER_INTERVIEW_QUOTES>", brief)
        self.assertIn("Show some respect to us, bro.", brief)

    async def test_pundits_interview_usage_tracking_and_payload(self) -> None:
        from commentary_bot.features.pundits.feature import PunditsFeature, _extract_debate_payload

        PunditsFeature().validate_startup()

        store = MemoryStateStore()
        saved = await store.save_interview_questions(
            [
                InterviewRecord(
                    season_id=1,
                    match_id=223,
                    matchweek=5,
                    question_index=1,
                    role_slot="winner",
                    home_team_id=4,
                    home_team_name="NOT PAID ENOUGH",
                    away_team_id=1,
                    away_team_name="Galaxy11",
                    home_score=3,
                    away_score=1,
                    target_app_user_id=7,
                    target_player_name="PRIYANK",
                    target_team_id=4,
                    target_team_name="NOT PAID ENOUGH",
                    target_telegram_user_id=1229964080,
                    question_text="Back-to-back hat-tricks?",
                    telegram_message_id=1749,
                )
            ]
        )
        iv_id = saved[0].id
        assert iv_id is not None
        await store.record_interview_answer(
            iv_id,
            reply_message_id=1752,
            responder_telegram_user_id=1229964080,
            responder_telegram_username="priyank_truestar",
            audio_file_id="f2",
            audio_mime_type="audio/ogg",
            audio_duration_sec=29,
            transcript_original="Hindi text",
            transcript_english="I am a master at long balls.",
            transcription_model="gemini-transcribe-1",
            translation_model="gemini-3.5-flash-lite",
        )

        unused_before = await store.get_recent_answered_interviews(
            season_id=1, limit=5, unused_by_pundits_only=True
        )
        self.assertEqual(len(unused_before), 1)

        await store.mark_interviews_used_by_pundits([iv_id])
        unused_after = await store.get_recent_answered_interviews(
            season_id=1, limit=5, unused_by_pundits_only=True
        )
        self.assertEqual(unused_after, [])

        turns, meta = _extract_debate_payload(
            '{"headline":"Long Ball Master","subtitle":"Priyank fires back","turns":[{"speaker":"Kate","text":"Welcome back.","pause_after_ms":280,"interrupt":false}],"used_interview_ids":[4, "bad", 4]}'
        )
        self.assertEqual(len(turns), 1)
        self.assertEqual(meta["used_interview_ids"], (4,))


if __name__ == "__main__":
    unittest.main()
