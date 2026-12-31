"""Phase 2 stub: Multi-topic broadcast commentary feature (tool -> script -> TTS audio)."""

from datetime import datetime
from typing import Optional

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.db.state_store import StateStore
from commentary_bot.features.base import BaseFeature, FeatureResult
from commentary_bot.llm.runner import GeminiRunner


class CommentaryFeature(BaseFeature):
    """Phase 2 broadcast commentary generator."""

    name = "commentary"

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
        raise NotImplementedError("CommentaryFeature (Phase 2) is not implemented yet.")
