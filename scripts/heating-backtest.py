#!/usr/bin/env python3
"""Replay space heating using Home Assistant hourly recorder statistics."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
from math import sqrt
from pathlib import Path
from statistics import linear_regression, mean, quantiles
from zoneinfo import ZoneInfo

HOUR = timedelta(hours=1)
LOCAL = ZoneInfo("Europe/Helsinki")
COUNTER = "sensor.stiebel_eltron_can_daily_heating_energy_consumption"
OUTSIDE = "sensor.stiebel_eltron_can_outside_temperature"
PRICE = "sensor.electricity_price_all_in"
ROOM = "sensor.h5102_bfe2_temperature"
UTC = ZoneInfo("UTC")


@dataclass(frozen=True)
class Reading:
    kwh: float
    outdoor: float
    price: float | None


def hourly_readings(records):
    series = {
        sensor: {datetime.fromisoformat(row["start"]): row for row in rows}
        for sensor, rows in records.items()
    }
    counter = series[COUNTER]
    readings = {}
    for hour, row in counter.items():
        previous = counter.get(hour - HOUR, {}).get("max")
        current = row.get("max")
        low = row.get("min")
        outdoor = series[OUTSIDE].get(hour, {}).get("mean")
        price = series.get(PRICE, {}).get(hour, {}).get("mean")
        if None in (previous, current, low, outdoor):
            continue
        if low < previous - 0.001 or not 0 <= current - previous <= 5:
            # Skip daily resets and large jumps whose timing cannot be recovered.
            continue
        readings[hour] = Reading(current - previous, outdoor, price)
    return readings


def fit(readings, by_hour):
    groups = defaultdict(list)
    for time, reading in readings:
        groups[time.astimezone(LOCAL).hour if by_hour else None].append(reading)
    return {
        key: linear_regression(
            [r.outdoor for r in group], [r.kwh for r in group]
        )
        for key, group in groups.items()
        if len({r.outdoor for r in group}) >= 2
    }


def predict(model, hour, reading):
    slope, intercept = model[hour.astimezone(LOCAL).hour if None not in model else None]
    return max(0, intercept + slope * reading.outdoor)


def window(readings, start, end):
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour < end:
        fraction = (min(end, hour + HOUR) - max(start, hour)) / HOUR
        yield hour, readings[hour], fraction
        hour += HOUR


def validate(readings, baseline, by_hour, hours):
    errors = []
    weeks = defaultdict(list)
    for hour, reading in baseline:
        local = hour.astimezone(LOCAL)
        weeks[local.isocalendar()[:2]].append((hour, reading))
    for held_out in weeks.values():
        withheld = {hour for hour, _ in held_out}
        model = fit([(hour, row) for hour, row in baseline if hour not in withheld], by_hour)
        for start, _ in held_out:
            if start.astimezone(LOCAL).hour % 3:
                continue
            try:
                slots = list(window(readings, start, start + hours * HOUR))
            except KeyError:
                continue
            if any(hour not in withheld for hour, _, _ in slots):
                continue
            try:
                errors.append(sum(predict(model, h, r) - r.kwh for h, r, _ in slots))
            except KeyError:
                continue
    if len(errors) < 2:
        raise ValueError("Not enough complete blocks across multiple baseline weeks")
    return mean(map(abs, errors)), quantiles(list(map(abs, errors)), n=10)[8], len(errors)


def compare(readings, model, start, end):
    slots = list(window(readings, start, end))
    actual = sum(row.kwh * fraction for _, row, fraction in slots)
    expected = sum(predict(model, hour, row) * fraction for hour, row, fraction in slots)
    saving = None
    if all(row.price is not None for _, row, _ in slots):
        saving = sum(
            (predict(model, hour, row) - row.kwh) * fraction * row.price
            for hour, row, fraction in slots
        )
    return actual, expected, saving


def matched_days(readings, room, start, end, first_date, cutoff):
    trial = [reading for _, reading, _ in window(readings, start, end)]
    starting_room = room[start - HOUR]
    hours = int((end - start) / HOUR)
    local_start = start.astimezone(LOCAL)
    local_end = end.astimezone(LOCAL)
    clock_hours = [(start + i * HOUR).astimezone(LOCAL).hour for i in range(hours)]
    for offset in range((cutoff - first_date).days):
        day = first_date + timedelta(days=offset)
        candidate_start = datetime.combine(day, local_start.time(), LOCAL).astimezone(UTC)
        candidate_end = candidate_start + hours * HOUR
        if (day >= local_start.date()
                or (candidate_end - timedelta(seconds=1)).astimezone(LOCAL).date() >= cutoff
                or candidate_end.astimezone(LOCAL).time() != local_end.time()):
            continue
        try:
            slots = list(window(readings, candidate_start, candidate_end))
            room_delta = room[candidate_start - HOUR] - starting_room
        except KeyError:
            continue
        if [hour.astimezone(LOCAL).hour for hour, _, _ in slots] != clock_hours:
            continue

        candidate = [reading for _, reading, _ in slots]
        outdoor_error = sqrt(mean((a.outdoor - b.outdoor) ** 2 for a, b in zip(trial, candidate)))
        trial_prices_available = all(reading.price is not None for reading in trial)
        saving = (
            sum((b.kwh - a.kwh) * a.price for a, b in zip(trial, candidate))
            if trial_prices_available else None
        )
        yield (
            sqrt(outdoor_error ** 2 + room_delta ** 2), day, outdoor_error, room_delta,
            sum(reading.kwh for reading in candidate), saving,
        )


def print_matches(records, readings, start, end, first_date, cutoff, count):
    if start >= end or start.minute or end.minute or start.second or end.second:
        raise ValueError("Match windows must start and end on whole hours, in chronological order")
    room = {
        datetime.fromisoformat(row["start"]): row["mean"]
        for row in records.get(ROOM, []) if row.get("mean") is not None
    }
    try:
        trial = list(window(readings, start, end))
        starting_room = room[start - HOUR]
        candidates = sorted(matched_days(readings, room, start, end, first_date, cutoff))
    except KeyError as error:
        raise ValueError(f"Trial window needs complete pump and outdoor data and the preceding hour of room data. Missing {error}") from error

    print(f"Trial {start.astimezone(LOCAL):%Y-%m-%d %H:%M}–{end.astimezone(LOCAL):%Y-%m-%d %H:%M}: "
          f"{sum(row.kwh for _, row, _ in trial):.2f} kWh, "
          f"{starting_room:.1f} °C indoors in the preceding hour")
    for _, day, outdoor_error, room_delta, kwh, saving in candidates[:count]:
        cost = f", trial saving at trial prices €{saving:+.2f}" if saving is not None else ""
        print(f"  {day}: {kwh:.2f} kWh, hourly outdoor RMSE {outdoor_error:.1f} °C, "
              f"starting room difference {room_delta:+.1f} °C{cost}")
    if not candidates:
        print("  No comparable dates with complete data in the baseline range")


def local_time(value):
    time = datetime.fromisoformat(value)
    return (time if time.tzinfo else time.replace(tzinfo=LOCAL)).astimezone(UTC)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("statistics", type=Path, help="JSON from ha-read.py statistics --period hour")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True, help="First baseline date in Helsinki")
    parser.add_argument("--before", type=date.fromisoformat, required=True, help="Exclusive baseline cutoff in Helsinki")
    parser.add_argument("--event", action="append", default=[], help="Local start of a three-hour setback (repeatable)")
    parser.add_argument("--match", nargs=2, metavar=("TRIAL_START", "TRIAL_END"), type=local_time,
                        help="Find historical controls for a whole-hour window (Helsinki local time)")
    parser.add_argument("--top", type=int, default=5, help="Number of matched dates to show")
    args = parser.parse_args()
    if args.top < 1 or args.start >= args.before:
        parser.error("Provide a positive match count and a nonempty baseline date range")

    records = json.loads(args.statistics.read_text())
    records = records.get("statistics", records)
    readings = hourly_readings(records)
    if args.match:
        try:
            print_matches(records, readings, *args.match, args.start, args.before, args.top)
        except ValueError as error:
            parser.error(str(error))
        if not args.event:
            return
    baseline = [
        (hour, row) for hour, row in readings.items()
        if args.start <= hour.astimezone(LOCAL).date() < args.before and row.outdoor <= 10
    ]
    try:
        pooled, by_hour = (validate(readings, baseline, group, 3) for group in (False, True))
        use_hour = by_hour[0] < pooled[0]
        recovery_mae, recovery_p90, recovery_count = validate(readings, baseline, use_hour, 9)
    except ValueError as error:
        parser.error(str(error))
    print(f"Baseline: {len(baseline)} hourly readings across "
          f"{len({hour.astimezone(LOCAL).date() for hour, _ in baseline})} dates")
    for name, (mae, p90, count) in (("Same model all day", pooled), ("By clock hour", by_hour)):
        print(f"{name}: held-out-week error {mae:.2f} kWh per 3h "
              f"(90th percentile {p90:.2f} kWh, {count} blocks)")
    model = fit(baseline, use_hour)
    min_outdoor = min(row.outdoor for _, row in baseline)
    max_outdoor = max(row.outdoor for _, row in baseline)
    print(f"Baseline outdoor temperatures: {min_outdoor:.1f} to {max_outdoor:.1f} °C")
    print(f"Selected model over 9h: average error {recovery_mae:.2f} kWh "
          f"(90th percentile {recovery_p90:.2f} kWh, {recovery_count} blocks)")
    print(f"Selected: {'by clock hour' if use_hour else 'same model all day'}")
    for event in args.event:
        start = local_time(event)
        print(event)
        try:
            outside_training = any(
                not min_outdoor <= row.outdoor <= max_outdoor
                for _, row, _ in window(readings, start, start + 9 * HOUR)
            )
        except KeyError:
            outside_training = False
        if outside_training:
            print("  Some outdoor temperatures are outside the baseline range")
        for label, first, last in (("setback", 0, 3), ("recovery", 3, 9), ("combined", 0, 9)):
            try:
                actual, expected, saving = compare(readings, model, start + first * HOUR, start + last * HOUR)
            except KeyError:
                print(f"  {label}: missing or invalid hourly readings")
                continue
            cost = f", estimated saving €{saving:+.2f}" if saving is not None else ""
            print(f"  {label}: {actual:.2f} kWh observed vs {expected:.2f} kWh baseline{cost}")


if __name__ == "__main__":
    main()
