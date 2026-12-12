"""Public facade orchestrating the 3 storyline-bucket signal scanners with Option 4 severity & diversity cap."""

from collections import defaultdict
from typing import Any, Dict, List, Optional

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.tools.anomalies.match_signals import scan_match_signals
from commentary_bot.tools.anomalies.player_signals import scan_player_signals
from commentary_bot.tools.anomalies.scoring import (
    BUCKET_MATCH_DRAMA,
    BUCKET_PLAYER_SPLITS,
    BUCKET_TEAM_TRENDS,
    CANONICAL_ANGLE_ALIASES,
    CANONICAL_NEGATIVE_ANGLES,
    CANONICAL_POSITIVE_ANGLES,
    LeagueBaselines,
    clamp,
    compute_baselines,
    normalize_canonical_angle,
)
from commentary_bot.tools.anomalies.team_signals import scan_team_signals

__all__ = [
    "BUCKET_MATCH_DRAMA",
    "BUCKET_PLAYER_SPLITS",
    "BUCKET_TEAM_TRENDS",
    "CANONICAL_ANGLE_ALIASES",
    "CANONICAL_NEGATIVE_ANGLES",
    "CANONICAL_POSITIVE_ANGLES",
    "LeagueBaselines",
    "normalize_canonical_angle",
    "scan_anomalies",
]


def scan_anomalies(
    snapshot: SeasonSnapshot,
    matchweek: Optional[int] = None,
    category: str = "all",
    polarity: str = "all",
    last_n_matches: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Scan SeasonSnapshot across 17 two-sided dynamic axes with Option 4 severity:
    `severity = round(base_score(50..100) * confidence(0.80..1.00) * recency(0.30..1.00), 1)`.
    - `polarity`: 'all' | 'negative' | 'positive'
    - `category`: 'all' or any specific canonical signal type (or bucket / legacy alias)
    - `last_n_matches`: optional recent-match window for home/away split (defaults to full season-to-date)
    """
    pol_filter = str(polarity or "all").strip().lower()
    if pol_filter not in ("all", "negative", "positive"):
        pol_filter = "all"

    cat_filter = str(category or "all").strip().lower()
    target_mw = matchweek if matchweek is not None else snapshot.current_matchweek
    base = compute_baselines(snapshot)

    latest_table = snapshot.latest_standings
    pos_map: Dict[int, int] = {r["team_id"]: int(r["position"]) for r in latest_table}
    row_by_tid: Dict[int, Dict[str, Any]] = {r["team_id"]: r for r in latest_table}
    top_half_tids = {tid for tid, pos in pos_map.items() if pos <= base.top_half_cutoff}
    bottom_half_tids = {tid for tid, pos in pos_map.items() if pos > base.top_half_cutoff}

    signals: List[Dict[str, Any]] = []

    def _emit(
        *,
        sig_type: str,
        sig_polarity: str,
        bucket: str,
        target_id: str,
        summary: str,
        base_score: float,
        confidence: float = 1.0,
        recency: float = 1.0,
    ) -> None:
        if pol_filter != "all" and sig_polarity != pol_filter:
            return
        if cat_filter != "all" and cat_filter not in (sig_type, bucket):
            if CANONICAL_ANGLE_ALIASES.get(cat_filter) != sig_type:
                return
        sev = round(clamp(base_score, 10.0, 100.0) * clamp(confidence, 0.5, 1.0) * clamp(recency, 0.25, 1.0), 1)
        signals.append(
            {
                "type": sig_type,
                "polarity": sig_polarity,
                "bucket": bucket,
                "severity": sev,
                "target_id": target_id,
                "summary": summary,
            }
        )

    scan_match_signals(snapshot, base, pos_map, top_half_tids, bottom_half_tids, target_mw, _emit)
    scan_player_signals(snapshot, base, latest_table, top_half_tids, bottom_half_tids, _emit)
    scan_team_signals(snapshot, base, latest_table, row_by_tid, top_half_tids, last_n_matches, _emit)

    signals.sort(key=lambda x: (-x["severity"], x["type"], x["target_id"]))
    capped: List[Dict[str, Any]] = []
    per_target_counts: Dict[str, int] = defaultdict(int)
    seen_target_type = set()
    for sig in signals:
        t_key = sig["target_id"].lower()
        pair = (t_key, sig["type"], sig["polarity"])
        if pair in seen_target_type or per_target_counts[t_key] >= 2:
            continue
        seen_target_type.add(pair)
        per_target_counts[t_key] += 1
        capped.append(sig)
        if len(capped) >= 18:
            break

    return {
        "current_matchweek": snapshot.current_matchweek,
        "max_official_mw": snapshot.max_official_mw,
        "polarity": pol_filter,
        "anomaly_count": len(capped),
        "anomalies": capped,
    }
