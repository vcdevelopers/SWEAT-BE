"""
apps/tenant_core/services_commerce_kpi.py — Unified KPI Drill-Down Selector & Normalizer.

Provides filtered, paginated, and export-ready drill-down rows for all 6 Revenue Analytics KPIs:
- gross_inflow
- refunded
- net_cash_flow
- cash_inflow
- online_inflow
- outstanding_dues
"""

from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet

from .models_commerce import Order, PaymentTransaction, Refund

CASH_Q = Q(payment_method__iregex=r'cash') | (
    Q(provider='CASH') & (Q(payment_method__isnull=True) | Q(payment_method__exact='') | Q(payment_method__exact=' '))
)

KPI_METADATA: Dict[str, Dict[str, str]] = {
    'gross_inflow': {
        'label': 'Total Came In (Gross Inflow)',
        'amount_label': 'Inflow Amount',
        'kind': 'transactions',
    },
    'refunded': {
        'label': 'Total Refunded',
        'amount_label': 'Refund Amount',
        'kind': 'refunds',
    },
    'net_cash_flow': {
        'label': 'Net Cash Flow (Recognized)',
        'amount_label': 'Transaction Amount',
        'kind': 'transactions',
    },
    'cash_inflow': {
        'label': 'Physical Cash Inflow',
        'amount_label': 'Cash Amount',
        'kind': 'transactions',
    },
    'online_inflow': {
        'label': 'Digital / Online Inflow',
        'amount_label': 'Digital Amount',
        'kind': 'transactions',
    },
    'outstanding_dues': {
        'label': 'Pending / Outstanding Dues',
        'amount_label': 'Amount Due',
        'kind': 'orders',
    },
}


def parse_multi_param(request: Any, *names: str) -> List[str]:
    """Parse comma-separated or repeated query parameters, ignoring 'all'."""
    vals: List[str] = []
    for name in names:
        if hasattr(request.query_params, 'getlist'):
            raw_list = request.query_params.getlist(name)
        else:
            v = request.query_params.get(name)
            raw_list = [v] if v else []
        for item in raw_list:
            if item:
                for part in str(item).split(','):
                    p = part.strip()
                    if p and p.lower() != 'all':
                        vals.append(p)
    return vals


def extract_kpi_filters(request: Any) -> Dict[str, Any]:
    """Extract standard Revenue Analytics filter parameters from a DRF request."""
    return {
        'branch_ids': parse_multi_param(request, 'branch_ids', 'branch_id', 'branch', 'location'),
        'program_ids': parse_multi_param(request, 'program_ids', 'program_id'),
        'package_ids': parse_multi_param(request, 'package_ids', 'package_id'),
        'sales_user_ids': parse_multi_param(request, 'sales_user_ids', 'sales_user_id'),
        'trainer_ids': parse_multi_param(request, 'trainer_ids', 'trainer_id'),
        'date_from': (request.query_params.get('date_from') or request.query_params.get('start_date') or '').strip(),
        'date_to': (request.query_params.get('date_to') or request.query_params.get('end_date') or '').strip(),
        'search': (request.query_params.get('search') or '').strip(),
    }


def _apply_common_filters(qs: QuerySet, filters: Dict[str, Any], *, is_order: bool) -> QuerySet:
    """Apply branch, date, program, package, sales, trainer, and search filters uniformly."""
    prefix = '' if is_order else 'order__'
    has_join = False

    if filters.get('branch_ids'):
        qs = qs.filter(**{f'{prefix}branch_id__in': filters['branch_ids']})
    if filters.get('date_from'):
        qs = qs.filter(created_at__date__gte=filters['date_from'])
    if filters.get('date_to'):
        qs = qs.filter(created_at__date__lte=filters['date_to'])

    if filters.get('program_ids'):
        qs = qs.filter(**{f'{prefix}items__package__program_id__in': filters['program_ids']})
        has_join = True
    if filters.get('package_ids'):
        qs = qs.filter(**{f'{prefix}items__package_id__in': filters['package_ids']})
        has_join = True

    if filters.get('sales_user_ids'):
        s_ids = filters['sales_user_ids']
        qs = qs.filter(
            Q(**{f'{prefix}sold_by_user_id__in': s_ids})
            | Q(**{f'{prefix}lead__assigned_sales_user_id__in': s_ids})
        )
    if filters.get('trainer_ids'):
        t_ids = filters['trainer_ids']
        qs = qs.filter(
            Q(**{f'{prefix}sold_by_user_id__in': t_ids})
            | Q(**{f'{prefix}lead__assigned_trainer_user_id__in': t_ids})
            | Q(**{f'{prefix}lead__referred_by_user_id__in': t_ids})
        )

    term = filters.get('search') or ''
    if term:
        qs = qs.filter(
            Q(**{f'{prefix}order_number__icontains': term})
            | Q(**{f'{prefix}user_profile__member_number__icontains': term})
            | Q(**{f'{prefix}user_profile__first_name_snapshot__icontains': term})
            | Q(**{f'{prefix}user_profile__last_name_snapshot__icontains': term})
            | Q(**{f'{prefix}user_profile__user__phone__icontains': term})
            | Q(**{f'{prefix}lead__first_name__icontains': term})
            | Q(**{f'{prefix}lead__last_name__icontains': term})
            | Q(**{f'{prefix}lead__phone_normalized__icontains': term})
        )

    if has_join:
        qs = qs.distinct()

    return qs


def _extract_customer_and_items(order: Optional[Order]) -> Dict[str, str]:
    """Extract normalized customer, branch, item, and salesperson metadata from an Order."""
    if not order:
        return {
            'order_number': '',
            'customer_name': 'Unknown Customer',
            'customer_type': '',
            'member_number': '',
            'customer_phone': '',
            'customer_email': '',
            'branch_name': 'Main Studio',
            'program_name': '',
            'item_summary': 'Membership Order',
            'sold_by_name': '',
        }

    if order.user_profile:
        customer_name = (
            f"{order.user_profile.first_name_snapshot or ''} {order.user_profile.last_name_snapshot or ''}".strip()
            or 'Member'
        )
        customer_type = 'Member'
        member_number = order.user_profile.member_number or ''
        user_obj = getattr(order.user_profile, 'user', None)
        phone = (user_obj.phone if user_obj else '') or ''
        email = (user_obj.email if user_obj else '') or ''
    elif order.lead:
        customer_name = f"{order.lead.first_name or ''} {order.lead.last_name or ''}".strip() or 'Lead'
        customer_type = 'Lead'
        member_number = ''
        phone = order.lead.phone_normalized or ''
        email = order.lead.email_normalized or ''
    else:
        customer_name = 'Unknown Customer'
        customer_type = ''
        member_number = ''
        phone = ''
        email = ''

    items = list(order.items.all())
    program_name = ''
    item_summary = order.notes.strip() if order.notes and order.notes.strip() else 'Membership Order'
    if items:
        first_item = items[0]
        base_name = first_item.item_name_snapshot or (
            first_item.package.name if first_item.package else 'Membership Package'
        )
        item_summary = f"{base_name} (+{len(items) - 1} more)" if len(items) > 1 else base_name
        for item in items:
            if item.package and item.package.program and item.package.program.name:
                program_name = item.package.program.name
                break

    sold_by_name = ''
    if order.sold_by_user:
        full_name = f"{order.sold_by_user.first_name or ''} {order.sold_by_user.last_name or ''}".strip()
        sold_by_name = order.sold_by_user.display_name or full_name or order.sold_by_user.email or ''

    return {
        'order_number': order.order_number,
        'customer_name': customer_name,
        'customer_type': customer_type,
        'member_number': member_number,
        'customer_phone': phone,
        'customer_email': email,
        'branch_name': order.branch.name if order.branch else 'Main Studio',
        'program_name': program_name,
        'item_summary': item_summary,
        'sold_by_name': sold_by_name,
    }


def _normalize_order_row(order: Order) -> Dict[str, Any]:
    meta = _extract_customer_and_items(order)
    paid_total = sum((p.amount for p in order.payments.all() if p.status == 'SUCCESS'), Decimal('0.00'))
    order_total = order.total_amount or Decimal('0.00')
    amount_due = max(Decimal('0.00'), order_total - paid_total)
    return {
        'id': str(order.id),
        'reference_number': order.order_number,
        'date': order.created_at.isoformat() if order.created_at else '',
        'payment_mode': 'Pending' if order.status == 'PENDING_PAYMENT' else 'Partial',
        'status': order.status,
        'order_total': str(order_total),
        'paid_amount': str(paid_total),
        'amount': str(amount_due),
        **meta,
    }


def _normalize_transaction_row(txn: PaymentTransaction, *, kpi: str) -> Dict[str, Any]:
    order = txn.order
    meta = _extract_customer_and_items(order)
    paid_total = sum((p.amount for p in order.payments.all() if p.status == 'SUCCESS'), Decimal('0.00')) if order else txn.amount
    order_total = order.total_amount if order else txn.amount
    amount_val = -abs(txn.amount) if (kpi == 'net_cash_flow' and txn.status == 'REFUNDED') else txn.amount
    mode_label = (txn.payment_method or txn.provider or 'ONLINE').strip()
    return {
        'id': str(txn.id),
        'reference_number': txn.provider_transaction_id or (order.order_number if order else str(txn.id)[:8]),
        'date': txn.created_at.isoformat() if txn.created_at else '',
        'payment_mode': mode_label,
        'status': txn.status,
        'order_total': str(order_total or Decimal('0.00')),
        'paid_amount': str(paid_total or Decimal('0.00')),
        'amount': str(amount_val or Decimal('0.00')),
        **meta,
    }


def _normalize_refund_row(refund: Refund) -> Dict[str, Any]:
    order = refund.order
    meta = _extract_customer_and_items(order)
    order_total = order.total_amount if order else refund.amount
    return {
        'id': str(refund.id),
        'reference_number': refund.provider_reference or (order.order_number if order else str(refund.id)[:8]),
        'date': refund.created_at.isoformat() if refund.created_at else '',
        'payment_mode': refund.reason_code or 'Refund',
        'status': refund.status,
        'order_total': str(order_total or Decimal('0.00')),
        'paid_amount': str(refund.amount or Decimal('0.00')),
        'amount': str(refund.amount or Decimal('0.00')),
        **meta,
    }


def _build_kpi_queryset(kpi: str, alias: str, filters: Dict[str, Any]) -> Tuple[str, QuerySet]:
    if kpi not in KPI_METADATA:
        raise ValidationError(f"Unsupported KPI '{kpi}'.")

    if kpi == 'outstanding_dues':
        qs = Order.objects.using(alias).filter(status__in=['PENDING_PAYMENT', 'PARTIALLY_PAID'])
        qs = _apply_common_filters(qs, filters, is_order=True)
        return 'orders', (
            qs.select_related('branch', 'user_profile', 'user_profile__user', 'lead', 'sold_by_user')
            .prefetch_related('items', 'items__package', 'items__package__program', 'payments')
            .order_by('-created_at')
        )

    if kpi == 'refunded':
        qs = Refund.objects.using(alias).filter(status__in=['SUCCESS', 'PROCESSED', 'APPROVED'])
        qs = _apply_common_filters(qs, filters, is_order=False)
        return 'refunds', (
            qs.select_related(
                'order', 'order__branch', 'order__user_profile', 'order__user_profile__user',
                'order__lead', 'order__sold_by_user',
            )
            .prefetch_related('order__items', 'order__items__package', 'order__items__package__program')
            .order_by('-created_at')
        )

    qs = PaymentTransaction.objects.using(alias).all()
    if kpi == 'net_cash_flow':
        qs = qs.filter(status__in=['SUCCESS', 'REFUNDED'])
    elif kpi == 'cash_inflow':
        qs = qs.filter(status='SUCCESS').filter(CASH_Q)
    elif kpi == 'online_inflow':
        qs = qs.filter(status='SUCCESS').exclude(CASH_Q)
    else:  # gross_inflow
        qs = qs.filter(status='SUCCESS')

    qs = _apply_common_filters(qs, filters, is_order=False)
    return 'transactions', (
        qs.select_related(
            'order', 'order__branch', 'order__user_profile', 'order__user_profile__user',
            'order__lead', 'order__sold_by_user',
        )
        .prefetch_related('order__items', 'order__items__package', 'order__items__package__program', 'order__payments')
        .order_by('-created_at')
    )


def _serialize_kpi_items(kpi: str, kind: str, items: List[Any]) -> List[Dict[str, Any]]:
    if kind == 'orders':
        return [_normalize_order_row(obj) for obj in items]
    if kind == 'refunds':
        return [_normalize_refund_row(obj) for obj in items]
    return [_normalize_transaction_row(obj, kpi=kpi) for obj in items]


def get_kpi_drilldown_page(
    *,
    kpi: str,
    alias: str,
    filters: Dict[str, Any],
    page: int = 1,
    page_size: int = 25,
) -> Dict[str, Any]:
    """Return a paginated, normalized drill-down payload for any Revenue Analytics KPI."""
    safe_page = max(1, page)
    safe_size = max(1, min(page_size, 200))
    kind, qs = _build_kpi_queryset(kpi, alias, filters)
    total_count = qs.count()
    offset = (safe_page - 1) * safe_size
    items = list(qs[offset:offset + safe_size])

    meta = KPI_METADATA[kpi]
    return {
        'kpi': kpi,
        'label': meta['label'],
        'amount_label': meta['amount_label'],
        'count': total_count,
        'page': safe_page,
        'page_size': safe_size,
        'results': _serialize_kpi_items(kpi, kind, items),
    }


def get_kpi_drilldown_all_rows(*, kpi: str, alias: str, filters: Dict[str, Any]) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Return metadata and all matching normalized rows for Excel export."""
    kind, qs = _build_kpi_queryset(kpi, alias, filters)
    return KPI_METADATA[kpi], _serialize_kpi_items(kpi, kind, list(qs))
