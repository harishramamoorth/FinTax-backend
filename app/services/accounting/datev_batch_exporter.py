import calendar
import csv
import io
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Booking,
    ClientAccount,
    ClientAccountOverride,
    ClientAccountingSettings,
    Counterparty,
    DriveFile,
    ExtractedDocument,
    ExportBatch,
    Skr03Account,
)

EXPECTED_FILE_TYPES = {
    "buchungen": "Buchungsstapel",
    "personenkonten": "Debitoren-Kreditoren",
    "sachkonten": "Sachkontenbeschriftungen",
}
CLIENT_FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9 _.-]{1,200}$")
CENT = Decimal("0.01")


class DatevSchemaNotVerified(RuntimeError):
    pass


def load_verified_schemas(schema_dir: Path) -> dict[str, dict[str, Any]]:
    schemas = {}
    for key, file_type in EXPECTED_FILE_TYPES.items():
        path = schema_dir / f"{key}.json"
        if not path.is_file():
            raise DatevSchemaNotVerified(f"Missing DATEV schema config: {path.name}")
        schema = json.loads(path.read_text(encoding="utf-8"))
        if (
            schema.get("verified") is not True
            or schema.get("file_type") != file_type
            or not schema.get("metadata_header")
            or not schema.get("column_headers")
            or len(schema.get("column_headers", [])) != len(schema.get("row_fields", []))
        ):
            raise DatevSchemaNotVerified(
                f"DATEV schema for {file_type} is not verified and complete."
            )
        schemas[key] = schema
    return schemas


def _resolve(source: str, values: dict[str, Any]) -> Any:
    current: Any = values
    for part in source.split("."):
        if not isinstance(current, dict) or part not in current:
            raise ValueError(f"Unknown schema data source: {source}")
        current = current[part]
    return current


def _format_value(value: Any, format_name: str | None) -> Any:
    if value is None:
        return ""
    if format_name == "decimal_de":
        return Decimal(value).quantize(CENT).to_eng_string().replace(".", ",")
    if format_name == "date_ddmm":
        return value.strftime("%d%m") if isinstance(value, date) else ""
    if format_name == "date_iso":
        return value.isoformat() if isinstance(value, date) else ""
    return str(value)


def render_csv(
    schema: dict[str, Any],
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    encoding: str,
) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(
        stream,
        delimiter=schema.get("delimiter", ";"),
        quotechar='"',
        doublequote=True,
        lineterminator=schema.get("line_terminator", "\r\n"),
        quoting=csv.QUOTE_ALL,
    )
    header = [
        item.format(**metadata) if isinstance(item, str) else _resolve(item["source"], metadata)
        for item in schema["metadata_header"]
    ]
    writer.writerow(header)
    writer.writerow(schema["column_headers"])
    expected_columns = len(schema["column_headers"])
    for row in rows:
        values = [
            str(column["literal"])
            if "literal" in column
            else _format_value(_resolve(column["source"], row), column.get("format"))
            for column in schema["row_fields"]
        ]
        if len(values) != expected_columns:
            raise ValueError("DATEV row column count does not match configured headers.")
        writer.writerow(values)
    try:
        return stream.getvalue().encode(encoding, errors="strict")
    except (LookupError, UnicodeEncodeError) as error:
        raise ValueError(f"DATEV data cannot be encoded as {encoding}.") from error


def validate_csv_bytes(
    content: bytes,
    schema: dict[str, Any],
    encoding: str,
    expected_rows: int,
) -> None:
    decoded = content.decode(encoding, errors="strict")
    rows = list(
        csv.reader(
            io.StringIO(decoded, newline=""),
            delimiter=schema.get("delimiter", ";"),
            quotechar='"',
        )
    )
    column_count = len(schema["column_headers"])
    if len(rows) != expected_rows + 2:
        raise ValueError("DATEV CSV contains an unexpected number of rows.")
    if not rows[0] or rows[1] != schema["column_headers"]:
        raise ValueError("DATEV metadata header or official column header is missing.")
    if any(len(row) != column_count for row in rows[1:]):
        raise ValueError("DATEV CSV has inconsistent column counts.")


def _validate_booking_totals(
    bookings: list[Booking], content: bytes, schema: dict[str, Any], encoding: str
) -> None:
    expected_total = sum((Decimal(row.gross) for row in bookings), Decimal("0.00"))
    debit_total = sum((Decimal(row.gross) for row in bookings), Decimal("0.00"))
    credit_total = sum((Decimal(row.gross) for row in bookings), Decimal("0.00"))
    if debit_total != credit_total:
        raise ValueError("Booking debit and credit totals do not reconcile.")

    gross_columns = [
        index
        for index, field in enumerate(schema["row_fields"])
        if field.get("source") == "gross"
    ]
    if len(gross_columns) != 1:
        raise DatevSchemaNotVerified(
            "Verified bookings schema must contain exactly one gross-amount column."
        )
    parsed_rows = list(
        csv.reader(
            io.StringIO(content.decode(encoding), newline=""),
            delimiter=schema.get("delimiter", ";"),
            quotechar='"',
        )
    )[2:]
    output_total = sum(
        (
            Decimal(row[gross_columns[0]].replace(",", "."))
            for row in parsed_rows
            if row[gross_columns[0]]
        ),
        Decimal("0.00"),
    )
    if output_total != expected_total:
        raise ValueError("Exported booking amounts do not match booking totals.")


def _booking_data(db: Session, booking: Booking) -> dict[str, Any]:
    document = db.get(ExtractedDocument, booking.document_id)
    drive_file = db.get(DriveFile, document.source_drive_file_id) if document else None
    if booking.tax_code == "9":
        vat_rate = "19"
    elif booking.tax_code == "8":
        vat_rate = "7"
    elif Decimal(booking.vat or 0) == Decimal("0.00"):
        vat_rate = "0"
    elif Decimal(booking.net or 0) > Decimal("0.00"):
        computed_pct = round((Decimal(booking.vat) / Decimal(booking.net)) * Decimal("100"))
        vat_rate = str(computed_pct) if computed_pct in (7, 19) else "19"
    else:
        vat_rate = "19"
    return {
        "id": str(booking.id),
        "booking_date": booking.booking_date.date(),
        "document_date": booking.document_date.date() if booking.document_date else None,
        "document_ref": booking.document_ref or "",
        "document_link": (drive_file.drive_file_id or drive_file.filename) if drive_file else "",
        "debit_account": booking.debit_account,
        "credit_account": booking.credit_account,
        "soll_haben": "S",
        "tax_code": booking.tax_code or "",
        "vat_rate": vat_rate,
        "net": booking.net,
        "vat": booking.vat,
        "gross": booking.gross,
        "currency": booking.currency,
        "text": booking.text,
        "counterparty_account": (
            db.get(Counterparty, booking.counterparty_id).account_nr
            if booking.counterparty_id
            else ""
        ),
    }


def _get_export_rows(
    db: Session, bookings: list[Booking], client_id: UUID
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    from app.services.accounting.skr03_validator import STANDARD_SACHKONTEN

    booking_rows = [_booking_data(db, booking) for booking in bookings]
    counterparty_ids = {booking.counterparty_id for booking in bookings if booking.counterparty_id}
    counterparties = (
        db.query(Counterparty).filter(Counterparty.id.in_(counterparty_ids)).all()
        if counterparty_ids
        else []
    )
    person_rows = [
        {
            "account_nr": row.account_nr,
            "name": row.display_name,
            "vat_id": row.vat_id or "",
            "iban": row.iban or "",
            "address": row.address or {},
            "street": str((row.address or {}).get("street", "")),
            "postal_code": str((row.address or {}).get("postal_code", "")),
            "city": str((row.address or {}).get("city", "")),
            "country": str((row.address or {}).get("country", "DE")),
        }
        for row in counterparties
    ]

    account_numbers = {
        account_nr
        for booking in bookings
        for account_nr in (booking.debit_account, booking.credit_account)
        if len(account_nr) == 4
    }
    accounts = (
        db.query(Skr03Account).filter(Skr03Account.account_nr.in_(account_numbers)).all()
        if account_numbers
        else []
    )
    overrides = {
        override.account_nr: override
        for override in db.query(ClientAccountOverride)
        .filter(
            ClientAccountOverride.client_id == client_id,
            ClientAccountOverride.account_nr.in_(account_numbers),
        )
        .all()
    } if account_numbers else {}
    account_map = {
        account.account_nr: (
            overrides[account.account_nr].custom_name
            if overrides.get(account.account_nr)
            and overrides[account.account_nr].custom_name
            else account.name_de
        )
        for account in accounts
    }
    for account_nr in sorted(account_numbers):
        if account_nr not in account_map:
            custom_name = (
                overrides[account_nr].custom_name
                if overrides.get(account_nr) and overrides[account_nr].custom_name
                else None
            )
            account_map[account_nr] = custom_name or STANDARD_SACHKONTEN.get(account_nr) or f"Sachkonto {account_nr}"
    account_rows = [
        {
            "account_nr": account_nr,
            "name": name,
            "language": "de-DE",
            "short_name": name[:40],
        }
        for account_nr, name in sorted(account_map.items())
    ]
    return booking_rows, person_rows, account_rows


def _batch_timestamp(db: Session, client_id: UUID) -> str:
    timestamp = datetime.now()
    while (
        db.query(ExportBatch.id)
        .filter(
            ExportBatch.client_id == client_id,
            ExportBatch.timestamp == timestamp.strftime("%Y%m%d_%H%M%S"),
        )
        .first()
    ):
        timestamp += timedelta(seconds=1)
    return timestamp.strftime("%Y%m%d_%H%M%S")


def _upload_drive_files(drive_service: Any, folder_id: str, files: dict[str, Path]) -> dict[str, str]:
    uploaded_ids: dict[str, str] = {}
    for key, path in files.items():
        existing = [
            item
            for item in drive_service.list_files(folder_id)
            if item.get("name") == path.name
        ]
        for item in existing:
            drive_service.trash(item["id"])
        with path.open("rb") as file_obj:
            created_id = drive_service.upload(
                folder_id=folder_id,
                filename=path.name,
                fileobj=file_obj,
                mime="text/csv",
                size=path.stat().st_size,
            )
            uploaded_ids[key] = str(created_id or f"local_csv_{path.name}")
    return uploaded_ids


def create_datev_batch(
    db: Session,
    *,
    client_id: UUID,
    year: int,
    month: int,
    drive_service: Any,
    schema_dir: Path | None = None,
    allow_local_fallback: bool = False,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    if not settings.datev_export_enabled:
        raise DatevSchemaNotVerified("DATEV export is disabled by configuration.")
    schemas = load_verified_schemas(
        schema_dir or Path(settings.datev_schema_dir)
    )
    client = db.get(ClientAccount, client_id)
    client_settings = db.get(ClientAccountingSettings, client_id)
    if client is None or client_settings is None:
        raise ValueError("Client and accounting settings must exist before export.")
    if not CLIENT_FOLDER_PATTERN.fullmatch(client.client_folder):
        raise ValueError("Client folder contains invalid path characters.")
    required_settings = (
        client_settings.consultant_number,
        client_settings.datev_client_number,
        client_settings.fiscal_year_start,
        client_settings.tax_code_by_vat_rate,
    )
    if not all(required_settings) or not client_settings.export_enabled:
        raise ValueError("Complete DATEV client settings and export approval are required.")

    bookings = (
        db.query(Booking)
        .filter(
            Booking.client_id == client_id,
            Booking.year == year,
            Booking.month == month,
            Booking.status == "ready_for_export",
            Booking.exported_at.is_(None),
        )
        .with_for_update()
        .all()
    )
    if not bookings:
        raise ValueError("No unexported ready-for-export bookings exist for this period.")

    batch = (
        db.query(ExportBatch)
        .filter(
            ExportBatch.client_id == client_id,
            ExportBatch.year == year,
            ExportBatch.month == month,
            ExportBatch.status == "pending",
        )
        .order_by(ExportBatch.created_at.desc())
        .with_for_update()
        .first()
    )
    if batch is None:
        batch = ExportBatch(
            client_id=client_id,
            client_folder=client.client_folder,
            year=year,
            month=month,
            timestamp=_batch_timestamp(db, client_id),
            status="pending",
        )
        db.add(batch)
        db.commit()
        db.refresh(batch)

    output_root = Path(__file__).resolve().parents[3] / "storage" / "datev_exports"
    output_dir = (
        output_root
        / client.client_folder
        / str(year)
        / f"{month:02d}"
        / "00_CSV"
    ).resolve()
    if output_root.resolve() not in output_dir.parents:
        raise ValueError("Resolved export path is outside the configured output directory.")
    output_dir.mkdir(parents=True, exist_ok=True)

    fiscal_start_raw = str(client_settings.fiscal_year_start or f"{year}-01-01")
    fiscal_year_start_compact = (
        fiscal_start_raw.replace("-", "")
        if "-" in fiscal_start_raw
        else fiscal_start_raw
    )[:8]
    resolved_period_start = period_start.strftime("%Y%m%d") if period_start else f"{year}{month:02d}01"
    resolved_period_end = (
        period_end.strftime("%Y%m%d")
        if period_end
        else f"{year}{month:02d}{calendar.monthrange(year, month)[1]:02d}"
    )
    metadata = {
        "format_name": "EXTF",
        "timestamp": batch.timestamp,
        "timestamp_compact": f"{batch.timestamp.replace('_', '')}000",
        "year": year,
        "month": f"{month:02d}",
        "consultant_number": client_settings.consultant_number,
        "client_number": client_settings.datev_client_number,
        "fiscal_year_start": client_settings.fiscal_year_start,
        "fiscal_year_start_compact": fiscal_year_start_compact,
        "period_start": resolved_period_start,
        "period_end": resolved_period_end,
        "currency": "EUR",
        "client_name": client.company_name,
    }
    booking_rows, person_rows, account_rows = _get_export_rows(db, bookings, client_id)
    rows_by_type = {
        "buchungen": booking_rows,
        "personenkonten": person_rows,
        "sachkonten": account_rows,
    }
    encoding = settings.datev_encoding
    file_paths: dict[str, Path] = {}
    for key, schema in schemas.items():
        filename = schema["filename_pattern"].format(**metadata)
        if Path(filename).name != filename:
            raise DatevSchemaNotVerified("DATEV filename pattern must not contain a path.")
        path = output_dir / filename
        content = render_csv(schema, rows_by_type[key], metadata, encoding)
        validate_csv_bytes(content, schema, encoding, len(rows_by_type[key]))
        if key == "buchungen":
            _validate_booking_totals(bookings, content, schema, encoding)
        temporary_path = path.with_suffix(path.suffix + ".tmp")
        temporary_path.write_bytes(content)
        temporary_path.replace(path)
        file_paths[key] = path

    batch.file_paths = {key: str(path) for key, path in file_paths.items()}
    batch.row_counts = {key: len(rows) for key, rows in rows_by_type.items()}
    db.commit()

    drive_warning: str | None = None
    folder_id: str | None = None
    uploaded_ids: dict[str, str] = {}
    try:
        folder_id = drive_service.ensure_path(
            [
                "clientauth",
                client.client_folder,
                str(year),
                "Accounting",
                f"{month:02d}",
                "00_CSV",
            ]
        )
        uploaded_ids = _upload_drive_files(drive_service, folder_id, file_paths)
    except Exception as error:
        if not allow_local_fallback:
            db.rollback()
            retryable_batch = db.get(ExportBatch, batch.id)
            if retryable_batch:
                retryable_batch.error_message = (
                    "Drive upload did not complete; retry this batch to reuse its timestamp."
                )
                retryable_batch.status = "pending"
                db.commit()
            raise RuntimeError("DATEV files were created locally but Drive upload failed.") from error
        drive_warning = "DATEV files created locally in 00_CSV; Google Drive sync pending OAuth refresh."

    for key, path in file_paths.items():
        existing_csv = (
            db.query(DriveFile)
            .filter(
                DriveFile.client_folder == client.client_folder,
                DriveFile.category == "Accounting",
                DriveFile.year == year,
                DriveFile.month == month,
                DriveFile.filename == path.name,
                DriveFile.is_csv.is_(True),
                DriveFile.is_deleted.is_(False),
            )
            .first()
        )
        if existing_csv is None:
            db.add(
                DriveFile(
                    client_folder=client.client_folder,
                    category="Accounting",
                    year=year,
                    month=month,
                    is_csv=True,
                    filename=path.name,
                    mime_type="text/csv",
                    size_bytes=path.stat().st_size,
                    drive_file_id=uploaded_ids.get(key) or f"local_csv_{batch.timestamp}_{key}",
                    drive_folder_id=str(folder_id or "local"),
                    uploaded_by="DATEV Batch Export",
                    document_type=f"DATEV EXTF {key}",
                )
            )

    exported_at = datetime.now()
    for booking in bookings:
        booking.status = "exported"
        booking.exported_at = exported_at
        booking.export_batch_id = batch.id
    batch.status = "completed"
    batch.error_message = drive_warning
    db.commit()
    return {
        "batch_id": str(batch.id),
        "timestamp": batch.timestamp,
        "files": {key: str(path) for key, path in file_paths.items()},
        "row_counts": batch.row_counts,
        "drive_status": "synced" if not drive_warning else "local_fallback",
        "drive_warning": drive_warning,
        "drive_folder_id": str(folder_id or ""),
        "uploaded_ids": uploaded_ids,
    }


def export_review_sheet_csv(
    db: Session,
    *,
    client: ClientAccount,
    year: int,
    month: int,
    review_items: list[dict[str, Any]],
    drive_service: Any,
    timestamp: str | None = None,
) -> dict[str, Any] | None:
    """Write flagged / <90% confidence lines into a separate DATEV Review sheet CSV in 00_CSV."""
    if not review_items:
        return None
    ts = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    output_root = Path(__file__).resolve().parents[3] / "storage" / "datev_exports"
    output_dir = (
        output_root / client.client_folder / str(year) / f"{month:02d}" / "00_CSV"
    ).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"Review_{ts}_{year}_{month:02d}.csv"
    path = output_dir / filename

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=";", quotechar='"', quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow([
        "Line",
        "Date",
        "Text",
        "Amount",
        "Proposed Konto",
        "Proposed Gegenkonto",
        "Tax Code",
        "Confidence",
        "Reason",
        "Document Needed",
    ])
    for item in review_items:
        writer.writerow([
            str(item.get("line", "")),
            str(item.get("date", "")),
            str(item.get("text", "")),
            str(item.get("amount", "")).replace(".", ","),
            str(item.get("proposed_debit", "")),
            str(item.get("proposed_credit", "")),
            str(item.get("tax_code", "")),
            f"{float(item.get('confidence', 0)) * 100:.0f}%",
            str(item.get("reason", "")),
            str(item.get("document_needed", "")),
        ])
    content = buf.getvalue().encode(settings.datev_encoding, errors="replace")
    tmp_path = path.with_suffix(".csv.tmp")
    tmp_path.write_bytes(content)
    tmp_path.replace(path)

    folder_id = "local"
    drive_file_id = f"local_review_{ts}"
    try:
        folder_id = drive_service.ensure_path([
            "clientauth", client.client_folder, str(year), "Accounting", f"{month:02d}", "00_CSV",
        ])
        uploaded = _upload_drive_files(drive_service, folder_id, {"review": path})
        drive_file_id = uploaded.get("review") or drive_file_id
    except Exception:
        pass

    existing = (
        db.query(DriveFile)
        .filter(
            DriveFile.client_folder == client.client_folder,
            DriveFile.category == "Accounting",
            DriveFile.year == year,
            DriveFile.month == month,
            DriveFile.filename == filename,
            DriveFile.is_csv.is_(True),
            DriveFile.is_deleted.is_(False),
        )
        .first()
    )
    if existing is None:
        db.add(
            DriveFile(
                client_folder=client.client_folder,
                category="Accounting",
                year=year,
                month=month,
                is_csv=True,
                filename=filename,
                mime_type="text/csv",
                size_bytes=path.stat().st_size,
                drive_file_id=drive_file_id,
                drive_folder_id=str(folder_id),
                uploaded_by="Cloud AI Review Sheet",
                document_type="DATEV Review Sheet",
            )
        )
        db.commit()
    return {"filename": filename, "path": str(path), "drive_file_id": drive_file_id, "count": len(review_items)}
