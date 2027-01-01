"""Bucket 1 — Single-Match Drama detectors (blowouts, goal fests, upsets, MVP ratings, deadline dodgers)."""

from collections import defaultdict
from typing import Dict, List, Set

from commentary_bot.db.league_reader import MatchStatRecord
from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.tools.anomalies.scoring import (
    BUCKET_MATCH_DRAMA,
    BUCKET_TEAM_TRENDS,
    EmitFn,
    LeagueBaselines,
    confidence,
    recency_multiplier,
    score_range,
)


def scan_match_signals(
    snapshot: SeasonSnapshot,
    base: LeagueBaselines,
    pos_map: Dict[int, int],
    top_half_tids: Set[int],
    bottom_half_tids: Set[int],
    target_mw: int,
    emit: EmitFn,
) -> None:
    """Emit Axis 6, 7, 11, 12, and 17 single-match signals (plus multi-scalp team giant-killers)."""
    top_half_wins_by_underdog: Dict[int, List[str]] = defaultdict(list)

    for m in snapshot.accepted_matches:
        if m.home_score is None or m.away_score is None:
            continue
        ht = snapshot.teams_by_id.get(m.home_team_id)
        at = snapshot.teams_by_id.get(m.away_team_id)
        if not ht or not at:
            continue

        recency = recency_multiplier(m.matchweek, snapshot.max_official_mw)
        margin = abs(m.home_score - m.away_score)
        tot_goals = m.home_score + m.away_score
        score_str = f"{ht.name} {m.home_score}-{m.away_score} {at.name}"

        # Admin-awarded 3-0 walkover/forfeit: never emit blowout or 0-MVP disasterclass signals
        if snapshot.is_forfeit_match(m.id):
            winner, loser = (ht, at) if m.home_score > m.away_score else (at, ht)
            emit(
                sig_type="deadline_dodger",
                sig_polarity="negative",
                bucket=BUCKET_MATCH_DRAMA,
                target_id=f"team:{loser.name}",
                summary=(
                    f"MW{m.matchweek} forfeit/walkover: {loser.name} conceded a 3-0 admin forfeit "
                    f"to {winner.name} (no stats recorded — banter {loser.name} for dodging the fixture, "
                    f"NOT {winner.name} for having 0 MVP points)."
                ),
                base_score=74.0,
                recency=recency,
            )
            continue

        # Axis 6a: Blowout Loss / Statement Win (hard floor >= 3)
        if margin >= base.blowout_margin:
            winner, loser = (ht, at) if m.home_score > m.away_score else (at, ht)
            m_score = score_range(margin, base.blowout_margin, base.blowout_margin + 4)
            emit(
                sig_type="blowout_loss",
                sig_polarity="negative",
                bucket=BUCKET_MATCH_DRAMA,
                target_id=f"team:{loser.name}",
                summary=f"MW{m.matchweek}: {winner.name} demolished {loser.name} ({m.home_score}-{m.away_score}).",
                base_score=m_score,
                recency=recency,
            )
            emit(
                sig_type="statement_win",
                sig_polarity="positive",
                bucket=BUCKET_MATCH_DRAMA,
                target_id=f"team:{winner.name}",
                summary=f"MW{m.matchweek} statement win: {winner.name} crushed {loser.name} ({m.home_score}-{m.away_score}).",
                base_score=m_score,
                recency=recency,
            )

        # Axis 6b: Goal Fest Thriller (e.g. 5-4, 4-4, 6-3)
        if tot_goals >= base.goal_fest_total:
            gf_score = score_range(tot_goals, base.goal_fest_total, base.goal_fest_total + 4)
            loser_name = (
                at.name if m.home_score > m.away_score else (ht.name if m.away_score > m.home_score else ht.name)
            )
            emit(
                sig_type="goal_fest",
                sig_polarity="negative",
                bucket=BUCKET_MATCH_DRAMA,
                target_id=f"team:{loser_name}",
                summary=f"MW{m.matchweek} defensive chaos ({tot_goals} goals): {score_str} — neither defense showed up.",
                base_score=gf_score,
                recency=recency,
            )
            emit(
                sig_type="goal_fest",
                sig_polarity="positive",
                bucket=BUCKET_MATCH_DRAMA,
                target_id=f"match:{ht.name}_vs_{at.name}_mw{m.matchweek}",
                summary=f"MW{m.matchweek} {tot_goals}-goal classic: {score_str}.",
                base_score=gf_score,
                recency=recency,
            )

        # Axis 7: Upset Victim / Giant Killer (Team)
        hp, ap = pos_map.get(ht.id, 99), pos_map.get(at.id, 99)
        if m.home_score > m.away_score:
            if ht.id in bottom_half_tids and at.id in top_half_tids:
                top_half_wins_by_underdog[ht.id].append(f"#{ap} {at.name} ({m.home_score}-{m.away_score} MW{m.matchweek})")
            if hp - ap >= base.min_rank_gap:
                u_score = score_range(hp - ap, base.min_rank_gap, max(base.min_rank_gap + 3, base.n_teams - 1))
                emit(
                    sig_type="upset_victim",
                    sig_polarity="negative",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"team:{at.name}",
                    summary=f"MW{m.matchweek} upset: #{hp} {ht.name} stunned #{ap} {at.name} ({m.home_score}-{m.away_score}).",
                    base_score=u_score,
                    recency=recency,
                )
                emit(
                    sig_type="giant_killer",
                    sig_polarity="positive",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"team:{ht.name}",
                    summary=f"MW{m.matchweek} giant-killing: #{hp} {ht.name} knocked off #{ap} {at.name} ({m.home_score}-{m.away_score}).",
                    base_score=u_score,
                    recency=recency,
                )
        elif m.away_score > m.home_score:
            if at.id in bottom_half_tids and ht.id in top_half_tids:
                top_half_wins_by_underdog[at.id].append(f"#{hp} {ht.name} ({m.home_score}-{m.away_score} MW{m.matchweek})")
            if ap - hp >= base.min_rank_gap:
                u_score = score_range(ap - hp, base.min_rank_gap, max(base.min_rank_gap + 3, base.n_teams - 1))
                emit(
                    sig_type="upset_victim",
                    sig_polarity="negative",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"team:{ht.name}",
                    summary=f"MW{m.matchweek} upset: #{ap} {at.name} stunned #{hp} {ht.name} ({m.home_score}-{m.away_score}).",
                    base_score=u_score,
                    recency=recency,
                )
                emit(
                    sig_type="giant_killer",
                    sig_polarity="positive",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"team:{at.name}",
                    summary=f"MW{m.matchweek} giant-killing: #{ap} {at.name} knocked off #{hp} {ht.name} ({m.home_score}-{m.away_score}).",
                    base_score=u_score,
                    recency=recency,
                )

        # Axis 11 & 12: Per-Match MVP Ratings
        m_stats = snapshot.stats_by_match.get(m.id, [])
        stats_by_tid: Dict[int, List[MatchStatRecord]] = defaultdict(list)
        for st in m_stats:
            st_tid = snapshot.player_to_team_id.get(st.user_id)
            if st_tid is not None:
                stats_by_tid[st_tid].append(st)

        handled_duo_tids = set()
        for tid, t_stats in stats_by_tid.items():
            if len(t_stats) >= 2 and all(s.total_points < base.low_mvp_cutoff for s in t_stats):
                t_obj = snapshot.teams_by_id.get(tid)
                if t_obj:
                    handled_duo_tids.add(tid)
                    avg_duo = sum(s.total_points for s in t_stats) / len(t_stats)
                    names_pts = " & ".join(
                        f"{snapshot.players_by_id[s.user_id].name} ({s.total_points} pts)"
                        for s in t_stats
                        if s.user_id in snapshot.players_by_id
                    )
                    emit(
                        sig_type="sub_800_disasterclass",
                        sig_polarity="negative",
                        bucket=BUCKET_MATCH_DRAMA,
                        target_id=f"team:{t_obj.name}",
                        summary=f"MW{m.matchweek} synchronized horror show by {t_obj.name} in {score_str}: {names_pts}.",
                        base_score=min(100.0, score_range(avg_duo, base.low_mvp_cutoff, 550.0) + 12.0),
                        recency=recency,
                    )

        for st in m_stats:
            player = snapshot.players_by_id.get(st.user_id)
            st_tid = snapshot.player_to_team_id.get(st.user_id)
            if not player or st_tid is None:
                continue
            p_team = snapshot.teams_by_id.get(st_tid)
            is_home = st_tid == m.home_team_id
            team_gf, team_ga = (m.home_score, m.away_score) if is_home else (m.away_score, m.home_score)

            if st_tid not in handled_duo_tids and st.total_points < base.low_mvp_cutoff:
                emit(
                    sig_type="sub_800_disasterclass",
                    sig_polarity="negative",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"player:{player.name}",
                    summary=(
                        f"MW{m.matchweek} disasterclass: {player.name} ({p_team.name if p_team else ''}) "
                        f"dropped {st.total_points} MVP pts ({st.goals}G, {st.assists}A) in {score_str}."
                    ),
                    base_score=score_range(st.total_points, base.low_mvp_cutoff, 550.0),
                    recency=recency,
                )

            if st.total_points >= base.high_mvp_cutoff and (st.goals + st.assists) >= 1:
                emit(
                    sig_type="mvp_masterclass",
                    sig_polarity="positive",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"player:{player.name}",
                    summary=(
                        f"MW{m.matchweek} masterclass: {player.name} ({p_team.name if p_team else ''}) "
                        f"posted {st.total_points} MVP pts ({st.goals}G, {st.assists}A) in {score_str}."
                    ),
                    base_score=score_range(st.total_points, base.high_mvp_cutoff, base.high_mvp_cutoff + 300.0),
                    recency=recency,
                )

            if st.total_points >= base.empty_mvp_cutoff and st.goals == 0 and st.assists == 0:
                bonus = 12.0 if (team_gf == 0 and team_ga == 0) or (team_gf < team_ga) else 0.0
                emit(
                    sig_type="empty_calorie_mvp",
                    sig_polarity="negative",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"player:{player.name}",
                    summary=(
                        f"MW{m.matchweek} empty-calorie MVP farming: {player.name} ({p_team.name if p_team else ''}) "
                        f"racked up {st.total_points} MVP pts with 0G and 0A in {score_str}."
                    ),
                    base_score=min(100.0, score_range(st.total_points, base.empty_mvp_cutoff, base.empty_mvp_cutoff + 350.0) + bonus),
                    recency=recency,
                )

            if team_gf - team_ga == 1 and team_gf >= 2:
                contrib_share = (st.goals + st.assists) / team_gf
                if contrib_share >= 0.65 and st.goals >= 1:
                    emit(
                        sig_type="clinical_match_winner",
                        sig_polarity="positive",
                        bucket=BUCKET_MATCH_DRAMA,
                        target_id=f"player:{player.name}",
                        summary=(
                            f"MW{m.matchweek} clutch match-winner: {player.name} contributed {st.goals}G {st.assists}A "
                            f"in {p_team.name if p_team else ''}'s tight {score_str} win."
                        ),
                        base_score=score_range(contrib_share * 100.0, 65.0, 100.0),
                        recency=recency,
                    )

    # Multi-scalp Giant Killer summary (bottom-half team with 2+ top-half wins)
    for tid, scalps in top_half_wins_by_underdog.items():
        if len(scalps) >= 2:
            t_obj = snapshot.teams_by_id.get(tid)
            if t_obj:
                emit(
                    sig_type="giant_killer",
                    sig_polarity="positive",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t_obj.name}",
                    summary=f"Bottom-half giant-killers {t_obj.name} have already beaten {len(scalps)} top-half sides: {', '.join(scalps[:3])}.",
                    base_score=score_range(len(scalps), 2, 5),
                    confidence=confidence(len(scalps), 2, 4),
                )

    # Axis 17: Fixture Compliance (`deadline_dodger`)
    mw_matches = [m for m in snapshot.matches if m.matchweek == target_mw]
    if mw_matches:
        completed_in_mw = sum(1 for m in mw_matches if m.status in ("accepted", "auto_drawn"))
        completion_pct = completed_in_mw / len(mw_matches)
        for m in mw_matches:
            if m.status in ("pending", "disputed"):
                ht = snapshot.teams_by_id.get(m.home_team_id)
                at = snapshot.teams_by_id.get(m.away_team_id)
                h_name = ht.name if ht else "Unknown"
                a_name = at.name if at else "Unknown"
                base_sev = 45.0 + 35.0 * completion_pct + (12.0 if m.status == "disputed" else 0.0)
                emit(
                    sig_type="deadline_dodger",
                    sig_polarity="negative",
                    bucket=BUCKET_MATCH_DRAMA,
                    target_id=f"match:{h_name}_vs_{a_name}_mw{m.matchweek}",
                    summary=(
                        f"MW{m.matchweek} {h_name} vs {a_name} is still '{m.status}' "
                        f"({completed_in_mw}/{len(mw_matches)} MW{m.matchweek} fixtures already finished)."
                    ),
                    base_score=min(95.0, base_sev),
                )
