"""Shared reusable prompt building blocks (strict DB grounding, persona formatting, cooldowns, dossier wrapper).

Feature-specific prompt templates (e.g. Hater Central's FORMAT ROTATION, slander-name memory, and JSON schema,
or Commentary's broadcast script) live inside their respective `features/<name>/` packages.
"""

import json
from typing import Any, Dict, List, Sequence

from commentary_bot.features.models import Persona


def format_grounding_rules(extra_rules: Sequence[str] = ()) -> str:
    """Shared non-negotiable anti-hallucination data grounding rules for all features."""
    extra_block = ""
    if extra_rules:
        extra_block = "\n" + "\n".join(
            f"{idx}. {rule}" for idx, rule in enumerate(extra_rules, start=6)
        )
    return (
        "STRICT DATA GROUNDING RULES (NON-NEGOTIABLE):\n"
        "1. Ground your entire output strictly in the verified league analytics data for this turn "
        "(either pre-gathered inside `<VERIFIED_TOOL_DATA>` or returned by live tool calls if tools are attached).\n"
        "2. Every STATISTIC (scoreline, rank, goal, assist, point total, match count, split, or streak) "
        "you mention MUST come verbatim from the verified tool data in this turn.\n"
        "3. NEVER invent, guess, extrapolate, or round statistics. If no official matches have been played yet "
        "(max_official_mw == 0), base your output strictly on upcoming pending fixtures and rosters from "
        "`get_season_context` / `query_matches_and_h2h`.\n"
        "4. LAYERED DEPTH: Whenever multiple tool datasets are available, combine at least 2 complementary "
        "numbers or contradictions (e.g. headline tally + duo carry/passenger split, opponent split, "
        "counterfactual table drop, streak, comparison delta, or H2H scoreline) instead of quoting a single surface stat.\n"
        "5. NEVER output internal IDs, database keys, or raw JSON field names in user-facing text."
        f"{extra_block}"
    )


def format_persona_sections(persona: Persona) -> str:
    """Render a `Persona`'s voice, formatting, angles, guardrails, and examples as clean prompt sections."""
    style_lines = "\n".join(f"- {s}" for s in persona.voice.style) or "- Concise, engaging football commentary."
    format_lines = "\n".join(f"- {f}" for f in persona.voice.formatting) or "- Plain text only."
    angle_lines = "\n".join(f"- {a}" for a in persona.preferred_angles) or "- Highlight notable stats or fixtures."
    guardrail_lines = "\n".join(f"- {g}" for g in persona.guardrails) or "- Ground all claims in tool outputs."

    examples_block = ""
    if persona.examples:
        ex_lines = "\n".join(f"- {ex}" for ex in persona.examples)
        examples_block = (
            "\n\nSTYLE EXAMPLES (MATCH THIS RHYTHM, BREVITY & TONE — NEVER COPY THESE NAMES OR NUMBERS):\n"
            f"{ex_lines}"
        )

    return (
        f"VOICE & STYLE:\n{style_lines}\n\n"
        f"FORMATTING:\n{format_lines}\n\n"
        f"PREFERRED ANGLES:\n{angle_lines}\n\n"
        f"GUARDRAILS:\n{guardrail_lines}{examples_block}"
    )


def format_candidate_leads_block(candidate_leads: Sequence[Dict[str, Any]]) -> str:
    """Format pre-scanned storyline leads for Stage 1 or Stage 2 briefs."""
    if not candidate_leads:
        return (
            "Inspect the league using your tools (start with `query_standings_timeline` or "
            "`query_matches_and_h2h`, then drill down with targeted tool calls) and surface one fresh storyline."
        )
    lead_lines = "\n".join(
        f"- [{lead.get('type')}] ({lead.get('target_id')}): {lead.get('summary')}"
        for lead in candidate_leads
    )
    return (
        "CANDIDATE LEADS (pre-scanned across match drama, player splits & team trends — "
        "pick ONE strong lead and verify supporting numbers):\n"
        + lead_lines
    )


def format_cooldown_block(
    excluded_targets: Sequence[str] = (),
    excluded_angles: Sequence[str] = (),
) -> str:
    """Build reusable target & angle cooldown lines (returns empty string if neither is set)."""
    parts: List[str] = []
    if excluded_targets:
        parts.append(
            "COOLDOWN — Avoid making these recently covered targets the main focus unless no other storyline exists: "
            + ", ".join(excluded_targets)
        )
    if excluded_angles:
        parts.append(
            "COOLDOWN — Avoid repeating these recently used angles if another strong angle is available: "
            + ", ".join(excluded_angles)
        )
    return "\n\n".join(parts)


def format_recent_posts_block(recent_posts: Sequence[str] = ()) -> str:
    """Build reusable anti-repetition recent-post memory block."""
    history_lines = "\n".join(
        f"[{idx}] {post.strip()}"
        for idx, post in enumerate(recent_posts, start=1)
        if post and post.strip()
    )
    if not history_lines:
        return ""
    return (
        "RECENT POSTS ALREADY PUBLISHED (DO NOT copy or reuse their openers, metaphors, catchphrases, or closers — "
        "write something genuinely fresh):\n"
        + history_lines
    )


def format_verified_dossier_block(
    dossier: Sequence[Dict[str, Any]],
    *,
    guidance: str = "",
) -> str:
    """Wrap verified Stage 1 tool outputs in `<VERIFIED_TOOL_DATA>` for tool-free Stage 2 synthesis."""
    dossier_json = json.dumps(list(dossier), ensure_ascii=False, separators=(",", ":"))
    extra = f" {guidance.strip()}" if guidance.strip() else ""
    return (
        "TOOL EXECUTION COMPLETE — All league analytics tool calls for this turn have ALREADY been executed. "
        "Do NOT attempt to call tools. Treat the `VERIFIED TOOL DATA` JSON array below as the authoritative "
        f"tool responses for this turn.{extra}\n"
        f"<VERIFIED_TOOL_DATA>\n{dossier_json}\n</VERIFIED_TOOL_DATA>"
    )


def build_system_prompt(
    persona: Persona,
    extra_rules: Sequence[str] = (),
    output_format: str = "",
) -> str:
    """Compose a generic system prompt from shared grounding rules, persona sections, and feature output format."""
    sections = [
        f"You are {persona.name} ({persona.handle}), {persona.role}.",
        format_grounding_rules(extra_rules),
        format_persona_sections(persona),
    ]
    if output_format.strip():
        sections.append(f"OUTPUT FORMAT:\n{output_format.strip()}")
    return "\n\n".join(sections)
