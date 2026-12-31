"""Bucket 3 — Team & Table Trends detectors (scoring/form streaks, draws, defense, home/away, table trajectory, GD illusion)."""

import math
from typing import Any, Dict, List, Optional, Set, Tuple

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.tools.anomalies.scoring import (
    BUCKET_TEAM_TRENDS,
    EmitFn,
    LeagueBaselines,
    confidence,
    score_range,
    tail_count,
    team_official_chronological,
)


def _ppg(games: List[Tuple[int, int]]) -> float:
    if not games:
        return 0.0
    pts = sum(3 if gf > ga else (1 if gf == ga else 0) for gf, ga in games)
    return pts / len(games)


def scan_team_signals(
    snapshot: SeasonSnapshot,
    base: LeagueBaselines,
    latest_table: List[Dict[str, Any]],
    row_by_tid: Dict[int, Dict[str, Any]],
    top_half_tids: Set[int],
    last_n_matches: Optional[int],
    emit: EmitFn,
) -> None:
    """Emit Axis 3, 4, 5, 8 (team), 9, 10, 15, and 16 team-level signals."""
    team_avg_gf = max(0.8, base.mu_goals / 2.0)
    tear_goals_gate = max(3, math.ceil(base.mu_goals))
    cs_drought_gate = max(3, base.min_run + 1)

    for t in snapshot.teams:
        chron = team_official_chronological(snapshot, t.id)
        played = len(chron)
        if played == 0:
            continue

        # Axis 3: Team Scoring Run
        team_goalless = tail_count(chron, lambda item: item[1] == 0)
        if team_goalless >= 2:
            emit(
                sig_type="team_scoring_drought",
                sig_polarity="negative",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} have failed to score in {team_goalless} consecutive official matches.",
                base_score=score_range(team_goalless, 2, 5),
                confidence=confidence(team_goalless, 2, 4),
            )
        team_tear = tail_count(chron, lambda item: item[1] >= tear_goals_gate)
        if team_tear >= 2:
            emit(
                sig_type="team_scoring_tear",
                sig_polarity="positive",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} have scored {tear_goals_gate}+ goals in {team_tear} consecutive matches.",
                base_score=score_range(team_tear, 2, 5),
                confidence=confidence(team_tear, 2, 4),
            )

        # Axis 4: Winless Skid vs Win Streak
        form = snapshot.team_recent_form(t.id)
        winless_streak = int(form.get("winless_streak", 0))
        win_streak = tail_count(chron, lambda item: item[1] > item[2])
        if winless_streak >= base.min_run:
            emit(
                sig_type="winless_skid",
                sig_polarity="negative",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=(
                    f"{t.name} are winless in {winless_streak} straight official matches "
                    f"(recent form: {form.get('recent_form', '')})."
                ),
                base_score=score_range(winless_streak, base.min_run, base.min_run + 4),
                confidence=confidence(winless_streak, base.min_run, base.min_run + 3),
            )
        win_gate = 2 if base.median_played <= 2 else 3
        if win_streak >= win_gate:
            emit(
                sig_type="win_streak",
                sig_polarity="positive",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} are riding a {win_streak}-match winning streak ({form.get('recent_form', '')}).",
                base_score=score_range(win_streak, win_gate, win_gate + 4),
                confidence=confidence(win_streak, win_gate, win_gate + 3),
            )

        # Axis 5: Draw Merchant vs Unbeaten Run
        draw_streak = tail_count(chron, lambda item: item[1] == item[2])
        row = row_by_tid.get(t.id, {})
        drawn = int(row.get("drawn", 0))
        won = int(row.get("won", 0))
        lost = int(row.get("lost", 0))
        draw_rate = drawn / played
        draw_rate_gate = max(0.50, base.league_draw_rate + 0.18)

        if draw_streak >= 3 or (played >= max(3, base.median_played // 2) and drawn >= 2 and draw_rate >= draw_rate_gate):
            if draw_streak >= 3:
                d_score = score_range(draw_streak, 3, 6)
                d_summary = (
                    f"{t.name} (#{row.get('position')}, {row.get('points')} pts) have drawn {draw_streak} "
                    f"straight matches ({drawn} draws in {played} played: W{won}-D{drawn}-L{lost})."
                )
            else:
                d_score = score_range(draw_rate * 100.0, 50.0, 85.0)
                d_summary = (
                    f"{t.name} (#{row.get('position')}, {row.get('points')} pts) have drawn {drawn} of "
                    f"{played} matches ({round(draw_rate * 100)}% draw rate; W{won}-D{drawn}-L{lost})."
                )
            emit(
                sig_type="draw_merchant",
                sig_polarity="negative",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=d_summary,
                base_score=d_score,
                confidence=confidence(played, 3, 7),
            )

        unbeaten_streak = tail_count(chron, lambda item: item[1] >= item[2])
        if unbeaten_streak >= 3:
            run_slice = chron[-unbeaten_streak:]
            run_wins = sum(1 for _, gf, ga in run_slice if gf > ga)
            run_draws = unbeaten_streak - run_wins
            if run_wins >= 2 and run_wins > run_draws:
                emit(
                    sig_type="unbeaten_run",
                    sig_polarity="positive",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t.name}",
                    summary=(
                        f"{t.name} are unbeaten in {unbeaten_streak} straight matches "
                        f"({run_wins}W-{run_draws}D in that run)."
                    ),
                    base_score=score_range(unbeaten_streak, 3, 8),
                    confidence=confidence(unbeaten_streak, 3, 6),
                )

        # Axis 10: Defense & Clean Sheets
        conceded_streak = tail_count(chron, lambda item: item[2] > 0)
        if conceded_streak >= cs_drought_gate:
            emit(
                sig_type="clean_sheet_drought",
                sig_polarity="negative",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} have gone {conceded_streak} straight matches without keeping a clean sheet.",
                base_score=score_range(conceded_streak, cs_drought_gate, cs_drought_gate + 4),
                confidence=confidence(conceded_streak, cs_drought_gate, cs_drought_gate + 3),
            )

        if played >= 3:
            ga_total = sum(ga for _, _, ga in chron)
            ga_per_game = ga_total / played
            leaky_gate = max(2.2, team_avg_gf * 1.45)
            if ga_per_game >= leaky_gate:
                emit(
                    sig_type="defensive_shambles",
                    sig_polarity="negative",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t.name}",
                    summary=(
                        f"{t.name} are leaking {round(ga_per_game, 2)} goals/game "
                        f"({ga_total} conceded in {played} matches vs league avg {round(team_avg_gf, 2)})."
                    ),
                    base_score=score_range(ga_per_game, leaky_gate, leaky_gate + 1.8),
                    confidence=confidence(played, 3, 7),
                )

        cs_streak = tail_count(chron, lambda item: item[2] == 0)
        if cs_streak >= 2:
            emit(
                sig_type="defensive_fortress",
                sig_polarity="positive",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} have kept {cs_streak} consecutive clean sheets.",
                base_score=score_range(cs_streak, 2, 5),
                confidence=confidence(cs_streak, 2, 4),
            )
        elif played >= 3:
            ga_total = sum(ga for _, _, ga in chron)
            ga_per_game = ga_total / played
            fortress_gate = min(0.85, team_avg_gf * 0.5)
            if ga_per_game <= fortress_gate:
                emit(
                    sig_type="defensive_fortress",
                    sig_polarity="positive",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t.name}",
                    summary=f"{t.name} allow just {round(ga_per_game, 2)} goals/game ({ga_total} conceded in {played}).",
                    base_score=score_range(ga_per_game, fortress_gate, 0.0),
                    confidence=confidence(played, 3, 7),
                )

        # Axis 15: Home vs Away Split
        ha_window = chron[-last_n_matches:] if (last_n_matches and last_n_matches > 0) else chron
        home_games = [(gf, ga) for m, gf, ga in ha_window if m.home_team_id == t.id]
        away_games = [(gf, ga) for m, gf, ga in ha_window if m.away_team_id == t.id]

        if len(home_games) >= 2 and len(away_games) >= 2:
            h_ppg = _ppg(home_games)
            a_ppg = _ppg(away_games)
            ppg_diff = abs(h_ppg - a_ppg)
            weak_ppg = min(h_ppg, a_ppg)
            if ppg_diff >= 1.5 and weak_ppg <= 0.75:
                weak_label = "away" if a_ppg < h_ppg else "at home"
                emit(
                    sig_type="home_away_collapse",
                    sig_polarity="negative",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t.name}",
                    summary=(
                        f"{t.name} have a massive venue split: {round(h_ppg, 2)} PPG at home ({len(home_games)}G) "
                        f"vs {round(a_ppg, 2)} PPG away ({len(away_games)}G) — collapsing {weak_label}."
                    ),
                    base_score=score_range(ppg_diff, 1.5, 2.75),
                    confidence=confidence(len(home_games) + len(away_games), 4, 10),
                )
        if len(away_games) >= 3 and _ppg(away_games) >= 2.25:
            a_ppg = _ppg(away_games)
            emit(
                sig_type="road_warriors",
                sig_polarity="positive",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} are dominant on the road: {round(a_ppg, 2)} PPG across {len(away_games)} away games.",
                base_score=score_range(a_ppg, 2.25, 3.0),
                confidence=confidence(len(away_games), 3, 6),
            )
        if len(home_games) >= 3 and _ppg(home_games) >= 2.50:
            h_ppg = _ppg(home_games)
            emit(
                sig_type="home_fortress",
                sig_polarity="positive",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{t.name}",
                summary=f"{t.name} have turned home turf into a fortress: {round(h_ppg, 2)} PPG across {len(home_games)} home games.",
                base_score=score_range(h_ppg, 2.50, 3.0),
                confidence=confidence(len(home_games), 3, 6),
            )

        # Axis 8 (team): Big-Game Bottler vs Big-Game Specialist
        overall_ppg = _ppg([(gf, ga) for _, gf, ga in chron])
        vs_top = [
            (gf, ga)
            for m, gf, ga in chron
            if (m.away_team_id if m.home_team_id == t.id else m.home_team_id) in top_half_tids
        ]
        if len(vs_top) >= 2:
            top_ppg = _ppg(vs_top)
            if t.id in top_half_tids and top_ppg <= 1.0 and top_ppg <= overall_ppg - 0.6:
                emit(
                    sig_type="big_game_bottler",
                    sig_polarity="negative",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t.name}",
                    summary=(
                        f"{t.name} average {round(overall_ppg, 2)} PPG overall but collapse to "
                        f"{round(top_ppg, 2)} PPG across {len(vs_top)} matches vs top-half rivals."
                    ),
                    base_score=score_range(overall_ppg - top_ppg, 0.6, 2.2),
                    confidence=confidence(len(vs_top), 2, 5),
                )
            elif top_ppg >= 2.0:
                emit(
                    sig_type="big_game_specialist",
                    sig_polarity="positive",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{t.name}",
                    summary=f"{t.name} thrive in big games: {round(top_ppg, 2)} PPG across {len(vs_top)} matches vs top-half rivals.",
                    base_score=score_range(top_ppg, 2.0, 3.0),
                    confidence=confidence(len(vs_top), 2, 5),
                )

    # Axis 9: Table Trajectory (`table_collapse` / `table_climber`)
    if snapshot.max_official_mw >= 2:
        peak_pos: Dict[int, int] = {}
        trough_pos: Dict[int, int] = {}
        for mw in range(1, snapshot.max_official_mw + 1):
            for r in snapshot.standings_timeline.get(mw, []):
                tid = r["team_id"]
                pos = int(r["position"])
                peak_pos[tid] = min(peak_pos.get(tid, 99), pos)
                trough_pos[tid] = max(trough_pos.get(tid, 0), pos)

        for r in latest_table:
            tid = r["team_id"]
            cur = int(r["position"])
            drop = cur - peak_pos.get(tid, cur)
            climb = trough_pos.get(tid, cur) - cur
            if drop >= base.min_rank_swing:
                emit(
                    sig_type="table_collapse",
                    sig_polarity="negative",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{r['team_name']}",
                    summary=f"{r['team_name']} peaked at #{peak_pos[tid]} earlier this season but sits #{cur} now.",
                    base_score=score_range(drop, base.min_rank_swing, max(base.min_rank_swing + 2, base.n_teams - 1)),
                    confidence=confidence(snapshot.max_official_mw, 2, 6),
                )
            if climb >= base.min_rank_swing:
                emit(
                    sig_type="table_climber",
                    sig_polarity="positive",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{r['team_name']}",
                    summary=f"{r['team_name']} climbed from #{trough_pos[tid]} earlier this season up to #{cur}.",
                    base_score=score_range(climb, base.min_rank_swing, max(base.min_rank_swing + 2, base.n_teams - 1)),
                    confidence=confidence(snapshot.max_official_mw, 2, 6),
                )

    # Axis 16: Table Rank vs GD Illusion (`gd_table_illusion` / `unlucky_underdog`)
    for r in latest_table:
        played = int(r.get("played", 0))
        if played < 3:
            continue
        pos = int(r["position"])
        gd = int(r["goal_difference"])
        if pos <= base.top_half_cutoff and gd <= (played / 2.0):
            higher_gd_below = [
                other for other in latest_table if int(other["position"]) > pos and int(other["goal_difference"]) > gd
            ]
            if higher_gd_below:
                best_below = max(higher_gd_below, key=lambda o: int(o["goal_difference"]))
                gd_deficit = int(best_below["goal_difference"]) - gd
                emit(
                    sig_type="gd_table_illusion",
                    sig_polarity="negative",
                    bucket=BUCKET_TEAM_TRENDS,
                    target_id=f"team:{r['team_name']}",
                    summary=(
                        f"#{pos} {r['team_name']} sit in the top half with just {gd:+d} GD across {played} games, "
                        f"trailing #{best_below['position']} {best_below['team_name']} ({int(best_below['goal_difference']):+d} GD)."
                    ),
                    base_score=score_range(gd_deficit, 1, 8),
                    confidence=confidence(played, 3, 7),
                )
        elif pos > base.top_half_cutoff and gd > 0:
            emit(
                sig_type="unlucky_underdog",
                sig_polarity="positive",
                bucket=BUCKET_TEAM_TRENDS,
                target_id=f"team:{r['team_name']}",
                summary=f"#{pos} {r['team_name']} sit in the bottom half despite a positive {gd:+d} Goal Difference ({played} played).",
                base_score=score_range(gd, 1, 8),
                confidence=confidence(played, 3, 7),
            )
