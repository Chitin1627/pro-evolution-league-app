"""Typed dataclasses for feature personas, schedules, stage model waterfalls, and grudges."""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class PersonaVoice:
    """Tone, phrasing, and formatting instructions for a persona."""

    style: Tuple[str, ...] = ()
    formatting: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CooldownConfig:
    """Anti-repetition window for targets and angles."""

    avoid_last_n_targets: int = 2
    avoid_last_n_angles: int = 2


@dataclass(frozen=True)
class Persona:
    """Unified persona definition loaded from a feature's `persona.yaml` or `StateStore`."""

    id: str
    name: str
    handle: str
    branch: str
    role: str
    voice: PersonaVoice = field(default_factory=PersonaVoice)
    preferred_angles: Tuple[str, ...] = ()
    guardrails: Tuple[str, ...] = ()
    examples: Tuple[str, ...] = ()
    cooldown: CooldownConfig = field(default_factory=CooldownConfig)


@dataclass(frozen=True)
class Grudge:
    """Phase 3/4 persistent grudge held by a fan or pundit against a player or team."""

    season_key: str
    holder_type: str  # 'fan' | 'pundit'
    holder_id: str
    target_type: str  # 'player' | 'team'
    target_id: int
    target_name: str
    grudge_kind: str
    heat_score: int
    origin_reason: str
    status: str = "active"  # 'active' | 'dropped'


@dataclass(frozen=True)
class FeatureSchedule:
    """Independent weekly posting frequency and spacing for a single feature."""

    enabled: bool
    posts_per_week_min: int
    posts_per_week_max: int
    min_gap_hours: float


@dataclass(frozen=True)
class FeatureMemoryConfig:
    """Per-feature post history, cooldowns & metadata retention settings."""

    max_stored_posts: int = 50
    recent_posts_in_prompt: int = 3
    recent_post_max_chars: int = 380
    store_message_text: bool = True
    avoid_last_n_targets: Optional[int] = None
    avoid_last_n_angles: Optional[int] = None


@dataclass(frozen=True)
class EffortPolicy:
    """Single thinking-effort step inside a model's step-down ladder."""

    level: str  # 'OFF' | 'MINIMAL' | 'LOW' | 'MEDIUM' | 'HIGH' | 'XHIGH'
    attempts: int = 2
    timeout_sec: Optional[float] = None


@dataclass(frozen=True)
class ModelPolicy:
    """Ordered model candidate in a stage's waterfall, with its own effort ladder."""

    model: str
    efforts: Tuple[EffortPolicy, ...]
    key_order: Optional[Tuple[int, ...]] = None  # None = inherit stage.key_order


@dataclass(frozen=True)
class StagePolicy:
    """Routing, key-rotation, effort-ladder, retry, and timeout policy for one LLM stage."""

    name: str
    key_order: Tuple[int, ...] = (1, 2)
    attempts: int = 2
    backoff_sec: float = 2.5
    timeout_sec: Optional[float] = None
    temperature: float = 0.9
    voice: str = ""
    models: Tuple[ModelPolicy, ...] = ()


@dataclass(frozen=True)
class FeaturePipeline:
    """Complete parsed `pipeline.yaml` for a feature (schedule + memory + options + named LLM stages)."""

    feature_name: str
    schedule: FeatureSchedule
    memory: FeatureMemoryConfig = field(default_factory=FeatureMemoryConfig)
    options: Dict[str, Any] = field(default_factory=dict)
    stages: Dict[str, StagePolicy] = field(default_factory=dict)

    def require_stage(self, stage_name: str) -> StagePolicy:
        if stage_name not in self.stages:
            raise KeyError(
                f"Feature '{self.feature_name}' pipeline.yaml is missing required stage '{stage_name}'. "
                f"Available stages: {list(self.stages.keys())}"
            )
        return self.stages[stage_name]
