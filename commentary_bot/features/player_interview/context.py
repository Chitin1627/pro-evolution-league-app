"""Match dossier builder, fixed-split responder assignment, and Telegram HTML formatting."""

from dataclasses import dataclass, field
import html
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from commentary_bot.db.league_reader import MatchRecord, MatchStatRecord, PlayerLinkRecord
from commentary_bot.db.snapshot import OFFICIAL_STATUSES, SeasonSnapshot

PIPELINE_PATH = Path(__file__).resolve().parent / "pipeline.yaml"


def load_interview_config() -> Dict[str, Any]:
    if not PIPELINE_PATH.exists():
        return {}
    with PIPELINE_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return dict(data) if isinstance(data, dict) else {}


@dataclass(frozen=True)
class MatchPlayerContext:
    app_user_id: int
    name: str
    efootball_username: str
    team_id: int
    team_name: str
    side: str  # "home" | "away"
    match_points: int
    match_goals: int
    match_assists: int
    telegram_user_id: Optional[int] = None
    telegram_username: Optional[str] = None
    is_newcomer: bool = False
    season_matches: int = 0
    season_points: int = 0
    season_goals: int = 0
    season_assists: int = 0
    season_avg_points: float = 0.0
    recent_form: Tuple[Dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ResponderAssignment:
    question_index: int
    role_slot: str  # "winner" | "loser" | "home_rep" | "away_rep" | "standout_or_underperformer"
    player: MatchPlayerContext
    assignment_reason: str


@dataclass(frozen=True)
class MatchInterviewDossier:
    season_id: int
    season_key: str
    match_id: int
    matchweek: int
    home_team_id: int
    home_team_name: str
    away_team_id: int
    away_team_name: str
    home_score: int
    away_score: int
    players: Tuple[MatchPlayerContext, ...]
    responders: Tuple[ResponderAssignment, ...]
    standings_context: Dict[str, Any] = field(default_factory=dict)
    leaderboard_watch: Dict[str, Any] = field(default_factory=dict)
    home_recent_fixtures: Tuple[Dict[str, Any], ...] = ()
    away_recent_fixtures: Tuple[Dict[str, Any], ...] = ()
    h2h_history: Tuple[Dict[str, Any], ...] = ()
    previous_season_h2h: Tuple[Dict[str, Any], ...] = ()

    def to_prompt_payload(self) -> Dict[str, Any]:
        return {
            "match": {
                "match_id": self.match_id,
                "matchweek": self.matchweek,
                "home_team": self.home_team_name,
                "away_team": self.away_team_name,
                "home_score": self.home_score,
                "away_score": self.away_score,
                "result": (
                    f"{self.home_team_name} win"
                    if self.home_score > self.away_score
                    else f"{self.away_team_name} win"
                    if self.away_score > self.home_score
                    else "draw"
                ),
            },
            "standings": self.standings_context,
            "leaderboard_watch": self.leaderboard_watch,
            "home_recent_fixtures": list(self.home_recent_fixtures),
            "away_recent_fixtures": list(self.away_recent_fixtures),
            "h2h_current_season": list(self.h2h_history),
            "h2h_previous_season": list(self.previous_season_h2h),
            "players_in_match": [
                {
                    "name": p.name,
                    "team": p.team_name,
                    "side": p.side,
                    "is_newcomer": p.is_newcomer,
                    "match_points": p.match_points,
                    "match_goals": p.match_goals,
                    "match_assists": p.match_assists,
                    "season_matches": p.season_matches,
                    "season_points": p.season_points,
                    "season_goals": p.season_goals,
                    "season_assists": p.season_assists,
                    "season_avg_points": round(p.season_avg_points, 2),
                    "recent_form": list(p.recent_form),
                }
                for p in self.players
            ],
            "assigned_questions": [
                {
                    "question_index": r.question_index,
                    "role_slot": r.role_slot,
                    "player_name": r.player.name,
                    "team_name": r.player.team_name,
                    "reason": r.assignment_reason,
                }
                for r in self.responders
            ],
        }

    def to_context_summary(self) -> Dict[str, Any]:
        return {
            "match_score": f"{self.home_team_name} {self.home_score}-{self.away_score} {self.away_team_name}",
            "matchweek": self.matchweek,
            "standings": self.standings_context,
            "h2h_count": len(self.h2h_history) + len(self.previous_season_h2h),
            "player_stats": [
                {
                    "app_user_id": p.app_user_id,
                    "name": p.name,
                    "team": p.team_name,
                    "pts": p.match_points,
                    "g": p.match_goals,
                    "a": p.match_assists,
                }
                for p in self.players
            ],
        }


def is_forfeit_match(
    home_score: Optional[int],
    away_score: Optional[int],
    stats: Sequence[MatchStatRecord],
) -> bool:
    """Return True for admin-overridden 3-0/0-3 forfeits where all 4 players are 0/0/0."""
    if home_score is None or away_score is None:
        return False
    if sorted((int(home_score), int(away_score))) != [0, 3]:
        return False
    if not stats:
        return True
    return all(
        int(st.total_points) == 0 and int(st.goals) == 0 and int(st.assists) == 0
        for st in stats
    )


def _top_performer_key(p: MatchPlayerContext) -> Tuple[int, int, int, int]:
    return (p.match_goals + p.match_assists, p.match_points, p.match_goals, -p.app_user_id)


def _loser_storyline_key(p: MatchPlayerContext) -> Tuple[int, int, int, int, int]:
    zero_ga = 1 if (p.match_goals + p.match_assists) == 0 else 0
    return (zero_ga, -p.match_points, -(p.match_goals + p.match_assists), p.match_goals, -p.app_user_id)


def _pick_from_pool(
    pool: Sequence[MatchPlayerContext],
    sort_fn,
    *,
    prefer_linked: bool = True,
) -> Optional[MatchPlayerContext]:
    if not pool:
        return None
    if prefer_linked:
        linked = [p for p in pool if p.telegram_user_id is not None]
        if linked:
            return max(linked, key=sort_fn)
    return max(pool, key=sort_fn)


def select_interview_responders(
    match_players: Sequence[MatchPlayerContext],
    home_score: int,
    away_score: int,
) -> List[ResponderAssignment]:
    """
    Fixed-split 3-question responder selection:
    - Decisive: winner (top winning performer), loser (sharpest losing storyline),
      standout_or_underperformer (from remaining 2 players, sharpest extreme vs. match avg).
    - Draw: home_rep, away_rep, standout_or_underperformer (from remaining 2).
    - Unlinked fallback: always prefer linked players; if 1-2 linked players exist,
      assign all 3 slots to linked players. If 0 linked, return [].
    """
    linked_all = [p for p in match_players if p.telegram_user_id is not None]
    if not linked_all:
        return []

    home_players = [p for p in match_players if p.side == "home"]
    away_players = [p for p in match_players if p.side == "away"]

    used_ids: set[int] = set()
    assignments: List[ResponderAssignment] = []

    def _pick_slot(pool: Sequence[MatchPlayerContext], sort_fn, fallback_pool: Sequence[MatchPlayerContext]) -> MatchPlayerContext:
        available_linked = [p for p in pool if p.telegram_user_id is not None and p.app_user_id not in used_ids]
        if available_linked:
            return max(available_linked, key=sort_fn)
        fb_linked_unused = [p for p in fallback_pool if p.telegram_user_id is not None and p.app_user_id not in used_ids]
        if fb_linked_unused:
            return max(fb_linked_unused, key=sort_fn)
        fb_linked_any = [p for p in fallback_pool if p.telegram_user_id is not None]
        return max(fb_linked_any, key=sort_fn)

    if home_score != away_score:
        win_pool = home_players if home_score > away_score else away_players
        lose_pool = away_players if home_score > away_score else home_players

        winner = _pick_slot(win_pool, _top_performer_key, linked_all)
        used_ids.add(winner.app_user_id)
        assignments.append(
            ResponderAssignment(
                question_index=1,
                role_slot="winner",
                player=winner,
                assignment_reason=(
                    f"Winning team standout ({winner.match_goals}G {winner.match_assists}A, {winner.match_points} pts)"
                    if winner in win_pool
                    else f"Linked fallback for winner slot ({winner.match_goals}G {winner.match_assists}A, {winner.match_points} pts)"
                ),
            )
        )

        loser = _pick_slot(lose_pool, _loser_storyline_key, linked_all)
        used_ids.add(loser.app_user_id)
        assignments.append(
            ResponderAssignment(
                question_index=2,
                role_slot="loser",
                player=loser,
                assignment_reason=(
                    f"Losing team storyline ({loser.match_goals}G {loser.match_assists}A, {loser.match_points} pts)"
                    if loser in lose_pool
                    else f"Linked fallback for loser slot ({loser.match_goals}G {loser.match_assists}A, {loser.match_points} pts)"
                ),
            )
        )
    else:
        home_rep = _pick_slot(home_players, _top_performer_key, linked_all)
        used_ids.add(home_rep.app_user_id)
        assignments.append(
            ResponderAssignment(
                question_index=1,
                role_slot="home_rep",
                player=home_rep,
                assignment_reason=(
                    f"Home team rep in draw ({home_rep.match_goals}G {home_rep.match_assists}A, {home_rep.match_points} pts)"
                ),
            )
        )

        away_rep = _pick_slot(away_players, _top_performer_key, linked_all)
        used_ids.add(away_rep.app_user_id)
        assignments.append(
            ResponderAssignment(
                question_index=2,
                role_slot="away_rep",
                player=away_rep,
                assignment_reason=(
                    f"Away team rep in draw ({away_rep.match_goals}G {away_rep.match_assists}A, {away_rep.match_points} pts)"
                ),
            )
        )

    avg_pts = (
        sum(p.match_points for p in match_players) / len(match_players)
        if match_players
        else 0.0
    )

    def _extreme_key(p: MatchPlayerContext) -> Tuple[float, int, int]:
        return (abs(p.match_points - avg_pts), p.match_goals + p.match_assists, -p.app_user_id)

    remaining_linked = [p for p in linked_all if p.app_user_id not in used_ids]
    third = _pick_from_pool(remaining_linked, _extreme_key, prefer_linked=False)
    if third is None:
        # Only 1-2 linked players exist: pick the linked player with the sharpest extreme vs avg
        third = max(linked_all, key=_extreme_key)
    role_desc = "Standout" if third.match_points >= avg_pts else "Underperformer"
    assignments.append(
        ResponderAssignment(
            question_index=3,
            role_slot="standout_or_underperformer",
            player=third,
            assignment_reason=(
                f"{role_desc} vs match avg {avg_pts:.1f} pts "
                f"({third.match_goals}G {third.match_assists}A, {third.match_points} pts)"
            ),
        )
    )
    return assignments


def _format_fixture_summary(m: MatchRecord, team_id: int, teams_by_id: Dict[int, Any]) -> Dict[str, Any]:
    is_home = m.home_team_id == team_id
    opp_id = m.away_team_id if is_home else m.home_team_id
    opp_name = teams_by_id[opp_id].name if opp_id in teams_by_id else f"Team #{opp_id}"
    gf = int(m.home_score or 0) if is_home else int(m.away_score or 0)
    ga = int(m.away_score or 0) if is_home else int(m.home_score or 0)
    outcome = "W" if gf > ga else ("L" if gf < ga else "D")
    return {
        "mw": m.matchweek,
        "opponent": opp_name,
        "venue": "H" if is_home else "A",
        "score": f"{gf}-{ga}",
        "result": outcome,
    }


def _standings_entry_map(snapshot: SeasonSnapshot) -> Dict[int, Dict[str, Any]]:
    if snapshot.max_official_mw <= 0:
        return {}
    table = snapshot.standings_timeline.get(snapshot.max_official_mw) or []
    return {int(row["team_id"]): dict(row) for row in table if "team_id" in row}


def _player_season_totals(
    snapshot: SeasonSnapshot,
    user_id: int,
    prior_to: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int, int, int, float, Tuple[Dict[str, Any], ...]]:
    matches_played = 0
    total_pts = 0
    total_g = 0
    total_a = 0
    recent: List[Dict[str, Any]] = []

    user_stats = snapshot.stats_by_user.get(user_id, [])
    entries: List[Tuple[int, int, MatchStatRecord, MatchRecord]] = []
    for st in user_stats:
        m = snapshot.matches_by_id.get(st.match_id)
        if m is None or m.status != "accepted" or m.id in snapshot.forfeit_match_ids:
            continue
        entries.append((m.matchweek, m.id, st, m))
        matches_played += 1
        total_pts += int(st.total_points)
        total_g += int(st.goals)
        total_a += int(st.assists)

    entries.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for mw, mid, st, m in entries:
        if prior_to is not None and (mw, mid) >= prior_to:
            continue
        recent.append(
            {
                "mw": mw,
                "score": f"{m.home_score}-{m.away_score}",
                "pts": int(st.total_points),
                "g": int(st.goals),
                "a": int(st.assists),
            }
        )
        if len(recent) >= 3:
            break

    avg_pts = (total_pts / matches_played) if matches_played > 0 else 0.0
    return matches_played, total_pts, total_g, total_a, avg_pts, tuple(recent)


def _build_leaderboard_watch(
    snapshot: SeasonSnapshot,
    match_players: Sequence[MatchPlayerContext],
) -> Dict[str, Any]:
    lb_entries: List[Dict[str, Any]] = []
    for uid, player in snapshot.players_by_id.items():
        s_m, s_pts, s_g, s_a, s_avg, _ = _player_season_totals(snapshot, uid)
        if s_m == 0:
            continue
        lb_entries.append(
            {
                "uid": uid,
                "name": player.name,
                "total_points": s_pts,
                "avg_points": round(s_avg, 2),
                "goals": s_g,
                "assists": s_a,
            }
        )

    mvp_sorted = sorted(lb_entries, key=lambda x: (-x["total_points"], -x["avg_points"], x["uid"]))
    goals_sorted = sorted(lb_entries, key=lambda x: (-x["goals"], -x["assists"], -x["total_points"], x["uid"]))
    assists_sorted = sorted(lb_entries, key=lambda x: (-x["assists"], -x["goals"], -x["total_points"], x["uid"]))

    mvp_rank = {e["uid"]: idx + 1 for idx, e in enumerate(mvp_sorted)}
    goals_rank = {e["uid"]: idx + 1 for idx, e in enumerate(goals_sorted)}
    assists_rank = {e["uid"]: idx + 1 for idx, e in enumerate(assists_sorted)}

    top_mvp_pts = mvp_sorted[0]["total_points"] if mvp_sorted else 0
    top_goals_val = goals_sorted[0]["goals"] if goals_sorted else 0
    top_assists_val = assists_sorted[0]["assists"] if assists_sorted else 0

    return {
        "top_mvp": [
            {
                "rank": idx + 1,
                "name": e["name"],
                "total_points": e["total_points"],
                "avg_points": e["avg_points"],
            }
            for idx, e in enumerate(mvp_sorted[:3])
        ],
        "top_scorers": [
            {"rank": idx + 1, "name": e["name"], "goals": e["goals"]}
            for idx, e in enumerate(goals_sorted[:3])
        ],
        "top_assisters": [
            {"rank": idx + 1, "name": e["name"], "assists": e["assists"]}
            for idx, e in enumerate(assists_sorted[:3])
        ],
        "match_players_ranks": [
            {
                "name": p.name,
                "mvp_rank": mvp_rank.get(p.app_user_id),
                "mvp_gap_to_1st": max(0, top_mvp_pts - p.season_points),
                "goals_rank": goals_rank.get(p.app_user_id),
                "goals_gap_to_1st": max(0, top_goals_val - p.season_goals),
                "assists_rank": assists_rank.get(p.app_user_id),
                "assists_gap_to_1st": max(0, top_assists_val - p.season_assists),
            }
            for p in match_players
        ],
    }


def build_snapshot_match_dossier(
    snapshot: SeasonSnapshot,
    match_id: int,
    links_by_user: Dict[int, PlayerLinkRecord],
) -> Optional[MatchInterviewDossier]:
    """Build a complete MatchInterviewDossier from a SeasonSnapshot (used by CLI/dry-run)."""
    match = snapshot.matches_by_id.get(int(match_id))
    if match is None or match.status != "accepted":
        return None
    if match.home_score is None or match.away_score is None:
        return None

    match_stats = snapshot.stats_by_match.get(match.id, [])
    if is_forfeit_match(match.home_score, match.away_score, match_stats):
        return None

    home_team = snapshot.teams_by_id.get(match.home_team_id)
    away_team = snapshot.teams_by_id.get(match.away_team_id)
    if home_team is None or away_team is None:
        return None

    match_order_key = (int(match.matchweek), int(match.id))
    prev_player_ids = (
        set(snapshot.previous_snapshot.players_by_id.keys())
        if snapshot.previous_snapshot is not None
        else None
    )

    stats_by_uid = {st.user_id: st for st in match_stats}
    players: List[MatchPlayerContext] = []
    for side, team in (("home", home_team), ("away", away_team)):
        for uid in (team.player1_id, team.player2_id):
            p = snapshot.players_by_id.get(uid)
            st = stats_by_uid.get(uid)
            link = links_by_user.get(uid)
            s_m, s_pts, s_g, s_a, s_avg, recent_form = _player_season_totals(
                snapshot, uid, prior_to=match_order_key
            )
            players.append(
                MatchPlayerContext(
                    app_user_id=uid,
                    name=p.name if p else f"Player #{uid}",
                    efootball_username=p.efootball_username if p else "",
                    team_id=team.id,
                    team_name=team.name,
                    side=side,
                    match_points=int(st.total_points) if st else 0,
                    match_goals=int(st.goals) if st else 0,
                    match_assists=int(st.assists) if st else 0,
                    telegram_user_id=link.telegram_user_id if link else None,
                    telegram_username=link.telegram_username if link else None,
                    is_newcomer=(uid not in prev_player_ids) if prev_player_ids is not None else False,
                    season_matches=s_m,
                    season_points=s_pts,
                    season_goals=s_g,
                    season_assists=s_a,
                    season_avg_points=s_avg,
                    recent_form=recent_form,
                )
            )

    responders = select_interview_responders(players, int(match.home_score), int(match.away_score))
    if not responders:
        return None

    standings_map = _standings_entry_map(snapshot)
    standings_context = {
        "total_teams": len(snapshot.teams),
        "home": standings_map.get(home_team.id),
        "away": standings_map.get(away_team.id),
    }
    leaderboard_watch = _build_leaderboard_watch(snapshot, players)

    def _recent_for_team(tid: int) -> Tuple[Dict[str, Any], ...]:
        items = [
            m
            for m in snapshot.official_matches
            if (int(m.matchweek), int(m.id)) < match_order_key
            and (m.home_team_id == tid or m.away_team_id == tid)
        ]
        items.sort(key=lambda m: (m.matchweek, m.id), reverse=True)
        return tuple(_format_fixture_summary(m, tid, snapshot.teams_by_id) for m in items[:4])

    h2h_cur = [
        _format_fixture_summary(m, home_team.id, snapshot.teams_by_id)
        for m in snapshot.accepted_matches
        if (int(m.matchweek), int(m.id)) < match_order_key
        and {m.home_team_id, m.away_team_id} == {home_team.id, away_team.id}
    ]

    prev_h2h: List[Dict[str, Any]] = []
    if snapshot.previous_snapshot is not None:
        prev = snapshot.previous_snapshot
        h_name_low = home_team.name.strip().lower()
        a_name_low = away_team.name.strip().lower()
        for m in prev.official_matches:
            ht = prev.teams_by_id.get(m.home_team_id)
            at = prev.teams_by_id.get(m.away_team_id)
            if ht is None or at is None:
                continue
            if {ht.name.strip().lower(), at.name.strip().lower()} == {h_name_low, a_name_low}:
                prev_h2h.append(
                    {
                        "mw": m.matchweek,
                        "home": ht.name,
                        "away": at.name,
                        "score": f"{m.home_score}-{m.away_score}",
                    }
                )

    season_id = int(snapshot.settings.get("loaded_season_id") or snapshot.settings.get("current_season_id") or 1)
    return MatchInterviewDossier(
        season_id=season_id,
        season_key=snapshot.season_key,
        match_id=match.id,
        matchweek=match.matchweek,
        home_team_id=home_team.id,
        home_team_name=home_team.name,
        away_team_id=away_team.id,
        away_team_name=away_team.name,
        home_score=int(match.home_score),
        away_score=int(match.away_score),
        players=tuple(players),
        responders=tuple(responders),
        standings_context=standings_context,
        leaderboard_watch=leaderboard_watch,
        home_recent_fixtures=_recent_for_team(home_team.id),
        away_recent_fixtures=_recent_for_team(away_team.id),
        h2h_history=tuple(h2h_cur),
        previous_season_h2h=tuple(prev_h2h),
    )


def format_interview_question_html(
    question_index: int,
    total_questions: int,
    dossier: MatchInterviewDossier,
    responder: ResponderAssignment,
    question_text: str,
) -> str:
    """Render one Telegram HTML message tagging the assigned responder."""
    p = responder.player
    esc_name = html.escape(p.name)
    esc_team = html.escape(p.team_name)
    esc_home = html.escape(dossier.home_team_name)
    esc_away = html.escape(dossier.away_team_name)
    esc_q = html.escape(question_text.strip())

    mention = (
        f'<a href="tg://user?id={p.telegram_user_id}">{esc_name}</a>'
        if p.telegram_user_id is not None
        else esc_name
    )

    return (
        f"🎙️ <b>Post-Match Press Conference ({question_index}/{total_questions})</b>\n"
        f"<b>MW{dossier.matchweek}:</b> {esc_home} {dossier.home_score}–{dossier.away_score} {esc_away}\n\n"
        f"<b>To:</b> {mention} ({esc_team})\n"
        f"{esc_q}\n\n"
        f"<i>Reply directly to this message with a voice note.</i>"
    )
