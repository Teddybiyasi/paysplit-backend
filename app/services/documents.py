import csv
import io
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.models import Transaction, User
from app.services.notifications import format_naira


def _fmt_dt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else ""


def receipt_pdf(user: User, txn: Transaction) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title=f"Receipt {txn.reference}")
    styles = getSampleStyleSheet()
    rows = [
        ["Transaction reference", txn.reference],
        ["Type", txn.type.replace("_", " ").title()],
        ["Amount", format_naira(txn.amount_kobo)],
        ["Fee", format_naira(txn.fee_kobo)],
        ["Status", txn.status],
        ["Date", _fmt_dt(txn.completed_at or txn.created_at)],
        ["Source", txn.source_label or "-"],
        ["Destination", txn.destination_label or "-"],
        ["Provider reference", txn.provider_reference or "-"],
        ["Account holder", f"{user.first_name} {user.last_name}"],
    ]
    table = Table(rows, colWidths=[160, 320])
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
        ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
    ]))
    doc.build([Paragraph("PaySplit Transaction Receipt", styles["Title"]), Spacer(1, 12), table])
    return buf.getvalue()


STATEMENT_COLUMNS = ["date", "reference", "type", "description", "source", "destination", "amount_ngn", "fee_ngn",
                     "status"]


def _naira(kobo: int) -> str:
    return f"{kobo // 100}.{kobo % 100:02d}"


def statement_rows(txns: list[Transaction]) -> list[list[str]]:
    return [
        [_fmt_dt(t.created_at), t.reference, t.type, t.description, t.source_label or "", t.destination_label or "",
         _naira(t.amount_kobo), _naira(t.fee_kobo), t.status]
        for t in txns
    ]


def statement_totals(txns: list[Transaction]) -> dict:
    ok = [t for t in txns if t.status == "success"]
    return {
        "salary_received_kobo": sum(t.amount_kobo for t in ok if t.type == "salary_received"),
        "wallet_allocations_kobo": sum(t.amount_kobo for t in ok if t.type == "wallet_allocation"),
        "beneficiary_transfers_kobo": sum(t.amount_kobo for t in ok if t.type == "beneficiary_transfer"),
        "wallet_to_salary_kobo": sum(t.amount_kobo for t in ok if t.type == "wallet_to_salary"),
        "transaction_count": len(txns),
    }


def statement_csv(txns: list[Transaction]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(STATEMENT_COLUMNS)
    w.writerows(statement_rows(txns))
    totals = statement_totals(txns)
    w.writerow([])
    for k, v in totals.items():
        w.writerow([k, _naira(v) if k.endswith("_kobo") else v])
    return out.getvalue().encode()


def statement_pdf(user: User, txns: list[Transaction], period: str) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title="PaySplit Statement")
    styles = getSampleStyleSheet()
    header = ["Date", "Reference", "Type", "Amount (NGN)", "Status"]
    data = [header] + [
        [_fmt_dt(t.created_at), t.reference, t.type.replace("_", " "), _naira(t.amount_kobo), t.status] for t in txns
    ]
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
    ]))
    totals = statement_totals(txns)
    summary = Table([[k.replace("_", " "), _naira(v) if k.endswith("_kobo") else str(v)] for k, v in totals.items()])
    doc.build([
        Paragraph("PaySplit Account Statement", styles["Title"]),
        Paragraph(f"{user.first_name} {user.last_name} — {period}", styles["Normal"]),
        Spacer(1, 10), summary, Spacer(1, 12), table,
    ])
    return buf.getvalue()
