"""Retrospective US heating-degree-day nowcast of residential natural gas demand."""

from calendar import monthrange
from datetime import date
from statistics import mean
from .store import record, unpack


def study(db, clock, rows):
    sources = [r for (kind, _), r in rows.items() if kind == "energy_observation"]
    weather, gas = {}, {}
    for r in sorted(sources, key=lambda r: (r["seen"], r["name"])):
        body = unpack(r)
        target = gas if body["unit"] == "million cubic feet" else weather
        target.update(body["months"])
    shared = sorted(weather.keys() & gas.keys())
    if not shared:
        return
    daily = {}
    for key in shared:
        when = date.fromisoformat(key + "-01")
        n = monthrange(when.year, when.month)[1]
        daily[when.year * 12 + when.month - 1] = (weather[key] / n, gas[key] / n, key)
    observations = []
    warmup = 0
    for t, (x, y, label) in sorted(daily.items()):
        prior = daily.get(t - 12)
        train = [v for k, v in daily.items() if k <= t - 3]
        if not prior or len(train) < 12:
            warmup += 1
            continue
        mx = mean(a for a, _, _ in train)
        my = mean(b for _, b, _ in train)
        denominator = sum((a - mx) ** 2 for a, _, _ in train)
        if not denominator:
            continue
        slope = sum((a - mx) * (b - my) for a, b, _ in train) / denominator
        baseline = prior[1]
        adjusted = baseline + slope * (x - prior[0])
        observations.append(
            dict(
                month=label,
                actual_mmcf_per_day=y,
                seasonal=baseline,
                weather_adjusted=adjusted,
                train_months=len(train),
                last_training_month=max(v[2] for v in train),
            )
        )
    if not observations:
        return
    output = dict(
        state="evaluated retrospectively",
        matched_months=len(shared),
        gas_months_without_degree_days=sorted(gas.keys() - weather.keys()),
        degree_day_months_without_gas=sorted(weather.keys() - gas.keys()),
        warmup_or_missing_previous_year=warmup,
        scored_months=len(observations),
        weather_MAE_mmcf_per_day=mean(
            abs(r["weather_adjusted"] - r["actual_mmcf_per_day"]) for r in observations
        ),
        seasonal_MAE_mmcf_per_day=mean(
            abs(r["seasonal"] - r["actual_mmcf_per_day"]) for r in observations
        ),
        observations=observations,
        reasons=[
            "Target is US residential gas consumption per day. Compare last year's same calendar month with a correction for realized heating degree days per day. Months within a winter share conditions.",
            "Observed monthly weather and revised EIA demand are retrospective. Historical timely availability has not been verified. This evaluates a physical relationship, without a gas-price forecast, settlement mapping, executable quote, fees or order.",
        ],
    )
    record(
        db,
        "US heating and residential gas",
        clock,
        sources,
        {
            "version": 1,
            "min_training_months": 12,
            "exclude_recent_months": 2,
            "unit": "million cubic feet per day",
            "baseline": "year-ago daily demand",
            "feature": "population-weighted realized HDD per day",
        },
        output,
    )
    return output
