"""
Batch enrichment helpers for TrialBooking list/detail serialization.

Avoids N+1 queries by resolving conversion status, purchased package/session
details, paid amount, and payment mode across a page of TrialBookings in a
small, fixed number of tenant-scoped queries.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from .models_catalog import PackageEntitlementDefinition, PackageVersion
from .models_commerce import Order, OrderItem, PaymentTransaction
from .models_crm import LeadConversion, TrialBooking
from .models_memberships import Membership

_ENTITLEMENT_PRIORITY = (
    "CLASS_SESSION",
    "HOME_BRANCH_SESSION",
    "PERSONAL_TRAINING_SESSION",
    "CROSS_BRANCH_SESSION",
    "CREDIT_WALLET",
)

_PAYMENT_LABEL_MAP = {
    "CASH": "Cash",
    "CASH - OFFLINE": "Cash",
    "UPI": "UPI",
    "UPI PAYMENT": "UPI",
    "GPAY": "UPI",
    "PHONEPE": "UPI",
    "PAYTM": "UPI",
    "RAZORPAY": "Razorpay",
    "CARD": "Card",
    "DEBIT CARD": "Card",
    "CREDIT CARD": "Card",
    "ICICI_POS": "Card",
    "BANK_TRANSFER": "Bank Transfer",
    "STRIPE": "Stripe",
    "PAYMENT_LINK": "Payment Link",
}


def resolve_trial_booking_through(trial: TrialBooking) -> str:
    """
    Resolve the display label for who/what booked a trial:
      - MOBILE_APP -> 'Self Booked (App)'
      - VOICE_AGENT -> 'Voice Agent'
      - Staff/Admin/Sales/Front Desk/Web with created_by_user -> user's full name (or email/username)
      - WEB without created_by_user -> 'Self Booked (Web)'
      - Fallback -> booking_source label or 'System'
    """
    source = (getattr(trial, "booking_source", None) or "").upper()
    if source == "MOBILE_APP":
        return "Self Booked (App)"
    if source == "VOICE_AGENT":
        return "Voice Agent"

    creator = getattr(trial, "created_by_user", None)
    if creator is not None:
        full_name = f"{getattr(creator, 'first_name', '') or ''} {getattr(creator, 'last_name', '') or ''}".strip()
        if full_name:
            return full_name
        email = (getattr(creator, "email", None) or "").strip()
        if email:
            return email
        username = (getattr(creator, "username", None) or "").strip()
        if username:
            return username

    if source == "WEB":
        return "Self Booked (Web)"
    if source:
        return dict(TrialBooking.BOOKING_SOURCES).get(
            source, source.replace("_", " ").title()
        )
    return "System"


def resolve_trial_attendance_status(trial: TrialBooking) -> str | None:
    """Map TrialBooking.status to ATTENDED / NO_SHOW / CANCELLED, or None if upcoming."""
    st = (getattr(trial, "status", None) or "").upper()
    if st in ("ATTENDED", "CONVERTED"):
        return "ATTENDED"
    if st == "NO_SHOW":
        return "NO_SHOW"
    if st in ("CANCELLED", "RESCHEDULED"):
        return "CANCELLED"
    return None


def _format_plain_amount(amount: Decimal | None) -> str | None:
    if amount is None:
        return None
    dec = Decimal(str(amount))
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f")


def _format_payment_mode(txns: list[PaymentTransaction]) -> str | None:
    if not txns:
        return None
    labels: list[str] = []
    seen = set()
    for txn in txns:
        method = (getattr(txn, "payment_method", None) or "").strip().upper()
        provider = (getattr(txn, "provider", None) or "").strip().upper()
        raw_key = (
            method if method and method in _PAYMENT_LABEL_MAP else (provider or method)
        )
        label = _PAYMENT_LABEL_MAP.get(raw_key)
        if not label and raw_key:
            label = raw_key.replace("_", " ").title()
        if label and label not in seen:
            seen.add(label)
            labels.append(label)
    return ", ".join(labels) if labels else None


def _resolve_payment_date(
    txns: list[PaymentTransaction], order: Order | None = None
) -> str | None:
    for txn in txns:
        dt = getattr(txn, "paid_at", None) or getattr(txn, "created_at", None)
        if dt:
            return dt.isoformat()
    if order and getattr(order, "created_at", None):
        return order.created_at.isoformat()
    return None


def _pick_session_count(entitlements: list[PackageEntitlementDefinition]) -> str | None:
    if not entitlements:
        return None
    ordered = sorted(
        entitlements,
        key=lambda e: (
            _ENTITLEMENT_PRIORITY.index(e.entitlement_type)
            if e.entitlement_type in _ENTITLEMENT_PRIORITY
            else len(_ENTITLEMENT_PRIORITY)
        ),
    )
    for ent in ordered:
        if ent.is_unlimited or ent.allocated_units is None:
            continue
        if ent.allocated_units > Decimal(0):
            return _format_plain_amount(ent.allocated_units)
    return None


def _is_paid_non_trial_membership(
    mem: Membership,
    orders_by_id: dict[Any, Order],
    txns_by_order: dict[Any, list[PaymentTransaction]],
) -> bool:
    pv = getattr(mem, "package_version", None)
    if pv and (
        getattr(pv, "is_trial", False)
        or getattr(pv, "is_trial_package", False)
        or getattr(pv, "only_for_trial", False)
    ):
        return False
    pkg_name = (getattr(getattr(mem, "package", None), "name", None) or "").lower()
    if "trial" in pkg_name:
        return False

    order_id = mem.source_order_id
    if not order_id:
        return False
    txns = txns_by_order.get(order_id, [])
    if any(t.amount and t.amount > Decimal("0.00") for t in txns):
        return True
    ord_obj = orders_by_id.get(order_id)
    return bool(
        ord_obj and ord_obj.status == "PAID" and ord_obj.total_amount > Decimal("0.00")
    )


def build_trial_enrichment_map(
    trials: Iterable[TrialBooking], db_alias: str
) -> dict[str, dict[str, Any]]:
    """Batch-build enrichment payloads keyed by str(trial.id)."""
    trial_list = list(trials)
    if not trial_list:
        return {}

    lead_ids = {t.lead_id for t in trial_list if t.lead_id}
    conv_by_lead: dict[Any, LeadConversion] = {}
    if lead_ids:
        for conv in (
            LeadConversion.objects.using(db_alias)
            .filter(lead_id__in=lead_ids)
            .order_by("-converted_at", "-created_at")
        ):
            if conv.lead_id not in conv_by_lead:
                conv_by_lead[conv.lead_id] = conv

    uprof_ids = set()
    for t in trial_list:
        if t.user_profile_id:
            uprof_ids.add(t.user_profile_id)
        elif t.lead and getattr(t.lead, "converted_user_profile_id", None):
            uprof_ids.add(t.lead.converted_user_profile_id)

    membership_ids = {c.membership_id for c in conv_by_lead.values() if c.membership_id}
    memberships_by_id: dict[Any, Membership] = {}
    memberships_by_uprof: dict[Any, list[Membership]] = {}

    if membership_ids or uprof_ids:
        from django.db.models import Q

        mem_q = Q()
        if membership_ids:
            mem_q |= Q(id__in=membership_ids)
        if uprof_ids:
            mem_q |= Q(user_profile_id__in=uprof_ids)
        for mem in (
            Membership.objects.using(db_alias)
            .filter(mem_q)
            .select_related("package", "package_version")
            .order_by("-created_at")
        ):
            memberships_by_id[mem.id] = mem
            if mem.user_profile_id:
                memberships_by_uprof.setdefault(mem.user_profile_id, []).append(mem)

    order_ids = set()
    pv_ids = set()
    for conv in conv_by_lead.values():
        if conv.order_id:
            order_ids.add(conv.order_id)
        if conv.package_version_id:
            pv_ids.add(conv.package_version_id)
    for mem in memberships_by_id.values():
        if mem.source_order_id:
            order_ids.add(mem.source_order_id)
        if mem.package_version_id:
            pv_ids.add(mem.package_version_id)

    orders_by_id: dict[Any, Order] = {}
    order_items_by_order: dict[Any, OrderItem] = {}
    txns_by_order: dict[Any, list[PaymentTransaction]] = {}

    if order_ids:
        for ord_obj in Order.objects.using(db_alias).filter(id__in=order_ids):
            orders_by_id[ord_obj.id] = ord_obj

        for item in (
            OrderItem.objects.using(db_alias)
            .filter(order_id__in=order_ids, item_type="PACKAGE")
            .select_related("package", "package_version")
        ):
            if item.order_id not in order_items_by_order:
                order_items_by_order[item.order_id] = item
            if item.package_version_id:
                pv_ids.add(item.package_version_id)

        for txn in (
            PaymentTransaction.objects.using(db_alias)
            .filter(order_id__in=order_ids, status="SUCCESS")
            .order_by("-paid_at", "-created_at")
        ):
            txns_by_order.setdefault(txn.order_id, []).append(txn)

    pv_by_id: dict[Any, PackageVersion] = {}
    entitlements_by_pv: dict[Any, list[PackageEntitlementDefinition]] = {}
    if pv_ids:
        for pv in (
            PackageVersion.objects.using(db_alias)
            .filter(id__in=pv_ids)
            .select_related("package", "package__program")
        ):
            pv_by_id[pv.id] = pv

        for ent in PackageEntitlementDefinition.objects.using(db_alias).filter(
            package_version_id__in=pv_ids,
            status="ACTIVE",
        ):
            entitlements_by_pv.setdefault(ent.package_version_id, []).append(ent)

    result: dict[str, dict[str, Any]] = {}
    for trial in trial_list:
        conv = conv_by_lead.get(trial.lead_id)
        uprof_id = trial.user_profile_id or (
            getattr(trial.lead, "converted_user_profile_id", None)
            if trial.lead
            else None
        )

        # Fallback: when LeadConversion is absent (e.g. migrated/existing member),
        # resolve latest paid non-trial Membership on the member's UserProfile.
        fallback_mem: Membership | None = None
        if not conv and uprof_id:
            for cand_mem in memberships_by_uprof.get(uprof_id, []):
                if _is_paid_non_trial_membership(cand_mem, orders_by_id, txns_by_order):
                    fallback_mem = cand_mem
                    break

        is_converted = bool(conv) or bool(fallback_mem)
        trial_status = (getattr(trial, "status", None) or "").upper()
        if is_converted:
            conversion_status: str | None = "CONVERTED"
        elif trial_status in ("BOOKED", "CONFIRMED", "RESCHEDULED"):
            conversion_status = None
        else:
            conversion_status = "DROPPED"

        pkg_name: str | None = None
        sessions_str: str | None = None
        amount_str: str | None = None
        package_display: str | None = None
        payment_mode: str | None = None
        payment_date: str | None = None

        if conversion_status == "CONVERTED":
            mem = (
                memberships_by_id.get(conv.membership_id)
                if (conv and conv.membership_id)
                else fallback_mem
            )
            resolved_order_id = (conv.order_id if conv else None) or (
                mem.source_order_id if mem else None
            )
            order_item = (
                order_items_by_order.get(resolved_order_id)
                if resolved_order_id
                else None
            )
            resolved_pv_id = (
                (conv.package_version_id if conv else None)
                or (mem.package_version_id if mem else None)
                or (order_item.package_version_id if order_item else None)
            )

            pv = pv_by_id.get(resolved_pv_id) if resolved_pv_id else None
            if pv and pv.package:
                pkg_name = pv.package.name or pv.name_snapshot
            elif pv:
                pkg_name = pv.name_snapshot
            elif mem and mem.package:
                pkg_name = mem.package.name
            elif order_item:
                pkg_name = (
                    order_item.package.name
                    if order_item.package
                    else order_item.item_name_snapshot
                )

            if resolved_pv_id:
                sessions_str = _pick_session_count(
                    entitlements_by_pv.get(resolved_pv_id, [])
                )

            txns = txns_by_order.get(resolved_order_id, []) if resolved_order_id else []
            ord_obj = orders_by_id.get(resolved_order_id) if resolved_order_id else None
            if txns:
                total_paid = sum((t.amount for t in txns), Decimal("0.00"))
                amount_str = _format_plain_amount(total_paid)
                payment_mode = _format_payment_mode(txns)
                payment_date = _resolve_payment_date(txns, ord_obj)
            elif ord_obj and ord_obj.status == "PAID":
                amount_str = _format_plain_amount(ord_obj.total_amount)
                payment_date = _resolve_payment_date([], ord_obj)

            if pkg_name:
                full_pkg_label = pkg_name.strip()
                if sessions_str and not re.search(
                    rf"\b{re.escape(sessions_str)}\b", full_pkg_label
                ):
                    full_pkg_label = f"{full_pkg_label} {sessions_str}"
                package_display = (
                    f"{full_pkg_label} - {amount_str}" if amount_str else full_pkg_label
                )

        result[str(trial.id)] = {
            "booking_through": resolve_trial_booking_through(trial),
            "attendance_status": resolve_trial_attendance_status(trial),
            "conversion_status": conversion_status,
            "converted_package_name": pkg_name,
            "converted_sessions": sessions_str,
            "converted_amount_paid": amount_str,
            "converted_package_display": package_display,
            "payment_mode": payment_mode,
            "payment_date": payment_date,
        }

    return result
