"""Phase 3: Pundit Studio Debate — League Tools -> Gemini JSON Script -> Hugging Face Voice Studio MP3."""

from datetime import datetime
import json
import logging
from pathlib import Path
import random
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from google.genai import types
import yaml

from commentary_bot.config import Settings
from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.db.state_store import StateStore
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
from commentary_bot.tools.anomaly_tools import scan_anomalies
from commentary_bot.tools.registry import build_gemini_tools

logger = logging.getLogger(__name__)

PERSONAS_PATH = Path(__file__).resolve().parent / "personas.yaml"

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


def _extract_debate_payload(raw_text: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Parse Stage 2 Gemini JSON response.
    Supports either:
    - Preferred object: `{"headline", "subtitle", "controversial_quote": {"speaker", "text"}, "turns": [...]}`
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
) -> Tuple[str, str]:
    min_turns, max_turns = target_turns
    cast_brief = _format_cast_brief(anchor, pundits, allow_lore_target=allow_lore_target)
    dossier_json = json.dumps(list(dossier), ensure_ascii=False, separators=(",", ":"))
    lead_json = json.dumps(chosen_lead, ensure_ascii=False, separators=(",", ":"))
    recent_block = format_recent_posts_block(recent_posts)
    if recent_block:
        recent_block = "\n\n" + recent_block + "\n(Do NOT repeat the same topic framing or jokes.)"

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
     ]
   }}
2. `turns` must contain {min_turns} to {max_turns} turn objects.
3. `speaker`: MUST be exactly one of {list(allowed_speakers)}.
4. `text`: SPOKEN WORDS ONLY.
   - NO `[laughs]`, `(sighs)`, `*emphasis*`, or stage directions.
   - NO ellipses (`...`), em-dashes (`—`), double hyphens (`--`), or hyphens inside names/scores (use commas, periods, and write `six zero` instead of `six-zero` so TTS does not pause awkwardly).
   - Spell out numbers/years naturally for speech (e.g., "twenty twenty-six", "three two", "zero clean sheets").
   - PHONETIC FOREIGN NAMES: Inside `turns[].text` ONLY, write tricky foreign or non-English player/team/manager names using consistent, fused, hyphen-free English phonetic spellings (e.g., "Ibrahimovic" -> "Eebrahimovich", "Genghis Kahn" -> "Gengis Khan") so F5-TTS pronounces them naturally. Use the EXACT same spelling every time a name appears. Keep real spellings in `headline`, `subtitle`, and `controversial_quote` for the poster card.
5. `pause_after_ms`: integer between 250 and 320 (use 250 right before an `interrupt: true` turn, 280-320 for normal turns).
6. `interrupt`: boolean (`true` on ~3-5 sharp mid-debate cut-ins where a pundit jumps over the previous speaker, `false` otherwise).
7. All {len(allowed_speakers)} speakers MUST participate naturally, with Kate hosting, dropping verified stat receipts, and closing the show cleanly.
8. {lore_rule}
9. STRICT DATA GROUNDING: Every scoreline, rank, goal/assist count, streak, and MVP point total spoken on air MUST match the VERIFIED DOSSIER below verbatim.{recent_block}"""

    user_prompt = (
        f"PRIMARY DEBATE ANGLE:\n{lead_json}\n\n"
        f"VERIFIED LEAGUE TOOL DOSSIER:\n{dossier_json}\n\n"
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
    ) -> FeatureResult:
        del now_ist, forced_format, tweet_card_override
        pipeline = self.load_pipeline()
        options = pipeline.options
        allowed_speakers = tuple(str(s) for s in (options.get("speakers") or DEFAULT_ALLOWED_SPEAKERS))
        tool_rounds = max(1, int(options.get("tool_rounds", 1)))
        max_calls = max(1, int(options.get("max_tool_calls_per_wave", 4)))
        raw_target_turns = options.get("target_turns") or [14, 20]
        target_turns = (int(raw_target_turns[0]), int(raw_target_turns[1]))

        anchor, pundits, panel_rules = _load_cast_profiles(allowed_speakers)
        tool_stage = pipeline.require_stage("tool")
        debate_stage = pipeline.require_stage("debate")

        # Cooldown check from StateStore
        mem = pipeline.memory
        recent_records = await state_store.get_recent_posts(
            branch=self.name,
            limit=max(mem.recent_posts_in_prompt, 5),
        )
        recent_posts = [r.message_text for r in recent_records if r.message_text][: mem.recent_posts_in_prompt]
        excluded_targets = {
            t.strip().lower()
            for r in recent_records[:2]
            for t in (r.primary_targets or r.focal_targets)
            if t
        }

        # Stage 1: Scan anomalies & gather verified tool dossier
        scan = scan_anomalies(snapshot, polarity="all")
        candidates = list(scan.get("anomalies") or [])[:12]
        fresh = [
            c for c in candidates
            if str(c.get("target_id") or "").strip().lower() not in excluded_targets
        ]
        pool = fresh or candidates
        if pool:
            weights = [max(1.0, float(c.get("severity", 50.0))) for c in pool[:6]]
            chosen_lead = random.choices(pool[:6], weights=weights, k=1)[0]
        else:
            chosen_lead = {
                "type": "season_overview",
                "target_id": f"season:{snapshot.season_key}",
                "headline": f"Matchweek {snapshot.current_matchweek} Title Race",
                "summary": "Review the latest standings, form trends, and standout duos.",
            }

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

        sys_prompt, user_prompt = _build_debate_prompts(
            anchor=anchor,
            pundits=pundits,
            allowed_speakers=allowed_speakers,
            chosen_lead=chosen_lead,
            dossier=dossier,
            recent_posts=recent_posts,
            target_turns=target_turns,
            allow_lore_target=allow_lore_target,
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
        return FeatureResult(
            text="" if audio_bytes is not None else f"{caption}\n\n{transcript_text}",
            focal_targets=primary_targets,
            primary_targets=primary_targets,
            angle=str(chosen_lead.get("type") or "studio_debate"),
            format_style="hf_voice_studio_debate",
            scratchpad=transcript_text,
            tools_used=tools_used,
            writer_model=text_res.writer_model_label,
            matchweek=snapshot.current_matchweek,
            image_bytes=poster_bytes,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
        )
