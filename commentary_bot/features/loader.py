"""YAML loader and validator for per-feature `persona.yaml` and `pipeline.yaml` files."""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from commentary_bot.features.models import (
    CooldownConfig,
    EffortPolicy,
    FeatureMemoryConfig,
    FeaturePipeline,
    FeatureSchedule,
    ModelPolicy,
    Persona,
    PersonaVoice,
    StagePolicy,
)

FEATURES_DIR = Path(__file__).resolve().parent

VALID_EFFORT_LEVELS = {
    "OFF",
    "NONE",
    "DEFAULT",
    "UNSPECIFIED",
    "MINIMAL",
    "LOW",
    "MEDIUM",
    "HIGH",
    "XHIGH",
}


def parse_persona_dict(raw: Dict[str, Any]) -> Persona:
    voice_raw = raw.get("voice") or {}
    cooldown_raw = raw.get("cooldown") or {}
    return Persona(
        id=str(raw["id"]),
        name=str(raw["name"]),
        handle=str(raw.get("handle") or raw["name"]),
        branch=str(raw["branch"]),
        role=str(raw.get("role") or ""),
        voice=PersonaVoice(
            style=tuple(str(x) for x in (voice_raw.get("style") or ())),
            formatting=tuple(str(x) for x in (voice_raw.get("formatting") or ())),
        ),
        preferred_angles=tuple(str(x) for x in (raw.get("preferred_angles") or ())),
        guardrails=tuple(str(x) for x in (raw.get("guardrails") or ())),
        examples=tuple(str(x) for x in (raw.get("examples") or ())),
        cooldown=CooldownConfig(
            avoid_last_n_targets=int(cooldown_raw.get("avoid_last_n_targets", 2)),
            avoid_last_n_angles=int(cooldown_raw.get("avoid_last_n_angles", 2)),
        ),
    )


def load_feature_persona(feature_name: str, filename: str = "persona.yaml") -> Persona:
    """Load a single-persona YAML file from `features/<feature_name>/<filename>`."""
    path = FEATURES_DIR / feature_name / filename
    if not path.exists():
        raise FileNotFoundError(f"Persona file not found for feature '{feature_name}': {path}")

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    if not isinstance(data, dict) or "id" not in data:
        raise ValueError(f"Invalid single-persona YAML structure in {path}")

    return parse_persona_dict(data)


def _parse_key_order(raw: Any, context: str) -> Tuple[int, ...]:
    if raw is None:
        return (1, 2)
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError(f"{context}: 'key_order' must be a non-empty list of positive API key numbers (e.g. [1, 2]).")
    parsed: List[int] = []
    for item in raw:
        idx = int(item)
        if idx < 1:
            raise ValueError(f"{context}: invalid key index {idx} in 'key_order' (must be >= 1).")
        if idx not in parsed:
            parsed.append(idx)
    return tuple(parsed)


def _resolve_timeout_override(raw_timeout: Any, effort_level: str, context: str) -> Optional[float]:
    """Support either a single number (`timeout_sec: 45`) or an effort map (`timeout_sec: {HIGH: 90, LOW: 30}`)."""
    if raw_timeout is None:
        return None
    if isinstance(raw_timeout, (int, float)):
        val = float(raw_timeout)
        if val <= 0:
            raise ValueError(f"{context}: 'timeout_sec' must be > 0.")
        return val
    if isinstance(raw_timeout, dict):
        upper_map = {str(k).strip().upper(): float(v) for k, v in raw_timeout.items() if v is not None}
        if effort_level in upper_map:
            if upper_map[effort_level] <= 0:
                raise ValueError(f"{context}: 'timeout_sec[{effort_level}]' must be > 0.")
            return upper_map[effort_level]
        return None
    raise ValueError(f"{context}: 'timeout_sec' must be a positive number or per-effort mapping.")


def _normalize_effort_level(raw_level: Any, context: str) -> str:
    if raw_level is False:
        return "OFF"
    lvl = str(raw_level or "").strip().upper()
    if lvl not in VALID_EFFORT_LEVELS:
        raise ValueError(
            f"{context}: unknown effort level '{raw_level}'. Valid levels: {sorted(VALID_EFFORT_LEVELS)}"
        )
    if lvl in ("NONE",):
        return "OFF"
    return lvl


def _parse_efforts(
    raw_efforts: Any,
    default_attempts: int,
    parent_timeout_raw: Any,
    context: str,
) -> Tuple[EffortPolicy, ...]:
    if raw_efforts is None:
        raw_efforts = ["LOW"]
    if not isinstance(raw_efforts, (list, tuple)) or not raw_efforts:
        raise ValueError(f"{context}: 'efforts' must be a non-empty list.")

    policies: List[EffortPolicy] = []
    for idx, item in enumerate(raw_efforts):
        item_ctx = f"{context}.efforts[{idx}]"
        if isinstance(item, str) or item is False:
            lvl = _normalize_effort_level(item, item_ctx)
            eff_timeout = _resolve_timeout_override(parent_timeout_raw, lvl, item_ctx)
            policies.append(EffortPolicy(level=lvl, attempts=default_attempts, timeout_sec=eff_timeout))
        elif isinstance(item, dict):
            if "level" not in item:
                raise ValueError(f"{item_ctx}: dict effort specification must include 'level'.")
            lvl = _normalize_effort_level(item["level"], item_ctx)
            attempts = int(item.get("attempts", default_attempts))
            if attempts < 1:
                raise ValueError(f"{item_ctx}: 'attempts' must be >= 1.")
            if "timeout_sec" in item and item["timeout_sec"] is not None:
                eff_timeout = float(item["timeout_sec"])
                if eff_timeout <= 0:
                    raise ValueError(f"{item_ctx}: 'timeout_sec' must be > 0.")
            else:
                eff_timeout = _resolve_timeout_override(parent_timeout_raw, lvl, item_ctx)
            policies.append(EffortPolicy(level=lvl, attempts=attempts, timeout_sec=eff_timeout))
        else:
            raise ValueError(f"{item_ctx}: expected effort string (e.g. 'HIGH') or mapping.")
    return tuple(policies)


def _parse_stage_policy(stage_name: str, raw: Dict[str, Any], feature_name: str) -> StagePolicy:
    ctx = f"{feature_name}.stages.{stage_name}"
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}: stage configuration must be a YAML mapping.")

    key_order = _parse_key_order(raw.get("key_order"), ctx)
    default_attempts = int(raw.get("attempts", 2))
    if default_attempts < 1:
        raise ValueError(f"{ctx}: 'attempts' must be >= 1.")

    backoff_sec = float(raw.get("backoff_sec", 2.5))
    if backoff_sec < 0:
        raise ValueError(f"{ctx}: 'backoff_sec' must be >= 0.")

    stage_timeout_raw = raw.get("timeout_sec")
    stage_scalar_timeout: Optional[float] = (
        float(stage_timeout_raw) if isinstance(stage_timeout_raw, (int, float)) else None
    )
    temperature = float(raw.get("temperature", 0.9))
    voice = str(raw.get("voice") or "").strip()

    raw_models = raw.get("models") or []
    if not isinstance(raw_models, list) or not raw_models:
        raise ValueError(f"{ctx}: 'models' must be a non-empty list of model specifications.")

    models: List[ModelPolicy] = []
    for idx, m_raw in enumerate(raw_models):
        m_ctx = f"{ctx}.models[{idx}]"
        if isinstance(m_raw, str):
            model_id = m_raw.strip()
            if not model_id:
                raise ValueError(f"{m_ctx}: model name cannot be empty.")
            efforts = _parse_efforts(["LOW"], default_attempts, stage_timeout_raw, m_ctx)
            models.append(ModelPolicy(model=model_id, efforts=efforts, key_order=None))
        elif isinstance(m_raw, dict):
            model_id = str(m_raw.get("model") or "").strip()
            if not model_id:
                raise ValueError(f"{m_ctx}: missing non-empty 'model' key.")
            model_attempts = int(m_raw.get("attempts", default_attempts))
            if model_attempts < 1:
                raise ValueError(f"{m_ctx}: 'attempts' must be >= 1.")
            model_timeout_raw = m_raw.get("timeout_sec", stage_timeout_raw)
            model_keys = (
                _parse_key_order(m_raw["key_order"], m_ctx)
                if m_raw.get("key_order") is not None
                else None
            )
            efforts = _parse_efforts(
                m_raw.get("efforts"),
                default_attempts=model_attempts,
                parent_timeout_raw=model_timeout_raw,
                context=m_ctx,
            )
            models.append(ModelPolicy(model=model_id, efforts=efforts, key_order=model_keys))
        else:
            raise ValueError(f"{m_ctx}: expected mapping with 'model' and 'efforts'.")

    return StagePolicy(
        name=stage_name,
        key_order=key_order,
        attempts=default_attempts,
        backoff_sec=backoff_sec,
        timeout_sec=stage_scalar_timeout,
        temperature=temperature,
        voice=voice,
        models=tuple(models),
    )


def load_feature_pipeline(feature_name: str, filename: str = "pipeline.yaml") -> FeaturePipeline:
    """Load and validate `features/<feature_name>/pipeline.yaml`."""
    path = FEATURES_DIR / feature_name / filename
    if not path.exists():
        raise FileNotFoundError(f"Pipeline file not found for feature '{feature_name}': {path}")

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    if not isinstance(data, dict):
        raise ValueError(f"Invalid YAML root in {path}")

    sched_raw = data.get("schedule") or {}
    schedule = FeatureSchedule(
        enabled=bool(sched_raw.get("enabled", False)),
        posts_per_week_min=max(1, int(sched_raw.get("posts_per_week_min", 1))),
        posts_per_week_max=max(1, int(sched_raw.get("posts_per_week_max", 3))),
        min_gap_hours=max(0.1, float(sched_raw.get("min_gap_hours", 6.0))),
    )

    mem_raw = data.get("memory") or {}
    if not isinstance(mem_raw, dict):
        raise ValueError(f"{feature_name}: 'memory' in {path} must be a mapping.")
    raw_n_targets = mem_raw.get("avoid_last_n_targets")
    raw_n_angles = mem_raw.get("avoid_last_n_angles")
    memory = FeatureMemoryConfig(
        max_stored_posts=max(1, int(mem_raw.get("max_stored_posts", 50))),
        recent_posts_in_prompt=max(0, int(mem_raw.get("recent_posts_in_prompt", 3))),
        recent_post_max_chars=max(50, int(mem_raw.get("recent_post_max_chars", 380))),
        store_message_text=bool(mem_raw.get("store_message_text", True)),
        avoid_last_n_targets=max(0, int(raw_n_targets)) if raw_n_targets is not None else None,
        avoid_last_n_angles=max(0, int(raw_n_angles)) if raw_n_angles is not None else None,
    )

    options_raw = data.get("options") or {}
    if not isinstance(options_raw, dict):
        raise ValueError(f"{feature_name}: 'options' in {path} must be a mapping.")

    stages_raw = data.get("stages") or {}
    if not isinstance(stages_raw, dict):
        raise ValueError(f"{feature_name}: 'stages' in {path} must be a mapping.")

    stages: Dict[str, StagePolicy] = {
        str(stage_name): _parse_stage_policy(str(stage_name), stage_cfg, feature_name)
        for stage_name, stage_cfg in stages_raw.items()
    }

    return FeaturePipeline(
        feature_name=feature_name,
        schedule=schedule,
        memory=memory,
        options=dict(options_raw),
        stages=stages,
    )
