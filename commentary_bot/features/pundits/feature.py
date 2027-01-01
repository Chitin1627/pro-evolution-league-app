"""Phase 3: Pundit Studio Debate — League Tools -> Gemini JSON Script -> Hugging Face Voice Studio MP3."""

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import random
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from google.genai import types
import yaml

from commentary_bot.config import Settings
from commentary_bot.db.snapshot import SeasonSnapshot, build_previous_season_reference
from commentary_bot.db.state_store import InterviewRecord, StateStore
from commentary_bot.delivery.hf_tts import (
    DEFAULT_ALLOWED_SPEAKERS,
    DEFAULT_HF_SPACE_URL,
    HFVoiceStudioClient,
    sanitize_hf_turns,
)
from commentary_bot.features.base import BaseFeature, FeatureResult
from commentary_bot.features.models import FeaturePipeline, StagePolicy
from commentary_bot.features.pundits.poster_card import (
    pick_most_controversial_quote,
    render_pundits_poster,
)
from commentary_bot.llm.prompts import format_recent_posts_block
from commentary_bot.llm.runner import GeminiRunner
from commentary_bot.tools.anomaly_tools import (
    BUCKET_MATCH_DRAMA,
    BUCKET_PLAYER_SPLITS,
    BUCKET_TEAM_TRENDS,
    CANONICAL_NEGATIVE_ANGLES,
    CANONICAL_POSITIVE_ANGLES,
    normalize_canonical_angle,
    scan_anomalies,
)
from commentary_bot.tools.registry import build_gemini_tools

logger = logging.getLogger(__name__)

PERSONAS_PATH = Path(__file__).resolve().parent / "personas.yaml"

ALL_CANONICAL_ANGLES = (
    frozenset(CANONICAL_NEGATIVE_ANGLES)
    | frozenset(CANONICAL_POSITIVE_ANGLES)
    | frozenset({"interview_receipts"})
)
STORYLINE_BUCKETS: Tuple[str, ...] = (
    BUCKET_MATCH_DRAMA,
    BUCKET_PLAYER_SPLITS,
    BUCKET_TEAM_TRENDS,
)


def _build_upcoming_fixture_leads(snapshot: SeasonSnapshot, *, limit: int = 3) -> List[Dict[str, Any]]:
    """
    Build up to `limit` exciting upcoming unplayed fixture previews for the closing ~1/4
    segment of a pundit debate during an active season.
    Flags rival rematches, title/close-race clashes, and best-vs-best / worst-vs-worst player duels.
    """
    if not snapshot.season_live:
        return []

    unplayed = [
        m
        for m in snapshot.matches
        if m.status not in {"accepted", "auto_drawn"}
    ]
    if not unplayed:
        return []

    cur_mw = snapshot.current_matchweek
    window = [m for m in unplayed if m.matchweek in (cur_mw, cur_mw + 1)]
    if not window:
        next_mw = min(m.matchweek for m in unplayed)
        window = [m for m in unplayed if m.matchweek == next_mw]

    table_by_tid = {int(r["team_id"]): r for r in snapshot.latest_standings}
    player_rows = snapshot.player_timeline.get(snapshot.max_official_mw, [])
    player_by_uid = {int(r["user_id"]): r for r in player_rows}
    num_teams = max(1, len(snapshot.teams))
    num_players = max(1, len(player_rows))

    def _player_brief(uid: int) -> Dict[str, Any]:
        row = player_by_uid.get(uid) or {}
        p = snapshot.players_by_id.get(uid)
        return {
            "name": row.get("name") or (p.name if p else str(uid)),
            "mvp_rank": row.get("rank"),
            "points": row.get("total_points", 0),
            "goals": row.get("goals", 0),
            "assists": row.get("assists", 0),
        }

    leads: List[Dict[str, Any]] = []
    for m in window:
        home = snapshot.teams_by_id.get(m.home_team_id)
        away = snapshot.teams_by_id.get(m.away_team_id)
        if not home or not away:
            continue

        h_row = table_by_tid.get(m.home_team_id) or {}
        a_row = table_by_tid.get(m.away_team_id) or {}
        h_pos = int(h_row.get("position", num_teams))
        a_pos = int(a_row.get("position", num_teams))
        h_pts = int(h_row.get("points", 0))
        a_pts = int(a_row.get("points", 0))
        pts_gap = abs(h_pts - a_pts)

        h_players = [_player_brief(home.player1_id), _player_brief(home.player2_id)]
        a_players = [_player_brief(away.player1_id), _player_brief(away.player2_id)]

        h_ranks = [int(p["mvp_rank"]) for p in h_players if p.get("mvp_rank") is not None]
        a_ranks = [int(p["mvp_rank"]) for p in a_players if p.get("mvp_rank") is not None]
        top_cutoff = max(2, num_players // 4)
        bot_cutoff = max(top_cutoff + 1, num_players - max(2, num_players // 4) + 1)

        prior_h2h_matches = [
            om
            for om in snapshot.official_matches
            if {om.home_team_id, om.away_team_id} == {m.home_team_id, m.away_team_id}
        ]
        prior_h2h_scores = [
            f"MW{om.matchweek} {snapshot.teams_by_id[om.home_team_id].name} {om.home_score}-{om.away_score} {snapshot.teams_by_id[om.away_team_id].name}"
            for om in prior_h2h_matches
            if om.home_score is not None and om.away_score is not None
        ]

        tags: List[str] = []
        bonus = 0.0
        if h_pos <= max(2, num_teams // 2) and a_pos <= max(2, num_teams // 2):
            tags.append("top_of_table_clash")
            bonus += 18.0
        if h_pos > max(1, num_teams // 2) and a_pos > max(1, num_teams // 2):
            tags.append("bottom_battle")
            bonus += 10.0
        if h_ranks and a_ranks and min(h_ranks) <= top_cutoff and min(a_ranks) <= top_cutoff:
            tags.append("best_players_duel")
            bonus += 14.0
        if h_ranks and a_ranks and max(h_ranks) >= bot_cutoff and max(a_ranks) >= bot_cutoff:
            tags.append("worst_players_duel")
            bonus += 10.0
        if prior_h2h_matches:
            tags.append("rival_rematch")
            bonus += 12.0
        if pts_gap <= 3:
            tags.append("close_points_race")
            bonus += 8.0
        if m.matchweek == cur_mw:
            bonus += 8.0

        severity = round(min(99.0, 45.0 + bonus), 1)
        leads.append(
            {
                "matchweek": m.matchweek,
                "home_team": home.name,
                "home_pos": h_pos,
                "home_pts": h_pts,
                "home_players": h_players,
                "away_team": away.name,
                "away_pos": a_pos,
                "away_pts": a_pts,
                "away_players": a_players,
                "tags": tags or ["upcoming_fixture"],
                "prior_h2h": prior_h2h_scores,
                "severity": severity,
            }
        )

    leads.sort(key=lambda item: float(item.get("severity", 0.0)), reverse=True)
    return leads[:limit]


def _is_target_excluded(target_id: str, excluded_prefixed: set[str], excluded_team_names: set[str]) -> bool:
    """
    Compare canonical prefixed keys (`team:<name>` vs `player:<name>`, case-insensitive)
    so teams and players never collide. Only `match:` leads check team-name substrings.
    """
    if not target_id or not excluded_prefixed:
        return False
    low = target_id.strip().lower()
    if low in excluded_prefixed:
        return True
    if low.startswith("match:") and excluded_team_names:
        return any(t_name in low for t_name in excluded_team_names if len(t_name) >= 3)
    return False


def _pick_lead_from_buckets(leads: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Select 1 lead by first sampling 1 weighted representative per non-empty Storyline Bucket,
    then picking among those representatives (weighted by severity). Prevents high-volume
    buckets from drowning out other debate storylines.
    """
    if not leads:
        return None

    def _weight(item: Dict[str, Any]) -> float:
        return max(1.0, float(item.get("severity", 50.0)))

    by_bucket: Dict[str, List[Dict[str, Any]]] = {b: [] for b in STORYLINE_BUCKETS}
    overflow: List[Dict[str, Any]] = []
    for lead in leads:
        b = str(lead.get("bucket") or "")
        if b in by_bucket:
            by_bucket[b].append(lead)
        else:
            overflow.append(lead)

    representatives: List[Dict[str, Any]] = []
    for b in STORYLINE_BUCKETS:
        pool = by_bucket[b]
        if not pool:
            continue
        representatives.append(random.choices(pool, weights=[_weight(item) for item in pool], k=1)[0])

    final_pool = representatives or overflow or list(leads)
    return random.choices(final_pool, weights=[_weight(item) for item in final_pool], k=1)[0]

RESEARCHER_SYSTEM_PROMPT = """You are a football studio producer researching the single hottest, most debate-worthy storyline from verified eFootball league data.
Call tools in parallel to inspect match scores, 2v2 duo splits, player timelines, standings, and head-to-head trends around the candidate lead(s).
Every stat must come directly from tool output. Never invent scores, streaks, or player names."""


def _canonical_call_key(name: str, args: Dict[str, Any]) -> str:
    return f"{name}:{json.dumps(args or {}, sort_keys=True, default=str)}"


def _load_cast_profiles(allowed_speakers: Sequence[str]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
    raw = yaml.safe_load(PERSONAS_PATH.read_text(encoding="utf-8")) or {}
    anchor = raw.get("anchor") or {}
    all_pundits = [p for p in (raw.get("personas") or []) if p.get("name")]
    panel_rules = dict(raw.get("panel_rules") or {})

    wanted_low = {s.lower() for s in allowed_speakers}
    selected_pundits = [p for p in all_pundits if str(p.get("name", "")).lower() in wanted_low]

    if not anchor.get("name") or not selected_pundits:
        raise ValueError(
            f"personas.yaml is missing anchor or requested speakers {list(allowed_speakers)}. "
            f"Found pundits: {[p.get('name') for p in all_pundits]}"
        )
    return anchor, selected_pundits, panel_rules


def _format_cast_brief(
    anchor: Dict[str, Any],
    pundits: Sequence[Dict[str, Any]],
    *,
    allow_lore_target: Optional[str],
) -> str:
    blocks: List[str] = []
    va = anchor.get("voice_acting") or {}
    ms = anchor.get("moderation_style") or {}
    blocks.append(
        f"HOST: {anchor['name']} ({anchor.get('full_name', anchor['name'])})\n"
        f"- Archetype: {anchor.get('archetype', '')}\n"
        f"- Voice & phrasing: {va.get('dialect_and_phrasing', '')}\n"
        f"- Hosting style: {ms.get('opening_hook_style', '')} {ms.get('receipt_and_hypocrisy_check', '')}"
    )

    for p in pundits:
        pva = p.get("voice_acting") or {}
        fb = p.get("football_brain") or {}
        rh = p.get("rhetoric") or {}
        lore_line = (
            f"- Optional 1 brief career jab allowed against {p['name']}: {p.get('career_lore', '')}\n"
            if allow_lore_target == p["name"]
            else ""
        )
        blocks.append(
            f"PUNDIT: {p['name']} ({p.get('full_name', p['name'])})\n"
            f"- Archetype: {p.get('archetype', '')}\n"
            f"{lore_line}"
            f"- Voice & phrasing: {pva.get('dialect_and_phrasing', '')}\n"
            f"- Rhythm: {pva.get('sentence_rhythm', '')}\n"
            f"- Philosophy: {fb.get('core_philosophy', '')}\n"
            f"- Stat attitude: {fb.get('stat_attitude', '')}\n"
            f"- Contrarian angle: {fb.get('contrarian_defense_angle', '')}\n"
            f"- Roast style: {rh.get('humour_and_roast_style', '')}"
        )
    return "\n\n".join(blocks)


def _coerce_interview_ids(raw_ids: Any) -> Tuple[int, ...]:
    if not isinstance(raw_ids, (list, tuple, set)):
        return ()
    out: List[int] = []
    for item in raw_ids:
        try:
            val = int(item)
            if val > 0 and val not in out:
                out.append(val)
        except (TypeError, ValueError):
            continue
    return tuple(out)


def _extract_debate_payload(raw_text: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Parse Stage 2 Gemini JSON response.
    Supports either:
    - Preferred object: `{"headline", "subtitle", "controversial_quote": {"speaker", "text"}, "turns": [...], "used_interview_ids": [...]}`
    - Legacy plain array: `[...]`
    """
    text = (raw_text or "").strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        obj_start, obj_end = text.find("{"), text.rfind("}")
        arr_start, arr_end = text.find("["), text.rfind("]")
        if obj_start != -1 and obj_end > obj_start and (arr_start == -1 or obj_start < arr_start):
            parsed = json.loads(text[obj_start : obj_end + 1])
        elif arr_start != -1 and arr_end > arr_start:
            parsed = json.loads(text[arr_start : arr_end + 1])
        else:
            raise ValueError(f"LLM did not return valid debate JSON: {text[:300]}")

    if isinstance(parsed, dict) and isinstance(parsed.get("turns"), list):
        turns = [t for t in parsed["turns"] if isinstance(t, dict)]
        meta = {
            "headline": str(parsed.get("headline") or "").strip(),
            "subtitle": str(parsed.get("subtitle") or "").strip(),
            "controversial_quote": parsed.get("controversial_quote") if isinstance(parsed.get("controversial_quote"), dict) else {},
            "used_interview_ids": _coerce_interview_ids(parsed.get("used_interview_ids")),
        }
        return turns, meta
    if isinstance(parsed, list):
        return [t for t in parsed if isinstance(t, dict)], {}
    raise ValueError(f"Expected JSON object with 'turns' or list of turns, got {type(parsed).__name__}")


def _build_debate_prompts(
    anchor: Dict[str, Any],
    pundits: Sequence[Dict[str, Any]],
    allowed_speakers: Sequence[str],
    chosen_lead: Dict[str, Any],
    dossier: Sequence[Dict[str, Any]],
    recent_posts: Sequence[str],
    target_turns: Tuple[int, int],
    *,
    allow_lore_target: Optional[str],
    excluded_targets: Sequence[str] = (),
    excluded_angles: Sequence[str] = (),
    is_off_season: bool = False,
    loaded_season_id: Optional[int] = None,
    previous_season_ref: Optional[Dict[str, Any]] = None,
    upcoming_fixtures: Sequence[Dict[str, Any]] = (),
    interview_quotes: Sequence[Dict[str, Any]] = (),
) -> Tuple[str, str]:
    min_turns, max_turns = target_turns
    cast_brief = _format_cast_brief(anchor, pundits, allow_lore_target=allow_lore_target)
    dossier_json = json.dumps(list(dossier), ensure_ascii=False, separators=(",", ":"))
    lead_json = json.dumps(chosen_lead, ensure_ascii=False, separators=(",", ":"))
    recent_block = format_recent_posts_block(recent_posts)
    if recent_block:
        recent_block = "\n\n" + recent_block + "\n(Do NOT repeat the same topic framing or jokes.)"

    cooldown_lines: List[str] = []
    if excluded_targets:
        cooldown_lines.append(f"- Main-focus targets from the last debates: {', '.join(excluded_targets)}")
    if excluded_angles:
        cooldown_lines.append(f"- Topic angles from the last debates: {', '.join(excluded_angles)}")
    cooldown_block = ""
    if cooldown_lines:
        cooldown_block = (
            "\n\nRECENT MAIN-FOCUS COOLDOWN (you MAY mention these players/teams in passing for context, "
            "comparison, or callbacks, but do NOT make them the main focus of this debate):\n"
            + "\n".join(cooldown_lines)
        )

    lore_rule = (
        f"At most ONE brief career jab is allowed across the entire show (only toward {allow_lore_target})."
        if allow_lore_target
        else "Keep 100% of the heat and banter focused on THIS league's actual matches, stats, and players — no real-life managerial/trophy digs."
    )

    system_prompt = f"""You are the head showrunner writing an electric, hilarious, razor-sharp live TV football studio debate for an eFootball 2v2 league.
Your output goes directly into a Hugging Face TTS studio that speaks the exact JSON you return.

CAST PROFILES (USE ONLY THESE EXACT SPEAKER NAMES: {', '.join(allowed_speakers)}):
{cast_brief}

STRICT TTS & GROUNDING RULES:
1. Return ONLY a valid JSON object — NO markdown explanation outside the JSON — with this exact schema:
   {{
     "headline": "Short punchy 3-6 word debate headline (e.g. 'Is Siddhartha Hiding?')",
     "subtitle": "1 crisp stat-grounded sentence summarizing the debate stakes",
     "controversial_quote": {{"speaker": "Roy", "text": "exact spiciest line copied verbatim from turns below"}},
     "turns": [
       {{"speaker": "Kate|Thierry|Roy|Zlatan", "text": "1-2 punchy spoken sentences", "pause_after_ms": 350, "interrupt": false}}
     ],
     "used_interview_ids": [<integer interview_id(s) referenced from VERIFIED_PLAYER_INTERVIEW_QUOTES, or []>]
   }}
2. `turns` must contain {min_turns} to {max_turns} turn objects.
3. `speaker`: MUST be exactly one of {list(allowed_speakers)}.
4. `text`: SPOKEN WORDS ONLY.
   - NO `[laughs]`, `(sighs)`, `*emphasis*`, or stage directions.
   - NO ellipses (`...`), em-dashes (`—`), double hyphens (`--`), or hyphens inside names/scores (use commas, periods, and write `six zero` instead of `six-zero` so TTS does not pause awkwardly).
   - NO ALL-CAPS words for team/player names or emphasis inside `turns[].text` (write `Not Paid Enough` instead of `NOT PAID ENOUGH` so F5-TTS reads it as normal words, not acronyms).
   - Spell out numbers/years naturally for speech (e.g., "twenty twenty-six", "three two", "zero clean sheets").
   - PHONETIC FOREIGN NAMES: Inside `turns[].text` ONLY, write tricky foreign or non-English player/team/manager names using consistent, fused, hyphen-free English phonetic spellings (e.g., "Ibrahimovic" -> "Eebrahimovich", "Genghis Kahn" -> "Gengis Khan") so F5-TTS pronounces them naturally. Use the EXACT same spelling every time a name appears. Keep real spellings in `headline`, `subtitle`, and `controversial_quote` for the poster card.
5. `pause_after_ms`: integer between 250 and 320 (use 250 right before an `interrupt: true` turn, 280-320 for normal turns).
6. `interrupt`: boolean (`true` on ~3-5 sharp mid-debate cut-ins where a pundit jumps over the previous speaker, `false` otherwise).
7. All {len(allowed_speakers)} speakers MUST participate naturally, with Kate hosting, dropping verified stat receipts, and closing the show cleanly.
8. {lore_rule}
9. STRICT DATA GROUNDING: Every scoreline, rank, goal/assist count, streak, and MVP point total spoken on air MUST match the VERIFIED DOSSIER below verbatim.{cooldown_block}{recent_block}"""

    preview_block = ""
    if upcoming_fixtures:
        preview_turns = max(3, min(5, round(max_turns * 0.25)))
        upcoming_json = json.dumps(list(upcoming_fixtures), ensure_ascii=False, separators=(",", ":"))
        preview_block = (
            f"\n\nSHOW PACING — 3/4 MAIN DEBATE + 1/4 UPCOMING FIXTURE LOOKAHEAD:\n"
            f"- Spend the FIRST ~3/4 of the show debating the PRIMARY DEBATE ANGLE above.\n"
            f"- In the FINAL ~{preview_turns} turns (with Kate pivoting into a quick lookahead segment before closing), "
            f"have the panel hype 1-2 of the exciting UPCOMING UNPLAYED FIXTURES below — calling out rival rematches, "
            f"title/bottom battles, or best-vs-best / worst-vs-worst player duels — and throw out bold score predictions.\n"
            f"- These upcoming matches have NOT been played yet: NEVER invent a final score as if they already happened.\n"
            f"UPCOMING FIXTURES:\n{upcoming_json}"
        )

    season_mode_block = ""
    if is_off_season:
        season_label = f"Season {loaded_season_id} " if loaded_season_id else ""
        season_mode_block = (
            f"\n\nOFF-SEASON MODE: No active season is live right now. Base the debate on the "
            f"completed {season_label}data below as normal."
        )
    elif previous_season_ref:
        prev_json = json.dumps(previous_season_ref, ensure_ascii=False, separators=(",", ":"))
        season_mode_block = (
            "\n\nPREVIOUS SEASON REFERENCE (CALLBACK / PASSING COMMENT ONLY):\n"
            "An active season IS live right now. Do NOT make previous-season stats the main topic of focus. "
            "Use this data ONLY as a brief reference, comparison, or passing callback when relevant to the current debate. "
            "Previous-season table rows and fixtures are included ONLY for teams whose 2-player roster is unchanged from last season.\n"
            f"{prev_json}"
        )

    quotes_block = ""
    if interview_quotes:
        quotes_json = json.dumps(list(interview_quotes), ensure_ascii=False, separators=(",", ":"))
        quotes_block = (
            "\n\n<VERIFIED_PLAYER_INTERVIEW_QUOTES>\n"
            "OPTIONAL POST-MATCH PRESS CONFERENCE QUOTES (only bring up on air if genuinely relevant and funny):\n"
            "- DO NOT force quotes into the debate. Only cite a quote if it directly exposes hypocrisy or sharpens the banter on the topic.\n"
            "- If you quote one on air, paraphrase or speak the short English quote naturally (keeping TTS rules: no hyphens, no ALL-CAPS) and include its `interview_id` in `used_interview_ids`.\n"
            "- If no quote fits naturally, ignore all of them and return `\"used_interview_ids\": []`. NEVER invent quotes.\n"
            f"{quotes_json}\n"
            "</VERIFIED_PLAYER_INTERVIEW_QUOTES>"
        )

    user_prompt = (
        f"PRIMARY DEBATE ANGLE:\n{lead_json}\n\n"
        f"VERIFIED LEAGUE TOOL DOSSIER:\n{dossier_json}{quotes_block}{preview_block}{season_mode_block}\n\n"
        f"Write the JSON debate object ({min_turns}-{max_turns} turns) now."
    )
    return system_prompt, user_prompt


def _format_caption(
    headline: str,
    speakers: Sequence[str],
    turn_count: int,
    writer_model: str,
) -> str:
    del speakers, turn_count, writer_model
    return f"🎙️ Pundit Studio Debate — {headline}"


class PunditsFeature(BaseFeature):
    """Generates a grounded pundit debate MP3: league tools -> Gemini JSON script -> HF Voice Studio."""

    name = "pundits"

    def validate_startup(self) -> FeaturePipeline:
        pipeline = self.load_pipeline()
        speakers = tuple(str(s) for s in (pipeline.options.get("speakers") or DEFAULT_ALLOWED_SPEAKERS))
        _load_cast_profiles(speakers)
        pipeline.require_stage("tool")
        pipeline.require_stage("debate")
        return pipeline

    async def _gather_tool_dossier(
        self,
        chosen_lead: Dict[str, Any],
        snapshot: SeasonSnapshot,
        llm_runner: GeminiRunner,
        tool_stage: StagePolicy,
        tool_rounds: int,
        max_calls_per_wave: int,
    ) -> Tuple[List[Dict[str, Any]], Tuple[str, ...]]:
        tools = build_gemini_tools(snapshot)
        tool_map: Dict[str, Callable[..., Any]] = {fn.__name__: fn for fn in tools}
        cache: Dict[str, Dict[str, Any]] = {}
        dossier: List[Dict[str, Any]] = []
        tools_used: List[str] = []

        preseed_json = ""
        if "get_season_context" in tool_map:
            ctx_res = tool_map["get_season_context"]()
            cache[_canonical_call_key("get_season_context", {})] = ctx_res
            if isinstance(ctx_res, dict) and "error" not in ctx_res:
                dossier.append({"tool": "get_season_context", "args": {}, "result": ctx_res})
                tools_used.append("get_season_context")
                preseed_json = json.dumps(ctx_res, ensure_ascii=False, separators=(",", ":"))

        allowed = [n for n in tool_map if n not in {"get_season_context", "scan_anomalies"}] or list(tool_map.keys())
        brief = (
            f"Verify all stats, match scores, standings, and 2v2 duo splits around this debate storyline:\n"
            f"{json.dumps(chosen_lead, ensure_ascii=False)}\n"
            f"Call up to {max_calls_per_wave} targeted tools in parallel."
        )
        if preseed_json:
            brief += f"\n\nPRE-LOADED `get_season_context` (use exact names):\n{preseed_json}"

        history: List[Any] = [types.Content(role="user", parts=[types.Part.from_text(text=brief)])]

        for wave_idx in range(1, max(1, tool_rounds) + 1):
            turn = await llm_runner.call_tools(
                contents=history,
                tools=list(tools),
                system_prompt=RESEARCHER_SYSTEM_PROMPT,
                stage_policy=tool_stage,
                allowed_function_names=allowed,
                stage_label=f"pundits_tool_wave_{wave_idx}",
            )
            if not turn.function_calls:
                break

            fn_parts: List[types.Part] = []
            for fc in turn.function_calls[:max_calls_per_wave]:
                fn_name = str(fc.name or "")
                fn_args = dict(fc.args or {})
                key = _canonical_call_key(fn_name, fn_args)
                if key in cache:
                    res = cache[key]
                elif fn_name in tool_map:
                    try:
                        res = tool_map[fn_name](**fn_args)
                    except Exception as exc:
                        res = {"error": f"{type(exc).__name__}: {exc}"}
                    cache[key] = res
                    if isinstance(res, dict) and "error" not in res:
                        dossier.append({"tool": fn_name, "args": fn_args, "result": res})
                        if fn_name not in tools_used:
                            tools_used.append(fn_name)
                else:
                    res = {"error": f"Unknown tool: {fn_name}"}

                fn_parts.append(
                    types.Part.from_function_response(name=fn_name, response={"result": res})
                )

            if wave_idx < tool_rounds and turn.raw_content is not None and fn_parts:
                history.append(turn.raw_content)
                history.append(types.Content(role="user", parts=fn_parts))

        return dossier, tuple(tools_used)

    async def generate(
        self,
        snapshot: SeasonSnapshot,
        state_store: StateStore,
        llm_runner: GeminiRunner,
        *,
        now_ist: Optional[datetime] = None,
        forced_format: Optional[str] = None,
        force_text: bool = False,
        tweet_card_override: Optional[bool] = None,
        target_filter: Optional[Sequence[str]] = None,
        forced_angle: Optional[str] = None,
    ) -> FeatureResult:
        del now_ist, forced_format, tweet_card_override
        pipeline = self.load_pipeline()
        options = pipeline.options
        allowed_speakers = tuple(str(s) for s in (options.get("speakers") or DEFAULT_ALLOWED_SPEAKERS))
        tool_rounds = max(1, int(options.get("tool_rounds", 1)))
        max_calls = max(1, int(options.get("max_tool_calls_per_wave", 4)))
        interview_quotes_limit = max(1, int(options.get("interview_quotes_limit", 8)))
        raw_target_turns = options.get("target_turns") or [14, 20]
        target_turns = (int(raw_target_turns[0]), int(raw_target_turns[1]))

        anchor, pundits, panel_rules = _load_cast_profiles(allowed_speakers)
        tool_stage = pipeline.require_stage("tool")
        debate_stage = pipeline.require_stage("debate")

        # Cooldown check from StateStore (scoped to current season)
        mem = pipeline.memory
        n_targets = mem.avoid_last_n_targets if mem.avoid_last_n_targets is not None else 2
        n_angles = mem.avoid_last_n_angles if mem.avoid_last_n_angles is not None else 2
        excluded_targets, excluded_angles = await state_store.get_recent_exclusions(
            branch=self.name,
            n_targets=n_targets,
            n_angles=n_angles,
            season_key=snapshot.season_key,
        )
        recent_records = (
            await state_store.get_recent_posts(
                branch=self.name,
                limit=mem.recent_posts_in_prompt,
                season_key=snapshot.season_key,
            )
            if mem.recent_posts_in_prompt > 0
            else []
        )
        recent_posts: List[str] = []
        for r in recent_records:
            body = (r.message_text or r.scratchpad or "").strip()
            if not body:
                continue
            target_label = ", ".join(r.primary_targets or r.focal_targets)
            header = f"[{r.angle} | {target_label}] " if (r.angle or target_label) else ""
            snippet = (header + body)[: mem.recent_post_max_chars]
            recent_posts.append(snippet)

        # Stage 1: Scan all anomalies, filter recent main-focus targets/angles, & pick a fresh lead
        all_anomalies = list(scan_anomalies(snapshot, polarity="all").get("anomalies") or [])
        upcoming_fixtures = _build_upcoming_fixture_leads(snapshot, limit=3)

        excluded_prefixed = {str(t).strip().lower() for t in excluded_targets if t}
        excluded_team_names = {
            t.split(":", 1)[1].strip()
            for t in excluded_prefixed
            if t.startswith("team:") and ":" in t
        }
        excluded_angles_norm = {
            normalize_canonical_angle(a, allowed=ALL_CANONICAL_ANGLES, fallback=a.strip().lower())
            for a in excluded_angles
            if a
        }

        def _norm_lead_angle(lead: Dict[str, Any]) -> str:
            raw_type = str(lead.get("type") or "").strip().lower()
            return normalize_canonical_angle(raw_type, allowed=ALL_CANONICAL_ANGLES, fallback=raw_type)

        fresh_leads = [
            a
            for a in all_anomalies
            if not _is_target_excluded(str(a.get("target_id") or ""), excluded_prefixed, excluded_team_names)
            and _norm_lead_angle(a) not in excluded_angles_norm
        ]

        if fresh_leads:
            lead_pool = fresh_leads
        elif all_anomalies:
            last_posted_map = await state_store.get_target_last_posted(
                branch=self.name,
                season_key=snapshot.season_key,
            )
            epoch_min = datetime.min.replace(tzinfo=timezone.utc)

            def _age_sort_key(item: Dict[str, Any]) -> Tuple[datetime, float]:
                tid_key = str(item.get("target_id") or "").strip().lower()
                ts = last_posted_map.get(tid_key, epoch_min)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                return (ts, -float(item.get("severity", 0.0)))

            angle_fresh = [a for a in all_anomalies if _norm_lead_angle(a) not in excluded_angles_norm]
            fallback_src = angle_fresh or list(all_anomalies)
            fallback_src.sort(key=_age_sort_key)
            cutoff = max(3, (len(fallback_src) + 1) // 2)
            lead_pool = fallback_src[:cutoff]
            logger.info(
                "All pundit leads were on cooldown; using least-recently-debated fallback (%d candidates).",
                len(lead_pool),
            )
        else:
            lead_pool = []

        loaded_season_id = snapshot.settings.get("loaded_season_id")
        unused_interviews: List[InterviewRecord] = []
        try:
            unused_interviews = await state_store.get_recent_answered_interviews(
                season_id=int(loaded_season_id) if loaded_season_id is not None else None,
                limit=interview_quotes_limit,
                unused_by_pundits_only=True,
            )
        except Exception as exc:
            logger.warning("Failed to fetch player interviews for Pundits (%s); continuing without quotes.", exc)

        target_filter_set = {
            str(t).strip().lstrip("@").lower()
            for t in (target_filter or ())
            if str(t).strip()
        }
        if target_filter_set:
            unused_interviews = [
                iv
                for iv in unused_interviews
                if iv.target_player_name.strip().lower() in target_filter_set
                or iv.target_team_name.strip().lower() in target_filter_set
                or (iv.target_telegram_username or "").strip().lstrip("@").lower() in target_filter_set
            ]
            filtered_pool = [
                ld
                for ld in lead_pool
                if any(
                    tok in f"{ld.get('target_id', '')} {ld.get('summary', '')}".lower()
                    for tok in target_filter_set
                )
            ]
            if filtered_pool:
                lead_pool = filtered_pool

        if unused_interviews and (forced_angle == "interview_receipts" or "interview_receipts" not in excluded_angles_norm):
            chosen_iv = next(
                (
                    iv
                    for iv in unused_interviews
                    if (iv.transcript_english or "").strip()
                    and not _is_target_excluded(
                        f"player:{iv.target_player_name}",
                        excluded_prefixed,
                        excluded_team_names,
                    )
                ),
                None,
            )
            if chosen_iv is None:
                chosen_iv = next(
                    (iv for iv in unused_interviews if (iv.transcript_english or "").strip()),
                    None,
                )
            if chosen_iv is not None:
                quote_snippet = (chosen_iv.transcript_english or "").strip()[:240]
                receipt_lead = {
                    "type": "interview_receipts",
                    "bucket": BUCKET_MATCH_DRAMA,
                    "polarity": "negative",
                    "severity": 100.0 if forced_angle == "interview_receipts" else 70.0,
                    "target_id": f"player:{chosen_iv.target_player_name}",
                    "headline": f"{chosen_iv.target_player_name} Presser Fallout",
                    "summary": (
                        f"{chosen_iv.target_player_name} ({chosen_iv.target_team_name}) gave a post-match quote "
                        f"after MW{chosen_iv.matchweek} ({chosen_iv.home_team_name} {chosen_iv.home_score}-"
                        f"{chosen_iv.away_score} {chosen_iv.away_team_name}): \"{quote_snippet}\""
                    ),
                }
                if forced_angle == "interview_receipts":
                    lead_pool = [receipt_lead]
                else:
                    lead_pool = [*lead_pool, receipt_lead]

        chosen_lead = _pick_lead_from_buckets(lead_pool) or {
            "type": "season_overview",
            "target_id": f"season:{snapshot.season_key}",
            "headline": f"Matchweek {snapshot.current_matchweek} Title Race",
            "summary": "Review the latest standings, form trends, and standout duos.",
        }

        lead_text_low = f"{chosen_lead.get('target_id', '')} {chosen_lead.get('summary', '')}".lower()
        relevant_interviews = [
            iv
            for iv in unused_interviews
            if iv.id is not None
            and (iv.transcript_english or "").strip()
            and (
                forced_angle == "interview_receipts"
                or iv.target_player_name.lower() in lead_text_low
                or iv.target_team_name.lower() in lead_text_low
            )
        ]
        scored_interviews = sorted(
            relevant_interviews,
            key=lambda iv: iv.answered_at or iv.asked_at,
            reverse=True,
        )[:interview_quotes_limit]
        interview_quote_payloads: List[Dict[str, Any]] = [
            {
                "interview_id": int(iv.id),
                "player": iv.target_player_name,
                "team": iv.target_team_name,
                "mw": iv.matchweek,
                "scoreline": f"{iv.home_team_name} {iv.home_score}-{iv.away_score} {iv.away_team_name}",
                "role_slot": iv.role_slot,
                "question": iv.question_text[:180],
                "english_quote": (iv.transcript_english or "").strip()[:320],
            }
            for iv in scored_interviews
            if iv.id is not None
        ]
        offered_interview_ids = {int(q["interview_id"]) for q in interview_quote_payloads}

        dossier, tools_used = await self._gather_tool_dossier(
            chosen_lead=chosen_lead,
            snapshot=snapshot,
            llm_runner=llm_runner,
            tool_stage=tool_stage,
            tool_rounds=tool_rounds,
            max_calls_per_wave=max_calls,
        )

        # Stage 2: Generate structured JSON debate script in one Gemini call
        spice_budget = dict(panel_rules.get("spice_budget") or {})
        lore_prob = float(spice_budget.get("career_lore_probability", 0.35))
        allow_lore_target = random.choice(pundits)["name"] if (pundits and random.random() < lore_prob) else None

        is_off_season = not snapshot.season_live
        previous_season_ref = build_previous_season_reference(snapshot)

        sys_prompt, user_prompt = _build_debate_prompts(
            anchor=anchor,
            pundits=pundits,
            allowed_speakers=allowed_speakers,
            chosen_lead=chosen_lead,
            dossier=dossier,
            recent_posts=recent_posts,
            target_turns=target_turns,
            allow_lore_target=allow_lore_target,
            excluded_targets=excluded_targets,
            excluded_angles=excluded_angles,
            is_off_season=is_off_season,
            loaded_season_id=loaded_season_id,
            previous_season_ref=previous_season_ref,
            upcoming_fixtures=upcoming_fixtures,
            interview_quotes=interview_quote_payloads,
        )
        text_res = await llm_runner.call_text_with_meta(
            user_prompt,
            system_prompt=sys_prompt,
            stage_policy=debate_stage,
            stage_label="pundits_debate_json_script",
        )
        raw_turns, debate_meta = _extract_debate_payload(text_res.text)
        turns = sanitize_hf_turns(raw_turns, allowed_speakers=allowed_speakers)

        fallback_headline = str(
            chosen_lead.get("headline")
            or chosen_lead.get("target_id")
            or f"Matchweek {snapshot.current_matchweek}"
        )
        headline = str(debate_meta.get("headline") or fallback_headline).strip()
        subtitle = str(debate_meta.get("subtitle") or chosen_lead.get("summary") or "").strip()

        raw_quote = debate_meta.get("controversial_quote") or {}
        q_spk = str(raw_quote.get("speaker") or "").strip()
        q_txt = str(raw_quote.get("text") or "").strip()
        if not q_txt:
            q_spk, q_txt = pick_most_controversial_quote(turns)

        caption = _format_caption(headline, allowed_speakers, len(turns), text_res.writer_model_label)
        transcript_text = "\n".join(f"{t['speaker']}: {t['text']}" for t in turns)
        readable_script = "\n\n".join(f"{t['speaker']}: {t['text']}" for t in turns)

        # Stage 3: Synthesize MP3 via Hugging Face Pundit Voice Studio FIRST
        # (Poster PNG is generated only after audio is ready so Telegram receives image -> audio back-to-back with zero lag.)
        audio_bytes: Optional[bytes] = None
        poster_bytes: Optional[bytes] = None
        if not force_text:
            settings = Settings.from_env()
            tts_cfg = dict(options.get("tts") or {})
            space_url = str(tts_cfg.get("space_url") or settings.pundit_tts_space_url or DEFAULT_HF_SPACE_URL)
            endpoint = str(tts_cfg.get("endpoint") or "/synthesize_script")
            timeout_sec = float(tts_cfg.get("timeout_sec", 240.0))
            attempts = int(tts_cfg.get("attempts", 2))
            backoff_sec = float(tts_cfg.get("backoff_sec", 4.0))

            hf_client = HFVoiceStudioClient(
                space_url=space_url,
                hf_token=settings.hf_token,
                hf_tokens=settings.hf_tokens,
                endpoint=endpoint,
                timeout_sec=timeout_sec,
                attempts=attempts,
                backoff_sec=backoff_sec,
            )
            audio_bytes, _preview = await hf_client.synthesize_script(
                turns,
                allowed_speakers=allowed_speakers,
            )
            poster_bytes = render_pundits_poster(
                headline=headline,
                subtitle=subtitle,
                quote_speaker=q_spk,
                quote_text=q_txt,
            )

        season_num = int(
            snapshot.settings.get("loaded_season_id")
            or snapshot.settings.get("current_season_id")
            or 1
        )
        season_posts = await state_store.get_recent_posts(
            branch=self.name,
            limit=200,
            season_key=snapshot.season_key,
        )
        episode_num = len(season_posts) + 1
        audio_filename = f"Season {season_num} Episode {episode_num}.mp3"

        target_id = str(chosen_lead.get("target_id") or "")
        primary_targets = (target_id,) if target_id else ()
        canonical_angle = normalize_canonical_angle(
            str(chosen_lead.get("type") or ""),
            allowed=ALL_CANONICAL_ANGLES,
            fallback=str(chosen_lead.get("type") or "studio_debate").strip().lower() or "studio_debate",
        )
        valid_used_interview_ids = tuple(
            i for i in (debate_meta.get("used_interview_ids") or ()) if i in offered_interview_ids
        )
        return FeatureResult(
            text="" if audio_bytes is not None else f"{caption}\n\n{readable_script}",
            focal_targets=primary_targets,
            primary_targets=primary_targets,
            angle=canonical_angle,
            format_style="hf_voice_studio_debate",
            scratchpad=transcript_text,
            tools_used=tools_used,
            writer_model=text_res.writer_model_label,
            matchweek=snapshot.current_matchweek,
            used_interview_ids=valid_used_interview_ids,
            image_bytes=poster_bytes,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
        )
