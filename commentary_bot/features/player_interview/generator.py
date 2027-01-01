"""Dynamic post-match interview question generator & sender (used by CLI/scripts)."""

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from google import genai
from google.genai import types

from commentary_bot.config import Settings
from commentary_bot.db.league_reader import fetch_player_links
from commentary_bot.db.snapshot import load_season_snapshot
from commentary_bot.db.state_store import InterviewRecord, StateStore
from commentary_bot.delivery.telegram import TelegramSender
from commentary_bot.features.player_interview.context import (
    MatchInterviewDossier,
    build_snapshot_match_dossier,
    format_interview_question_html,
    load_interview_config,
)

logger = logging.getLogger(__name__)

DEFAULT_QUESTION_MODELS: Tuple[Tuple[str, float], ...] = (
    ("gemini-3.8-flash", 0.85),
    ("gemini-3.6-flash", 0.85),
    ("gemini-3.5-flash-lite", 0.80),
)

QUESTION_SYSTEM_PROMPT = (
    "You are the official press officer and chief instigator for a competitive 2v2 eFootball league "
    "hosted in a Telegram group. Given the verified match dossier JSON, write exactly 3 sharp, "
    "banter-heavy interview questions — one for each entry in `assigned_questions`, in the exact "
    "same order (question_index 1, 2, 3).\n\n"
    "### Tone & Conciseness\n"
    "- Post-match Premier League press conference meets football Twitter banter: witty, observant, slightly provocative, grounded in real data.\n"
    "- Keep EVERY question concise: 1–2 short, punchy sentences max (~25–35 words). Players reply on Telegram — no long-winded setups.\n"
    "- Never ask generic clichés ('How do you feel about the win?', 'What are your thoughts?').\n"
    "- Do NOT generate rapid-fire questions or 'tag someone' prompts.\n"
    "- No numbering prefixes, no markdown, no HTML tags, no emojis.\n\n"
    "### Question Categories (pick the sharpest fit per responder from the data)\n"
    "1. Post-Match Touchline (Result-Driven): thrashings, thrillers, shock upsets, defensive collapses, comebacks.\n"
    "2. 2v2 Dressing Room & Chemistry: subtle carry accusations (big points gap between partners), playmaker vs. finisher debates, blame for conceded goals.\n"
    "3. Stat-Driven 'Gotcha': cardio merchants (high points, 0G/0A), pure poachers (high goals, ~0 assists), sudden point drops vs. season average, droughts.\n"
    "4. Tactical & eFootball Gameplay Banter: playful excuse-bait (scripting, lag, cursor switching, parking the bus, through-ball spam) — NEVER invent fake in-game telemetry.\n"
    "5. Head-to-Head & Rivalry History: losing streaks against this duo, revenge arcs, living rent-free across matchweeks or seasons.\n"
    "6. Season & League Narratives: title race pressure, wooden spoon (last place) avoidance, dark horses, veterans vs. newcomers (`is_newcomer`).\n"
    "7. Milestone & Award Watch: individual leaderboard races (MVP points, Golden Boot goals, Playmaker assists) using `leaderboard_watch` ranks & gaps to #1.\n\n"
    "### Strict Output Constraints\n"
    "- Only reference stats, scores, ranks, and names explicitly present in `<VERIFIED_MATCH_DOSSIER>`. Never hallucinate numbers.\n"
    "- Address the interviewee directly ('you' / their name).\n"
    "- Return STRICT JSON as an array of 3 objects with no extra filler:\n"
    '  [{"question_index": 1, "role_slot": "...", "angle": "short_snake_case", "question": "..."}, ...]'
)


def _fallback_questions(dossier: MatchInterviewDossier) -> Tuple[List[Dict[str, str]], str]:
    out: List[Dict[str, str]] = []
    scoreline = f"{dossier.home_team_name} {dossier.home_score}-{dossier.away_score} {dossier.away_team_name}"
    for r in dossier.responders:
        p = r.player
        if r.role_slot == "winner":
            q = (
                f"After finishing {scoreline} with {p.match_goals}G {p.match_assists}A and {p.match_points} points, "
                f"do you feel {p.team_name} are finally hitting peak form this season?"
            )
            angle = "winner_reaction"
        elif r.role_slot == "loser":
            q = (
                f"That {scoreline} loss leaves questions to answer after you posted "
                f"{p.match_goals}G {p.match_assists}A ({p.match_points} pts). What went wrong out there?"
            )
            angle = "loser_accountability"
        elif r.role_slot in ("home_rep", "away_rep"):
            q = (
                f"It ended {scoreline} with you recording {p.match_goals}G {p.match_assists}A ({p.match_points} pts). "
                f"Does a point feel like a gain or two points dropped?"
            )
            angle = "draw_verdict"
        else:
            q = (
                f"You finished {scoreline} on {p.match_points} points ({p.match_goals}G {p.match_assists}A) "
                f"while averaging {p.season_avg_points:.1f} this season. How do you explain today's display?"
            )
            angle = "form_check"
        out.append(
            {
                "question_index": str(r.question_index),
                "role_slot": r.role_slot,
                "angle": angle,
                "question": q,
            }
        )
    return out, "fallback_template"


def _parse_questions_json(raw_text: str, expected_count: int) -> Optional[List[Dict[str, str]]]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
    except Exception:
        return None
    if not isinstance(parsed, list) or len(parsed) != expected_count:
        return None

    normalized: List[Dict[str, str]] = []
    for idx, item in enumerate(parsed, start=1):
        if not isinstance(item, dict):
            return None
        q = str(item.get("question") or "").strip()
        if not q:
            return None
        normalized.append(
            {
                "question_index": str(idx),
                "role_slot": str(item.get("role_slot") or ""),
                "angle": str(item.get("angle") or "match_reaction").strip()[:60],
                "question": q,
            }
        )
    return normalized


def _generate_questions_sync(
    dossier: MatchInterviewDossier,
    api_keys: Mapping[int, str],
    config: Optional[Mapping[str, Any]] = None,
) -> Tuple[List[Dict[str, str]], str]:
    key_pairs = [(int(k), str(v).strip()) for k, v in sorted(api_keys.items()) if str(v).strip()]
    if not key_pairs:
        return _fallback_questions(dossier)

    cfg = dict(config or {})
    raw_models = cfg.get("question_models")
    models: List[Tuple[str, float]] = []
    if isinstance(raw_models, Sequence) and raw_models:
        for entry in raw_models:
            if isinstance(entry, Mapping) and entry.get("model"):
                models.append((str(entry["model"]).strip(), float(entry.get("temperature", 0.85))))
    if not models:
        models = list(DEFAULT_QUESTION_MODELS)

    user_prompt = (
        f"{QUESTION_SYSTEM_PROMPT}\n\n"
        f"<VERIFIED_MATCH_DOSSIER>\n{json.dumps(dossier.to_prompt_payload(), ensure_ascii=False, indent=2)}\n</VERIFIED_MATCH_DOSSIER>"
    )

    for model, temperature in models:
        for key_id, api_key in key_pairs:
            try:
                client = genai.Client(api_key=api_key)
                response = client.models.generate_content(
                    model=model,
                    contents=[user_prompt],
                    config=types.GenerateContentConfig(
                        temperature=temperature,
                        response_mime_type="application/json",
                    ),
                )
                parsed = _parse_questions_json(response.text or "", len(dossier.responders))
                if parsed is not None:
                    return parsed, f"{model} (key #{key_id})"
                logger.warning(
                    "Invalid interview JSON from %s (key #%d); trying next candidate.",
                    model,
                    key_id,
                )
            except Exception as exc:
                logger.warning(
                    "Interview question generation failed with %s (key #%d): %s",
                    model,
                    key_id,
                    exc,
                )

    return _fallback_questions(dossier)


async def generate_and_send_match_interviews(
    settings: Settings,
    state_store: StateStore,
    telegram_sender: Optional[TelegramSender],
    match_id: int,
    *,
    season_id: Optional[int] = None,
    allowed_players: Optional[Sequence[str]] = None,
    dry_run: bool = False,
    force: bool = False,
) -> List[InterviewRecord]:
    """Build dossier, generate 3 targeted questions, optionally send 3 HTML messages & store rows."""
    cfg = load_interview_config()
    snapshot = await load_season_snapshot(
        settings.league_database_url,
        check_season_live=False,
        season_id=season_id,
        include_previous_season=True,
    )
    if snapshot is None:
        logger.warning("No league snapshot available for match %s.", match_id)
        return []

    links_by_user = await fetch_player_links(settings.league_database_url)
    if allowed_players:
        allowed_set = {
            str(name).strip().lstrip("@").lower()
            for name in allowed_players
            if str(name).strip()
        }
        if allowed_set:
            filtered_links = {}
            for uid, link in links_by_user.items():
                player = snapshot.players_by_id.get(uid)
                candidates = {
                    (player.name if player else "").strip().lower(),
                    (player.efootball_username if player else "").strip().lstrip("@").lower(),
                    (link.efootball_username or "").strip().lstrip("@").lower(),
                    (link.telegram_username or "").strip().lstrip("@").lower(),
                }
                if candidates & allowed_set:
                    filtered_links[uid] = link
            links_by_user = filtered_links

    dossier = build_snapshot_match_dossier(snapshot, match_id, links_by_user)
    if dossier is None:
        logger.info("Match %s skipped for player interview (not accepted, forfeit, or no linked players).", match_id)
        return []

    if not dry_run and not force:
        if await state_store.has_interviews_for_match(dossier.season_id, dossier.match_id):
            logger.info("Match %s (season %s) already has interviews; skipping.", dossier.match_id, dossier.season_id)
            return []

    questions, model_used = await asyncio.to_thread(
        _generate_questions_sync,
        dossier,
        settings.gemini_api_keys,
        cfg,
    )

    now_utc = datetime.now(timezone.utc)
    context_summary = dossier.to_context_summary()
    records_to_save: List[InterviewRecord] = []

    for responder, q_item in zip(dossier.responders, questions):
        q_text = q_item["question"]
        q_angle = q_item.get("angle") or "match_reaction"
        html_msg = format_interview_question_html(
            question_index=responder.question_index,
            total_questions=len(dossier.responders),
            dossier=dossier,
            responder=responder,
            question_text=q_text,
        )

        tg_msg_id: Optional[int] = None
        if not dry_run:
            if telegram_sender is None:
                raise RuntimeError("telegram_sender is required when dry_run=False.")
            tg_msg_id = await telegram_sender.send_message(html_msg, parse_mode="HTML")
            if responder.question_index < len(dossier.responders):
                await asyncio.sleep(0.5)

        records_to_save.append(
            InterviewRecord(
                season_id=dossier.season_id,
                season_key=dossier.season_key,
                match_id=dossier.match_id,
                matchweek=dossier.matchweek,
                question_index=responder.question_index,
                role_slot=responder.role_slot,
                home_team_id=dossier.home_team_id,
                home_team_name=dossier.home_team_name,
                away_team_id=dossier.away_team_id,
                away_team_name=dossier.away_team_name,
                home_score=dossier.home_score,
                away_score=dossier.away_score,
                target_app_user_id=responder.player.app_user_id,
                target_player_name=responder.player.name,
                target_team_id=responder.player.team_id,
                target_team_name=responder.player.team_name,
                target_telegram_user_id=responder.player.telegram_user_id,
                target_telegram_username=responder.player.telegram_username,
                question_text=q_text,
                question_angle=q_angle,
                context_summary=context_summary,
                generator_model=model_used,
                telegram_chat_id=settings.telegram_chat_id if not dry_run else None,
                telegram_message_id=tg_msg_id,
                status="awaiting_reply",
                asked_at=now_utc,
            )
        )

    if dry_run:
        return records_to_save

    return await state_store.save_interview_questions(records_to_save)
