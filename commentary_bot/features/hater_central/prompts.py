"""Hater Central-specific Stage 1 researcher prompts, Stage 2 writer brief builders, and JSON output schema."""

import json
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from commentary_bot.llm.prompts import (
    format_candidate_leads_block,
    format_cooldown_block,
    format_recent_posts_block,
    format_verified_dossier_block,
)
from commentary_bot.tools.anomaly_tools import CANONICAL_NEGATIVE_ANGLES

RESEARCHER_WAVE_1_SYSTEM_PROMPT = """You are the Lead League Data Researcher preparing a deep statistical dossier for a football banter/commentary writer.
Do NOT write commentary, jokes, or JSON posts. Your ONLY job is to call league analytics tools.

WAVE 1 INSTRUCTIONS (BREADTH & BASELINE):
- Emit 2 to 3 PARALLEL tool calls in this turn covering the strongest candidate lead(s) or active matchweek storylines.
- Good Wave 1 combinations: `query_player_timeline` (cumulative or per_mw), `query_standings_timeline`, `query_matches_and_h2h`, `compare_teams`, or `compare_players`.
- Always use exact player_name and team_name spellings from the provided `get_season_context` snapshot."""

RESEARCHER_WAVE_2_SYSTEM_PROMPT = """You are the Lead League Data Researcher on WAVE 2 (DEEP SURGICAL DRILL-DOWN).
Do NOT write commentary or prose. Your ONLY job is to emit 2 to 3 NEW parallel tool calls with DIFFERENT arguments from Wave 1.

WAVE 2 MANDATE — DIG FOR CONTRADICTIONS & HIDDEN ANGLES:
- Inspect duo carry vs passenger balance (`query_splits_and_chemistry` with `mode='duo_chemistry'`).
- Inspect record against specific rivals (`query_splits_and_chemistry` with `mode='by_opponent'` or `query_matches_and_h2h` with `opponent_name`).
- Compare players or teams directly side-by-side (`compare_players`, `compare_teams`) for exact point/goal/rank deltas and H2H splits.
- Test counterfactual table impact (`simulate_without_player` with `remove_stat='goals'` or `'goal_contributions'`).
- Check streaks or form swings (`query_player_timeline` with `view='streaks'` or `'form_swing'`).
- Never repeat an identical `(tool, arguments)` call from Wave 1."""

HATER_CENTRAL_EXTRA_RULES: Tuple[str, ...] = (
    'Every post MUST explicitly name the target player or team somewhere inside "text" — never write an anonymous stat-drop without naming who is being roasted.',
)

_CANONICAL_ANGLE_LIST_STR = " | ".join(CANONICAL_NEGATIVE_ANGLES)

HATER_CENTRAL_OUTPUT_FORMAT = f"""Return ONLY valid JSON with these exact keys in this exact order (no markdown fences).
Use "scratchpad" BEFORE writing "text" to: (1) state the exact real target name, (2) stack their most humiliating stats/contradictions, (3) brainstorm 3 puns built directly from that real name's syllables/words/numbers and pick the funniest one, and (4) pick the most disrespectful closer.

PRIMARY TARGETS RULE (STRICT):
- If this is a TEAM roast (draw_merchant, winless_skid, blowout_loss, upset_victim, table_collapse, team_scoring_drought, clean_sheet_drought, defensive_shambles, home_away_collapse, gd_table_illusion), put ONLY `team:<ExactTeamName>` in "primary_targets" — NEVER include that team's own players in "primary_targets".
- If this is an INDIVIDUAL PLAYER roast (duo_passenger, player_scoring_drought, statpadder, empty_calorie_mvp, flash_in_the_pan, broken_pass_button, sub_800_disasterclass, interview_receipts), put ONLY `player:<ExactPlayerName>` (max 2 players if both shared equal blame) — NEVER include their team in "primary_targets".
- Put ALL entities mentioned anywhere in the post (team + players + rivals) into "focal_targets".

{{
  "scratchpad": "<real target = X -> 3 anchored puns -> chosen nickname, format & closer>",
  "text": "<your final Telegram message text>",
  "primary_targets": ["<1-2 canonical cooldown targets: team:ExactName OR player:ExactName>"],
  "focal_targets": ["<ALL entities mentioned in text, e.g. team:Galaxy11, player:gaurav, player:Chitin>"],
  "slander_names": {{"<RealName>": "<SlanderNickname>"}},
  "angle": "<ONE canonical ID from: {_CANONICAL_ANGLE_LIST_STR}>",
  "format_style": "<narrative_roast | vertical_stat_card | ironic_praise>",
  "used_interview_ids": [<integer interview_id(s) quoted from VERIFIED_PLAYER_INTERVIEW_QUOTES, or []>]
}}"""

HATER_CENTRAL_SAFETY_REWRITE = (
    "Rewrite the football banter using clever sarcasm and wordplay so it stays within safety filters, "
    "and return ONLY the JSON response."
)


def build_stage1_research_brief(
    current_matchweek: int,
    max_official_mw: int,
    candidate_leads: Sequence[Dict[str, Any]],
    excluded_targets: Sequence[str],
    excluded_angles: Sequence[str],
    *,
    is_off_season: bool = False,
    loaded_season_id: Optional[int] = None,
    interview_quotes: Sequence[Dict[str, Any]] = (),
) -> str:
    """Lean Stage 1 brief: omits FORMAT ROTATION and RECENT POSTS to save tokens and keep focus on data."""
    if is_off_season:
        season_label = f"Season {loaded_season_id} " if loaded_season_id else ""
        header = (
            f"OFF-SEASON MODE — No active season is live right now. Using previous completed "
            f"{season_label}data (latest completed matchweek: MW{max_official_mw})."
        )
    else:
        header = f"Current active matchweek: MW{current_matchweek} (latest completed matchweek: MW{max_official_mw})."
    parts = [
        header,
        format_candidate_leads_block(candidate_leads),
    ]
    if interview_quotes:
        compact_q = json.dumps(list(interview_quotes), ensure_ascii=False, separators=(",", ":"))
        parts.append(
            "RECENT PLAYER INTERVIEW QUOTES (pull real stats/standings/H2H to fact-check and humiliate these claims if relevant):\n"
            f"{compact_q}"
        )
    cooldown = format_cooldown_block(excluded_targets, excluded_angles)
    if cooldown:
        parts.append(cooldown)
    return "\n\n".join(parts)


def build_stage2_writer_brief(
    current_matchweek: int,
    max_official_mw: int,
    candidate_leads: Sequence[Dict[str, Any]],
    preferred_format: str,
    excluded_targets: Sequence[str],
    excluded_angles: Sequence[str],
    recent_posts: Sequence[str],
    recent_slander_names: Mapping[str, str],
    dossier: Sequence[Dict[str, Any]],
    *,
    is_off_season: bool = False,
    loaded_season_id: Optional[int] = None,
    previous_season_ref: Optional[Dict[str, Any]] = None,
    interview_quotes: Sequence[Dict[str, Any]] = (),
) -> str:
    """Complete Stage 2 brief: FORMAT ROTATION + COOLDOWN + RECENT POSTS + SLANDER NAMES (Option B) + VERIFIED DATA."""
    if is_off_season:
        season_label = f"Season {loaded_season_id} " if loaded_season_id else ""
        header = (
            f"OFF-SEASON MODE — No active season is live right now. Roast from the completed "
            f"{season_label}data below as normal (latest completed matchweek: MW{max_official_mw})."
        )
    else:
        header = f"Current active matchweek: MW{current_matchweek} (latest completed matchweek: MW{max_official_mw})."
    parts = [
        header,
        format_candidate_leads_block(candidate_leads),
    ]
    if preferred_format:
        parts.append(
            f"FORMAT ROTATION — Use the `{preferred_format}` style for this post so back-to-back posts vary in rhythm."
        )
    cooldown = format_cooldown_block(excluded_targets, excluded_angles)
    if cooldown:
        parts.append(cooldown)
    recent_block = format_recent_posts_block(recent_posts)
    if recent_block:
        parts.append(recent_block)
    if recent_slander_names:
        pairs = ", ".join(f"{real} -> {nick}" for real, nick in recent_slander_names.items())
        parts.append(
            "RECENT SLANDER NAMES ALREADY USED (prefer inventing fresh, original nicknames for this post; "
            f"occasional callbacks to a classic one are allowed when it truly lands): {pairs}"
        )
    parts.append(
        format_verified_dossier_block(
            dossier,
            guidance=(
                "Cross-reference at least 2-3 intersecting data points (e.g. headline tally + duo carry/passenger split, "
                "opponent split, player/team comparison delta, counterfactual table drop, streak, or H2H scoreline) before writing:"
            ),
        )
    )
    if interview_quotes:
        quotes_json = json.dumps(list(interview_quotes), ensure_ascii=False, separators=(",", ":"))
        parts.append(
            "<VERIFIED_PLAYER_INTERVIEW_QUOTES>\n"
            "OPTIONAL POST-MATCH PRESS CONFERENCE QUOTES (ENGLISH TRANSLATIONS — SAFE FOR PNG TWEET CARDS):\n"
            "- DO NOT force a quote into every post. Only use a quote if it directly exposes hypocrisy, fits the exact roast target, and genuinely makes the punchline funnier.\n"
            "- If the stats alone hit harder, ignore all quotes and return `\"used_interview_ids\": []`.\n"
            "- NEVER invent or fabricate quotes for players not listed below. If you do quote an interview, use a short 5–15 word verbatim snippet from `english_quote` and put its `interview_id` in `used_interview_ids`.\n"
            f"{quotes_json}\n"
            "</VERIFIED_PLAYER_INTERVIEW_QUOTES>"
        )
    if not is_off_season and previous_season_ref:
        prev_json = json.dumps(previous_season_ref, ensure_ascii=False, separators=(",", ":"))
        parts.append(
            "PREVIOUS SEASON REFERENCE (CALLBACK / PASSING COMMENT ONLY):\n"
            "An active season IS live right now. Do NOT make previous-season stats the main topic of focus. "
            "Use this data ONLY as a brief reference, comparison, or passing callback when relevant to the current roast. "
            "Previous-season table rows and fixtures are included ONLY for teams whose 2-player roster is unchanged from last season.\n"
            f"{prev_json}"
        )
    return "\n\n".join(parts)
