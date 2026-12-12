"""Phase 3 stub: Multi-pundit studio debate transcript feature."""

from datetime import datetime
from typing import Optional

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.db.state_store import StateStore
from commentary_bot.features.base import BaseFeature, FeatureResult
from commentary_bot.llm.runner import GeminiRunner


class PunditsFeature(BaseFeature):
    """Phase 3 studio pundit panel debate generator."""

    name = "pundits"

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
        raise NotImplementedError("PunditsFeature (Phase 3) is not implemented yet.")
