"""
rules_engine.py – Deterministic SKR03 account mapping for German bank statement lines.

Design
------
Rules are matched in this priority order:
  1. client_counterparty_rule  (per-client learned rules, highest priority)
  2. Built-in keyword rules     (maintained below)

A rule returns a RuleMatch with confidence >= 0.90 → LLM call is skipped for that line.
Lines with confidence < 0.90 are batched and sent to the LLM in one single request.

Public API
----------
  match_entry(db, client_id, entry)  → RuleMatch | None
  save_confirmed_rule(db, client_id, entry, booking)  → ClientCounterpartyRule
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from sqlalchemy.orm import Session
    from app.services.accounting.pipeline_schemas import CloudAiExtractedEntry

CONFIDENCE_RULE = Decimal("0.95")   # rules are considered authoritative
CONFIDENCE_LLM_SKIP = Decimal("0.90")  # >= this → skip LLM for this line


@dataclass
class RuleMatch:
    debit_account: str
    credit_account: str
    tax_code: str          # "" means no BU key
    source: str            # "client_rule" | "builtin"
    rule_name: str
    confidence: Decimal = CONFIDENCE_RULE


# ---------------------------------------------------------------------------
# Built-in keyword rules  (German bank statement context)
# ---------------------------------------------------------------------------

@dataclass
class _BuiltinRule:
    name: str
    keywords: list[str]       # any keyword hit → match (case-insensitive)
    debit_account: str        # for outgoing payments; swapped for incoming
    credit_account: str
    tax_code: str = ""
    direction: str = "both"   # "outgoing" | "incoming" | "both"


_BUILTIN_RULES: list[_BuiltinRule] = [
    # ---- Tax & Government ----
    _BuiltinRule("umsatzsteuer",   ["ums.st", "umsatzsteuer", "ust-vorauszahlung", "finanzamt ust"],
                 "1780", "1200", ""),
    _BuiltinRule("gewerbesteuer",  ["gewerbesteuer", "gew.st"],
                 "1900", "1200", ""),
    _BuiltinRule("lohnsteuer",     ["lohnsteuer", "lst-anmeldung"],
                 "3730", "1200", ""),
    _BuiltinRule("sozialversicherung", ["krankenkasse", "aok", "tkk", "dak", "barmer",
                                        "sozialversicherung", "rentenversicherung", "minijob"],
                 "4130", "1200", ""),

    # ---- Payroll ----
    _BuiltinRule("gehalt_lohn",    ["gehalt", "lohn", "entgelt", "arbeitnehmerlohn"],
                 "4120", "1200", "", "outgoing"),

    # ---- Banking fees ----
    _BuiltinRule("kontoführung",   ["kontoführung", "kontoführungsgebühr", "entgelt kto",
                                    "bankgebühr", "jahresentgelt"],
                 "4970", "1200", ""),

    # ---- Card / POS revenue ----
    _BuiltinRule("karteneingang",  ["payone", "händlerg", "haendlerg", "girocard", "sumup",
                                    "zettle", "stripe", "adyen"],
                 "1200", "8400", "", "incoming"),

    # ---- Fuel ----
    _BuiltinRule("kraftstoff",     ["shell", "aral", "esso", "total", "jet", "tankstelle",
                                    "tank", "diesel"],
                 "4530", "1200", "9"),

    # ---- Utilities ----
    _BuiltinRule("strom_gas",      ["strom", "energie", "stadtwerke", "e.on", "eon", "gas",
                                    "rabot", "vattenfall", "enpal"],
                 "4240", "1200", "9"),

    # ---- Telecom ----
    _BuiltinRule("telekom",        ["telekom", "vodafone", "o2", "1und1", "1&1", "lyca",
                                    "congstar"],
                 "4920", "1200", "9"),

    # ---- Insurance ----
    _BuiltinRule("versicherung",   ["versicherung", "allianz", "axa", "huk", "ergo",
                                    "generali", "signal iduna"],
                 "4360", "1200", ""),

    # ---- Postal / shipping ----
    _BuiltinRule("porto",          ["deutsche post", "dhl", "hermes", "dpd", "ups", "fedex",
                                    "porto", "briefmarke"],
                 "4910", "1200", "9"),

    # ---- Rent / leasing ----
    _BuiltinRule("miete",          ["miete", "mietvertrag", "pacht", "leasing"],
                 "4210", "1200", "9"),

    # ---- Transit / cash ----
    _BuiltinRule("geldtransit",    ["einzahlung", "sb-einzahlung", "bargeld", "geldtransit",
                                    "kasseneinlage", "entnahme"],
                 "1360", "1200", ""),

    # ---- Interest ----
    _BuiltinRule("zinsen",         ["zinsen", "habenzinsen", "sollzinsen", "zinsertrag"],
                 "4650", "1200", ""),
]


def _normalize(text: str) -> str:
    return text.lower()


def _match_builtin(entry: "CloudAiExtractedEntry") -> RuleMatch | None:
    search_text = _normalize(
        f"{entry.counterparty_name} {entry.description}"
    )
    for rule in _BUILTIN_RULES:
        if rule.direction != "both" and rule.direction != entry.direction:
            continue
        if any(kw in search_text for kw in rule.keywords):
            # For incoming payments swap debit/credit unless already set for incoming
            if entry.direction == "incoming" and rule.direction == "both":
                debit, credit = rule.credit_account, rule.debit_account
            else:
                debit, credit = rule.debit_account, rule.credit_account
            return RuleMatch(
                debit_account=debit,
                credit_account=credit,
                tax_code=rule.tax_code,
                source="builtin",
                rule_name=rule.name,
            )
    return None


# ---------------------------------------------------------------------------
# Per-client learned rules
# ---------------------------------------------------------------------------

def _match_client_rule(
    db: "Session",
    client_id: UUID,
    entry: "CloudAiExtractedEntry",
) -> RuleMatch | None:
    """Look up an exact (or normalized) counterparty name in ClientCounterpartyRule."""
    try:
        from app.models import ClientCounterpartyRule  # noqa: F401 — may not exist yet
    except ImportError:
        return None

    name_key = _normalize(entry.counterparty_name)[:120]
    row = (
        db.query(ClientCounterpartyRule)
        .filter(
            ClientCounterpartyRule.client_id == client_id,
            ClientCounterpartyRule.counterparty_name_normalized == name_key,
        )
        .first()
    )
    if row is None:
        return None
    return RuleMatch(
        debit_account=row.debit_account,
        credit_account=row.credit_account,
        tax_code=row.tax_code or "",
        source="client_rule",
        rule_name=f"client:{row.counterparty_name_normalized[:40]}",
        confidence=Decimal("0.97"),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def match_entry(
    db: "Session",
    client_id: UUID,
    entry: "CloudAiExtractedEntry",
) -> RuleMatch | None:
    """
    Try to match a bank statement entry against rules.
    Returns a RuleMatch (confidence >= 0.95) or None if no rule applies.
    Client-specific rules take priority over built-in rules.
    """
    return _match_client_rule(db, client_id, entry) or _match_builtin(entry)


def save_confirmed_rule(
    db: "Session",
    client_id: UUID,
    counterparty_name: str,
    debit_account: str,
    credit_account: str,
    tax_code: str,
) -> Any:
    """
    Persist a confirmed booking as a client-level rule so the same payee
    is never sent to the LLM again.

    Safe to call multiple times – uses upsert (update if exists, insert if new).
    """
    try:
        from app.models import ClientCounterpartyRule
    except ImportError:
        return None   # model not yet migrated; silently skip

    name_key = _normalize(counterparty_name)[:120]
    row = (
        db.query(ClientCounterpartyRule)
        .filter(
            ClientCounterpartyRule.client_id == client_id,
            ClientCounterpartyRule.counterparty_name_normalized == name_key,
        )
        .first()
    )
    if row is None:
        from app.models import ClientCounterpartyRule
        row = ClientCounterpartyRule(
            client_id=client_id,
            counterparty_name_normalized=name_key,
            debit_account=debit_account,
            credit_account=credit_account,
            tax_code=tax_code or "",
            confirmed_count=1,
        )
        db.add(row)
    else:
        row.debit_account = debit_account
        row.credit_account = credit_account
        row.tax_code = tax_code or ""
        row.confirmed_count = (row.confirmed_count or 0) + 1
    db.flush()
    return row
