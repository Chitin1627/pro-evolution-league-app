"""Central registry of all commentary & banter features."""

from typing import Dict

from commentary_bot.features.base import BaseFeature
from commentary_bot.features.commentary.feature import CommentaryFeature
from commentary_bot.features.fans.feature import FansFeature
from commentary_bot.features.hater_central.feature import HaterCentralFeature
from commentary_bot.features.pundits.feature import PunditsFeature


def build_feature_registry() -> Dict[str, BaseFeature]:
    """Instantiate all known feature packages keyed by feature name."""
    features = (
        HaterCentralFeature(),
        CommentaryFeature(),
        PunditsFeature(),
        FansFeature(),
    )
    return {feat.name: feat for feat in features}
