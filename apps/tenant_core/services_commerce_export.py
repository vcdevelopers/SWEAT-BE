"""
apps/tenant_core/services_commerce_export.py — Excel (.xlsx) Export Service for Finance & Commerce.

Generates formatted .xlsx workbooks for:
1. Pending / Outstanding Dues customer breakdown
2. Full Revenue Analytics report (KPIs, Payment Modes, Monthly Cash Flow,
   Branch/Program/Package breakdowns, Sales/Trainer referrals, and Outstanding Dues)
"""

import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

IST = timezone(timedelta(hours=5, minutes=30))

_HEADER_FILL = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_SUBHEADER_FILL = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
_TOTAL_FILL = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
_BOLD_FONT = Font(name="Calibri", size=11, bold=True)
_BODY_FONT = Font(name="Calibri", size=10)
_THIN_BORDER = Border(
    left=Side(style="thin", color="E2E8F0"),
    right=Side(style="thin", color="E2E8F0"),
    top=Side(style="thin", color="E2E8F0"),
    bottom=Side(style="thin", color="E2E8F0"),
)
_INR_FORMAT = "₹#,##0.00"


def _fmt_ist(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%Y-%m-%d %I:%M %p")


def _to_float(val: Any) -> float:
    try:
        return float(Decimal(str(val or "0")))
    except Exception:
        return 0.0


def _style_header_row(ws: Worksheet, headers: Sequence[str], row_idx: int = 1) -> None:
    for col_idx, text in enumerate(headers, start=1):
        cell = ws.cell(row=row_idx, column=col_idx, value=text)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        cell.border = _THIN_BORDER
    ws.row_dimensions[row_idx].height = 24
    ws.freeze_panes = f"A{row_idx + 1}"


def _auto_fit_columns(ws: Worksheet, max_width: int = 42) -> None:
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        longest = 10
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > longest:
                longest = len(val_str)
        ws.column_dimensions[col_letter].width = min(longest + 4, max_width)


def _extract_order_row(order: Any) -> Dict[str, Any]:
    """Extract normalized display fields from a prefetched Order instance."""
    if order.user_profile:
        customer_name = (
            f"{order.user_profile.first_name_snapshot or ''} {order.user_profile.last_name_snapshot or ''}".strip()
            or "Member"
        )
        customer_type = "Member"
        member_number = order.user_profile.member_number or ""
        user_obj = getattr(order.user_profile, "user", None)
        phone = (user_obj.phone if user_obj else "") or ""
        email = (user_obj.email if user_obj else "") or ""
    elif order.lead:
        customer_name = (
            f"{order.lead.first_name or ''} {order.lead.last_name or ''}".strip() or "Lead"
        )
        customer_type = "Lead"
        member_number = ""
        phone = order.lead.phone_normalized or ""
        email = order.lead.email_normalized or ""
    else:
        customer_name = "Unknown Customer"
        customer_type = ""
        member_number = ""
        phone = ""
        email = ""

    items = list(order.items.all())
    program_name = ""
    item_summary = order.notes.strip() if order.notes and order.notes.strip() else "Membership Order"
    if items:
        first_item = items[0]
        base_name = first_item.item_name_snapshot or (first_item.package.name if first_item.package else "Membership Package")
        item_summary = f"{base_name} (+{len(items) - 1} more)" if len(items) > 1 else base_name
        for item in items:
            if item.package and item.package.program and item.package.program.name:
                program_name = item.package.program.name
                break

    paid_total = sum((p.amount for p in order.payments.all() if p.status == "SUCCESS"), Decimal("0.00"))
    order_total = order.total_amount or Decimal("0.00")
    amount_due = max(Decimal("0.00"), order_total - paid_total)

    sold_by = ""
    if order.sold_by_user:
        full = f"{order.sold_by_user.first_name or ''} {order.sold_by_user.last_name or ''}".strip()
        sold_by = order.sold_by_user.display_name or full or order.sold_by_user.email or ""

    return {
        "order_number": order.order_number,
        "order_date": _fmt_ist(order.created_at),
        "customer_name": customer_name,
        "customer_type": customer_type,
        "member_number": member_number,
        "phone": phone,
        "email": email,
        "branch": order.branch.name if order.branch else "Main Studio",
        "program": program_name,
        "items": item_summary,
        "sold_by": sold_by,
        "status": "Partially Paid" if order.status == "PARTIALLY_PAID" else "Pending Payment",
        "total_amount": float(order_total),
        "paid_amount": float(paid_total),
        "amount_due": float(amount_due),
    }


def _populate_outstanding_sheet(ws: Worksheet, orders: Iterable[Any]) -> None:
    headers = [
        "Order #",
        "Order Date (IST)",
        "Customer Name",
        "Customer Type",
        "Member ID",
        "Phone",
        "Email",
        "Branch",
        "Program",
        "Package / Items",
        "Salesperson",
        "Status",
        "Order Total (INR)",
        "Paid Amount (INR)",
        "Amount Due (INR)",
    ]
    _style_header_row(ws, headers, row_idx=1)

    row_idx = 2
    sum_total = 0.0
    sum_paid = 0.0
    sum_due = 0.0

    for order in orders:
        r = _extract_order_row(order)
        values = [
            r["order_number"],
            r["order_date"],
            r["customer_name"],
            r["customer_type"],
            r["member_number"],
            r["phone"],
            r["email"],
            r["branch"],
            r["program"],
            r["items"],
            r["sold_by"],
            r["status"],
            r["total_amount"],
            r["paid_amount"],
            r["amount_due"],
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = _BODY_FONT
            cell.border = _THIN_BORDER
            if col_idx >= 13:
                cell.number_format = _INR_FORMAT
                cell.alignment = Alignment(horizontal="right", vertical="center")
        sum_total += r["total_amount"]
        sum_paid += r["paid_amount"]
        sum_due += r["amount_due"]
        row_idx += 1

    # Totals row
    ws.cell(row=row_idx, column=1, value="TOTAL").font = _BOLD_FONT
    for col_idx in range(1, 16):
        cell = ws.cell(row=row_idx, column=col_idx)
        cell.fill = _TOTAL_FILL
        cell.border = _THIN_BORDER
    for col_idx, total_val in [(13, sum_total), (14, sum_paid), (15, sum_due)]:
        c = ws.cell(row=row_idx, column=col_idx, value=total_val)
        c.font = _BOLD_FONT
        c.number_format = _INR_FORMAT
        c.alignment = Alignment(horizontal="right", vertical="center")

    _auto_fit_columns(ws)


def export_outstanding_dues_to_excel(orders: Iterable[Any]) -> bytes:
    """Generate an in-memory .xlsx workbook containing outstanding/partial orders."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Outstanding Dues"
    _populate_outstanding_sheet(ws, orders)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_revenue_summary_to_excel(summary: Dict[str, Any], outstanding_orders: Iterable[Any]) -> bytes:
    """Generate a multi-sheet .xlsx workbook for Revenue Analytics and Outstanding Dues."""
    wb = openpyxl.Workbook()

    # Sheet 1: Summary & Payment Modes
    ws_kpi = wb.active
    ws_kpi.title = "Summary & KPIs"
    _style_header_row(ws_kpi, ["Metric", "Value", "Notes"], row_idx=1)

    kpi_rows: List[List[Any]] = [
        ["Gross Inflow (Total Came In)", _to_float(summary.get("gross_revenue")), f"{summary.get('settled_orders', 0)} paid orders"],
        ["Total Refunded", _to_float(summary.get("refunded_amount")), f"{summary.get('refund_count', 0)} processed refund(s)"],
        ["Net Cash Flow (Recognized)", _to_float(summary.get("net_revenue")), "Gross minus refunds"],
        ["Physical Cash Inflow", _to_float(summary.get("cash_collected")), f"{summary.get('cash_txn_count', 0)} receipts"],
        ["Digital / Online Inflow", _to_float(summary.get("online_collected")), f"{summary.get('online_txn_count', 0)} UPI/Card/Bank"],
        ["Pending / Outstanding Dues", _to_float(summary.get("total_outstanding_amount")), f"{summary.get('pending_orders', 0)} unpaid/partial orders"],
        ["GST / Tax Component", _to_float(summary.get("tax_collected")), "Across paid orders"],
        ["Promotional Discounts", _to_float(summary.get("discount_given")), "Across paid orders"],
        ["Pending Approval Cash", _to_float(summary.get("pending_approval_cash_amount")), "Unapproved cash receipts"],
    ]
    r_idx = 2
    for label, val, note in kpi_rows:
        c1 = ws_kpi.cell(row=r_idx, column=1, value=label)
        c2 = ws_kpi.cell(row=r_idx, column=2, value=val)
        c3 = ws_kpi.cell(row=r_idx, column=3, value=note)
        for c in (c1, c2, c3):
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
        c2.number_format = _INR_FORMAT
        c2.alignment = Alignment(horizontal="right", vertical="center")
        r_idx += 1

    r_idx += 1
    _style_header_row(ws_kpi, ["Payment Mode", "Category", "Transactions", "Amount (INR)"], row_idx=r_idx)
    r_idx += 1
    for pm in summary.get("payment_mode_breakdown", []):
        row_vals = [pm.get("mode", ""), pm.get("category", ""), pm.get("count", 0), _to_float(pm.get("amount"))]
        for col_idx, val in enumerate(row_vals, start=1):
            cell = ws_kpi.cell(row=r_idx, column=col_idx, value=val)
            cell.font = _BODY_FONT
            cell.border = _THIN_BORDER
            if col_idx == 4:
                cell.number_format = _INR_FORMAT
                cell.alignment = Alignment(horizontal="right", vertical="center")
        r_idx += 1
    _auto_fit_columns(ws_kpi)

    # Sheet 2: Monthly Cash Flow
    ws_month = wb.create_sheet("Monthly Cash Flow")
    _style_header_row(ws_month, ["Month", "Transactions", "Cash Inflow (INR)", "Online Inflow (INR)", "Gross Inflow (INR)", "Refunded (INR)", "Net Cash Flow (INR)"])
    for idx, m in enumerate(summary.get("monthly_cash_flow", []), start=2):
        vals = [
            m.get("month", ""),
            m.get("txn_count", 0),
            _to_float(m.get("cash_inflow")),
            _to_float(m.get("online_inflow")),
            _to_float(m.get("gross_inflow")),
            _to_float(m.get("refunded")),
            _to_float(m.get("net_cash_flow")),
        ]
        for col_idx, val in enumerate(vals, start=1):
            c = ws_month.cell(row=idx, column=col_idx, value=val)
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
            if col_idx >= 3:
                c.number_format = _INR_FORMAT
                c.alignment = Alignment(horizontal="right", vertical="center")
    _auto_fit_columns(ws_month)

    # Sheet 3: Branch Breakdown
    ws_branch = wb.create_sheet("Branch Breakdown")
    _style_header_row(ws_branch, ["Branch", "Total Orders", "Paid Orders", "Pending Orders", "Cash Revenue (INR)", "Online Revenue (INR)", "Total Revenue (INR)", "Outstanding (INR)"])
    for idx, b in enumerate(summary.get("branch_breakdown", []), start=2):
        vals = [
            b.get("name", ""),
            b.get("total_orders", 0),
            b.get("paid_orders", 0),
            b.get("pending_orders", 0),
            _to_float(b.get("cash_revenue")),
            _to_float(b.get("online_revenue")),
            _to_float(b.get("revenue")),
            _to_float(b.get("outstanding")),
        ]
        for col_idx, val in enumerate(vals, start=1):
            c = ws_branch.cell(row=idx, column=col_idx, value=val)
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
            if col_idx >= 5:
                c.number_format = _INR_FORMAT
                c.alignment = Alignment(horizontal="right", vertical="center")
    _auto_fit_columns(ws_branch)

    # Sheet 4: Programs & Top Packages
    ws_prog = wb.create_sheet("Programs & Packages")
    _style_header_row(ws_prog, ["Program", "Category", "Total Orders", "Paid Orders", "Revenue (INR)"], row_idx=1)
    p_row = 2
    for p in summary.get("program_breakdown", []):
        vals = [p.get("name", ""), p.get("category", ""), p.get("total_orders", 0), p.get("paid_orders", 0), _to_float(p.get("revenue"))]
        for col_idx, val in enumerate(vals, start=1):
            c = ws_prog.cell(row=p_row, column=col_idx, value=val)
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
            if col_idx == 5:
                c.number_format = _INR_FORMAT
                c.alignment = Alignment(horizontal="right", vertical="center")
        p_row += 1
    p_row += 1
    _style_header_row(ws_prog, ["Package", "Program", "Orders Count", "Revenue (INR)"], row_idx=p_row)
    p_row += 1
    for pk in summary.get("top_packages", []):
        vals = [pk.get("name", ""), pk.get("program_name", ""), pk.get("orders_count", 0), _to_float(pk.get("revenue"))]
        for col_idx, val in enumerate(vals, start=1):
            c = ws_prog.cell(row=p_row, column=col_idx, value=val)
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
            if col_idx == 4:
                c.number_format = _INR_FORMAT
                c.alignment = Alignment(horizontal="right", vertical="center")
        p_row += 1
    _auto_fit_columns(ws_prog)

    # Sheet 5: Sales & Trainer Referrals
    ws_team = wb.create_sheet("Sales & Trainers")
    _style_header_row(ws_team, ["Role", "Name", "Email", "Total Orders", "Paid Orders", "Pending Orders", "Conversion %", "Revenue (INR)"])
    t_row = 2
    for s in summary.get("sales_user_breakdown", []):
        vals = ["Sales", s.get("name", ""), s.get("email", ""), s.get("total_orders", 0), s.get("paid_orders", 0), s.get("pending_orders", 0), s.get("conversion_rate", 0), _to_float(s.get("revenue"))]
        for col_idx, val in enumerate(vals, start=1):
            c = ws_team.cell(row=t_row, column=col_idx, value=val)
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
            if col_idx == 8:
                c.number_format = _INR_FORMAT
                c.alignment = Alignment(horizontal="right", vertical="center")
        t_row += 1
    for tr in summary.get("trainer_breakdown", []):
        vals = ["Trainer Referral", tr.get("name", ""), tr.get("email", ""), tr.get("total_referrals", 0), tr.get("referrals_joined", 0), 0, tr.get("conversion_rate", 0), _to_float(tr.get("revenue"))]
        for col_idx, val in enumerate(vals, start=1):
            c = ws_team.cell(row=t_row, column=col_idx, value=val)
            c.font = _BODY_FONT
            c.border = _THIN_BORDER
            if col_idx == 8:
                c.number_format = _INR_FORMAT
                c.alignment = Alignment(horizontal="right", vertical="center")
        t_row += 1
    _auto_fit_columns(ws_team)

    # Sheet 6: Outstanding Dues
    ws_dues = wb.create_sheet("Outstanding Dues")
    _populate_outstanding_sheet(ws_dues, outstanding_orders)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_kpi_drilldown_to_excel(meta: Dict[str, str], rows: List[Dict[str, Any]]) -> bytes:
    """Generate a styled .xlsx workbook for any normalized KPI drill-down dataset."""
    wb = openpyxl.Workbook()
    ws = wb.active
    sheet_title = (meta.get("label") or "KPI Drilldown")[:31].replace("/", "-")
    ws.title = sheet_title

    amount_label = meta.get("amount_label") or "Amount"
    headers = [
        "Reference #",
        "Order #",
        "Date (IST)",
        "Customer Name",
        "Customer Type",
        "Member ID",
        "Phone",
        "Email",
        "Branch",
        "Program",
        "Package / Items",
        "Salesperson",
        "Mode / Category",
        "Status",
        "Order Total (INR)",
        "Paid Amount (INR)",
        f"{amount_label} (INR)",
    ]
    _style_header_row(ws, headers, row_idx=1)

    row_idx = 2
    sum_order_total = 0.0
    sum_paid = 0.0
    sum_primary = 0.0

    for r in rows:
        dt_str = r.get("date") or ""
        try:
            if dt_str:
                dt_str = _fmt_ist(datetime.fromisoformat(dt_str))
        except Exception:
            pass

        order_total = _to_float(r.get("order_total"))
        paid_amt = _to_float(r.get("paid_amount"))
        primary_amt = _to_float(r.get("amount"))

        values = [
            r.get("reference_number", ""),
            r.get("order_number", ""),
            dt_str,
            r.get("customer_name", ""),
            r.get("customer_type", ""),
            r.get("member_number", ""),
            r.get("customer_phone", ""),
            r.get("customer_email", ""),
            r.get("branch_name", ""),
            r.get("program_name", ""),
            r.get("item_summary", ""),
            r.get("sold_by_name", ""),
            r.get("payment_mode", ""),
            r.get("status", ""),
            order_total,
            paid_amt,
            primary_amt,
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = _BODY_FONT
            cell.border = _THIN_BORDER
            if col_idx >= 15:
                cell.number_format = _INR_FORMAT
                cell.alignment = Alignment(horizontal="right", vertical="center")
        sum_order_total += order_total
        sum_paid += paid_amt
        sum_primary += primary_amt
        row_idx += 1

    ws.cell(row=row_idx, column=1, value="TOTAL").font = _BOLD_FONT
    for col_idx in range(1, 18):
        cell = ws.cell(row=row_idx, column=col_idx)
        cell.fill = _TOTAL_FILL
        cell.border = _THIN_BORDER
    for col_idx, total_val in [(15, sum_order_total), (16, sum_paid), (17, sum_primary)]:
        c = ws.cell(row=row_idx, column=col_idx, value=total_val)
        c.font = _BOLD_FONT
        c.number_format = _INR_FORMAT
        c.alignment = Alignment(horizontal="right", vertical="center")

    _auto_fit_columns(ws)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
