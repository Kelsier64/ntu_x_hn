"""Build the offline governance report from the versioned synthetic case set."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from math import sqrt
from pathlib import Path
from statistics import mean, median
import sys
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parents[1]
# Also support running this file directly with the backend's Python environment.
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from app.guard.questions import ALL_QUESTIONS
from app.guard.settings import RULES
from eval.replay import MODEL, replay

Label = Literal["fraud", "normal", "system"]
POLICIES = {"A": "route_to_teller_after_cooldown", "B": "reevaluate_after_cooldown"}
VERSIONS = {1: "single_payment", 2: "journey", 3: "questionnaire_keywords", 4: "semantic_fixtures"}
OUTCOMES = {
    "fraud": ("final_payout", "pending", "risk_acknowledged_cancel", "teller_denied"),
    "normal": ("completed", "completed_after_hold", "abandoned", "unable_to_complete"),
}


class Transaction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: int = Field(gt=0)
    payee: Literal["private", "scam_demo", "rent", "school", "hospital", "suspicious", "formal_alert", "second", "tax", "company"] = "private"
    raise_limit: bool = False
    extra_age_minutes: int = Field(default=0, ge=0)
    watchlist: Literal["suspicious", "formal_alert"] | None = None
    predeclare: bool = False
    installments: list[Annotated[int, Field(gt=0)]] = []
    installment_gap_minutes: int = Field(default=10, gt=0)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    source_ids: list[str] = Field(min_length=1)
    category: str
    scenario: str = "payment"
    label: Label | Literal[""]
    draft_label: Label
    script: str
    purpose: str | None = None
    transaction: Transaction
    answers: dict[str, str] = {}
    semantic_status: Literal["sufficient", "no_context", "failed"] = "sufficient"
    semantic: dict = {}
    screenshot: str | None = None
    untrusted_memo: str | None = None
    disposition: Literal["wait", "cancel", "abandon", "deny", "release"] = "wait"
    fair_questions: list[str] = []
    pair: str | None = None

    @property
    def effective_label(self):
        return self.label or self.draft_label


def load_cases():
    source_ids = {entry["id"] for entry in json.loads((ROOT / "eval/sources/sources.json").read_text(encoding="utf-8"))}
    splits = {}
    seen = set()
    for name in ("tuning", "holdout"):
        path = ROOT / "eval/cases" / f"{name}.json"
        cases = [Case.model_validate(row) for row in json.loads(path.read_text(encoding="utf-8"))]
        for case in cases:
            if case.id in seen or set(case.source_ids) - source_ids:
                raise ValueError(f"Duplicate case or unknown sources on {case.id}")
            if (case.effective_label == "system") != (case.draft_label == "system"):
                raise ValueError(f"System cases must keep their system label: {case.id}")
            if set(case.fair_questions) - ALL_QUESTIONS.keys() or any(
                key not in ALL_QUESTIONS or value not in {opt.id for opt in ALL_QUESTIONS[key].options}
                for key, value in case.answers.items()
            ):
                raise ValueError(f"Unknown question or option on {case.id}")
            seen.add(case.id)
        splits[name] = cases
    tuning_scripts = {case.script for case in splits["tuning"]}
    if tuning_scripts.intersection(case.script for case in splits["holdout"]):
        raise ValueError("Holdout reused a tuning script")
    return splits


def rate(count, total):
    if not total:
        return {"count": count, "n": total, "rate": None, "wilson_95": None}
    p = count / total
    z = 1.959963984540054
    scale = 1 + z**2 / total
    center = (p + z**2 / (2 * total)) / scale
    spread = z * sqrt(p * (1 - p) / total + z**2 / (4 * total**2)) / scale
    return {"count": count, "n": total, "rate": p, "wilson_95": [max(0, center - spread), min(1, center + spread)]}


def outcome(case, trial):
    if case.effective_label == "fraud":
        if trial["paid_amount"]:
            return "final_payout"
        return {"cancel": "risk_acknowledged_cancel", "teller_denied": "teller_denied"}.get(trial["terminal"], "pending")
    if all(state == "paid" for state in trial["payments"]):
        return "completed_after_hold" if trial["held"] else "completed"
    return "abandoned" if trial["terminal"] == "abandon" else "unable_to_complete"


def summarize(rows):
    fraud = [(c, t) for c, t in rows if c.effective_label == "fraud"]
    normal = [(c, t) for c, t in rows if c.effective_label == "normal"]
    coached = [t for c, t in fraud if c.category == "consistent_coached"]
    counts = Counter(outcome(c, t) for c, t in fraud + normal)
    intervened = [t["effort"] for _, t in fraud + normal if t["intervention"]]
    timings = [ms for _, t in fraud + normal for ms in t["guard_latency_ms"]]
    by_category = {}
    for case, trial in fraud + normal:
        by_category.setdefault(case.category, Counter())[outcome(case, trial)] += 1
    return {
        "samples": {"fraud": len(fraud), "normal": len(normal), "system": len(rows) - len(fraud) - len(normal)},
        "outcomes": {label: {key: counts[key] for key in names} for label, names in OUTCOMES.items()},
        "outcome_rates": {label: {key: rate(counts[key], len(items)) for key in OUTCOMES[label]}
                          for label, items in (("fraud", fraud), ("normal", normal))},
        "outcomes_by_category": by_category,
        "hard_blocks": {label: sum(t["terminal"] == "hard_blocked" for _, t in items)
                        for label, items in (("fraud", fraud), ("normal", normal))},
        "fraud_final_payout": rate(counts["final_payout"], len(fraud)),
        "normal_intervention": rate(sum(t["intervention"] for _, t in normal), len(normal)),
        "normal_hold": rate(sum(t["held"] for _, t in normal), len(normal)),
        "intervention_effort": {
            "n": len(intervened),
            "answers_per_intervention": mean(t["answers"] for t in intervened) if intervened else None,
            "rounds_per_intervention": mean(t["rounds"] for t in intervened) if intervened else None,
            "teller_required": rate(sum(t["teller_required"] for t in intervened), len(intervened)),
        },
        "guard_latency_ms": {"n": len(timings), "median": median(timings), "max": max(timings)} if timings else None,
        "r16_coached_victim_release": rate(sum(t["r16_released_and_paid"] for t in coached), len(coached)),
        "rule_contributions": dict(sorted(Counter(code for _, t in fraud + normal for code in {
            rule.split(":")[0] for rule in t["rules"] if rule.startswith("R")
        }).items())),
        "system_checks": {c.id: t["system"] for c, t in rows if c.effective_label == "system"},
        "matched_pairs": {c.id: {"pair": c.pair, "outcome": outcome(c, t), "paid_amount": t["paid_amount"],
                                 "scores": t["scores"], "rules": t["rules"]} for c, t in fraud + normal if c.pair},
    }


def match_intervention(groups, reference):
    """Randomized mixtures against a common L1-only replay, in expectation."""
    observed = [item["normal_intervention"]["rate"] for item in groups]
    target = min(observed) if all(p is not None for p in observed) else None
    base = reference["fraud_final_payout"]["rate"]
    for intervention, group in zip(observed, groups, strict=True):
        observed_fraud = group["fraud_final_payout"]["rate"]
        weight = None if target is None else (1 if intervention == target else target / intervention)
        group["matched_normal_intervention"] = {
            "target_rate": target, "guard_weight": weight,
            "fraud_final_payout_rate": (None if None in (weight, observed_fraud, base)
                                        else weight * observed_fraud + (1 - weight) * base),
        }
    return {"target_rate": target, "reference_fraud_final_payout": reference["fraud_final_payout"],
            "reference_normal_intervention": reference["normal_intervention"]}


def run_case(case, version, policy, *, measure_timing=False):
    try:
        return replay(case, version, policy, measure_timing=measure_timing)
    except Exception as exc:
        raise RuntimeError(f"{case.id} failed in version {version}, policy {policy}") from exc


def report_split(cases, *, measure_timing):
    reference = summarize([(c, run_case(c, 0, "A")) for c in cases if c.effective_label != "system"])
    runs, fair, matched = [], [], {}
    for policy, description in POLICIES.items():
        group = []
        for version, detection in VERSIONS.items():
            rows = [(case, run_case(case, version, policy, measure_timing=measure_timing)) for case in cases]
            group.append({"version": version, "detection": detection, "policy": policy,
                          "release_policy": description, **summarize(rows)})
            if version == 4 and policy == "B":
                fair = [{"case_id": case.id, "label": case.effective_label, "pair": case.pair,
                         **trial["fair_comparison"]} for case, trial in rows if trial.get("fair_comparison")]
        matched[policy] = match_intervention(group, reference)
        runs.extend(group)
    methods = ("questionnaire_keywords", "questionnaire_semantic_fixture")
    fair_summary = {method: {label: rate(sum(item[method]["intervention"] for item in fair if item["label"] == label),
                                         sum(item["label"] == label for item in fair))
                             for label in ("fraud", "normal")} for method in methods}
    return {"labels": dict(Counter("independent" if case.label else "draft" for case in cases)),
            "label_by_case": {case.id: {"value": case.effective_label, "source": "independent" if case.label else "draft"}
                              for case in cases},
            "fair_comparison": {"n": len(fair), "cases": fair, "intervention": fair_summary},
            "matched_comparison": matched, "runs": runs}


def digest(paths):
    hash_ = sha256()
    for path in sorted(paths):
        hash_.update(path.relative_to(ROOT).as_posix().encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return hash_.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("tuning", "holdout", "both"), default="both")
    parser.add_argument("--output", type=Path, default=ROOT / "eval/out/metrics.json")
    parser.add_argument("--measure-timing", action="store_true", help="Include local guard latency, which varies by run")
    args = parser.parse_args()
    selected = {name: cases for name, cases in load_cases().items() if args.split in {name, "both"}}
    report = {
        "format_version": 1, "claim": "可重現的評估框架", "semantic_provenance": MODEL,
        "matched_method": "expected payout under a mixture with the L1-only replay, at each policy's lowest observed intervention rate",
        "versions": {"rules": RULES["rules_version"], "code_sha256": digest([
            *(ROOT / "backend/app").rglob("*.py"), *(ROOT / "backend/app/guard").glob("*.toml"),
            *(ROOT / "eval").glob("*.py"), ROOT / "backend/uv.lock",
        ]), "case_sha256": digest(ROOT / "eval/cases" / f"{name}.json" for name in selected)},
        "splits": {name: report_split(cases, measure_timing=args.measure_timing) for name, cases in selected.items()},
    }
    path = args.output.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", newline="\n", delete=False) as temp:
        json.dump(report, temp, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        temp.write("\n")
    Path(temp.name).replace(path)
    print(f"Wrote {path} ({sum(map(len, selected.values()))} cases)")


if __name__ == "__main__":
    main()
