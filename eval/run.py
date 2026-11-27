import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
REFERENCE_DIR = ROOT / "data" / "skr03"
GOLD_FILE = Path(__file__).with_name("gold_cases.json")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _build_gold_cases() -> list[dict[str, Any]]:
    postings = json.loads(
        (REFERENCE_DIR / "standard_postings.json").read_text(encoding="utf-8")
    )
    quizzes = json.loads(
        (REFERENCE_DIR / "quiz_cases.json").read_text(encoding="utf-8")
    )
    cases = []
    for index, posting in enumerate(postings, start=1):
        cases.append(
            {
                "case_id": f"posting-{index:02d}",
                "suite": "standard_postings",
                "description": posting["description"],
                "expected_debit_accounts": [
                    account.strip() for account in posting["debit_account"].split("/")
                ],
                "expected_credit_accounts": [
                    account.strip() for account in posting["credit_account"].split("/")
                ],
            }
        )
    for index, quiz in enumerate(quizzes, start=1):
        cases.append(
            {
                "case_id": f"quiz-{index:02d}",
                "suite": "compass_quiz",
                "description": quiz["question"],
                "expected_account": quiz["expected_account"],
            }
        )
    return cases


def load_gold_cases() -> list[dict[str, Any]]:
    if GOLD_FILE.is_file():
        return json.loads(GOLD_FILE.read_text(encoding="utf-8"))["cases"]
    return _build_gold_cases()


def _accounts(prediction: dict[str, Any], side: str) -> set[str]:
    plural = prediction.get(f"{side}_accounts")
    singular = prediction.get(f"{side}_account")
    values = plural if plural is not None else ([singular] if singular else [])
    return {str(value).strip() for value in values if str(value).strip()}


def score_case(case: dict[str, Any], prediction: dict[str, Any] | None) -> bool:
    if prediction is None:
        return False
    debit = _accounts(prediction, "debit")
    credit = _accounts(prediction, "credit")
    if case["suite"] == "standard_postings":
        return (
            debit == set(case["expected_debit_accounts"])
            and credit == set(case["expected_credit_accounts"])
        )
    observed = debit | credit | {
        str(value).strip() for value in prediction.get("accounts", [])
    }
    return case["expected_account"] in observed


def score_predictions(
    cases: list[dict[str, Any]], predictions: dict[str, dict[str, Any]]
) -> dict[str, dict[str, int | float]]:
    report = {}
    for suite in ("standard_postings", "compass_quiz"):
        suite_cases = [case for case in cases if case["suite"] == suite]
        correct = sum(
            score_case(case, predictions.get(case["case_id"]))
            for case in suite_cases
        )
        total = len(suite_cases)
        report[suite] = {
            "correct": correct,
            "total": total,
            "accuracy": correct / total if total else 0.0,
        }
    return report


def read_predictions(path: Path) -> dict[str, dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("cases", data)
    if isinstance(rows, list):
        return {
            str(row["case_id"]): row
            for row in rows
            if isinstance(row, dict) and row.get("case_id")
        }
    if isinstance(rows, dict):
        return rows
    raise ValueError(f"Predictions file has an unsupported shape: {path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Score model account predictions against supplied SKR03 reference examples."
    )
    parser.add_argument("--models", help="Comma-separated model IDs; expects <model>.json files.")
    parser.add_argument(
        "--predictions-dir",
        type=Path,
        default=Path("eval-results"),
        help="Directory containing one JSON predictions file per model.",
    )
    parser.add_argument("--threshold", type=float, default=0.95)
    parser.add_argument("--write-gold", type=Path, help="Write the grounded reference cases as JSON.")
    args = parser.parse_args()
    cases = load_gold_cases()
    if args.write_gold:
        args.write_gold.parent.mkdir(parents=True, exist_ok=True)
        args.write_gold.write_text(
            json.dumps({"cases": cases}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Wrote {len(cases)} reference cases to {args.write_gold}")
        return 0
    if not args.models:
        parser.error("--models is required unless --write-gold is used")
    if not 0 <= args.threshold <= 1:
        parser.error("--threshold must be between 0 and 1")

    failed = False
    for model in (item.strip() for item in args.models.split(",")):
        if not MODEL_ID_RE.fullmatch(model):
            parser.error(f"Invalid model ID for a predictions filename: {model!r}")
        path = args.predictions_dir / f"{model}.json"
        predictions = read_predictions(path)
        report = score_predictions(cases, predictions)
        result = {
            "model": model,
            "scope": "account references only; not extraction, tax-code, or page-cost accuracy",
            "threshold": args.threshold,
            "metrics": report,
        }
        print(json.dumps(result, ensure_ascii=False))
        if any(metric["accuracy"] < args.threshold for metric in report.values()):
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
