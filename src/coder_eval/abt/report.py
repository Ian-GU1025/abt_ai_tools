"""Equal task weighting and a paired task-cluster bootstrap."""

import random
from statistics import mean

from .manifest import read
from .runner import database


def interval(values, seed):
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    draws = sorted(mean(rng.choices(values, k=len(values))) for _ in range(2000))
    return [draws[49], draws[1949]]


def report(root):
    study = read(root / "snapshot.json")
    with database(root) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY task,replicate,arm")]
        reviews = [dict(r) for r in db.execute("SELECT * FROM reviews WHERE submitted IS NOT NULL")]
    pairs = {}
    for row in rows:
        values = read(root / row["result"]) if row["result"] else {}
        row["metrics"] = values
        if row["status"] == "finished":
            trigger = values.get("trigger")
            values["trigger_rate"] = None if trigger in (None, "unknown") else int(trigger == "triggered")
            pairs.setdefault((row["task"], row["replicate"]), {})[row["arm"]] = values
    strata = {i: t.get("stratum", "positive") for i, t in study["tasks"].items()}
    groups = {}
    for group in ["overall", *sorted(set(strata.values()))]:
        metrics = {}
        for metric in ("score", "success", "tokens", "cost", "seconds", "trigger_rate"):
            tasks = {}
            observed = {"baseline": {}, "treatment": {}}
            for (task, _), arms in pairs.items():
                if group != "overall" and strata[task] != group:
                    continue
                a = arms.get("baseline", {}).get(metric)
                b = arms.get("treatment", {}).get(metric)
                for arm, value in (("baseline", a), ("treatment", b)):
                    if value is not None:
                        observed[arm].setdefault(task, []).append(value)
                if a is not None and b is not None:
                    tasks.setdefault(task, []).append(b - a)
            by_task = {key: mean(data) for key, data in tasks.items()}
            vals = list(by_task.values())
            ci = interval(vals, study["seed"])
            metrics[metric] = {
                "delta": mean(vals) if vals else None,
                "ci95": ci,
                "by_task": by_task,
                "paired_repeats": sum(map(len, tasks.values())),
                "n_tasks": len(tasks),
                "arms": {
                    arm: {
                        "mean": mean(mean(v) for v in data.values()) if data else None,
                        "observations": sum(map(len, data.values())),
                    }
                    for arm, data in observed.items()
                },
            }
        ci = metrics["score"]["ci95"]
        metrics["conclusion"] = "有回归" if ci and ci[1] < 0 else "有效" if ci and ci[0] > 0 else "未证明有效"
        groups[group] = metrics
    votes = {"baseline": 0, "treatment": 0, "tie": 0}
    for r in reviews:
        vote = r["choice"]
        winner = "tie" if vote == "tie" else ("baseline" if (vote == "A") != bool(r["swapped"]) else "treatment")
        votes[winner] += 1
    return {
        "groups": groups,
        "planned_tasks": len(strata),
        "repeats": study["repeats"],
        "bootstrap": {"unit": "task", "samples": 2000, "seed": study["seed"]},
        "votes": votes,
        "runs": rows,
    }
