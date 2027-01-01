"""Canonical angle constants, LeagueBaselines, Option 4 severity curves, and shared chronology helpers."""

from dataclasses import dataclass
import math
import statistics
from typing import Any, Callable, Dict, List, Sequence, Tuple

from commentary_bot.db.league_reader import MatchRecord, MatchStatRecord
from commentary_bot.db.snapshot import SeasonSnapshot

BUCKET_MATCH_DRAMA = "match_drama"
BUCKET_PLAYER_SPLITS = "player_splits"
BUCKET_TEAM_TRENDS = "team_trends"

CANONICAL_NEGATIVE_ANGLES: Tuple[str, ...] = (
    "duo_passenger",
    "player_scoring_drought",
    "team_scoring_drought",
    "winless_skid",
    "draw_merchant",
    "blowout_loss",
    "goal_fest",
    "upset_victim",
    "giant_killer",
    "big_game_bottler",
    "statpadder",
    "table_collapse",
    "clean_sheet_drought",
    "defensive_shambles",
    "sub_800_disasterclass",
    "empty_calorie_mvp",
    "flash_in_the_pan",
    "broken_pass_button",
    "home_away_collapse",
    "gd_table_illusion",
    "deadline_dodger",
    "interview_receipts",
)

CANONICAL_POSITIVE_ANGLES: Tuple[str, ...] = (
    "dynamic_duo",
    "player_hot_streak",
    "team_scoring_tear",
    "win_streak",
    "unbeaten_run",
    "statement_win",
    "goal_fest",
    "giant_killer",
    "big_game_specialist",
    "table_climber",
    "defensive_fortress",
    "mvp_masterclass",
    "clinical_match_winner",
    "sustained_excellence",
    "playmaker_engine",
    "road_warriors",
    "home_fortress",
    "unlucky_underdog",
)

CANONICAL_ANGLE_ALIASES: Dict[str, str] = {
    "duo_carry": "duo_passenger",
    "passenger": "duo_passenger",
    "goal_drought": "player_scoring_drought",
    "scoring_drought": "player_scoring_drought",
    "007": "player_scoring_drought",
    "presser_meltdown": "interview_receipts",
    "delusional_presser": "interview_receipts",
    "quote_roast": "interview_receipts",
    "team_drought": "team_scoring_drought",
    "blowout": "blowout_loss",
    "upset": "upset_victim",
    "goalfest": "goal_fest",
    "thriller": "goal_fest",
    "sub_750_disasterclass": "sub_800_disasterclass",
    "disasterclass": "sub_800_disasterclass",
    "empty_calorie": "empty_calorie_mvp",
    "mvp_farmer": "empty_calorie_mvp",
    "point_farmer": "empty_calorie_mvp",
    "disappearing_act": "flash_in_the_pan",
    "pass_allergy": "broken_pass_button",
    "ball_hog": "broken_pass_button",
    "home_away_split": "home_away_collapse",
    "gd_illusion": "gd_table_illusion",
    "false_contender": "gd_table_illusion",
    "haramball": "draw_merchant",
    "flat_track_bully": "statpadder",
    "bottler": "big_game_bottler",
    "leaky_defense": "defensive_shambles",
}

EmitFn = Callable[..., None]


def normalize_canonical_angle(
    raw_angle: str,
    *,
    allowed: Sequence[str] = CANONICAL_NEGATIVE_ANGLES,
    fallback: str = "general",
) -> str:
    """Map raw LLM angle strings (or legacy aliases) onto canonical snake_case angle IDs."""
    cleaned = str(raw_angle or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not cleaned:
        return fallback
    allowed_set = set(allowed)
    if cleaned in allowed_set:
        return cleaned
    if cleaned in CANONICAL_ANGLE_ALIASES and CANONICAL_ANGLE_ALIASES[cleaned] in allowed_set:
        return CANONICAL_ANGLE_ALIASES[cleaned]
    for canon in allowed:
        if canon in cleaned or cleaned in canon:
            return canon
    for alias, canon in CANONICAL_ANGLE_ALIASES.items():
        if alias in cleaned and canon in allowed_set:
            return canon
    return fallback


@dataclass(frozen=True)
class LeagueBaselines:
    """League-wide distributions computed once per scan to drive dynamic thresholds."""

    median_played: int
    n_teams: int
    top_half_cutoff: int
    min_run: int
    mu_goals: float
    sigma_goals: float
    mu_margin: float
    sigma_margin: float
    league_draw_rate: float
    mu_pts: float
    sigma_pts: float
    mu_ga: float
    median_player_goals: int
    low_mvp_cutoff: float
    high_mvp_cutoff: float
    empty_mvp_cutoff: float
    blowout_margin: int
    goal_fest_total: int
    min_rank_gap: int
    min_rank_swing: int


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def score_range(value: float, trigger_min: float, extreme_max: float) -> float:
    """Map raw metric from [trigger_min -> 50.0] to [extreme_max -> 100.0] (supports ascending & descending)."""
    if trigger_min == extreme_max:
        return 75.0
    ratio = (value - trigger_min) / (extreme_max - trigger_min)
    clamped = clamp(ratio, 0.0, 1.0)
    curved = 0.65 * clamped + 0.35 * math.sqrt(clamped)
    return 50.0 + 50.0 * curved


def confidence(sample_size: float, min_sample: float = 2.0, full_sample: float = 6.0) -> float:
    """Scale confidence multiplier smoothly from 0.80 (at min_sample) to 1.00 (at full_sample)."""
    if full_sample <= min_sample:
        return 1.0
    ratio = clamp((sample_size - min_sample) / (full_sample - min_sample), 0.0, 1.0)
    return 0.80 + 0.20 * ratio


def recency_multiplier(matchweek: int, max_official_mw: int) -> float:
    """Decay single-match events by matchweek age: 1.00 -> 0.75 -> 0.50 -> 0.30."""
    age = max(0, max_official_mw - matchweek)
    if age == 0:
        return 1.00
    if age == 1:
        return 0.75
    if age == 2:
        return 0.50
    return 0.30


def compute_baselines(snapshot: SeasonSnapshot) -> LeagueBaselines:
    n_teams = max(1, len(snapshot.teams))
    top_half_cutoff = max(1, n_teams // 2)
    played_counts = [int(r.get("played", 0)) for r in snapshot.latest_standings]
    median_played = int(statistics.median(played_counts)) if played_counts else 0
    min_run = 2 if median_played <= 4 else 3

    official_scores = [
        (m.home_score, m.away_score)
        for m in snapshot.official_matches
        if m.home_score is not None and m.away_score is not None
    ]
    total_goals_list = [h + a for h, a in official_scores]
    margins_decisive = [abs(h - a) for h, a in official_scores if h != a]
    draws = sum(1 for h, a in official_scores if h == a)

    mu_goals = statistics.mean(total_goals_list) if total_goals_list else 2.6
    sigma_goals = statistics.pstdev(total_goals_list) if len(total_goals_list) >= 2 else 1.2
    mu_margin = statistics.mean(margins_decisive) if margins_decisive else 1.5
    sigma_margin = statistics.pstdev(margins_decisive) if len(margins_decisive) >= 2 else 0.8
    league_draw_rate = (draws / len(official_scores)) if official_scores else 0.25

    pts_list = [st.total_points for st in snapshot.match_stats]
    ga_list = [st.goals + st.assists for st in snapshot.match_stats]
    mu_pts = statistics.mean(pts_list) if pts_list else 950.0
    sigma_pts = statistics.pstdev(pts_list) if len(pts_list) >= 2 else 150.0
    mu_ga = statistics.mean(ga_list) if ga_list else 0.75

    nonzero_player_goals = [
        sum(s.goals for s in snapshot.stats_by_user.get(p.id, []))
        for p in snapshot.players
    ]
    nonzero_player_goals = [g for g in nonzero_player_goals if g > 0]
    median_player_goals = int(statistics.median(nonzero_player_goals)) if nonzero_player_goals else 3

    low_mvp_cutoff = (
        800.0
        if len(pts_list) < 12
        else clamp(mu_pts - 1.15 * sigma_pts, 750.0, 820.0)
    )
    high_mvp_cutoff = max(1350.0, round(mu_pts + 1.75 * sigma_pts))
    empty_mvp_cutoff = max(1050.0, round(mu_pts + 0.75 * sigma_pts))
    blowout_margin = max(3, round(mu_margin + 1.25 * sigma_margin))
    goal_fest_total = max(6, round(mu_goals + 1.5 * sigma_goals))
    min_rank_gap = max(2, math.ceil(n_teams * 0.35))
    min_rank_swing = max(2, math.ceil(n_teams * 0.25))

    return LeagueBaselines(
        median_played=median_played,
        n_teams=n_teams,
        top_half_cutoff=top_half_cutoff,
        min_run=min_run,
        mu_goals=mu_goals,
        sigma_goals=sigma_goals,
        mu_margin=mu_margin,
        sigma_margin=sigma_margin,
        league_draw_rate=league_draw_rate,
        mu_pts=mu_pts,
        sigma_pts=sigma_pts,
        mu_ga=mu_ga,
        median_player_goals=median_player_goals,
        low_mvp_cutoff=low_mvp_cutoff,
        high_mvp_cutoff=high_mvp_cutoff,
        empty_mvp_cutoff=empty_mvp_cutoff,
        blowout_margin=blowout_margin,
        goal_fest_total=goal_fest_total,
        min_rank_gap=min_rank_gap,
        min_rank_swing=min_rank_swing,
    )


def team_official_chronological(snapshot: SeasonSnapshot, team_id: int) -> List[Tuple[MatchRecord, int, int]]:
    """Return `(match, goals_for, goals_against)` sorted chronologically for a team."""
    rows: List[Tuple[MatchRecord, int, int]] = []
    for m in snapshot.official_matches:
        if m.home_score is None or m.away_score is None:
            continue
        if m.home_team_id == team_id:
            rows.append((m, m.home_score, m.away_score))
        elif m.away_team_id == team_id:
            rows.append((m, m.away_score, m.home_score))
    rows.sort(key=lambda item: (item[0].matchweek, item[0].id))
    return rows


def player_stats_chronological(snapshot: SeasonSnapshot, user_id: int) -> List[Tuple[MatchRecord, MatchStatRecord]]:
    """Return `(match, stat)` sorted chronologically for played (non-forfeit) accepted matches."""
    rows: List[Tuple[MatchRecord, MatchStatRecord]] = []
    for st in snapshot.stats_by_user.get(user_id, []):
        m = snapshot.matches_by_id.get(st.match_id)
        if m is not None and m.status == "accepted" and not snapshot.is_forfeit_match(m.id):
            rows.append((m, st))
    rows.sort(key=lambda item: (item[0].matchweek, item[0].id))
    return rows


def tail_count(items: Sequence[Any], predicate: Any) -> int:
    count = 0
    for item in reversed(items):
        if predicate(item):
            count += 1
        else:
            break
    return count
