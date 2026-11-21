"""Compare power anomaly detectors on held-out synthetic households."""

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression


MINUTES_PER_DAY = 1440
WINDOW = 60
ACTIVE_WATTS = 35.0
FALSE_ALARM_TARGET = 0.01


@dataclass
class Household:
    features: np.ndarray
    labels: np.ndarray
    events: tuple[slice, ...]
    long_normal_minutes: np.ndarray


def generate_household(rng, allow_faults):
    """Generate minute-level power and label only the unintended extension."""
    days = 14
    size = days * MINUTES_PER_DAY
    power = rng.normal(rng.uniform(2, 9), 1.2, size).clip(0)
    faults = np.zeros(size, dtype=bool)
    typical_duration = rng.integers(15, 55)
    typical_power = rng.uniform(75, 400)
    start_hours = rng.choice([7, 12, 18, 21], 2, replace=False)
    fault_days = rng.choice(days, rng.integers(2, 5), replace=False) if allow_faults else ()

    for day in range(days):
        weekend_shift = 60 if day % 7 >= 5 else 0
        for slot, hour in enumerate(start_hours):
            start = day * MINUTES_PER_DAY + hour * 60 + weekend_shift
            start += int(rng.integers(-25, 26))
            duration = int(max(5, rng.normal(typical_duration, 8)))
            if rng.random() < 0.14:
                duration += int(rng.integers(15, 65))
            intended_end = min(size, start + duration)
            end = intended_end
            if slot == 0 and day in fault_days:
                end = min(size, intended_end + int(rng.integers(12, 65)))
                faults[intended_end:end] = True
            power[start:end] += rng.normal(typical_power, typical_power * 0.06, end - start)

    windows = np.lib.stride_tricks.sliding_window_view(power, WINDOW)
    active = windows > ACTIVE_WATTS
    # Count consecutive active minutes ending at the current observation.
    run = np.cumprod(active[:, ::-1], axis=1).sum(axis=1)
    angle = 2 * np.pi * np.arange(WINDOW - 1, size) / MINUTES_PER_DAY
    features = np.column_stack((
        windows / 500,
        windows.mean(axis=1) / 500,
        windows.std(axis=1) / 500,
        run / WINDOW,
        np.sin(angle),
        np.cos(angle),
    ))
    labels = faults[WINDOW - 1:]
    boundaries = np.flatnonzero(np.diff(np.r_[False, labels, False]))
    events = tuple(slice(start, end) for start, end in boundaries.reshape(-1, 2))
    long_normal_minutes = (run >= 45) & ~labels
    return Household(features, labels, events, long_normal_minutes)


def fit_and_score(features, labels, households):
    if np.all(labels == labels[0]):
        return [np.full(len(home.labels), float(labels[0])) for home in households]
    model = LogisticRegression(solver="liblinear", class_weight="balanced", max_iter=500)
    model.fit(features, labels)
    return [model.predict_proba(home.features)[:, 1] for home in households]


def choose_threshold(validation, scores):
    """Set the threshold using equally weighted normal minutes per household."""
    normal_scores = [score[~home.labels] for home, score in zip(validation, scores)]
    values = np.concatenate(normal_scores)
    weights = np.concatenate([np.full(len(score), 1 / len(score)) for score in normal_scores])
    order = np.argsort(values)
    cumulative = np.cumsum(weights[order])
    position = np.searchsorted(cumulative, (1 - FALSE_ALARM_TARGET) * cumulative[-1])
    return float(values[order[position]])


def evaluate(validation, test, scores):
    threshold = choose_threshold(validation, scores[:len(validation)])
    rows = []
    all_delays = []
    long_normal_alarms = 0
    long_normal_minutes = 0
    for household_id, home, score in zip(range(18, 24), test, scores[len(validation):]):
        alarms = score > threshold
        delays = []
        for event in home.events:
            hits = np.flatnonzero(alarms[event])
            if hits.size:
                delays.append(int(hits[0]))
        events_found = len(delays)
        all_delays.extend(delays)
        long_minutes = int(home.long_normal_minutes.sum())
        long_alarms = int((alarms & home.long_normal_minutes).sum())
        long_normal_minutes += long_minutes
        long_normal_alarms += long_alarms
        rows.append({
            "household_id": household_id,
            "events": len(home.events),
            "events_detected": events_found,
            "detection_delays_minutes": delays,
            "long_normal_minutes": long_minutes,
            "long_normal_alarms": long_alarms,
            "event_recall": events_found / len(home.events),
            "false_alarm_rate": float(alarms[~home.labels].mean()),
        })
    return {
        "threshold": threshold,
        "event_recall": float(np.mean([row["event_recall"] for row in rows])),
        "false_alarm_rate": float(np.mean([row["false_alarm_rate"] for row in rows])),
        "median_delay_minutes": float(np.median(all_delays)) if all_delays else None,
        "long_normal_false_alarm_rate": (
            long_normal_alarms / long_normal_minutes if long_normal_minutes else None
        ),
        "households": rows,
    }


def average_models(results):
    households = [home for result in results for home in result["households"]]
    delays = [delay for home in households for delay in home["detection_delays_minutes"]]
    long_minutes = sum(home["long_normal_minutes"] for home in households)
    long_alarms = sum(home["long_normal_alarms"] for home in households)
    return {
        "median_delay_minutes": float(np.median(delays)) if delays else None,
        "long_normal_false_alarm_rate": long_alarms / long_minutes if long_minutes else None,
        "event_recall": float(np.mean([result["event_recall"] for result in results])),
        "false_alarm_rate": float(np.mean([result["false_alarm_rate"] for result in results])),
        "models": results,
    }


def run(seed):
    generation, sampling = [np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(2)]
    # Household profiles are drawn from the same distribution for all splits.
    no_fault_ids = set(generation.choice(14, 3, replace=False))
    households = [generate_household(generation, i not in no_fault_ids) for i in range(24)]
    train, validation, test = households[:14], households[14:18], households[18:]
    evaluation = validation + test

    rule = evaluate(validation, test, [home.features[:, WINDOW + 2] for home in evaluation])
    independent = []
    for i, home in enumerate(train):
        result = evaluate(validation, test, fit_and_score(home.features, home.labels, evaluation))
        result.update(training_household_id=i, training_fault_events=len(home.events))
        independent.append(result)

    features = np.concatenate([home.features for home in train])
    labels = np.concatenate([home.labels for home in train])
    pooled = evaluate(validation, test, fit_and_score(features, labels, evaluation))

    # Match a full single-household training set in minutes, spreading the
    # pooled sample across households as evenly as possible.
    sample_size = len(train[0].labels)
    per_household, remainder = divmod(sample_size, len(train))
    indices = np.concatenate([
        i * sample_size + sampling.choice(sample_size, per_household + (i < remainder), replace=False)
        for i in range(len(train))
    ])
    matched = evaluate(validation, test, fit_and_score(features[indices], labels[indices], evaluation))
    sampled = np.zeros_like(labels)
    sampled[indices] = True
    matched.update(
        training_windows=sample_size,
        training_fault_windows=int(labels[indices].sum()),
        training_fault_events=sum(
            bool(sampled[i * sample_size:(i + 1) * sample_size][event].any())
            for i, home in enumerate(train) for event in home.events
        ),
    )
    return {
        "seed": seed,
        "normal_minute_false_alarm_target": FALSE_ALARM_TARGET,
        "household_split": {"train": list(range(14)), "validation": list(range(14, 18)),
                            "test": list(range(18, 24))},
        "duration_rule": rule,
        "independent": average_models(independent),
        "centralized": pooled,
        "centralized_matched_windows": matched,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", nargs="+", type=int, default=[42, 43, 44])
    parser.add_argument("--output", type=Path, help="Write detailed results as JSON.")
    args = parser.parse_args()
    results = [run(seed) for seed in args.seeds]
    methods = ("duration_rule", "independent", "centralized", "centralized_matched_windows")
    print(f"{'seed':>5}  {'method':<30}  {'recall':>8}  {'FPR':>8}  "
          f"{'long-run FPR':>12}  {'median delay':>12}")
    for result in results:
        for method in methods:
            metrics = result[method]
            long_fpr = metrics["long_normal_false_alarm_rate"]
            delay = metrics["median_delay_minutes"]
            long_fpr_text = f"{long_fpr:.2%}" if long_fpr is not None else "—"
            delay_text = f"{delay:g} min" if delay is not None else "—"
            print(f"{result['seed']:>5}  {method:<30}  "
                  f"{metrics['event_recall']:>8.2%}  {metrics['false_alarm_rate']:>8.2%}  "
                  f"{long_fpr_text:>12}  {delay_text:>12}")
    if args.output:
        args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
