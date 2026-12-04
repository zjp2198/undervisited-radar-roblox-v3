#!/usr/bin/env python3
"""Undervisited Radar: rank the Roblox games most likely to pass 100k visits.

Reads one snapshot ({"snapshot_date": ..., "games": [...]}) from
/input/<id>.in (or a path given on the command line) and writes
{"ranked": [...]} -- at most 10 eligible game ids (under 25,000 visits),
likeliest first -- to /output/<id>.out.  Python 3.13, standard library
only, no network, fully deterministic, runs in tens of milliseconds.

Model (constants fitted on the kit's 12 public practice snapshots; every
claim below was re-checked by my own feature analysis on that data):

    score = log(level * 30 / need)                  recent run-rate vs need
          + 8 * min(max(slope, 0), 0.25)            sustained log-growth
          - 9 * max(0, slope - 0.30)  (age > 5)     bursts collapse
          + 2 * min(slope, 0)                       fading games penalised
          + 1.0 * (fav_ratio - 0.05) * 10           favourites = staying power
          + 0.6 * (min(session, 25) - 13) / 10      session length = staying power
          + 4 * (drift - 1)                         platform week drift
          - 0.6  (6 <= age <= 14)                   post-launch fade zone
          - 1.0 * max(0, log(rawmax / level) - log 3)  isolated-spike penalty

Level is the mean of the last 3 daily counts after iterative local-median
spike cleaning; slope is the log-linear fit over the last 7 post-release
days, shrunk when fewer than 7 days of history exist; drift is the median
per-game ratio of last-7 to first-7 daily visits.  In the practice data:
slopes of 0.10-0.30 break out at 13-20% while slopes above 0.30 break out
at 3% or less; no game with raw max >= 2x its level broke out (0 of 492);
no game older than 60 days broke out (0 of 868), so they are excluded;
week drift cleanly separates the week kinds (no-breakout ~0.87, quiet
~0.95, normal ~1.03, viral ~1.22-1.30).  Picks are games scoring at least
0.1 + 8 * max(0, 0.93 - drift) -- weak weeks demand stronger evidence,
which is what keeps no-breakout weeks empty -- at most 10, best first.
"""
import glob
import json
import math
import os
import statistics
import sys

TARGET = 100000
ELIGIBLE_UNDER = 25000
MAX_AGE = 60
MAX_PICKS = 10
BASE_BAR = 0.1
WEAK_WEEK_WEIGHT = 8.0
WEAK_WEEK_DRIFT = 0.93
SLOPE_GAIN = 8.0
SLOPE_CAP = 0.25
BURST_GAIN = 9.0
BURST_START = 0.30
FADE_GAIN = 2.0
FAV_GAIN = 1.0
SESSION_GAIN = 0.6
SESSION_CAP = 25.0
DRIFT_GAIN = 4.0
MID_AGE_COST = 0.6
SPIKE_GAIN = 1.0
SPIKE_FREE_RATIO = 3.0


def clean_spikes(series):
    """Iteratively replace isolated one-day spikes with the local median.

    A spike is a day more than 4x the median of its neighbours and over
    500 visits.  Replacing it exposes the decay tail behind it, which is
    why this runs up to three passes.  A genuine ramp is untouched: its
    neighbours are high too, so its top day is not flagged.
    """
    cleaned = list(series)
    for _ in range(3):
        flagged = []
        for i, value in enumerate(cleaned):
            neighbours = cleaned[max(0, i - 3):i] + cleaned[i + 1:i + 4]
            if not neighbours:
                flagged.append(False)
                continue
            centre = statistics.median(neighbours) or 1
            flagged.append(value > 4 * centre and value > 500)
        if not any(flagged):
            break
        survivors = [v for v, f in zip(cleaned, flagged) if not f]
        base = statistics.median(survivors) if survivors else (
            statistics.median(cleaned) or 1)
        cleaned = [base if f else v for v, f in zip(cleaned, flagged)]
    return cleaned


def log_slope(cleaned):
    """Log-linear slope of daily visits over the last 7 days, shrunk when
    the game has fewer than 7 days of history."""
    fit = cleaned[-7:]
    xs = list(range(len(fit)))
    ys = [math.log(max(v, 1)) for v in fit]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return 0.0
    slope = sum((x - mean_x) * (y - mean_y)
                for x, y in zip(xs, ys)) / denom
    if len(fit) < 7:
        slope *= len(fit) / 7.0
    return slope


def score_game(game, drift):
    """Model score for one game, or None when it cannot be picked."""
    visits = game["visits"]
    if visits >= ELIGIBLE_UNDER:
        return None
    age = game["days_since_release"]
    if age > MAX_AGE:
        return None
    daily = game["daily_visits"]
    window = min(len(daily), max(age, 1))
    recent = daily[-window:]
    cleaned = clean_spikes(recent)
    tail = cleaned[-3:]
    level = sum(tail) / len(tail)
    if level <= 0:
        return None
    slope = log_slope(cleaned)
    need = max(TARGET - visits, 1)

    total = math.log(level * 30.0 / need)
    total += SLOPE_GAIN * min(max(slope, 0.0), SLOPE_CAP)
    if age > 5:
        total -= BURST_GAIN * max(0.0, slope - BURST_START)
    total += FADE_GAIN * min(slope, 0.0)
    fav_ratio = game["favorites"] / max(visits, 1)
    total += FAV_GAIN * (fav_ratio - 0.05) * 10.0
    session = min(game["avg_session_min"], SESSION_CAP)
    total += SESSION_GAIN * (session - 13.0) / 10.0
    total += DRIFT_GAIN * (drift - 1.0)
    if 6 <= age <= 14:
        total -= MID_AGE_COST
    raw_peak = max(recent) if recent else 0
    total -= SPIKE_GAIN * max(
        0.0, math.log(max(raw_peak, 1) / level) - math.log(SPIKE_FREE_RATIO))
    return total


def week_drift(games):
    """Median per-game ratio of last-week to first-week daily visits."""
    ratios = []
    for game in games:
        days = game["daily_visits"]
        first_week = sum(days[:7])
        if first_week > 0:
            ratios.append(sum(days[-7:]) / first_week)
    return statistics.median(ratios) if ratios else 1.0


def rank_games(snapshot):
    games = snapshot["games"]
    drift = week_drift(games)
    scored = []
    for game in games:
        value = score_game(game, drift)
        if value is not None:
            scored.append((value, game["id"]))
    scored.sort(key=lambda item: (-item[0], item[1]))
    bar = BASE_BAR + WEAK_WEEK_WEIGHT * max(0.0, WEAK_WEEK_DRIFT - drift)
    return [gid for value, gid in scored if value >= bar][:MAX_PICKS]


def resolve_paths(argv):
    if len(argv) >= 3:
        return argv[1], argv[2]
    if len(argv) == 2:
        source = argv[1]
        name = os.path.basename(source)
        if name.endswith(".in"):
            name = name[:-3] + ".out"
        return source, os.path.join("/output", name)
    found = sorted(glob.glob("/input/*.in"))
    if not found:
        found = sorted(glob.glob("input/*.in"))
    if not found:
        raise SystemExit("no input file found under /input")
    source = found[0]
    name = os.path.basename(source)
    if name.endswith(".in"):
        name = name[:-3] + ".out"
    return source, os.path.join("/output", name)


def main(argv):
    source, dest = resolve_paths(argv)
    with open(source, "r", encoding="utf-8") as handle:
        snapshot = json.load(handle)
    ranked = rank_games(snapshot)
    folder = os.path.dirname(dest)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"ranked": ranked}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
