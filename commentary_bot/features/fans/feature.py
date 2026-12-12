"""Phase 4 stub: Short 2-3 line team fan reaction feature with grudge memory."""

from datetime import datetime
from typing import Optional

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.db.state_store import StateStore
from commentary_bot.features.base import BaseFeature, FeatureResult
from commentary_bot.llm.runner import GeminiRunner


class FansFeature(BaseFeature):
    """Phase 4 team fan reaction generator."""

    name = "fans"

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
        raise NotImplementedError("FansFeature (Phase 4) is not implemented yet.")
