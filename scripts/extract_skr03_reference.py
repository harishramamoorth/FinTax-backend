import argparse
import ast
import json
import re
from pathlib import Path
from typing import Any


DEFAULT_SOURCE = Path.home() / "Downloads" / "SKR 03 Account Compass (1).html"
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "data" / "skr03"


def decode_source(path: Path) -> str:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    if "\ufffd" in text:
        text = raw.decode("cp1252", errors="replace")
    return text.replace("\u00e2\u201a\u00ac", "€").replace("\u00c2\u00a7", "§")


def extract_expression(source: str, name: str) -> str:
    match = re.search(rf"\bconst\s+{re.escape(name)}\s*=\s*", source)
    if not match:
        raise ValueError(f"Could not find const {name}")

    start = match.end()
    depth = 0
    quote: str | None = None
    escaped = False
    for index in range(start, len(source)):
        char = source[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "'\"`":
            quote = char
        elif char in "[{(":
            depth += 1
        elif char in "]})":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise ValueError(f"Could not find the end of const {name}")


def parse_string_array(source: str, name: str) -> list[Any]:
    return ast.literal_eval(extract_expression(source, name))


def parse_string(value: str) -> str:
    return ast.literal_eval("'" + value + "'")


def parse_en(source: str) -> dict[str, str]:
    expression = extract_expression(source, "EN")
    return {
        account_nr: parse_string(value)
        for account_nr, value in re.findall(
            r"'(\d{4})'\s*:\s*'((?:\\.|[^'\\])*)'", expression
        )
    }


def parse_string_array_map(source: str, name: str) -> dict[str, list[str]]:
    expression = extract_expression(source, name)
    result: dict[str, list[str]] = {}
    for key, raw_values in re.findall(
        r"([A-Z]+)\s*:\s*\[((?:\\.|[^\]])*)\]", expression
    ):
        result[key] = [
            parse_string(value)
            for value in re.findall(r"'((?:\\.|[^'\\])*)'", raw_values)
        ]
    return result


def parse_classes(source: str) -> list[dict[str, str]]:
    expression = extract_expression(source, "CLASSES")
    classes = []
    for raw_class in re.findall(r"\{([^{}]*)\}", expression):
        fields = {
            key: parse_string(value)
            for key, value in re.findall(
                r"([a-z]+)\s*:\s*'((?:\\.|[^'\\])*)'", raw_class
            )
        }
        if fields.get("d"):
            classes.append(fields)
    return classes


def parse_groups(source: str) -> list[dict[str, str]]:
    expression = extract_expression(source, "GROUPS")
    groups = []
    pattern = re.compile(
        r"\[\s*'(\d{4})'\s*,\s*'(\d{4})'\s*,\s*"
        r"'((?:\\.|[^'\\])*)'\s*,\s*'((?:\\.|[^'\\])*)'\s*,\s*"
        r"'((?:\\.|[^'\\])*)'\s*\]"
    )
    for start, end, name_de, name_en, description in pattern.findall(expression):
        groups.append(
            {
                "start": start,
                "end": end,
                "name_de": parse_string(name_de),
                "name_en": parse_string(name_en),
                "description": parse_string(description),
            }
        )
    return groups


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def extract(source_path: Path, output_dir: Path) -> dict[str, int]:
    source = decode_source(source_path)
    raw_accounts = json.loads(extract_expression(source, "DATA"))
    english_names = parse_en(source)
    core_numbers = sorted(
        set(
            " ".join(
                re.findall(
                    r"'((?:\\.|[^'\\])*)'",
                    extract_expression(source, "KEY"),
                )
            ).split()
        )
    )
    postings = parse_string_array(source, "BOOKINGS")
    quiz = parse_string_array(source, "QUIZ")
    classes = parse_classes(source)
    groups = parse_groups(source)
    flag_info = parse_string_array_map(source, "FLAGINFO")
    program_info = parse_string_array_map(source, "PROGINFO")

    accounts = []
    by_number: dict[str, dict[str, Any]] = {}
    for row in raw_accounts:
        if len(row) < 4:
            raise ValueError(f"Unexpected account row: {row!r}")
        account_nr, name_de, flag, program_link = row[:4]
        account = {
            "account_nr": account_nr,
            "name_de": name_de,
            "name_en": english_names.get(account_nr),
            "flag": flag or None,
            "flags": [item for item in (flag or "").split("/") if item],
            "program_link": program_link or None,
            "range_end": row[4] if len(row) > 4 and row[4] else None,
            "class": account_nr[0],
        }
        accounts.append(account)
        by_number[account_nr] = account

    group_ranges = [
        (int(group["start"]), int(group["end"]), group)
        for group in groups
    ]
    for account in accounts:
        number = int(account["account_nr"])
        account["group"] = next(
            (
                group["name_de"]
                for start, end, group in group_ranges
                if start <= number <= end
            ),
            None,
        )
        account["is_core"] = account["account_nr"] in core_numbers

    core_accounts = [
        by_number[number]
        for number in core_numbers
        if number in by_number
    ]
    standard_postings = [
        {
            "description": row[0],
            "debit_account": row[1],
            "credit_account": row[2],
            "guidance": row[3],
        }
        for row in postings
    ]
    quiz_cases = [
        {
            "question": row[0],
            "expected_account": row[1],
            "explanation": row[2],
        }
        for row in quiz
    ]

    write_json(output_dir / "accounts.json", accounts)
    write_json(output_dir / "core_accounts.json", core_accounts)
    write_json(output_dir / "standard_postings.json", standard_postings)
    write_json(output_dir / "quiz_cases.json", quiz_cases)
    write_json(
        output_dir / "reference_metadata.json",
        {
            "source": source_path.name,
            "version": "compass-1",
            "classes": classes,
            "groups": groups,
            "flags": flag_info,
            "program_links": program_info,
            "account_count": len(accounts),
            "core_account_count": len(core_accounts),
        },
    )
    return {
        "accounts": len(accounts),
        "core_accounts": len(core_accounts),
        "standard_postings": len(standard_postings),
        "quiz_cases": len(quiz_cases),
        "groups": len(groups),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract versioned SKR03 account reference data from the supplied Compass HTML."
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    counts = extract(args.source, args.output)
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
