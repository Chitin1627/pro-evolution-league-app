"""Phase 1: Hater Central X.com-style roast & agenda feature orchestration."""

import asyncio
from datetime import datetime, timezone
import json
import logging
import random
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from google.genai import types

from commentary_bot.db.snapshot import SeasonSnapshot, build_previous_season_reference
from commentary_bot.db.state_store import InterviewRecord, StateStore
from commentary_bot.features.base import BaseFeature, FeatureResult
from commentary_bot.features.hater_central.parser import (
    ensure_tweet_frame,
    guard_primary_targets,
    infer_targets_from_text,
    normalize_prefixed_target,
    parse_llm_json,
    strip_tweet_chrome,
)
from commentary_bot.features.hater_central.prompts import (
    HATER_CENTRAL_EXTRA_RULES,
    HATER_CENTRAL_OUTPUT_FORMAT,
    HATER_CENTRAL_SAFETY_REWRITE,
    RESEARCHER_WAVE_1_SYSTEM_PROMPT,
    RESEARCHER_WAVE_2_SYSTEM_PROMPT,
    build_stage1_research_brief,
    build_stage2_writer_brief,
)
from commentary_bot.features.hater_central.tweet_card import render_tweet_png
from commentary_bot.features.loader import load_feature_persona
from commentary_bot.features.models import FeaturePipeline, StagePolicy
from commentary_bot.llm.prompts import build_system_prompt
from commentary_bot.llm.runner import GeminiRunner
from commentary_bot.tools.anomaly_tools import (
    BUCKET_MATCH_DRAMA,
    BUCKET_PLAYER_SPLITS,
    BUCKET_TEAM_TRENDS,
    CANONICAL_NEGATIVE_ANGLES,
    normalize_canonical_angle,
    scan_anomalies,
)
from commentary_bot.tools.registry import build_gemini_tools

logger = logging.getLogger(__name__)

FORMAT_STYLES: Tuple[str, ...] = (
    "narrative_roast",
    "vertical_stat_card",
    "ironic_praise",
)

STORYLINE_BUCKETS: Tuple[str, ...] = (
    BUCKET_MATCH_DRAMA,
    BUCKET_PLAYER_SPLITS,
    BUCKET_TEAM_TRENDS,
)

DEEP_SURGICAL_TOOLS: Tuple[str, ...] = (
    "query_splits_and_chemistry",
    "simulate_without_player",
    "query_matches_and_h2h",
    "query_player_timeline",
    "compare_players",
    "compare_teams",
)


def _canonical_call_key(name: str, args: Dict[str, Any]) -> str:
    return f"{name}:{json.dumps(args or {}, sort_keys=True, default=str)}"


def _is_target_excluded(target_id: str, excluded_prefixed: set[str], excluded_team_names: set[str]) -> bool:
    """
    Compare full canonical prefixed keys (`team:<name>` vs `player:<name>`, case-insensitive)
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


def _weighted_bucket_sample(
    leads: Sequence[Dict[str, Any]],
    category_weights: Mapping[str, float],
    k: int = 3,
) -> List[Dict[str, Any]]:
    """
    Option 4 Step 5: Pick up to `k` leads by selecting 1 lead per non-empty Storyline Bucket
    via weighted random selection proportional to `severity * category_weight`, filling any
    remaining slots from the leftover pool.
    """
    if not leads:
        return []

    def _eff_weight(item: Dict[str, Any]) -> float:
        base_sev = max(1.0, float(item.get("severity", 50.0)))
        mult = float(category_weights.get(str(item.get("type") or ""), 1.0))
        return max(1.0, base_sev * mult)

    by_bucket: Dict[str, List[Dict[str, Any]]] = {b: [] for b in STORYLINE_BUCKETS}
    overflow: List[Dict[str, Any]] = []
    for lead in leads:
        b = str(lead.get("bucket") or "")
        if b in by_bucket:
            by_bucket[b].append(lead)
        else:
            overflow.append(lead)

    chosen: List[Dict[str, Any]] = []
    chosen_ids: set[Tuple[str, str]] = set()

    for b in STORYLINE_BUCKETS:
        pool = by_bucket[b]
        if not pool:
            continue
        weights = [_eff_weight(item) for item in pool]
        pick = random.choices(pool, weights=weights, k=1)[0]
        chosen.append(pick)
        chosen_ids.add((str(pick.get("type")), str(pick.get("target_id"))))
        if len(chosen) >= k:
            return chosen

    remaining = [
        item
        for item in [*leads, *overflow]
        if (str(item.get("type")), str(item.get("target_id"))) not in chosen_ids
    ]
    while len(chosen) < k and remaining:
        weights = [_eff_weight(item) for item in remaining]
        pick = random.choices(remaining, weights=weights, k=1)[0]
        chosen.append(pick)
        key = (str(pick.get("type")), str(pick.get("target_id")))
        chosen_ids.add(key)
        remaining = [r for r in remaining if (str(r.get("type")), str(r.get("target_id"))) not in chosen_ids]

    return chosen


class HaterCentralFeature(BaseFeature):
    """Generates Hater Central X-style roasts via 2-wave tool researcher + roast writer waterfall + Pillow PNG card."""

    name = "hater_central"

    def validate_startup(self) -> FeaturePipeline:
        pipeline = self.load_pipeline()
        load_feature_persona(self.name)
        pipeline.require_stage("tool")
        pipeline.require_stage("text")
        return pipeline

    async def _gather_tool_dossier(
        self,
        research_prompt: str,
        tools: Sequence[Callable[..., Any]],
        tool_stage: StagePolicy,
        tool_rounds: int,
        max_calls_per_wave: int,
    ) -> Tuple[List[Dict[str, Any]], Tuple[str, ...]]:
        """Run Step 0 RAM pre-seed + `tool_rounds` parallel tool waves using `llm_runner.call_tools`."""
        tool_list = list(tools)
        tool_map: Dict[str, Callable[..., Any]] = {fn.__name__: fn for fn in tool_list}
        cache: Dict[str, Dict[str, Any]] = {}
        dossier: List[Dict[str, Any]] = []
        tools_used: List[str] = []

        preseed_context_json = ""
        if "get_season_context" in tool_map:
            ctx_args: Dict[str, Any] = {}
            ctx_key = _canonical_call_key("get_season_context", ctx_args)
            ctx_res = tool_map["get_season_context"]()
            cache[ctx_key] = ctx_res
            if isinstance(ctx_res, dict) and "error" not in ctx_res:
                dossier.append({"tool": "get_season_context", "args": ctx_args, "result": ctx_res})
                tools_used.append("get_season_context")
                preseed_context_json = json.dumps(ctx_res, ensure_ascii=False, separators=(",", ":"))

        excluded_wave1 = {"get_season_context", "scan_anomalies"}
        wave1_allowed = [n for n in tool_map if n not in excluded_wave1] or list(tool_map.keys())
        deep_allowed = [n for n in DEEP_SURGICAL_TOOLS if n in tool_map] or wave1_allowed

        research_brief = research_prompt
        if preseed_context_json:
            research_brief = (
                f"{research_prompt}\n\n"
                "PRE-LOADED `get_season_context` (already fetched — use these exact player_name and team_name strings; "
                "do NOT call `get_season_context` again):\n"
                f"{preseed_context_json}"
            )

        history: List[Any] = [types.Content(role="user", parts=[types.Part.from_text(text=research_brief)])]

        for wave_idx in range(1, max(1, tool_rounds) + 1):
            sys_prompt = RESEARCHER_WAVE_1_SYSTEM_PROMPT if wave_idx == 1 else RESEARCHER_WAVE_2_SYSTEM_PROMPT
            allowed = wave1_allowed if wave_idx == 1 else deep_allowed
            wave_temp = tool_stage.temperature if wave_idx == 1 else min(0.5, tool_stage.temperature + 0.1)

            try:
                turn = await self._active_runner.call_tools(
                    history,
                    system_prompt=sys_prompt,
                    tools=tool_list,
                    stage_policy=tool_stage,
                    allowed_function_names=allowed,
                    mode="ANY",
                    temperature_override=wave_temp,
                    stage_label=f"{self.name}.tool.wave{wave_idx}",
                )
            except Exception as exc:
                if dossier:
                    logger.warning(
                        "HaterCentral tool wave %d failed (%s); proceeding with %d gathered tool payloads.",
                        wave_idx,
                        exc,
                        len(dossier),
                    )
                    break
                raise

            if not turn.function_calls:
                logger.info("HaterCentral tool wave %d returned no function calls; ending research early.", wave_idx)
                break

            if turn.model_content is not None:
                history.append(turn.model_content)

            response_parts: List[types.Part] = []
            executed_this_wave = 0
            for fc in turn.function_calls:
                fn_name = str(getattr(fc, "name", "") or "")
                raw_args = getattr(fc, "args", None) or {}
                fn_args: Dict[str, Any] = dict(raw_args) if isinstance(raw_args, dict) else {}
                fc_id: Optional[str] = getattr(fc, "id", None)
                call_key = _canonical_call_key(fn_name, fn_args)

                if fn_name not in tool_map:
                    tool_out: Dict[str, Any] = {"error": f"Unknown tool '{fn_name}'"}
                elif call_key in cache:
                    tool_out = {
                        "cached_duplicate": True,
                        "note": "Identical tool call already executed earlier in this research session.",
                        "data": cache[call_key],
                    }
                elif executed_this_wave >= max_calls_per_wave:
                    tool_out = {"skipped": "Per-wave tool execution cap reached."}
                else:
                    executed_this_wave += 1
                    res = tool_map[fn_name](**fn_args)
                    tool_out = res if isinstance(res, dict) else {"result": res}
                    cache[call_key] = tool_out
                    if "error" not in tool_out:
                        dossier.append({"tool": fn_name, "args": fn_args, "result": tool_out})
                        if fn_name not in tools_used:
                            tools_used.append(fn_name)
                    else:
                        logger.info(
                            "HaterCentral wave %d tool '%s(%s)' returned error: %s",
                            wave_idx,
                            fn_name,
                            fn_args,
                            tool_out.get("error"),
                        )

                part_kwargs: Dict[str, Any] = {"name": fn_name, "response": tool_out}
                if fc_id:
                    part_kwargs["id"] = fc_id
                response_parts.append(types.Part.from_function_response(**part_kwargs))

            history.append(types.Content(role="user", parts=response_parts))

        summary_labels = [
            f"{entry['tool']}({', '.join(f'{k}={v!r}' for k, v in entry['args'].items())})"
            for entry in dossier
        ]
        logger.info("HaterCentral gathered %d verified tool payloads: %s", len(dossier), summary_labels)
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
        self._active_runner = llm_runner
        pipeline = self.load_pipeline()
        persona = load_feature_persona(self.name)
        tool_stage = pipeline.require_stage("tool")
        text_stage = pipeline.require_stage("text")

        tool_rounds = max(1, int(pipeline.options.get("tool_rounds", 2)))
        max_calls_per_wave = max(1, int(pipeline.options.get("max_tool_calls_per_wave", 5)))
        slander_limit = max(1, int(pipeline.options.get("slander_names_history_limit", 10)))
        interview_quotes_limit = max(1, int(pipeline.options.get("interview_quotes_limit", 8)))
        raw_weights = pipeline.options.get("category_weights") or {}
        category_weights: Dict[str, float] = (
            {str(k): float(v) for k, v in raw_weights.items() if v is not None}
            if isinstance(raw_weights, Mapping)
            else {}
        )

        cfg_tweet_card = bool(pipeline.options.get("tweet_card_image", True))
        if tweet_card_override is not None:
            cfg_tweet_card = tweet_card_override
        render_card = cfg_tweet_card and not force_text

        if forced_format:
            if forced_format not in FORMAT_STYLES:
                raise ValueError(
                    f"Unsupported format '{forced_format}' for '{self.name}'. Allowed: {FORMAT_STYLES}"
                )
            preferred_format = forced_format
        else:
            last_format = await state_store.get_last_format(self.name, season_key=snapshot.season_key)
            available_formats = [f for f in FORMAT_STYLES if f != last_format] or list(FORMAT_STYLES)
            preferred_format = random.choice(available_formats)

        n_targets = (
            pipeline.memory.avoid_last_n_targets
            if pipeline.memory.avoid_last_n_targets is not None
            else persona.cooldown.avoid_last_n_targets
        )
        n_angles = (
            pipeline.memory.avoid_last_n_angles
            if pipeline.memory.avoid_last_n_angles is not None
            else persona.cooldown.avoid_last_n_angles
        )
        excluded_targets, excluded_angles = await state_store.get_recent_exclusions(
            branch=self.name,
            n_targets=n_targets,
            n_angles=n_angles,
            season_key=snapshot.season_key,
        )
        recent_records = (
            await state_store.get_recent_posts(
                branch=self.name,
                limit=pipeline.memory.recent_posts_in_prompt,
                season_key=snapshot.season_key,
            )
            if pipeline.memory.recent_posts_in_prompt > 0
            else []
        )
        recent_post_bodies = [
            strip_tweet_chrome(rec.message_text, max_chars=pipeline.memory.recent_post_max_chars)
            for rec in recent_records
            if rec.message_text
        ]
        recent_slander_names = await state_store.get_recent_slander_names(
            branch=self.name,
            limit=slander_limit,
            season_key=snapshot.season_key,
        )

        all_anomalies = scan_anomalies(snapshot, polarity="negative").get("anomalies", [])

        excluded_prefixed = {str(t).strip().lower() for t in excluded_targets if t}
        excluded_team_names = {
            t.split(":", 1)[1].strip()
            for t in excluded_prefixed
            if t.startswith("team:") and ":" in t
        }
        excluded_angles_norm = {
            normalize_canonical_angle(a, allowed=CANONICAL_NEGATIVE_ANGLES, fallback=a.strip().lower())
            for a in excluded_angles
            if a
        }

        fresh_leads: List[Dict[str, Any]] = [
            a
            for a in all_anomalies
            if not _is_target_excluded(str(a.get("target_id") or ""), excluded_prefixed, excluded_team_names)
            and str(a.get("type") or "").lower() not in excluded_angles_norm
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

            angle_fresh = [a for a in all_anomalies if str(a.get("type") or "").lower() not in excluded_angles_norm]
            fallback_src = angle_fresh or list(all_anomalies)
            fallback_src.sort(key=_age_sort_key)
            cutoff = max(3, (len(fallback_src) + 1) // 2)
            lead_pool = fallback_src[:cutoff]
            logger.info(
                "All leads were on cooldown; using least-recently-roasted fallback (%d candidates).",
                len(lead_pool),
            )
        else:
            lead_pool = []

        is_off_season = not snapshot.season_live
        loaded_season_id = snapshot.settings.get("loaded_season_id")
        previous_season_ref = build_previous_season_reference(snapshot)

        # Fetch unroasted English player interview quotes from STATE_DATABASE_URL
        unused_interviews: List[InterviewRecord] = []
        try:
            unused_interviews = await state_store.get_recent_answered_interviews(
                season_id=int(loaded_season_id) if loaded_season_id is not None else None,
                limit=interview_quotes_limit,
                unused_by_hater_central_only=True,
            )
        except Exception as exc:
            logger.warning("Failed to fetch player interviews for HaterCentral (%s); continuing without quotes.", exc)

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

        # Layer 2: Inject a dedicated `interview_receipts` storyline lead when fresh quotes exist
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
                    "severity": 100.0 if forced_angle == "interview_receipts" else 72.0,
                    "target_id": f"player:{chosen_iv.target_player_name}",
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

        candidate_leads = _weighted_bucket_sample(lead_pool, category_weights=category_weights, k=3)

        # Layer 1: Only pass quotes relevant to the sampled leads (unless forced_angle == 'interview_receipts')
        lead_text_low = " ".join(
            f"{ld.get('target_id', '')} {ld.get('summary', '')}" for ld in candidate_leads
        ).lower()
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
                "question_angle": iv.question_angle,
                "question": iv.question_text[:180],
                "english_quote": (iv.transcript_english or "").strip()[:320],
            }
            for iv in scored_interviews
            if iv.id is not None
        ]
        offered_interview_ids = {int(q["interview_id"]) for q in interview_quote_payloads}

        research_prompt = build_stage1_research_brief(
            current_matchweek=snapshot.current_matchweek,
            max_official_mw=snapshot.max_official_mw,
            candidate_leads=candidate_leads,
            excluded_targets=excluded_targets,
            excluded_angles=excluded_angles,
            is_off_season=is_off_season,
            loaded_season_id=loaded_season_id,
            interview_quotes=interview_quote_payloads,
        )
        tools = build_gemini_tools(snapshot)
        dossier, tools_used = await self._gather_tool_dossier(
            research_prompt=research_prompt,
            tools=tools,
            tool_stage=tool_stage,
            tool_rounds=tool_rounds,
            max_calls_per_wave=max_calls_per_wave,
        )

        system_prompt = build_system_prompt(
            persona,
            extra_rules=HATER_CENTRAL_EXTRA_RULES,
            output_format=HATER_CENTRAL_OUTPUT_FORMAT,
        )
        writer_prompt = build_stage2_writer_brief(
            current_matchweek=snapshot.current_matchweek,
            max_official_mw=snapshot.max_official_mw,
            candidate_leads=candidate_leads,
            preferred_format=preferred_format,
            excluded_targets=excluded_targets,
            excluded_angles=excluded_angles,
            recent_posts=recent_post_bodies,
            recent_slander_names=recent_slander_names,
            dossier=dossier,
            is_off_season=is_off_season,
            loaded_season_id=loaded_season_id,
            previous_season_ref=previous_season_ref,
            interview_quotes=interview_quote_payloads,
        )
        text_turn = await llm_runner.call_text_with_meta(
            writer_prompt,
            system_prompt=system_prompt,
            stage_policy=text_stage,
            safety_rewrite_prompt=HATER_CENTRAL_SAFETY_REWRITE,
            stage_label=f"{self.name}.text",
        )

        parsed = parse_llm_json(text_turn.text, default_format=preferred_format)
        framed_text = ensure_tweet_frame(parsed.text)

        guarded_primary = guard_primary_targets(
            raw_primary=parsed.primary_targets,
            raw_focal=parsed.focal_targets,
            text=parsed.text,
            snapshot=snapshot,
        )
        normalized_focal: List[str] = []
        for item in (*parsed.focal_targets, *guarded_primary):
            norm = normalize_prefixed_target(item, snapshot)
            if norm and norm not in normalized_focal:
                normalized_focal.append(norm)
        final_focal = tuple(normalized_focal) or infer_targets_from_text(parsed.text, snapshot)

        fallback_lead_angle = (
            str(candidate_leads[0].get("type"))
            if candidate_leads and candidate_leads[0].get("type") in CANONICAL_NEGATIVE_ANGLES
            else "general"
        )
        canonical_angle = normalize_canonical_angle(
            parsed.angle,
            allowed=CANONICAL_NEGATIVE_ANGLES,
            fallback=fallback_lead_angle,
        )

        png_bytes: Optional[bytes] = None
        if render_card:
            try:
                png_bytes = await asyncio.to_thread(render_tweet_png, framed_text, now_ist=now_ist)
            except Exception as exc:
                logger.warning("Tweet card PNG rendering failed (%s); falling back to plain text.", exc)
                png_bytes = None

        valid_used_interview_ids = tuple(
            i for i in parsed.used_interview_ids if i in offered_interview_ids
        )

        return FeatureResult(
            text=framed_text,
            primary_targets=guarded_primary,
            focal_targets=final_focal,
            slander_names=parsed.slander_names,
            angle=canonical_angle,
            format_style=parsed.format_style,
            scratchpad=parsed.scratchpad,
            tools_used=tools_used,
            writer_model=text_turn.writer_model_label,
            matchweek=snapshot.current_matchweek,
            used_interview_ids=valid_used_interview_ids,
            image_bytes=png_bytes,
        )
