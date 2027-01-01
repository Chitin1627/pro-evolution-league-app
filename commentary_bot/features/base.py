"""BaseFeature contract and FeatureResult payload shared across all commentary/banter features."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Dict, Optional, Tuple

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.db.state_store import StateStore
from commentary_bot.features.loader import load_feature_pipeline
from commentary_bot.features.models import FeaturePipeline

if TYPE_CHECKING:
    from commentary_bot.llm.runner import GeminiRunner


@dataclass(frozen=True)
class FeatureResult:
    """Generated post output (text + optional PNG image or audio bytes) and DB/cooldown metadata."""

    text: str
    focal_targets: Tuple[str, ...]
    angle: str
    format_style: str = ""
    scratchpad: str = ""
    primary_targets: Tuple[str, ...] = ()
    slander_names: Dict[str, str] = field(default_factory=dict)
    tools_used: Tuple[str, ...] = ()
    writer_model: str = ""
    matchweek: int = 0
    used_interview_ids: Tuple[int, ...] = ()
    image_bytes: Optional[bytes] = None
    audio_bytes: Optional[bytes] = None
    audio_filename: str = "commentary.wav"


class BaseFeature(ABC):
    """Contract implemented by HaterCentral, Commentary, Pundits, and Fans."""

    name: str

    def load_pipeline(self) -> FeaturePipeline:
        """Load this feature's `pipeline.yaml` (schedule, options, and stage model waterfalls)."""
        return load_feature_pipeline(self.name)

    def validate_startup(self) -> FeaturePipeline:
        """Validate YAML configs at startup so malformed persona/pipeline files fail fast on deploy."""
        return self.load_pipeline()

    @abstractmethod
    async def generate(
        self,
        snapshot: SeasonSnapshot,
        state_store: StateStore,
        llm_runner: "GeminiRunner",
        *,
        now_ist: Optional[datetime] = None,
        forced_format: Optional[str] = None,
        force_text: bool = False,
        tweet_card_override: Optional[bool] = None,
    ) -> FeatureResult:
        """Generate one Telegram-ready post grounded in `snapshot`."""
        raise NotImplementedError
