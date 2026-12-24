# SPDX-License-Identifier: GPL-3.0-or-later
"""The referee. It holds a contract, measures, and never takes an agent's word for anything.

A rule gives a margin: how far a measurement is from breaking it, as a share of the limit. Above zero is kept, below is
broken. Margins make breaking a graph a search with a direction, which is what the saboteur's own hunting uses.
"""

import numpy as np

from x3d_arsenal.core import ArsenalError


def _finite(m, r):
    return (1.0 if m["finite"] else -1.0), m["finite"], "every coordinate is a finite number"


def _instances(m, r):
    n, lo, hi = m["instances"], r.get("min", 1), r.get("max", 10**9)
    return min(n / lo - 1, 1 - n / hi), n, f"{lo:,} to {hi:,} instances"


def _download(m, r):
    n = m["unique_triangles"]
    return (1 - n / r["max"]) if n else -1.0, n, f"at most {r['max']:,} unique triangles to download"


def _drawn(m, r):
    return 1 - m["drawn_triangles"] / r["max"], m["drawn_triangles"], f"at most {r['max']:,} triangles drawn"


def _box(m, r):
    if "low" not in m:
        return -1.0, None, "something to put in the box"
    half, low, high = np.array(r["half"], float), np.array(m["low"]), np.array(m["high"])
    reach = np.maximum(np.abs(low), np.abs(high))
    return float((1 - reach / half).min()), [low.tolist(), high.tolist()], f"stay within ±{r['half']} m"


def _ground(m, r):
    if "low" not in m:
        return -1.0, None, "something to stand on the ground"
    sink = max(0.0, -m["low"][2])
    return 1 - sink / r["depth"], round(m["low"][2], 3), f"reach no deeper than {r['depth']} m below ground"


def _overlap(m, r):
    v = m.get("overlap", 0.0)
    return 1 - v / r["max"], v, f"at most {r['max']:.0%} of instances run into a neighbour"


def _scale(m, r):
    if "scale_min" not in m:
        return -1.0, None, "instances with a size"
    lo, hi = m["scale_min"], m["scale_max"]
    return (
        min(lo / r["min"] - 1, 1 - hi / r["max"]),
        [round(lo, 4), round(hi, 3)],
        f"instance scale from {r['min']} to {r['max']}",
    )


def _variety(m, r):
    v = m.get("variety", 0.0)
    return v / r["min"] - 1, round(v, 3), f"sizes vary by at least {r['min']:.0%}"


RULES = {f.__name__[1:]: f for f in (_finite, _instances, _download, _drawn, _box, _ground, _overlap, _scale, _variety)}


def judge(measured, contract, everywhere=True):
    """One row per rule. Rules marked "at": "default" bind only the settings the builder ships."""
    rows = []
    for rule in contract:
        if rule["rule"] not in RULES:
            raise ArsenalError(f"no rule {rule['rule']!r}")
        if everywhere and rule.get("at") == "default":
            continue
        margin, value, says = RULES[rule["rule"]](measured, rule)
        rows.append(
            {
                "rule": rule["rule"],
                "says": says,
                "value": value,
                "margin": round(float(np.clip(margin, -1e6, 1)), 4),
                "ok": bool(margin >= 0),
            }
        )
    return rows


def worst(rows):
    return min(rows, key=lambda r: r["margin"])


def hunt(bench, contract, budget=24, seed=0, first=(), on=None):
    """Look for parameter settings, inside their declared ranges, that break the contract, then shrink what is found.

    `first` are settings to try before searching (a model's guesses). Returns None when nothing broke within the budget.
    """
    rows = [p for p in bench.params() if p["min"] is not None and p["type"] in ("FLOAT", "INT")]
    home = {p["name"]: p["value"] for p in rows}
    rng, tried = np.random.default_rng(seed), []

    def look(settings, source):
        actual = {k: v for k, v in bench.values({**home, **settings}).items() if k in home}
        measured = bench.measure()
        verdict = judge(measured, contract)
        row = {
            "settings": actual,
            "source": source,
            "margin": worst(verdict)["margin"],
            "rows": verdict,
            "measured": measured,
        }
        tried.append(row)
        if on:
            on(row)
        return row

    def broken(row):
        return row["margin"] < 0

    def guesses():
        for g in first:
            yield g, "model"
        yield {p["name"]: p["max"] for p in rows}, "corner"
        yield {p["name"]: p["min"] for p in rows}, "corner"
        for p in rows:
            yield {p["name"]: p["max"]}, "edge"
            yield {p["name"]: p["min"]}, "edge"
        while True:  # climb down from the closest call so far
            best = min(tried, key=lambda r: r["margin"])["settings"]
            step = rng.normal(0, 0.35, len(rows)) * (rng.random(len(rows)) < 0.6)
            yield {p["name"]: best[p["name"]] + s * (p["max"] - p["min"]) for p, s in zip(rows, step)}, "climb"

    try:
        found = None
        if rows:
            for settings, source in guesses():
                if len(tried) >= budget:
                    break
                row = look(settings, source)
                if broken(row):
                    found = row
                    break
        if found is None:
            return None, tried
        rule = worst(found["rows"])["rule"]

        def same(row):
            return any(r["rule"] == rule and not r["ok"] for r in row["rows"])

        for p in rows:  # fewest changes: put back what does not matter
            if found["settings"][p["name"]] != home[p["name"]]:
                trial = look({**found["settings"], p["name"]: home[p["name"]]}, "shrink")
                if same(trial):
                    found = {**trial, "source": found["source"]}
        edge = {}
        for p in rows:  # then how far each remaining change may go before it breaks
            bad, good = found["settings"][p["name"]], home[p["name"]]
            if bad == good:
                continue
            for _ in range(5):
                middle = (good + bad) / 2
                middle = int(middle) if p["type"] == "INT" else middle
                if middle in (good, bad):
                    break
                good, bad = (
                    (good, middle) if same(look({**found["settings"], p["name"]: middle}, "bisect")) else (middle, bad)
                )
            edge[p["name"]] = {"safe": good, "breaks": bad}
        return {
            **{k: found[k] for k in ("settings", "source", "measured")},
            "rule": next(r for r in found["rows"] if r["rule"] == rule),
            "changed": {k: v for k, v in found["settings"].items() if v != home[k]},
            "edge": edge,
        }, tried
    finally:
        bench.values(home)
