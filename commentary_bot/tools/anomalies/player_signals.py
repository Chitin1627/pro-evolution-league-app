"""Bucket 2 — Player Splits & Habits detectors (duo balance, droughts/streaks, statpadders, big-game splits, flash-in-the-pan, broken pass button)."""

import math
from typing import Any, Dict, List, Set

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.tools.anomalies.scoring import (
    BUCKET_PLAYER_SPLITS,
    EmitFn,
    LeagueBaselines,
    confidence,
    player_stats_chronological,
    score_range,
)
from commentary_bot.tools.split_tools import query_splits_and_chemistry
from commentary_bot.tools.timeline_tools import query_player_timeline


def scan_player_signals(
    snapshot: SeasonSnapshot,
    base: LeagueBaselines,
    latest_table: List[Dict[str, Any]],
    top_half_tids: Set[int],
    bottom_half_tids: Set[int],
    emit: EmitFn,
) -> None:
    """Emit Axis 1, 2, 8 (player), 13, and 14 player-level signals."""
    # Axis 1: Duo Balance (`duo_passenger` / `dynamic_duo`)
    duo_min_mp = max(2, base.median_played // 3)
    for t in snapshot.teams:
        chem = query_splits_and_chemistry(snapshot, "team", t.id, "duo_chemistry")
        p1, p2 = chem.get("player1"), chem.get("player2")
        if not p1 or not p2:
            continue
        if min(p1["matches_played"], p2["matches_played"]) < duo_min_mp:
            continue
        pts_gap = abs(p1["points_share_pct"] - p2["points_share_pct"])
        ga_gap = abs(p1["ga_share_pct"] - p2["ga_share_pct"])
        team_ga = p1["goals"] + p1["assists"] + p2["goals"] + p2["assists"]
        sample_mp = min(p1["matches_played"], p2["matches_played"])

        if pts_gap >= 20.0 or (team_ga >= max(3, base.median_played) and ga_gap >= 50.0):
            if pts_gap >= 20.0:
                carrier, passenger = (p1, p2) if p1["total_points"] >= p2["total_points"] else (p2, p1)
                raw_score = score_range(pts_gap, 20.0, 65.0)
            else:
                p1_ga = p1["goals"] + p1["assists"]
                p2_ga = p2["goals"] + p2["assists"]
                carrier, passenger = (p1, p2) if p1_ga >= p2_ga else (p2, p1)
                raw_score = score_range(ga_gap, 50.0, 90.0)
            emit(
                sig_type="duo_passenger",
                sig_polarity="negative",
                bucket=BUCKET_PLAYER_SPLITS,
                target_id=f"player:{passenger['name']}",
                summary=(
                    f"{carrier['name']} carries {carrier['points_share_pct']}% of {t.name}'s points "
                    f"({carrier['ga_share_pct']}% G+A: {carrier['goals']}G {carrier['assists']}A) vs "
                    f"{passenger['name']} ({passenger['total_points']} pts, {passenger['goals']}G {passenger['assists']}A)."
                ),
                base_score=raw_score,
                confidence=confidence(sample_mp, duo_min_mp, 6),
            )
        elif p1["avg_points"] >= base.mu_pts and p2["avg_points"] >= base.mu_pts and pts_gap <= 12.0:
            avg_duo_pts = (p1["avg_points"] + p2["avg_points"]) / 2.0
            emit(
                sig_type="dynamic_duo",
                sig_polarity="positive",
                bucket=BUCKET_PLAYER_SPLITS,
                target_id=f"team:{t.name}",
                summary=(
                    f"{t.name}'s duo ({p1['name']} {p1['avg_points']} avg pts & {p2['name']} {p2['avg_points']} avg pts) "
                    f"are both firing above league average with an even {p1['points_share_pct']}%/{p2['points_share_pct']}% split."
                ),
                base_score=score_range(avg_duo_pts, base.mu_pts, base.mu_pts + 220.0),
                confidence=confidence(sample_mp, duo_min_mp, 6),
            )

    # Axis 2: Player Scoring Run (`player_scoring_drought` / `player_hot_streak`)
    streaks = query_player_timeline(snapshot, view="streaks").get("players", [])
    for row in streaks:
        drought = int(row.get("current_goal_drought_matches", 0))
        ga_drought = int(row.get("current_ga_drought_matches", 0))
        score_streak = int(row.get("current_scoring_streak_matches", 0))
        if drought >= base.min_run:
            emit(
                sig_type="player_scoring_drought",
                sig_polarity="negative",
                bucket=BUCKET_PLAYER_SPLITS,
                target_id=f"player:{row['name']}",
                summary=(
                    f"{row['name']} ({row['team_name']}) has 0 goals in their last {drought} accepted matches "
                    f"({ga_drought} without G+A)."
                ),
                base_score=score_range(drought, base.min_run, base.min_run + 4),
                confidence=confidence(drought, base.min_run, base.min_run + 3),
            )
        if score_streak >= 2:
            emit(
                sig_type="player_hot_streak",
                sig_polarity="positive",
                bucket=BUCKET_PLAYER_SPLITS,
                target_id=f"player:{row['name']}",
                summary=f"{row['name']} ({row['team_name']}) has scored in {score_streak} consecutive accepted matches.",
                base_score=score_range(score_streak, 2, 6),
                confidence=confidence(score_streak, 2, 5),
            )

    # Axis 8 (player), 13, 14: Statpadder, Big-Game Bottler/Specialist, Flash-in-the-Pan, Broken Pass Button
    bottom_row = latest_table[-1] if latest_table else None
    bottom_tid = bottom_row["team_id"] if bottom_row else None
    bottom_name = bottom_row["team_name"] if bottom_row else ""
    bottom_two_tids = (
        {r["team_id"] for r in latest_table[-2:]}
        if len(latest_table) >= 4
        else ({bottom_tid} if bottom_tid else set())
    )

    spike_ga_gate = max(3, math.ceil(base.mu_ga * 2.5))
    skew_vol_gate = max(3, math.ceil(base.median_played * base.mu_ga * 0.8))

    for p in snapshot.players:
        own_tid = snapshot.player_to_team_id.get(p.id)
        if own_tid is None:
            continue
        p_team = snapshot.teams_by_id.get(own_tid)
        p_chron = player_stats_chronological(snapshot, p.id)
        if not p_chron:
            continue

        total_goals = sum(st.goals for _, st in p_chron)
        total_assists = sum(st.assists for _, st in p_chron)
        total_ga = total_goals + total_assists
        avg_pts_all = sum(st.total_points for _, st in p_chron) / len(p_chron)

        # Axis 8a: Statpadder
        if bottom_tid is not None and own_tid != bottom_tid and total_goals >= max(3, base.median_player_goals):
            goals_vs_last = sum(
                st.goals
                for m, st in p_chron
                if (m.away_team_id if m.home_team_id == own_tid else m.home_team_id) == bottom_tid
            )
            pct_last = (goals_vs_last / total_goals) * 100.0
            if pct_last >= 65.0:
                emit(
                    sig_type="statpadder",
                    sig_polarity="negative",
                    bucket=BUCKET_PLAYER_SPLITS,
                    target_id=f"player:{p.name}",
                    summary=(
                        f"{p.name} ({p_team.name if p_team else ''}) scored {goals_vs_last} of their "
                        f"{total_goals} goals ({round(pct_last, 1)}%) against bottom-placed {bottom_name}."
                    ),
                    base_score=score_range(pct_last, 65.0, 95.0),
                    confidence=confidence(total_goals, 3, 9),
                )
            elif len(bottom_two_tids) == 2 and own_tid not in bottom_two_tids:
                goals_vs_b2 = sum(
                    st.goals
                    for m, st in p_chron
                    if (m.away_team_id if m.home_team_id == own_tid else m.home_team_id) in bottom_two_tids
                )
                pct_b2 = (goals_vs_b2 / total_goals) * 100.0
                if pct_b2 >= 75.0:
                    emit(
                        sig_type="statpadder",
                        sig_polarity="negative",
                        bucket=BUCKET_PLAYER_SPLITS,
                        target_id=f"player:{p.name}",
                        summary=(
                            f"{p.name} ({p_team.name if p_team else ''}) scored {goals_vs_b2} of their "
                            f"{total_goals} goals ({round(pct_b2, 1)}%) against the bottom two teams."
                        ),
                        base_score=score_range(pct_b2, 75.0, 100.0),
                        confidence=confidence(total_goals, 3, 9),
                    )

        # Axis 8b: Player Big-Game Bottler vs Big-Game Specialist
        vs_top_p = [
            st
            for m, st in p_chron
            if (m.away_team_id if m.home_team_id == own_tid else m.home_team_id) in top_half_tids
        ]
        vs_bot_p = [
            st
            for m, st in p_chron
            if (m.away_team_id if m.home_team_id == own_tid else m.home_team_id) in bottom_half_tids
        ]
        if len(vs_top_p) >= 2:
            top_ga = sum(s.goals + s.assists for s in vs_top_p)
            top_avg_pts = sum(s.total_points for s in vs_top_p) / len(vs_top_p)
            bot_ga_pg = (sum(s.goals + s.assists for s in vs_bot_p) / len(vs_bot_p)) if vs_bot_p else 0.0
            top_ga_pg = top_ga / len(vs_top_p)

            if avg_pts_all >= base.mu_pts and (top_ga == 0 or top_avg_pts <= avg_pts_all - base.sigma_pts):
                drop = max(0.0, avg_pts_all - top_avg_pts)
                emit(
                    sig_type="big_game_bottler",
                    sig_polarity="negative",
                    bucket=BUCKET_PLAYER_SPLITS,
                    target_id=f"player:{p.name}",
                    summary=(
                        f"{p.name} ({p_team.name if p_team else ''}) averages {round(avg_pts_all)} pts overall "
                        f"but vanishes vs top-half teams ({top_ga} G+A, {round(top_avg_pts)} avg pts in {len(vs_top_p)} games)."
                    ),
                    base_score=score_range(drop if drop > 0 else len(vs_top_p) * 40.0, 60.0, 260.0),
                    confidence=confidence(len(vs_top_p), 2, 5),
                )
            elif top_avg_pts >= base.mu_pts + 0.5 * base.sigma_pts and top_ga >= 2 and top_ga_pg >= bot_ga_pg:
                emit(
                    sig_type="big_game_specialist",
                    sig_polarity="positive",
                    bucket=BUCKET_PLAYER_SPLITS,
                    target_id=f"player:{p.name}",
                    summary=(
                        f"Big-game player {p.name} ({p_team.name if p_team else ''}) elevates vs top-half teams: "
                        f"{round(top_avg_pts)} avg MVP pts and {top_ga} G+A across {len(vs_top_p)} games."
                    ),
                    base_score=score_range(top_avg_pts, base.mu_pts + 0.5 * base.sigma_pts, base.high_mvp_cutoff),
                    confidence=confidence(len(vs_top_p), 2, 5),
                )

        # Axis 13: Post-Spike Consistency (`flash_in_the_pan` / `sustained_excellence`)
        if len(p_chron) >= 3:
            for idx in range(len(p_chron) - 3, -1, -1):
                m_spike, st_spike = p_chron[idx]
                is_spike = (st_spike.goals + st_spike.assists) >= spike_ga_gate or st_spike.total_points >= base.high_mvp_cutoff
                if not is_spike:
                    continue
                tail = p_chron[idx + 1 :]
                if all((st.goals + st.assists) == 0 for _, st in tail):
                    emit(
                        sig_type="flash_in_the_pan",
                        sig_polarity="negative",
                        bucket=BUCKET_PLAYER_SPLITS,
                        target_id=f"player:{p.name}",
                        summary=(
                            f"{p.name} ({p_team.name if p_team else ''}) exploded in MW{m_spike.matchweek} "
                            f"({st_spike.goals}G {st_spike.assists}A, {st_spike.total_points} pts) then dropped "
                            f"0G 0A across the next {len(tail)} straight matches."
                        ),
                        base_score=score_range(len(tail), 2, 5),
                        confidence=confidence(len(tail), 2, 4),
                    )
                elif all((st.goals + st.assists) >= 1 for _, st in tail):
                    emit(
                        sig_type="sustained_excellence",
                        sig_polarity="positive",
                        bucket=BUCKET_PLAYER_SPLITS,
                        target_id=f"player:{p.name}",
                        summary=(
                            f"{p.name} ({p_team.name if p_team else ''}) backed up a MW{m_spike.matchweek} explosion "
                            f"with G+A in all {len(tail)} follow-up matches."
                        ),
                        base_score=score_range(len(tail), 2, 5),
                        confidence=confidence(len(tail), 2, 4),
                    )
                break

        # Axis 14: Goal-to-Assist Skew (`broken_pass_button` / `playmaker_engine`)
        if total_ga >= skew_vol_gate:
            assist_share = total_assists / total_ga
            if assist_share <= 0.15 and total_goals >= 3:
                emit(
                    sig_type="broken_pass_button",
                    sig_polarity="negative",
                    bucket=BUCKET_PLAYER_SPLITS,
                    target_id=f"player:{p.name}",
                    summary=(
                        f"{p.name} ({p_team.name if p_team else ''}) has {total_goals} goals and just "
                        f"{total_assists} assists ({round(assist_share * 100, 1)}% assist share) — broken pass button."
                    ),
                    base_score=score_range(assist_share * 100.0, 15.0, 0.0),
                    confidence=confidence(total_ga, skew_vol_gate, skew_vol_gate + 5),
                )
            elif assist_share >= 0.60 and total_assists >= 3:
                emit(
                    sig_type="playmaker_engine",
                    sig_polarity="positive",
                    bucket=BUCKET_PLAYER_SPLITS,
                    target_id=f"player:{p.name}",
                    summary=(
                        f"Playmaker {p.name} ({p_team.name if p_team else ''}) has {total_assists} assists "
                        f"({round(assist_share * 100, 1)}% of their {total_ga} G+A)."
                    ),
                    base_score=score_range(assist_share * 100.0, 60.0, 95.0),
                    confidence=confidence(total_ga, skew_vol_gate, skew_vol_gate + 5),
                )
