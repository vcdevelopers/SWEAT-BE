"""
apps/tenant_core/services_memberships.py — Business Services for Layer 2 Module I: Memberships & Entitlements

Implements:
1. Atomic Membership Activation from Order/Purchase.
2. Immutable Contract Snapshot and Initial Entitlement Allocation.
3. Append-only Entitlement Ledger (Consumption & Reversals with balance_after).
4. Membership Freeze Management with automated end-date extension.
5. Membership Change Quoting & Execution (Upgrades, Downgrades, Cancellations).
6. Full Audit Trail (Status History, Branch History, Package History, BusinessAuditEvent, DomainOutboxEvent).
"""

import uuid
import logging
from decimal import Decimal
from datetime import date, datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from .models_memberships import (
    Membership,
    MembershipContractSnapshot,
    MembershipEntitlement,
    MembershipEntitlementLedger,
    MembershipBranchHistory,
    MembershipStatusHistory,
    MembershipFreeze,
    MembershipRenewalPolicy,
    MembershipChangePolicy,
    MembershipChangePolicyRule,
    MembershipChangeRequest,
    MembershipPackageHistory,
    MembershipExtension,
    MembershipPolicyConfig,
)
from .models_org import Branch
from .models_users import TenantUser
from .models_workforce import UserProfile
from .models_catalog import Package, PackageVersion, PackagePrice, PackageEntitlementDefinition
from .models_commerce import Order, OrderItem
from .services_reliability import record_business_audit, enqueue_outbox_event
from .context import get_current_tenant_db_alias

logger = logging.getLogger(__name__)


class MembershipLifecycleService:
    """
    Core business logic engine managing the complete lifecycle of memberships and entitlements.
    """

    @staticmethod
    def _reject_trial_package_upgrade(target_package_version: Optional[PackageVersion]) -> None:
        if target_package_version and (
            target_package_version.is_trial
            or target_package_version.is_trial_package
            or target_package_version.only_for_trial
        ):
            raise ValidationError(
                "Trial packages cannot replace an existing membership. Book a trial separately."
            )

    @classmethod
    def activate_membership_from_order(
        cls,
        order: Order,
        order_item: OrderItem,
        start_date: Optional[date] = None,
        db_alias: Optional[str] = None,
        created_by_user: Optional[TenantUser] = None,
    ) -> Membership:
        """
        Activates a new membership, creates immutable contract snapshot, and initializes entitlements.

        Entitlements are always created at their FULL package allocation, even when the order is only
        partially paid — the profile shows the complete package. While the source order is not fully
        paid, the booking cap increases by PARTIAL_PAYMENT_ENTITLEMENT_CAP (standard packs) or
        PARTIAL_PAYMENT_CREDIT_CAP (credit/Elite packs) for each successful payment; it lifts
        automatically once the order status becomes PAID.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            # Lock order to serialize concurrent activation attempts
            order = Order.objects.using(alias).select_for_update().get(id=order.id)

            # Idempotency: duplicate activation cannot create multiple active contracts
            existing = Membership.objects.using(alias).filter(
                source_order_item=order_item,
                status='ACTIVE'
            ).first()
            if existing:
                return existing

            if not order.user_profile:
                raise ValidationError("Order must have a member UserProfile to activate a membership.")

            if not order_item.package or not order_item.package_version:
                raise ValidationError("OrderItem must be a PACKAGE with package_version.")

            package = order_item.package
            package_version = order_item.package_version
            package_price = order_item.package_price

            # Calculate start and end dates
            start = start_date or timezone.now().date()
            duration_value = package_version.duration_value or 1
            duration_unit = package_version.duration_unit or 'MONTH'
            dur_unit_norm = str(duration_unit).upper().rstrip('S')

            if dur_unit_norm == 'DAY':
                end = start + timedelta(days=duration_value)
            elif dur_unit_norm == 'WEEK':
                end = start + timedelta(weeks=duration_value)
            elif dur_unit_norm == 'MONTH':
                end = start + timedelta(days=duration_value * 30)
            elif dur_unit_norm == 'YEAR':
                end = start + timedelta(days=duration_value * 365)
            else:
                end = start + timedelta(days=30)

            membership_number = f"MEM-{uuid.uuid4().hex[:8].upper()}"

            # Resolve applicable active PAR-Q form for the program or organization
            from .models_crm import IntakeForm
            org = order.branch.organization if order.branch else (order.user_profile.preferred_branch.organization if order.user_profile and order.user_profile.preferred_branch else None)
            parq_form = None
            if org:
                if package and package.program:
                    parq_form = (
                        IntakeForm.objects.using(alias)
                        .filter(organization=org, status='ACTIVE', form_type__in=['PAR_Q', 'PARQ'], assigned_programs=package.program)
                        .order_by('-version_number')
                        .first()
                    )
                if not parq_form:
                    parq_form = (
                        IntakeForm.objects.using(alias)
                        .filter(organization=org, status='ACTIVE', form_type__in=['PAR_Q', 'PARQ'], is_default_for_all_programs=True)
                        .order_by('-version_number')
                        .first()
                    )

            membership = Membership.objects.using(alias).create(
                user_profile=order.user_profile,
                program=package.program,
                package=package,
                package_version=package_version,
                package_price=package_price,
                source_order=order,
                source_order_item=order_item,
                purchase_branch=order.branch,
                home_branch=order.branch,
                membership_number=membership_number,
                start_date=start,
                end_date=end,
                status='ACTIVE',
                parq_status='PENDING',
                parq_form=parq_form,
                parq_submission=None,
                parq_completed_at=None,
                activated_at=timezone.now(),
            )

            # Member often fills the PAR-Q in the app just before paying: link that recent submission
            try:
                link_recent_parq_submission(membership, alias)
            except Exception:
                logger.exception('PAR-Q auto-link failed for membership %s', membership.id)

            # Snapshot entitlements definition
            entitlements_def_qs = PackageEntitlementDefinition.objects.using(alias).filter(
                package_version=package_version
            )
            entitlements_data = []
            for ed in entitlements_def_qs:
                entitlements_data.append({
                    'id': str(ed.id),
                    'entitlement_type': ed.entitlement_type,
                    'reference_type': ed.reference_type,
                    'reference_id': str(ed.reference_id) if ed.reference_id else None,
                    'allocated_units': str(ed.allocated_units) if ed.allocated_units else None,
                    'is_unlimited': ed.is_unlimited,
                })

            # Resolve accepted terms document versions for order/member
            from .models_catalog import TermsAcceptance
            terms_acc_ids = list(TermsAcceptance.objects.using(alias).filter(order_id=order.id).values_list('terms_document_version_id', flat=True))
            if not terms_acc_ids and order.user_profile:
                terms_acc_ids = list(TermsAcceptance.objects.using(alias).filter(user_profile=order.user_profile).order_by('-accepted_at').values_list('terms_document_version_id', flat=True)[:1])

            import copy
            ver_perks = getattr(package_version, 'perks_config', None) if package_version else None
            # Create Immutable Contract Snapshot
            contract_snapshot = MembershipContractSnapshot.objects.using(alias).create(
                terms_document_version_ids=[str(t_id) for t_id in terms_acc_ids],
                membership=membership,
                package=package,
                package_version=package_version,
                package_price=package_price,
                package_name_snapshot=order_item.item_name_snapshot or package.name,
                purchase_price=order_item.unit_price_snapshot,
                discount_amount=order_item.discount_amount,
                tax_amount=order_item.tax_amount,
                final_amount=order_item.total_amount,
                currency=order.currency,
                duration_value=duration_value,
                duration_unit=duration_unit,
                start_date=start,
                end_date=end,
                entitlements_snapshot=entitlements_data,
                perks_config=copy.deepcopy(ver_perks) if isinstance(ver_perks, dict) else {},
                purchase_branch=order.branch,
                source_order=order,
                source_order_item=order_item,
            )

            # Instantiate Entitlements & Initial Ledger entries
            now_dt = timezone.now()
            end_dt = timezone.make_aware(datetime.combine(end, datetime.max.time()))

            for ed in entitlements_def_qs:
                ent = MembershipEntitlement.objects.using(alias).create(
                    membership=membership,
                    source_definition=ed,
                    entitlement_type=ed.entitlement_type,
                    reference_type=ed.reference_type,
                    reference_id=ed.reference_id,
                    allocated_units=ed.allocated_units,
                    consumed_units=Decimal('0.00'),
                    is_unlimited=ed.is_unlimited,
                    valid_from=now_dt,
                    valid_until=end_dt,
                    status='ACTIVE',
                )

                # Record ledger row
                alloc_units = ed.allocated_units if not ed.is_unlimited else Decimal('999999.00')
                MembershipEntitlementLedger.objects.using(alias).create(
                    membership_entitlement=ent,
                    transaction_type='ALLOCATION',
                    units=alloc_units,
                    reason_code='INITIAL_PURCHASE',
                    reason_text=f"Initial allocation from contract {contract_snapshot.id}",
                    balance_after=alloc_units,
                    created_by_user=created_by_user,
                )

            # Append Branch History
            MembershipBranchHistory.objects.using(alias).create(
                membership=membership,
                to_branch=order.branch,
                change_type='INITIAL',
                reason="Membership purchase at home branch",
                changed_by_user=created_by_user,
            )

            # Append Status History
            MembershipStatusHistory.objects.using(alias).create(
                membership=membership,
                from_status=None,
                to_status='ACTIVE',
                reason_code='PURCHASE_ACTIVATION',
                reason_text=f"Activated via Order {order.order_number}",
                changed_by_user=created_by_user,
            )

            # Append Package History
            MembershipPackageHistory.objects.using(alias).create(
                membership=membership,
                to_package=package,
                to_package_version=package_version,
                change_type='UPGRADE',
                order=order,
                changed_by_user=created_by_user,
                reason="Initial package activation",
            )

            # An existing member bought an extra pack: close their open "existing member" enquiry leads
            try:
                from django.db import transaction as _tx
                from .models_crm import Lead as _Lead, LeadStatusHistory as _LSH
                with _tx.atomic(using=alias):
                    for _l in (_Lead.objects.using(alias)
                               .filter(existing_member_profile_id=membership.user_profile_id)
                               .exclude(current_status__in=('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED'))):
                        _old = _l.current_status
                        _l.current_status = 'CONVERTED'
                        _l.save(using=alias, update_fields=['current_status', 'updated_at'])
                        _LSH.objects.using(alias).create(
                            lead=_l, from_status=_old, to_status='CONVERTED', reason_code='EXTRA_PACK_PURCHASED',
                            reason_text=f"Existing member bought {package.name} (order {order.order_number})",
                            changed_by_user=created_by_user,
                        )
            except Exception:
                import logging as _lg
                _lg.getLogger(__name__).exception('closing existing-member leads failed for membership %s', membership.id)

            # Auditing & Outbox
            record_business_audit(
                organization=order.branch.organization,
                module='membership',
                action_code='MEMBERSHIP_ACTIVATED',
                entity_type='Membership',
                entity_id=membership.id,
                branch=order.branch,
                actor_user=created_by_user,
                metadata={
                    'membership_number': membership.membership_number,
                    'package_id': str(package.id),
                    'order_id': str(order.id),
                },
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=order.branch.organization,
                event_type='membership.activated',
                aggregate_type='Membership',
                aggregate_id=membership.id,
                payload={
                    'membership_id': str(membership.id),
                    'membership_number': membership.membership_number,
                    'user_profile_id': str(order.user_profile_id),
                    'start_date': str(start),
                    'end_date': str(end),
                },
                db_alias=alias,
            )

            # Set member home branch ONLY on first purchase; do NOT auto-transfer an existing member's home branch
            if order.user_profile and order.branch:
                if not order.user_profile.preferred_branch_id:
                    order.user_profile.preferred_branch = order.branch
                    order.user_profile.save(using=alias, update_fields=['preferred_branch', 'updated_at'])
                if getattr(order.user_profile, 'user', None) and not order.user_profile.user.home_branch_id:
                    order.user_profile.user.home_branch = order.branch
                    order.user_profile.user.save(using=alias, update_fields=['home_branch', 'updated_at'])

            return membership

    @classmethod
    def partial_payment_cap(cls, membership: Membership, alias: str, entitlement_type: Optional[str] = None) -> Optional[Decimal]:
        """Per-installment booking cap while the membership's source order is partially paid,
        or None when no cap applies (order fully paid / feature off /
        no source order). The member still SEES the full package allocation; this only limits
        how much can be consumed until the balance is cleared."""
        from django.conf import settings as _s
        if not getattr(_s, 'PARTIAL_PAYMENT_ACCESS_ENABLED', True):
            return None
        order_id = getattr(membership, 'source_order_id', None)
        if not order_id:
            return None
        from .models import Order
        from .models_commerce import PaymentTransaction
        status = (
            Order.objects.using(alias)
            .filter(id=order_id)
            .values_list('status', flat=True)
            .first()
        )
        if status != 'PARTIALLY_PAID':
            return None
        successful_installments = PaymentTransaction.objects.using(alias).filter(
            order_id=order_id,
            status='SUCCESS',
        ).count()
        # Both standard and credit-based packs unlock more per successful installment. Credit-based
        # (Elite) packs spend several credits per class, so they get a separate (higher) per-installment
        # cap. Each successful payment adds another cap's worth; the cap lifts entirely once PAID.
        per_installment = (
            getattr(_s, 'PARTIAL_PAYMENT_CREDIT_CAP', 26)
            if entitlement_type == 'CREDIT_WALLET'
            else getattr(_s, 'PARTIAL_PAYMENT_ENTITLEMENT_CAP', 12)
        )
        return Decimal(str(per_installment)) * Decimal(successful_installments)

    @classmethod
    def _primary_pools(cls, membership: Membership, alias: str) -> Dict[str, Any]:
        """One pool per entitlement type: the pool the member really uses.
        A membership can carry duplicate pools of the same type (e.g. an INACTIVE migration copy);
        INACTIVE/CANCELLED pools are never used, and among the rest ACTIVE wins, then EXPIRED,
        then EXHAUSTED (a pool with units left beats an empty one; oldest first on a tie)."""
        rank = {'ACTIVE': 0, 'EXPIRED': 1, 'EXHAUSTED': 2}
        best: Dict[str, Any] = {}
        for e in MembershipEntitlement.objects.using(alias).filter(
            membership=membership, status__in=list(rank.keys())
        ).order_by('created_at'):
            key = (rank[e.status], 0 if (e.is_unlimited or (e.remaining_units or Decimal('0.00')) > 0) else 1)
            cur = best.get(e.entitlement_type)
            if cur is None or key < cur[0]:
                best[e.entitlement_type] = (key, e)
        return {t: v[1] for t, v in best.items()}

    @classmethod
    def _revive_primary_pools(cls, membership: Membership, end_dt, alias: str) -> None:
        """Extension/reactivation: move every live pool's validity to end_dt and re-open only the
        primary pool of each type, so a membership never ends up with two ACTIVE pools of one type."""
        membership.entitlements.using(alias).filter(status__in=['ACTIVE', 'EXPIRED']).update(valid_until=end_dt)
        primary_ids = [e.id for e in cls._primary_pools(membership, alias).values() if e.status in ('ACTIVE', 'EXPIRED')]
        if primary_ids:
            MembershipEntitlement.objects.using(alias).filter(id__in=primary_ids).update(status='ACTIVE')

    @classmethod
    def _active_session_balance(cls, membership: Membership, alias: str):
        """(has_unlimited, remaining_units) across the membership's ACTIVE entitlements."""
        ents = list(
            MembershipEntitlement.objects.using(alias).filter(
                membership=membership, status='ACTIVE'
            )
        )
        has_unlimited = any(getattr(e, 'is_unlimited', False) for e in ents)
        remaining = sum(
            (e.remaining_units or Decimal('0.00'))
            for e in ents
            if not getattr(e, 'is_unlimited', False)
        )
        return has_unlimited, remaining

    @classmethod
    def _expire_if_depleted(cls, membership: Membership, alias: str, actor: Optional[TenantUser] = None):
        """Flip an ACTIVE membership to EXPIRED once every bookable session is used up,
        so it stops showing as active while calendar days still remain. No-op for
        unlimited memberships or while any session remains."""
        if membership.status != 'ACTIVE':
            return
        has_unlimited, remaining = cls._active_session_balance(membership, alias)
        if has_unlimited or remaining > Decimal('0.00'):
            return
        prev = membership.status
        membership.status = 'EXPIRED'
        membership.save(using=alias, update_fields=['status', 'updated_at'])
        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=prev,
            to_status='EXPIRED',
            reason_code='SESSIONS_EXHAUSTED',
            reason_text='All bookable sessions consumed; membership auto-expired.',
            changed_by_user=actor,
        )

    @classmethod
    def _reactivate_if_restored(cls, membership: Membership, alias: str, actor: Optional[TenantUser] = None):
        """Undo an automatic SESSIONS_EXHAUSTED expiry when sessions come back (booking
        cancelled, or staff re-grant) and the membership is still within its date window."""
        if membership.status != 'EXPIRED':
            return
        last = MembershipStatusHistory.objects.using(alias).filter(
            membership=membership
        ).order_by('-created_at').first()
        if not last or last.to_status != 'EXPIRED' or last.reason_code != 'SESSIONS_EXHAUSTED':
            return
        if membership.end_date and membership.end_date < date.today():
            return
        has_unlimited, remaining = cls._active_session_balance(membership, alias)
        if not has_unlimited and remaining <= Decimal('0.00'):
            return
        membership.status = 'ACTIVE'
        membership.save(using=alias, update_fields=['status', 'updated_at'])
        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status='EXPIRED',
            to_status='ACTIVE',
            reason_code='SESSIONS_RESTORED',
            reason_text='Sessions restored; membership reactivated.',
            changed_by_user=actor,
        )

    @classmethod
    def consume_entitlement(
        cls,
        membership: Membership,
        entitlement_type: str,
        units: Decimal = Decimal('1.00'),
        booking_id: Optional[uuid.UUID] = None,
        reason_text: Optional[str] = None,
        created_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> MembershipEntitlementLedger:
        """
        Consumes units from an active membership entitlement and appends an immutable ledger record.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            if membership.status != 'ACTIVE':
                raise ValidationError(f"Cannot consume sessions: Membership is {membership.status}.")

            if membership.legacy_reference and 'PROVISIONAL_CASH_LIMIT_REACHED' in membership.legacy_reference:
                raise ValidationError(
                    "PAYMENT_APPROVAL_PENDING_LIMIT_REACHED: Cash payment approval is still pending and provisional session limit has been reached.",
                    code="PAYMENT_APPROVAL_PENDING_LIMIT_REACHED"
                )

            ent = MembershipEntitlement.objects.using(alias).select_for_update().filter(
                membership=membership,
                entitlement_type=entitlement_type,
                status='ACTIVE',
            ).order_by('created_at').first()

            if not ent:
                if membership.legacy_reference and 'PROVISIONAL_CASH' in membership.legacy_reference:
                    membership.legacy_reference = "PROVISIONAL_CASH_LIMIT_REACHED:limit=provisional"
                    membership.save(using=alias, update_fields=['legacy_reference', 'updated_at'])
                    raise ValidationError(
                        "PAYMENT_APPROVAL_PENDING_LIMIT_REACHED: Cash payment approval is still pending and provisional session limit has been reached.",
                        code="PAYMENT_APPROVAL_PENDING_LIMIT_REACHED"
                    )
                raise ValidationError(f"No active entitlement of type '{entitlement_type}' found on this membership.")

            # Partial-payment booking cap: the member SEES the full package allocation, but while
            # the source order is only partially paid they may consume at most
            # PARTIAL_PAYMENT_ENTITLEMENT_CAP units per successful payment from this pool. The cap
            # lifts automatically once the order status becomes PAID (allocation is never reduced).
            _pp_cap = cls.partial_payment_cap(membership, alias, entitlement_type=entitlement_type)
            if _pp_cap is not None and (ent.consumed_units + units) > _pp_cap:
                raise ValidationError(
                    f"Partial payment pending: you can use up to {int(_pp_cap)} from this package until the balance is paid. Please pay the remaining amount to unlock the rest.",
                    code="PARTIAL_PAYMENT_CAP_REACHED",
                )

            if not ent.is_unlimited:
                remaining = ent.remaining_units
                if remaining is not None and remaining < units:
                    if membership.legacy_reference and 'PROVISIONAL_CASH' in membership.legacy_reference:
                        membership.legacy_reference = f"PROVISIONAL_CASH_LIMIT_REACHED:limit={ent.allocated_units}"
                        membership.save(using=alias, update_fields=['legacy_reference', 'updated_at'])
                        raise ValidationError(
                            "PAYMENT_APPROVAL_PENDING_LIMIT_REACHED: Cash payment approval is still pending and provisional session limit has been reached.",
                            code="PAYMENT_APPROVAL_PENDING_LIMIT_REACHED"
                        )
                    raise ValidationError(f"Insufficient entitlement units. Required: {units}, Remaining: {remaining}.")

                ent.consumed_units += units
                if ent.allocated_units and ent.consumed_units >= ent.allocated_units:
                    ent.status = 'EXHAUSTED'
                    if membership.legacy_reference and 'PROVISIONAL_CASH' in membership.legacy_reference:
                        membership.legacy_reference = f"PROVISIONAL_CASH_LIMIT_REACHED:limit={ent.allocated_units}"
                        membership.save(using=alias, update_fields=['legacy_reference', 'updated_at'])
                ent.save(using=alias, update_fields=['consumed_units', 'status', 'updated_at'])
                balance_after = ent.remaining_units
            else:
                ent.consumed_units += units
                ent.save(using=alias, update_fields=['consumed_units', 'updated_at'])
                balance_after = Decimal('999999.00')

            ledger = MembershipEntitlementLedger.objects.using(alias).create(
                membership_entitlement=ent,
                transaction_type='CONSUMPTION',
                units=-units,
                booking_id=booking_id,
                reason_code='BOOKING_CONSUMPTION',
                reason_text=reason_text or f"Consumed {units} unit(s) for booking {booking_id}",
                balance_after=balance_after,
                created_by_user=created_by_user,
            )

            cls._expire_if_depleted(membership, alias, actor=created_by_user)

            return ledger

    @classmethod
    def reverse_entitlement(
        cls,
        membership: Membership,
        entitlement_type: str,
        units: Decimal = Decimal('1.00'),
        booking_id: Optional[uuid.UUID] = None,
        reason_text: Optional[str] = None,
        created_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        reason_code: str = 'CANCELLATION_REVERSAL',
    ) -> MembershipEntitlementLedger:
        """
        Reverses consumed units back to an entitlement upon booking cancellation and writes an immutable ledger entry.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            candidates = MembershipEntitlement.objects.using(alias).select_for_update().filter(
                membership=membership,
                entitlement_type=entitlement_type,
            )
            ent = None
            # Refund to the exact pool this booking was deducted from. A membership can carry
            # duplicate pools of the same type (e.g. an INACTIVE migration copy); picking "any"
            # pool sent refunds to the inactive one, so the member never got the session back.
            if booking_id:
                consumed_ent_id = MembershipEntitlementLedger.objects.using(alias).filter(
                    booking_id=booking_id,
                    transaction_type='CONSUMPTION',
                    membership_entitlement__membership=membership,
                    membership_entitlement__entitlement_type=entitlement_type,
                ).order_by('-created_at').values_list('membership_entitlement_id', flat=True).first()
                if consumed_ent_id:
                    ent = candidates.filter(id=consumed_ent_id).first()
            if not ent:
                ent = (
                    candidates.filter(status='ACTIVE').order_by('created_at').first()
                    or candidates.filter(status='EXHAUSTED').order_by('created_at').first()
                    or candidates.order_by('created_at').first()
                )

            if not ent:
                raise ValidationError(f"Entitlement '{entitlement_type}' not found on this membership.")

            if not ent.is_unlimited:
                ent.consumed_units = max(Decimal('0.00'), ent.consumed_units - units)
                if ent.status == 'EXHAUSTED':
                    ent.status = 'ACTIVE'
                ent.save(using=alias, update_fields=['consumed_units', 'status', 'updated_at'])
                balance_after = ent.remaining_units
            else:
                ent.consumed_units = max(Decimal('0.00'), ent.consumed_units - units)
                ent.save(using=alias, update_fields=['consumed_units', 'updated_at'])
                balance_after = Decimal('999999.00')

            ledger = MembershipEntitlementLedger.objects.using(alias).create(
                membership_entitlement=ent,
                transaction_type='REVERSAL',
                units=units,
                booking_id=booking_id,
                reason_code=reason_code,
                reason_text=reason_text or f"Reversed {units} unit(s) for booking {booking_id}",
                balance_after=balance_after,
                created_by_user=created_by_user,
            )

            cls._reactivate_if_restored(membership, alias, actor=created_by_user)

            return ledger

    # Alias restore_entitlement to reverse_entitlement
    restore_entitlement = reverse_entitlement

    @classmethod
    def get_policy_config(
        cls,
        organization=None,
        db_alias: Optional[str] = None,
    ) -> MembershipPolicyConfig:
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        from .models_org import Organization
        org = organization
        if not org:
            org = Organization.objects.using(alias).filter(status='ACTIVE').order_by('-created_at').first()
        if not org:
            org = Organization.objects.using(alias).first()

        config, _ = MembershipPolicyConfig.objects.using(alias).get_or_create(
            organization=org,
            defaults={
                'extension_per_day_fee': Decimal('50.00'),
                'extension_activation_fee': Decimal('0.00'),
                'extension_min_days': 1,
                'extension_max_days': 90,
                'extension_requires_remaining_sessions': True,
                'charges_tax_inclusive': True,
                'reactivation_fee': Decimal('999.00'),
                'reactivation_period_days': 90,
                'reactivation_window_days': 365,
                'expiry_reminder_enabled': True,
                'expiry_reminder_days_before': '7,3,1',
                'expiry_reminder_wa_template': '',
                'freeze_per_day_fee': Decimal('50.00'),
                'freeze_min_days': 3,
                'freeze_max_days': 60,
                'freeze_max_count_per_cycle': 3,
                'passport_enabled': True,
                'passport_per_session_fee': Decimal('99.00'),
                'upgrade_allowed_window_days': 15,
            }
        )
        return config

    @staticmethod
    def split_charge_tax(amount, tax_pct, inclusive: bool):
        """
        Resolve a charge into (base_fee, tax_amount, total_fee) Decimals, 2dp.

        inclusive=True:  `amount` is the tax-INCLUSIVE total the member pays; GST is
                         backed out as a component (total unchanged).
        inclusive=False: `amount` is the pre-tax base; GST is added on top.
        """
        from decimal import Decimal, ROUND_HALF_UP
        q = Decimal('0.01')
        amt = Decimal(str(amount or '0'))
        pct = Decimal(str(tax_pct or '0'))
        if inclusive:
            total = amt.quantize(q, rounding=ROUND_HALF_UP)
            base = (total / (Decimal('1') + pct / Decimal('100'))).quantize(q, rounding=ROUND_HALF_UP)
            tax = (total - base).quantize(q, rounding=ROUND_HALF_UP)
        else:
            base = amt.quantize(q, rounding=ROUND_HALF_UP)
            tax = (base * pct / Decimal('100')).quantize(q, rounding=ROUND_HALF_UP)
            total = (base + tax).quantize(q, rounding=ROUND_HALF_UP)
        return base, tax, total

    @classmethod
    def send_expiry_reminders(cls, organization=None, db_alias=None) -> Dict[str, Any]:
        """
        Universal Package Expiry policy — pre-expiry reminders.
        For each configured lead day (e.g. 7, 3, 1), find ACTIVE memberships expiring exactly
        that many days from today and nudge the member: always an in-app notification, plus a
        best-effort WhatsApp message (needs an approved template + outbound comms enabled).
        Idempotent per membership + day bucket, so re-runs never double-send.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        from .models_org import Organization
        from .models_govern import InAppNotification
        orgs = [organization] if organization else list(
            Organization.objects.using(alias).filter(status='ACTIVE')
        )
        today = timezone.now().date()
        notifications_created = 0
        whatsapp_sent = 0

        for org in orgs:
            if not org:
                continue
            config = cls.get_policy_config(org, db_alias=alias)
            if not getattr(config, 'expiry_reminder_enabled', True):
                continue
            try:
                day_buckets = sorted({
                    int(x.strip()) for x in str(config.expiry_reminder_days_before or '7,3,1').split(',')
                    if x.strip() and int(x.strip()) >= 0
                }, reverse=True)
            except Exception:
                day_buckets = [7, 3, 1]

            wa_template = (getattr(config, 'expiry_reminder_wa_template', '') or '').strip()
            wa_enabled = False
            try:
                from .models_govern import WhatsAppAutomationPolicy
                wa_policy = WhatsAppAutomationPolicy.objects.using(alias).filter(organization=org).first()
                wa_enabled = bool(wa_policy and wa_policy.whatsapp_enabled and wa_template)
            except Exception:
                wa_enabled = False

            for d in day_buckets:
                target = today + timedelta(days=d)
                mships = Membership.objects.using(alias).filter(
                    status='ACTIVE', end_date=target, home_branch__organization=org,
                ).select_related('user_profile', 'user_profile__user', 'package')
                for m in mships:
                    user = getattr(m.user_profile, 'user', None)
                    if not user:
                        continue
                    idem = f"EXPIRY_REMINDER:{m.id}:D{d}"
                    if InAppNotification.objects.using(alias).filter(idempotency_key=idem).exists():
                        continue
                    pkg = m.package.name if m.package else 'Your package'
                    day_label = f"{d} day" if d == 1 else f"{d} days"
                    if d == 0:
                        title = "Your pack expires today"
                    else:
                        title = f"Your pack expires in {day_label}"
                    message = (
                        f"{pkg} expires on {m.end_date.strftime('%d %b %Y')}. "
                        f"Extend it at ₹{config.extension_per_day_fee}/day (inclusive of taxes) "
                        f"to keep using your remaining sessions."
                    )
                    try:
                        InAppNotification.objects.using(alias).create(
                            organization=org,
                            user=user,
                            notification_type='MEMBERSHIP_EXPIRY_REMINDER',
                            title=title,
                            message=message,
                            deep_link=f"/memberships?membership={m.id}",
                            data={'membership_id': str(m.id), 'days_left': d, 'end_date': m.end_date.isoformat()},
                            idempotency_key=idem,
                        )
                        notifications_created += 1
                    except Exception as notif_err:
                        logger.warning("Expiry reminder in-app notif failed for membership %s: %s", m.id, notif_err)
                        continue

                    if wa_enabled:
                        recipient = (getattr(user, 'phone', None) or getattr(m.user_profile, 'phone', None) or '').strip()
                        if recipient:
                            try:
                                from .communication.service import CommunicationService
                                name = (getattr(user, 'first_name', None) or getattr(m.user_profile, 'first_name_snapshot', None) or 'there')
                                CommunicationService.send_communication(
                                    organization=org,
                                    channel='WHATSAPP',
                                    recipient=recipient,
                                    template_reference=wa_template,
                                    subject='Membership expiring soon',
                                    body=message,
                                    context_data=[name, str(d), pkg],
                                    purpose='TRANSACTIONAL',
                                    idempotency_key=f"{idem}:WA",
                                    trigger_type='MEMBERSHIP_EXPIRY_REMINDER',
                                )
                                whatsapp_sent += 1
                            except Exception as wa_err:
                                logger.debug("Expiry reminder WhatsApp skipped for membership %s: %s", m.id, wa_err)

        return {'notifications_created': notifications_created, 'whatsapp_sent': whatsapp_sent}

    @classmethod
    def check_remaining_sessions(
        cls,
        membership: Membership,
        db_alias: Optional[str] = None,
    ) -> Tuple[bool, Decimal]:
        """
        Calculates remaining session units across active entitlements.
        Returns (has_remaining: bool, remaining_sessions: Decimal).
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        # Count each pool type once (duplicate/INACTIVE copies ignored). Passport pools are a
        # cross-branch sub-limit of the home pool (a passport booking deducts both), so they are
        # not added on top when a home/class pool exists.
        pools = cls._primary_pools(membership, alias)
        cross_types = {'CROSS_BRANCH', 'CROSS_BRANCH_SESSION'}
        if any(t not in cross_types for t in pools):
            pools = {t: e for t, e in pools.items() if t not in cross_types}
        ents = list(pools.values())
        if not ents:
            return False, Decimal('0.00')
        total = Decimal('0.00')
        has_unlimited = False
        for e in ents:
            if getattr(e, 'is_unlimited', False):
                has_unlimited = True
                break
            rem = e.remaining_units
            if rem and rem > Decimal('0.00'):
                total += rem
        if has_unlimited:
            return True, Decimal('999999')
        return (total > Decimal('0.00')), total

    @classmethod
    def calculate_freeze(
        cls,
        membership: Membership,
        freeze_from: date,
        freeze_until: date,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Quotes and validates a prospective membership freeze window against tenant policy.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        config = cls.get_policy_config(membership.organization, db_alias=alias)

        if freeze_until < freeze_from:
            return {
                'membership_id': str(membership.id),
                'can_freeze': False,
                'error': "Freeze end date must be on or after freeze start date.",
            }

        freeze_days = (freeze_until - freeze_from).days + 1

        if freeze_days < config.freeze_min_days:
            return {
                'membership_id': str(membership.id),
                'can_freeze': False,
                'error': f"Minimum freeze duration is {config.freeze_min_days} day(s). Selected: {freeze_days} day(s).",
            }

        if freeze_days > config.freeze_max_days:
            return {
                'membership_id': str(membership.id),
                'can_freeze': False,
                'error': f"Maximum freeze duration is {config.freeze_max_days} day(s). Selected: {freeze_days} day(s).",
            }

        past_freezes_count = MembershipFreeze.objects.using(alias).filter(
            membership=membership,
            status__in=['ACTIVE', 'COMPLETED', 'SCHEDULED']
        ).count()
        if past_freezes_count >= config.freeze_max_count_per_cycle:
            return {
                'membership_id': str(membership.id),
                'can_freeze': False,
                'error': f"Maximum allowed freezes ({config.freeze_max_count_per_cycle}) reached for this package.",
            }

        fee_per_day = config.freeze_per_day_fee
        total_fee = fee_per_day * Decimal(freeze_days)
        new_end_date = membership.end_date + timedelta(days=freeze_days)

        return {
            'membership_id': str(membership.id),
            'membership_number': membership.membership_number,
            'current_end_date': membership.end_date.isoformat(),
            'freeze_from': freeze_from.isoformat(),
            'freeze_until': freeze_until.isoformat(),
            'freeze_days': freeze_days,
            'fee_per_day': str(fee_per_day),
            'total_fee': str(total_fee),
            'new_end_date': new_end_date.isoformat(),
            'can_freeze': True,
            'error': None,
        }

    @classmethod
    def auto_sync_freeze_status(
        cls,
        membership: Membership,
        db_alias: Optional[str] = None,
    ) -> Membership:
        """
        Auto-reconciles freeze status:
        - If today > freeze_until for any ACTIVE freeze, marks it COMPLETED.
        - If today >= freeze_from and <= freeze_until for a SCHEDULED freeze, marks it ACTIVE and membership FROZEN.
        - If membership is FROZEN but has no active freezes today, restores status to ACTIVE.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        today = timezone.now().date()

        # Mark past active freezes as COMPLETED
        past_freezes = MembershipFreeze.objects.using(alias).filter(
            membership=membership,
            status='ACTIVE',
            freeze_until__lt=today,
        )
        if past_freezes.exists():
            past_freezes.update(status='COMPLETED')

        # Activate scheduled freezes whose start date has arrived
        due_scheduled = MembershipFreeze.objects.using(alias).filter(
            membership=membership,
            status='SCHEDULED',
            freeze_from__lte=today,
            freeze_until__gte=today,
        )
        if due_scheduled.exists():
            due_scheduled.update(status='ACTIVE')
            if membership.status != 'FROZEN':
                old_status = membership.status
                membership.status = 'FROZEN'
                membership.save(using=alias, update_fields=['status', 'updated_at'])
                MembershipStatusHistory.objects.using(alias).create(
                    membership=membership,
                    from_status=old_status,
                    to_status='FROZEN',
                    reason_code='FREEZE_AUTO_ACTIVATED',
                    reason_text=f"Scheduled freeze became active on {today}.",
                )
            return membership

        # If membership is FROZEN but no freeze is active today, restore ACTIVE status
        if membership.status == 'FROZEN':
            active_freeze_today = MembershipFreeze.objects.using(alias).filter(
                membership=membership,
                status='ACTIVE',
                freeze_from__lte=today,
                freeze_until__gte=today,
            ).exists()
            if not active_freeze_today:
                old_status = membership.status
                membership.status = 'ACTIVE'
                membership.save(using=alias, update_fields=['status', 'updated_at'])
                # Heal a profile left stuck on the invalid 'FROZEN' member_status by an older freeze.
                up = membership.user_profile
                if up is not None and up.member_status not in ('ACTIVE', 'INACTIVE'):
                    up.member_status = 'ACTIVE'
                    up.save(using=alias, update_fields=['member_status', 'updated_at'])
                MembershipStatusHistory.objects.using(alias).create(
                    membership=membership,
                    from_status=old_status,
                    to_status='ACTIVE',
                    reason_code='FREEZE_AUTO_RESUMED',
                    reason_text=f"Freeze window concluded on {today}. Booking and attendance access automatically resumed.",
                )

        return membership

    @classmethod
    @transaction.atomic
    def apply_freeze(
        cls,
        membership: Membership,
        freeze_from: date,
        freeze_until: date,
        reason_text: Optional[str] = None,
        approved_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> MembershipFreeze:
        """
        Applies a membership freeze, calculates freeze fee, extends membership end date,
        and enforces strict class booking lockout during the freeze window.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        calc = cls.calculate_freeze(membership, freeze_from, freeze_until, db_alias=alias)
        if not calc.get('can_freeze'):
            raise ValidationError(calc.get('error') or "Cannot freeze membership.")

        freeze_days = calc['freeze_days']
        fee_per_day = Decimal(calc['fee_per_day'])
        total_fee = Decimal(calc['total_fee'])
        new_end = date.fromisoformat(calc['new_end_date'])

        # Extend membership end_date
        old_end = membership.end_date
        membership.end_date = new_end

        today = timezone.now().date()
        is_active_now = freeze_from <= today <= freeze_until

        old_status = membership.status
        if is_active_now:
            membership.status = 'FROZEN'

        membership.save(using=alias, update_fields=['end_date', 'status', 'updated_at'])

        # Extend active and expired entitlements valid_until by freeze_days
        end_dt = timezone.make_aware(datetime.combine(new_end, datetime.max.time()))
        membership.entitlements.using(alias).filter(status__in=['ACTIVE', 'EXPIRED']).update(
            valid_until=end_dt
        )

        freeze = MembershipFreeze.objects.using(alias).create(
            membership=membership,
            freeze_from=freeze_from,
            freeze_until=freeze_until,
            reason_code='MEMBER_REQUEST',
            reason_text=reason_text,
            extend_membership_days=freeze_days,
            fee_per_day=fee_per_day,
            total_fee=total_fee,
            payment_status='PAID',
            status='ACTIVE' if is_active_now else 'SCHEDULED',
            approved_by_user=approved_by_user,
        )

        if is_active_now and old_status != 'FROZEN':
            MembershipStatusHistory.objects.using(alias).create(
                membership=membership,
                from_status=old_status,
                to_status='FROZEN',
                reason_code='FREEZE_APPLIED',
                reason_text=(
                    f"Frozen from {freeze_from} to {freeze_until}. "
                    f"Extended end date by {freeze_days} days from {old_end} to {new_end}. "
                    f"Freeze fee: ₹{total_fee} (₹{fee_per_day}/day x {freeze_days} days)."
                ),
                changed_by_user=approved_by_user,
            )

        # Handle existing bookings falling within the freeze window
        if membership.user_profile:
            try:
                from .models_bookings import Booking
                from .services_bookings import BookingAttendanceService
                freeze_bookings = Booking.objects.using(alias).filter(
                    user_profile=membership.user_profile,
                    occurrence__start_at__date__gte=freeze_from,
                    occurrence__start_at__date__lte=freeze_until,
                    status__in=['CONFIRMED', 'RESERVED', 'WAITLISTED']
                )
                mem_prog_id = membership.program_id or (membership.package.program_id if membership.package else None)
                for bk in freeze_bookings:
                    # Scope cancellation: cancel if explicitly booked under this membership,
                    # or unassigned but matching the frozen program. Do not cancel bookings
                    # belonging to other distinct active contracts of the same member.
                    is_for_this_mem = (bk.membership_id == membership.id)
                    if not is_for_this_mem and not bk.membership_id:
                        bk_prog_id = getattr(getattr(getattr(bk, 'occurrence', None), 'class_template', None), 'program_id', None)
                        if not bk_prog_id or bk_prog_id == mem_prog_id:
                            is_for_this_mem = True

                    if is_for_this_mem:
                        BookingAttendanceService.cancel_booking(
                            booking=bk,
                            cancellation_source='ADMIN',
                            reason_text=f"Membership ({membership.package.name if membership.package else 'Plan'}) frozen from {freeze_from} to {freeze_until}.",
                            actor_user=approved_by_user,
                            db_alias=alias,
                        )
            except Exception as e:
                logger.warning(f"Error cancelling bookings during freeze: {e}")

        # Comprehensive Activity & Audit Log
        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = f"{member_user.first_name} {member_user.last_name}".strip() if member_user else str(membership.user_profile_id)
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.FROZEN',
                action_category='MEMBERSHIP',
                action_verb='FROZEN',
                module='MEMBERS',
                submodule='MEMBERSHIPS',
                entity_type='Membership',
                entity_id=str(membership.id),
                entity_name=f"{pkg_name} ({member_name})",
                actor_user=approved_by_user,
                actor_type='STAFF' if approved_by_user else 'SYSTEM',
                branch=membership.home_branch or membership.branch,
                organization=membership.organization,
                before_state={'status': old_status, 'end_date': str(old_end)},
                after_state={'status': membership.status, 'end_date': str(new_end)},
                field_changes=[
                    {'field_name': 'status', 'field_label': 'Membership Status', 'old_value': old_status, 'new_value': membership.status},
                    {'field_name': 'end_date', 'field_label': 'Expiration Date', 'old_value': str(old_end), 'new_value': str(new_end)},
                    {'field_name': 'freeze_start', 'field_label': 'Freeze Start Date', 'old_value': None, 'new_value': str(freeze_from)},
                    {'field_name': 'freeze_end', 'field_label': 'Freeze End Date', 'old_value': None, 'new_value': str(freeze_until)},
                ],
                reason=reason_text or 'Member requested freeze',
                event_description=f"Membership '{pkg_name}' for member {member_name} frozen from {freeze_from} to {freeze_until}. End date extended by {freeze_days} days to {new_end}.",
                metadata={
                    'freeze_id': str(freeze.id),
                    'freeze_days': freeze_days,
                    'total_fee': float(total_fee),
                    'fee_per_day': float(fee_per_day),
                    'member_email': member_user.email if member_user else '',
                },
                db_alias=alias,
            )
        except Exception as log_err:
            logger.warning(f"Failed to record membership freeze audit: {log_err}")

        return freeze

    @classmethod
    @transaction.atomic
    def quote_and_apply_change(
        cls,
        membership: Membership,
        policy_rule: MembershipChangePolicyRule,
        target_package: Optional[Package] = None,
        target_package_version: Optional[PackageVersion] = None,
        reason: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        coupon_discount: Optional[Decimal] = None,
    ) -> MembershipChangeRequest:
        """
        Evaluates and applies a membership modification (upgrade, downgrade, cancellation).
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        policy = policy_rule.membership_change_policy
        change_type = policy_rule.change_type
        cls._reject_trial_package_upgrade(target_package_version)

        # Calculate remaining days snapshot
        today = timezone.now().date()
        remaining_days = max(0, (membership.end_date - today).days)

        # Calculate remaining sessions snapshot
        primary_ent = membership.entitlements.filter(status='ACTIVE').first()
        remaining_sessions = primary_ent.remaining_units if (primary_ent and not primary_ent.is_unlimited) else Decimal('0.00')

        # Compute financial quote
        contract = getattr(membership, 'contract_snapshot', None)
        orig_price = contract.final_amount if contract else Decimal('5000.00')

        # Rough proration calculation
        total_duration = max(1, (contract.end_date - contract.start_date).days if contract else 30)
        daily_rate = orig_price / Decimal(str(total_duration))
        original_remaining_val = (daily_rate * Decimal(str(remaining_days))).quantize(Decimal('0.01'))

        additional_amount = Decimal('0.00')
        penalty_amount = Decimal('0.00')
        refund_amount = Decimal('0.00')

        if change_type == 'UPGRADE' and target_package_version:
            target_price_obj = target_package_version.prices.filter(status='ACTIVE').first()
            target_price = target_price_obj.base_price if target_price_obj else Decimal('8000.00')
            _upg_disc = coupon_discount or Decimal('0.00')
            additional_amount = max(Decimal('0.00'), (target_price - _upg_disc) - original_remaining_val)
        elif change_type == 'CANCELLATION':
            if policy_rule.cancellation_fee_type == 'FIXED' and policy_rule.cancellation_fee_value:
                penalty_amount = policy_rule.cancellation_fee_value
            elif policy_rule.cancellation_fee_type == 'PERCENTAGE' and policy_rule.cancellation_fee_value:
                penalty_amount = (original_remaining_val * (policy_rule.cancellation_fee_value / Decimal('100.00'))).quantize(Decimal('0.01'))

            if policy_rule.refund_mode == 'PRORATED':
                refund_amount = max(Decimal('0.00'), original_remaining_val - penalty_amount)

        final_payable = additional_amount

        req = MembershipChangeRequest.objects.using(alias).create(
            membership=membership,
            membership_change_policy=policy,
            membership_change_policy_rule=policy_rule,
            policy_version_number=policy.version_number,
            change_type=change_type,
            current_package=membership.package,
            current_package_version=membership.package_version,
            target_package=target_package,
            target_package_version=target_package_version,
            effective_mode_applied=policy_rule.effective_mode,
            pricing_mode_applied=policy_rule.pricing_mode,
            remaining_sessions_snapshot=remaining_sessions,
            remaining_days_snapshot=remaining_days,
            original_remaining_value=original_remaining_val,
            penalty_amount=penalty_amount,
            refund_amount=refund_amount,
            additional_amount=additional_amount,
            final_amount_payable=final_payable,
            status='APPLIED',
            requested_by_user=actor_user,
            approved_by_user=actor_user,
            applied_at=timezone.now(),
            reason=reason,
        )

        # Apply membership changes
        if change_type in ['UPGRADE', 'DOWNGRADE'] and target_package and target_package_version:
            from_pkg = membership.package
            from_pkg_v = membership.package_version

            membership.package = target_package
            membership.package_version = target_package_version
            membership.save(using=alias, update_fields=['package', 'package_version', 'updated_at'])

            import copy
            target_perks_raw = getattr(target_package_version, 'perks_config', None) if target_package_version else None
            MembershipPackageHistory.objects.using(alias).create(
                membership=membership,
                from_package=from_pkg,
                from_package_version=from_pkg_v,
                to_package=target_package,
                to_package_version=target_package_version,
                perks_snapshot=copy.deepcopy(target_perks_raw) if isinstance(target_perks_raw, dict) else {},
                change_type=change_type,
                membership_change_request=req,
                changed_by_user=actor_user,
                reason=reason or f"Executed {change_type}",
            )

            # Provision and adjust entitlements for upgraded target package version
            entitlement_valid_until = timezone.make_aware(
                datetime.combine(membership.end_date, datetime.max.time())
            )
            for ped in target_package_version.entitlement_definitions.using(alias).filter(status='ACTIVE'):
                existing_ent = membership.entitlements.using(alias).filter(entitlement_type=ped.entitlement_type).first()
                if existing_ent:
                    if policy_rule.unused_session_handling == 'CARRY_FORWARD':
                        add_units = max(Decimal('0.00'), (ped.allocated_units or Decimal('0.00')) - (existing_ent.allocated_units or Decimal('0.00')))
                        if add_units > Decimal('0.00'):
                            cls.adjust_entitlement(
                                membership=membership,
                                entitlement_type=ped.entitlement_type,
                                units_delta=add_units,
                                reason_code='UPGRADE_ALLOCATION',
                                reason_text=f"Package upgrade to {target_package.name} (v{target_package_version.version_number})",
                                actor_user=actor_user,
                                db_alias=alias,
                            )
                        existing_ent.valid_until = entitlement_valid_until
                        existing_ent.save(using=alias, update_fields=['valid_until', 'updated_at'])
                    elif policy_rule.unused_session_handling == 'RESET':
                        rem = existing_ent.remaining_units or Decimal('0.00')
                        if rem > Decimal('0.00'):
                            MembershipEntitlementLedger.objects.using(alias).create(
                                membership_entitlement=existing_ent,
                                transaction_type='EXPIRY',
                                units=-rem,
                                reason_code='UPGRADE_RESET',
                                reason_text=f"Forfeited prior balance on upgrade to {target_package.name}",
                                balance_after=Decimal('0.00'),
                                created_by_user=actor_user,
                            )
                        existing_ent.allocated_units = ped.allocated_units
                        existing_ent.consumed_units = Decimal('0.00')
                        existing_ent.status = 'ACTIVE'
                        existing_ent.valid_until = entitlement_valid_until
                        existing_ent.save(using=alias, update_fields=['allocated_units', 'consumed_units', 'status', 'valid_until', 'updated_at'])
                        MembershipEntitlementLedger.objects.using(alias).create(
                            membership_entitlement=existing_ent,
                            transaction_type='ALLOCATION',
                            units=ped.allocated_units or Decimal('0.00'),
                            reason_code='UPGRADE_RESET_ALLOCATION',
                            reason_text=f"Reset allocation on upgrade to {target_package.name}",
                            balance_after=ped.allocated_units or Decimal('0.00'),
                            created_by_user=actor_user,
                        )
                else:
                    new_ent = MembershipEntitlement.objects.using(alias).create(
                        membership=membership,
                        source_definition=ped,
                        entitlement_type=ped.entitlement_type,
                        allocated_units=ped.allocated_units,
                        consumed_units=Decimal('0.00'),
                        is_unlimited=ped.is_unlimited,
                        valid_from=timezone.now(),
                        valid_until=timezone.make_aware(datetime.combine(membership.end_date, datetime.max.time())),
                        status='ACTIVE',
                    )
                    MembershipEntitlementLedger.objects.using(alias).create(
                        membership_entitlement=new_ent,
                        transaction_type='ALLOCATION',
                        units=ped.allocated_units or Decimal('0.00'),
                        reason_code='UPGRADE_NEW_ALLOCATION',
                        reason_text=f"Initial allocation on upgrade to {target_package.name}",
                        balance_after=ped.allocated_units or Decimal('0.00'),
                        created_by_user=actor_user,
                    )
        elif change_type == 'CANCELLATION':
            old_st = membership.status
            membership.status = 'CANCELLED'
            membership.cancelled_at = timezone.now()
            membership.save(using=alias, update_fields=['status', 'cancelled_at', 'updated_at'])

            # Expire entitlements
            for ent in membership.entitlements.filter(status='ACTIVE'):
                rem = ent.remaining_units or Decimal('0.00')
                if rem > Decimal('0.00'):
                    MembershipEntitlementLedger.objects.using(alias).create(
                        membership_entitlement=ent,
                        transaction_type='EXPIRY',
                        units=-rem,
                        reason_code='MEMBERSHIP_CANCELLED',
                        reason_text=reason_text or "Forfeited remaining units upon membership cancellation",
                        balance_after=Decimal('0.00'),
                        created_by_user=actor_user,
                    )
                ent.status = 'EXPIRED'
                ent.save(using=alias, update_fields=['status', 'updated_at'])

            MembershipStatusHistory.objects.using(alias).create(
                membership=membership,
                from_status=old_st,
                to_status='CANCELLED',
                reason_code='MEMBER_CANCELLATION',
                reason_text=reason or "Membership cancelled via change request",
                changed_by_user=actor_user,
            )

        return req

    @classmethod
    @transaction.atomic
    def execute_upgrade(
        cls,
        membership: 'Membership',
        target_package: 'Package',
        target_package_version: 'PackageVersion',
        target_branch: Optional['Branch'] = None,
        order: Optional['Order'] = None,
        actor_user: Optional['TenantUser'] = None,
        reason: Optional[str] = None,
        db_alias: Optional[str] = None,
    ) -> 'Membership':
        """
        Executes an immediate authoritative membership package upgrade:
        - Updates package, package_version, and home_branch on membership
        - Extends validity if target package has longer duration
        - Allocates/adjusts entitlements according to target package definition
        - Records immutable MembershipPackageHistory and MembershipStatusHistory
        - Restores/maintains ACTIVE status
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        cls._reject_trial_package_upgrade(target_package_version)

        from_pkg = membership.package
        from_pkg_v = membership.package_version

        membership.package = target_package
        membership.package_version = target_package_version
        if target_package.program:
            membership.program = target_package.program
        if target_branch:
            membership.home_branch = target_branch

        old_status = membership.status
        membership.status = 'ACTIVE'

        today = timezone.now().date()
        target_duration = getattr(target_package_version, 'duration_value', None) or 1
        target_unit = getattr(target_package_version, 'duration_unit', 'MONTH')

        if not membership.end_date or membership.end_date < today:
            start = today
            if target_unit == 'DAY':
                membership.end_date = start + timedelta(days=target_duration)
            elif target_unit == 'WEEK':
                membership.end_date = start + timedelta(weeks=target_duration)
            elif target_unit == 'MONTH':
                membership.end_date = start + timedelta(days=target_duration * 30)
            elif target_unit == 'YEAR':
                membership.end_date = start + timedelta(days=target_duration * 365)
            else:
                membership.end_date = start + timedelta(days=30)

        membership.save(using=alias, update_fields=['package', 'package_version', 'program', 'home_branch', 'status', 'end_date', 'updated_at'])

        # Record Package History
        from .models_memberships import (
            MembershipPackageHistory, MembershipStatusHistory,
            MembershipEntitlement, MembershipEntitlementLedger
        )
        import copy
        target_perks_raw = getattr(target_package_version, 'perks_config', None) if target_package_version else None
        MembershipPackageHistory.objects.using(alias).create(
            membership=membership,
            from_package=from_pkg,
            from_package_version=from_pkg_v,
            to_package=target_package,
            to_package_version=target_package_version,
            perks_snapshot=copy.deepcopy(target_perks_raw) if isinstance(target_perks_raw, dict) else {},
            change_type='UPGRADE',
            order=order,
            changed_by_user=actor_user,
            reason=reason or f"Self-service upgrade to {target_package.name}",
        )

        valid_until_dt = timezone.make_aware(datetime.combine(membership.end_date, datetime.max.time())) if membership.end_date else timezone.now() + timedelta(days=90)

        target_defs = list(target_package_version.entitlement_definitions.using(alias).filter(status='ACTIVE'))
        target_types = {ped.entitlement_type for ped in target_defs}

        # When upgrading into a CREDIT_WALLET (Elite) plan that replaces session pools,
        # expire stale session entitlements not carried by the target version so they do not
        # double-count or bypass Elite wallet accounting.
        if 'CREDIT_WALLET' in target_types:
            stale_session_types = {'HOME_BRANCH_SESSION', 'CLASS_SESSION', 'CROSS_BRANCH_SESSION', 'CROSS_BRANCH'} - target_types
            for stale_ent in membership.entitlements.using(alias).filter(
                status='ACTIVE',
                entitlement_type__in=stale_session_types,
            ):
                rem = stale_ent.remaining_units or Decimal('0.00')
                if rem > Decimal('0.00'):
                    MembershipEntitlementLedger.objects.using(alias).create(
                        membership_entitlement=stale_ent,
                        transaction_type='EXPIRY',
                        units=-rem,
                        reason_code='UPGRADE_SUPERSEDED_BY_CREDIT_WALLET',
                        reason_text=f"Closed {stale_ent.entitlement_type} pool on upgrade to {target_package.name}",
                        balance_after=Decimal('0.00'),
                        created_by_user=actor_user,
                    )
                stale_ent.status = 'EXPIRED'
                stale_ent.save(using=alias, update_fields=['status', 'updated_at'])

        for ped in target_defs:
            existing_ent = membership.entitlements.using(alias).filter(entitlement_type=ped.entitlement_type, status='ACTIVE').first()
            if existing_ent:
                add_units = max(Decimal('0.00'), (ped.allocated_units or Decimal('0.00')) - (existing_ent.allocated_units or Decimal('0.00')))
                if add_units > Decimal('0.00'):
                    cls.adjust_entitlement(
                        membership=membership,
                        entitlement_type=ped.entitlement_type,
                        units_delta=add_units,
                        reason_code='UPGRADE_ALLOCATION',
                        reason_text=f"Package upgrade to {target_package.name} (v{target_package_version.version_number})",
                        actor_user=actor_user,
                        db_alias=alias,
                    )
                existing_ent.valid_until = valid_until_dt
                existing_ent.save(using=alias, update_fields=['valid_until', 'updated_at'])
            else:
                new_ent = MembershipEntitlement.objects.using(alias).create(
                    membership=membership,
                    source_definition=ped,
                    entitlement_type=ped.entitlement_type,
                    allocated_units=ped.allocated_units,
                    consumed_units=Decimal('0.00'),
                    is_unlimited=ped.is_unlimited,
                    valid_from=timezone.now(),
                    valid_until=valid_until_dt,
                    status='ACTIVE',
                )
                MembershipEntitlementLedger.objects.using(alias).create(
                    membership_entitlement=new_ent,
                    transaction_type='ALLOCATION',
                    units=ped.allocated_units or Decimal('0.00'),
                    reason_code='UPGRADE_NEW_ALLOCATION',
                    reason_text=f"Initial allocation on upgrade to {target_package.name}",
                    balance_after=ped.allocated_units or Decimal('0.00'),
                    created_by_user=actor_user,
                )

        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=old_status,
            to_status='ACTIVE',
            reason_code='UPGRADE_APPLIED',
            reason_text=reason or f"Upgraded package to {target_package.name}.",
            changed_by_user=actor_user,
        )

        return membership



    @classmethod
    @transaction.atomic
    def unfreeze_membership(
        cls,
        membership: Membership,
        reason_text: Optional[str] = None,
        approved_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Membership:
        """
        Prematurely or normally unfreezes a frozen membership, marking active freeze completed and restoring ACTIVE status.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        freeze = MembershipFreeze.objects.using(alias).filter(
            membership=membership,
            status='ACTIVE'
        ).first()
        if freeze:
            freeze.status = 'COMPLETED'
            freeze.save(using=alias, update_fields=['status', 'updated_at'])

        old_status = membership.status
        membership.status = 'ACTIVE'
        membership.save(using=alias, update_fields=['status', 'updated_at'])

        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=old_status,
            to_status='ACTIVE',
            reason_code='UNFREEZE_APPLIED',
            reason_text=reason_text or "Membership unfreezed by staff.",
            changed_by_user=approved_by_user,
        )

        # Comprehensive Activity & Audit Log
        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = f"{member_user.first_name} {member_user.last_name}".strip() if member_user else str(membership.user_profile_id)
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.UNFROZEN',
                action_category='MEMBERSHIP',
                action_verb='UNFROZEN',
                module='MEMBERS',
                submodule='MEMBERSHIPS',
                entity_type='Membership',
                entity_id=str(membership.id),
                entity_name=f"{pkg_name} ({member_name})",
                actor_user=approved_by_user,
                actor_type='STAFF' if approved_by_user else 'SYSTEM',
                branch=membership.home_branch or membership.branch,
                organization=membership.organization,
                before_state={'status': old_status},
                after_state={'status': 'ACTIVE'},
                field_changes=[
                    {'field_name': 'status', 'field_label': 'Membership Status', 'old_value': old_status, 'new_value': 'ACTIVE'},
                ],
                reason=reason_text or 'Staff unfreezed membership',
                event_description=f"Membership '{pkg_name}' for member {member_name} unfrozen and returned to active status.",
                db_alias=alias,
            )
        except Exception as log_err:
            logger.warning(f"Failed to record membership unfreeze audit: {log_err}")

        return membership

    @classmethod
    def calculate_extension(
        cls,
        membership: Membership,
        days: int,
        is_staff_override: bool = False,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Quotes and validates a prospective package validity extension against tenant policy.
        When is_staff_override=True (e.g. Admin Panel), day limits are not restricted.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        config = cls.get_policy_config(membership.organization, db_alias=alias)

        if days <= 0:
            return {
                'membership_id': str(membership.id),
                'can_extend': False,
                'error': "Extension days must be greater than zero.",
            }

        if not is_staff_override:
            if days < config.extension_min_days:
                return {
                    'membership_id': str(membership.id),
                    'can_extend': False,
                    'error': f"Minimum extension duration is {config.extension_min_days} day(s).",
                }

            if days > config.extension_max_days:
                return {
                    'membership_id': str(membership.id),
                    'can_extend': False,
                    'error': f"Maximum extension duration is {config.extension_max_days} day(s).",
                }

        # Check remaining sessions
        has_remaining, remaining_sessions = cls.check_remaining_sessions(membership, db_alias=alias)
        if config.extension_requires_remaining_sessions and not has_remaining:
            return {
                'membership_id': str(membership.id),
                'membership_number': membership.membership_number,
                'status': membership.status,
                'is_expired': (membership.status == 'EXPIRED' or membership.end_date < timezone.now().date()),
                'current_end_date': membership.end_date.isoformat(),
                'new_end_date': None,
                'days': days,
                'fee_per_day': str(config.extension_per_day_fee),
                'activation_fee': str(config.extension_activation_fee),
                'total_fee': '0.00',
                'remaining_sessions': str(remaining_sessions),
                'can_extend': False,
                'error': "Cannot extend package: no remaining sessions left for consumption. Members can only extend if they have unused sessions.",
            }

        today = timezone.now().date()
        is_expired = (membership.status == 'EXPIRED' or membership.end_date < today)
        # Universal Package Expiry policy: expired packages may be extended/reactivated only WITHIN
        # the reactivation window (default 1 year), measured from the ORIGINAL expiry date — never
        # from a later extension. Beyond that the package is permanently expired. (Staff override bypasses.)
        anchor = membership.original_end_date or membership.end_date
        window_days = int(getattr(config, 'reactivation_window_days', 365) or 365)
        if (is_expired and not is_staff_override and anchor
                and (today - anchor).days > window_days):
            return {
                'membership_id': str(membership.id),
                'membership_number': membership.membership_number,
                'status': membership.status,
                'is_expired': True,
                'current_end_date': membership.end_date.isoformat(),
                'new_end_date': None,
                'days': days,
                'can_extend': False,
                'error': (
                    f"This package is beyond its {window_days}-day reactivation window "
                    f"(from original expiry {anchor.isoformat()}) and is permanently expired. "
                    f"Please purchase a new package."
                ),
            }
        fee_per_day = config.extension_per_day_fee
        activation_fee = config.extension_activation_fee if is_expired else Decimal('0.00')
        total_fee = activation_fee + (fee_per_day * Decimal(days))

        base_date = max(membership.end_date, today)
        new_end_date = base_date + timedelta(days=days)

        return {
            'membership_id': str(membership.id),
            'membership_number': membership.membership_number,
            'status': membership.status,
            'is_expired': is_expired,
            'current_end_date': membership.end_date.isoformat(),
            'new_end_date': new_end_date.isoformat(),
            'days': days,
            'fee_per_day': str(fee_per_day),
            'activation_fee': str(activation_fee),
            'total_fee': str(total_fee),
            'remaining_sessions': 'Unlimited' if remaining_sessions == Decimal('999999') else str(remaining_sessions),
            'can_extend': True,
            'error': None,
        }

    @classmethod
    @transaction.atomic
    def change_start_date(
        cls,
        membership: Membership,
        new_start_date,
        reason_text: Optional[str] = None,
        approved_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Membership:
        """
        Move a membership's start date to a fresh date, preserving the pack's full
        validity-window length (end date shifts by the same number of days) and
        re-aligning every live entitlement's validity window to the new window.
        Caller charges/waives the fee; this only applies the date move.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        if isinstance(new_start_date, str):
            new_start_date = date.fromisoformat(new_start_date[:10])
        today = timezone.now().date()
        if new_start_date < today:
            raise ValidationError("New start date cannot be in the past.")
        if not membership.start_date or not membership.end_date:
            raise ValidationError("Membership has no validity window to change.")
        old_start = membership.start_date
        old_end = membership.end_date
        if new_start_date == old_start:
            raise ValidationError("New start date is the same as the current start date.")
        duration = old_end - old_start
        new_end = new_start_date + duration
        old_status = membership.status

        membership.start_date = new_start_date
        membership.end_date = new_end
        if membership.original_end_date == old_end:
            membership.original_end_date = new_end
        if membership.status == 'EXPIRED':
            membership.status = 'ACTIVE'
        membership.save(
            using=alias,
            update_fields=['start_date', 'end_date', 'original_end_date', 'status', 'updated_at'],
        )

        start_dt = timezone.make_aware(datetime.combine(new_start_date, datetime.min.time()))
        end_dt = timezone.make_aware(datetime.combine(new_end, datetime.max.time()))
        membership.entitlements.filter(status__in=['ACTIVE', 'EXPIRED']).update(
            valid_from=start_dt, valid_until=end_dt, status='ACTIVE', updated_at=timezone.now()
        )

        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=old_status,
            to_status=membership.status,
            reason_code='START_DATE_CHANGED',
            reason_text=(
                f"Start date changed from {old_start} to {new_start_date} "
                f"(end {old_end} -> {new_end}; {duration.days}-day window preserved). "
                f"{reason_text or ''}".strip()
            ),
            changed_by_user=approved_by_user,
        )
        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = (
                f"{member_user.first_name} {member_user.last_name}".strip()
                if member_user else str(membership.user_profile_id)
            )
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.START_DATE_CHANGED',
                action_category='MEMBERSHIP',
                action_verb='UPDATED',
                module='MEMBERS',
                description=(
                    f"Start date of {pkg_name} for {member_name} changed to "
                    f"{new_start_date} (now valid until {new_end})."
                ),
                actor_user=approved_by_user,
                db_alias=alias,
            )
        except Exception as _ae:
            logger.warning("start-date-change audit log failed: %s", _ae)
        return membership

    @classmethod
    @transaction.atomic
    def extend_membership(
        cls,
        membership: Membership,
        days: int,
        reason_text: Optional[str] = None,
        approved_by_user: Optional[TenantUser] = None,
        is_staff_override: Optional[bool] = None,
        db_alias: Optional[str] = None,
    ) -> Tuple[Membership, MembershipExtension]:
        """
        Extends the validity end date of a membership by N days.
        Enforces:
        - Prerequisite: Only works when there are sessions left for consumption.
        - If active: charges per-day fee * days.
        - If already expired: charges activation fee + (per-day fee * days), reactivates membership and entitlements.
        - Records MembershipExtension and full audit history.
        - Bypasses duration limits if is_staff_override=True.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        if is_staff_override is None:
            is_staff_override = bool(
                approved_by_user and (
                    getattr(approved_by_user, 'is_staff', False)
                    or getattr(approved_by_user, 'is_superuser', False)
                    or str(getattr(approved_by_user, 'user_type', '')).upper() in ['ADMIN', 'STAFF', 'ORG_ADMIN']
                )
            )
        calc = cls.calculate_extension(membership, days, is_staff_override=is_staff_override, db_alias=alias)
        if not calc.get('can_extend'):
            raise ValidationError(calc.get('error') or "Cannot extend membership.")

        old_end = membership.end_date
        old_status = membership.status
        was_expired = calc['is_expired']
        new_end = date.fromisoformat(calc['new_end_date'])
        fee_per_day = Decimal(calc['fee_per_day'])
        activation_fee = Decimal(calc['activation_fee'])
        total_fee = Decimal(calc['total_fee'])
        rem_sessions = Decimal(calc['remaining_sessions']) if calc['remaining_sessions'] != 'Unlimited' else Decimal('999999')

        membership.end_date = new_end
        if membership.status == 'EXPIRED' or was_expired:
            membership.status = 'ACTIVE'
        membership.save(using=alias, update_fields=['end_date', 'status', 'updated_at'])

        # Update valid_until on active and expired entitlements
        end_dt = timezone.make_aware(datetime.combine(new_end, datetime.max.time()))
        cls._revive_primary_pools(membership, end_dt, alias)

        # Record append-only extension audit and fee entry
        extension = MembershipExtension.objects.using(alias).create(
            membership=membership,
            days=days,
            fee_per_day=fee_per_day,
            activation_fee=activation_fee,
            total_fee=total_fee,
            was_expired=was_expired,
            sessions_remaining_at_extension=rem_sessions,
            previous_end_date=old_end,
            new_end_date=new_end,
            reason_text=reason_text or f"Extended by {days} days from {old_end} to {new_end}.",
            created_by_user=approved_by_user,
        )

        # Status History
        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=old_status,
            to_status=membership.status,
            reason_code='EXTENSION_APPLIED',
            reason_text=(
                f"Extended by {days} days from {old_end} to {new_end}. "
                f"Fee: ₹{total_fee} (Activation: ₹{activation_fee}, Per-day: ₹{fee_per_day} x {days}). "
                f"{reason_text or ''}".strip()
            ),
            changed_by_user=approved_by_user,
        )

        # Package History
        MembershipPackageHistory.objects.using(alias).create(
            membership=membership,
            from_package=membership.package,
            from_package_version=membership.package_version,
            to_package=membership.package,
            to_package_version=membership.package_version,
            change_type='EXTENSION',
            changed_by_user=approved_by_user,
            reason=f"Validity extended by {days} days to {new_end}. Total fee: ₹{total_fee}.",
        )

        # Comprehensive Activity & Audit Log
        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = f"{member_user.first_name} {member_user.last_name}".strip() if member_user else str(membership.user_profile_id)
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.EXTENDED',
                action_category='MEMBERSHIP',
                action_verb='EXTENDED',
                module='MEMBERS',
                submodule='MEMBERSHIPS',
                entity_type='Membership',
                entity_id=str(membership.id),
                entity_name=f"{pkg_name} ({member_name})",
                actor_user=approved_by_user,
                actor_type='STAFF' if approved_by_user else 'SYSTEM',
                branch=membership.home_branch or membership.branch,
                organization=membership.organization,
                before_state={'end_date': str(old_end), 'status': old_status},
                after_state={'end_date': str(new_end), 'status': membership.status},
                field_changes=[
                    {'field_name': 'end_date', 'field_label': 'Expiration Date', 'old_value': str(old_end), 'new_value': str(new_end)},
                    {'field_name': 'extension_days', 'field_label': 'Extended Days', 'old_value': 0, 'new_value': days},
                    {'field_name': 'extension_fee', 'field_label': 'Extension Fee', 'old_value': 0, 'new_value': float(total_fee)},
                ],
                reason=reason_text or f"Extended by {days} days",
                event_description=f"Membership '{pkg_name}' for member {member_name} extended by {days} days to {new_end}. Total fee: ₹{total_fee}.",
                metadata={
                    'extension_id': str(extension.id),
                    'days': days,
                    'total_fee': float(total_fee),
                    'activation_fee': float(activation_fee),
                    'was_expired': was_expired,
                },
                db_alias=alias,
            )
        except Exception as log_err:
            logger.warning(f"Failed to record membership extension audit: {log_err}")

        return membership, extension

    @classmethod
    def reactivation_info_for_app(cls, membership: Membership, days: Optional[int] = None,
                                  db_alias: Optional[str] = None) -> Dict[str, Any]:
        """Reactivation block for the member app: eligibility, pricing (base fee + per-day x days)
        and a quote for `days` (default 30, capped to max_days). Total = reactivation_fee + fee_per_day * days."""
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        config = cls.get_policy_config(membership.organization, db_alias=alias)
        probe = cls.calculate_reactivation(membership, days=None, db_alias=alias)
        q_days = int(days) if days else int(probe.get('default_days') or 30)
        calc = cls.calculate_reactivation(membership, days=q_days, db_alias=alias)
        rem = calc.get('remaining_sessions')
        return {
            'can_reactivate': bool(calc.get('can_reactivate')),
            'reason': None if calc.get('can_reactivate') else calc.get('error'),
            'is_expired': bool(calc.get('is_expired')),
            'reactivation_fee': float(calc.get('base_fee') or 0),
            'fee_per_day': float(calc.get('fee_per_day') or 0),
            'min_days': calc.get('min_days', 1),
            'max_days': calc.get('max_total_days'),
            'days': calc.get('days', q_days),
            'default_days': calc.get('default_days'),
            'previous_end_date': calc.get('previous_end_date'),
            'gap_days': calc.get('gap_days', 0),
            'usable_days': calc.get('usable_days'),
            'counts_from': 'PREVIOUS_END_DATE',
            'total_amount': float(calc.get('fee') or 0),
            'tax_inclusive': bool(getattr(config, 'charges_tax_inclusive', True)),
            'new_end_date': calc.get('new_end_date'),
            'window_end_date': calc.get('window_end_date'),
            'remaining_sessions': rem,
            'reactivation_count': calc.get('reactivation_count', 0),
        }

    @classmethod
    def calculate_reactivation(
        cls,
        membership: Membership,
        days: Optional[int] = None,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Quote/validate a post-expiry REACTIVATION (Universal Package Expiry policy):
        reactivates an EXPIRED package (with remaining entitlement), only within the reactivation
        window (default 1 year) measured from the ORIGINAL expiry.

        Pricing: a base reactivation fee (reactivation_fee, e.g. ₹999) PLUS a selectable number of
        days at the per-day rate (extension_per_day_fee, e.g. ₹50/day) — total = base + rate*days,
        and validity is extended to today + days. When `days` is not supplied (legacy/mobile
        callers), it falls back to the flat base fee for the fixed reactivation_period_days.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        config = cls.get_policy_config(membership.organization, db_alias=alias)
        today = timezone.now().date()
        is_expired = (membership.status == 'EXPIRED' or (membership.end_date and membership.end_date < today))
        base_fee = Decimal(str(config.reactivation_fee or '0.00'))
        per_day = Decimal(str(getattr(config, 'extension_per_day_fee', 0) or '0.00'))
        max_days = int(config.reactivation_period_days or 90)
        # Days are counted from the PREVIOUS END DATE (expiry), not from today. The member pays for
        # the gap since expiry too, so the range is: (days since expiry + 1) .. (days since expiry + max_days).
        prev_end = membership.end_date or today
        gap_days = max(0, (today - prev_end).days)
        min_total_days = gap_days + 1
        max_total_days = gap_days + max_days
        default_days = gap_days + min(30, max_days)
        if days is not None:
            period = max(min_total_days, min(int(days), max_total_days))
            fee_per_day = per_day
            fee = base_fee + (per_day * Decimal(period))
        else:
            period = int(config.reactivation_period_days or 90)
            fee_per_day = Decimal('0.00')
            fee = base_fee
        window_days = int(getattr(config, 'reactivation_window_days', 365) or 365)
        anchor = membership.original_end_date or membership.end_date
        reactivation_count = MembershipExtension.objects.using(alias).filter(
            membership=membership, kind='REACTIVATION'
        ).count()
        window_end = (anchor + timedelta(days=window_days)) if anchor else None
        base = {
            'membership_id': str(membership.id),
            'membership_number': membership.membership_number,
            'status': membership.status,
            'is_expired': is_expired,
            'current_end_date': membership.end_date.isoformat() if membership.end_date else None,
            'original_end_date': anchor.isoformat() if anchor else None,
            'window_end_date': window_end.isoformat() if window_end else None,
            'fee': str(fee),
            'base_fee': str(base_fee),
            'fee_per_day': str(fee_per_day),
            'days': period,
            'max_days': max_days,
            'period_days': period,
            'window_days': window_days,
            'reactivation_count': reactivation_count,
            'new_end_date': None,
            'previous_end_date': prev_end.isoformat(),
            'gap_days': gap_days,
            'min_days': min_total_days,
            'max_total_days': max_total_days,
            'default_days': default_days,
            'counts_from': 'PREVIOUS_END_DATE' if days is not None else 'TODAY',
        }

        if not is_expired:
            return {**base, 'can_reactivate': False,
                    'error': 'Package is still active. Reactivation applies only to expired packages.'}

        has_remaining, remaining_sessions = cls.check_remaining_sessions(membership, db_alias=alias)
        base['remaining_sessions'] = 'Unlimited' if remaining_sessions == Decimal('999999') else str(remaining_sessions)
        if config.extension_requires_remaining_sessions and not has_remaining:
            return {**base, 'can_reactivate': False,
                    'error': 'No remaining sessions/services to consume. Reactivation is only for packages with unused entitlement.'}

        if anchor and (today - anchor).days > window_days:
            return {**base, 'can_reactivate': False,
                    'error': (f"This package is beyond its {window_days}-day reactivation window "
                              f"(ended {window_end.isoformat() if window_end else 'n/a'}) and is permanently expired. "
                              f"Please purchase a new package.")}

        if days is not None:
            new_end = prev_end + timedelta(days=period)
        else:
            new_end = today + timedelta(days=period)  # legacy flat-fee path (no days supplied)
        usable_days = max(0, (new_end - today).days + 1)
        return {**base, 'can_reactivate': True, 'new_end_date': new_end.isoformat(),
                'usable_days': usable_days, 'error': None}

    @classmethod
    @transaction.atomic
    def reactivate_membership(
        cls,
        membership: Membership,
        days: Optional[int] = None,
        reason_text: Optional[str] = None,
        approved_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        complimentary: bool = False,
    ) -> Tuple[Membership, MembershipExtension]:
        """
        complimentary=True reactivates free of charge (fee recorded as 0).
        Apply a paid post-expiry reactivation: shift end date to today + selected days,
        set status ACTIVE, extend entitlement validity, and record append-only history.
        Total fee = base reactivation fee + per-day rate * days (see calculate_reactivation).
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        calc = cls.calculate_reactivation(membership, days=days, db_alias=alias)
        if not calc.get('can_reactivate'):
            raise ValidationError(calc.get('error') or "Cannot reactivate membership.")

        old_end = membership.end_date
        old_status = membership.status
        period = int(calc['period_days'])
        fee = Decimal(calc['fee'])
        base_fee = Decimal(calc.get('base_fee') or '0.00')
        fee_per_day = Decimal(calc.get('fee_per_day') or '0.00')
        if complimentary:
            fee = base_fee = fee_per_day = Decimal('0.00')
        new_end = date.fromisoformat(calc['new_end_date'])
        rem = calc.get('remaining_sessions')
        rem_sessions = Decimal('999999') if rem == 'Unlimited' else Decimal(str(rem or '0'))

        membership.end_date = new_end
        membership.status = 'ACTIVE'
        membership.reactivation_count = (membership.reactivation_count or 0) + 1
        membership.save(using=alias, update_fields=['end_date', 'status', 'reactivation_count', 'updated_at'])

        end_dt = timezone.make_aware(datetime.combine(new_end, datetime.max.time()))
        cls._revive_primary_pools(membership, end_dt, alias)

        extension = MembershipExtension.objects.using(alias).create(
            membership=membership,
            kind='REACTIVATION',
            days=period,
            fee_per_day=fee_per_day,
            activation_fee=base_fee,
            total_fee=fee,
            was_expired=True,
            sessions_remaining_at_extension=rem_sessions,
            previous_end_date=old_end,
            new_end_date=new_end,
            reason_text=reason_text or f"Reactivated for {period} days from {old_end} to {new_end}. Fee: ₹{fee}.",
            created_by_user=approved_by_user,
        )

        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=old_status,
            to_status='ACTIVE',
            reason_code='REACTIVATION_APPLIED',
            reason_text=(
                f"Reactivated for {period} days (₹{fee}) from {old_end} to {new_end}. "
                f"{reason_text or ''}".strip()
            ),
            changed_by_user=approved_by_user,
        )

        MembershipPackageHistory.objects.using(alias).create(
            membership=membership,
            from_package=membership.package,
            from_package_version=membership.package_version,
            to_package=membership.package,
            to_package_version=membership.package_version,
            change_type='REACTIVATION',
            changed_by_user=approved_by_user,
            reason=f"Package reactivated for {period} days to {new_end}. Fee: ₹{fee}.",
        )

        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = f"{member_user.first_name} {member_user.last_name}".strip() if member_user else str(membership.user_profile_id)
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.REACTIVATED',
                action_category='MEMBERSHIP',
                action_verb='REACTIVATED',
                module='MEMBERS',
                submodule='MEMBERSHIPS',
                entity_type='Membership',
                entity_id=str(membership.id),
                entity_name=f"{pkg_name} ({member_name})",
                actor_user=approved_by_user,
                actor_type='STAFF' if approved_by_user else 'SYSTEM',
                branch=membership.home_branch,
                organization=membership.organization,
                before_state={'end_date': str(old_end), 'status': old_status},
                after_state={'end_date': str(new_end), 'status': membership.status},
                field_changes=[
                    {'field_name': 'end_date', 'field_label': 'Expiration Date', 'old_value': str(old_end), 'new_value': str(new_end)},
                    {'field_name': 'reactivation_days', 'field_label': 'Reactivation Days', 'old_value': 0, 'new_value': period},
                    {'field_name': 'reactivation_fee', 'field_label': 'Reactivation Fee', 'old_value': 0, 'new_value': float(fee)},
                ],
                reason=reason_text or f"Reactivated for {period} days",
                event_description=f"Membership '{pkg_name}' for member {member_name} reactivated for {period} days to {new_end}. Fee: ₹{fee}.",
                metadata={
                    'extension_id': str(extension.id),
                    'kind': 'REACTIVATION',
                    'days': period,
                    'total_fee': float(fee),
                    'reactivation_count': calc.get('reactivation_count', 0) + 1,
                },
                db_alias=alias,
            )
        except Exception as log_err:
            logger.warning(f"Failed to record membership reactivation audit: {log_err}")

        return membership, extension

    @classmethod
    @transaction.atomic
    def transfer_home_branch(
        cls,
        membership: Membership,
        target_branch: Branch,
        reason_text: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> MembershipBranchHistory:
        """
        Transfers the home branch of a membership and updates the member's preferred branch
        with operational availability validation (active branch, program availability, package availability).
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        from .models_catalog import ProgramBranchAvailability, PackageBranchAvailability

        if getattr(target_branch, 'status', 'ACTIVE') != 'ACTIVE':
            raise ValidationError(f"Target branch '{target_branch.name}' is inactive and cannot receive membership transfers.")

        if membership.home_branch_id == target_branch.id:
            raise ValidationError(f"Member is already assigned to '{target_branch.name}' as home branch.")

        # Program branch availability check
        prog = membership.program or (membership.package.program if membership.package else None)
        if prog:
            prog_avail = ProgramBranchAvailability.objects.using(alias).filter(program=prog, branch=target_branch).first()
            if prog_avail and not prog_avail.is_active:
                raise ValidationError(f"Program '{prog.name}' is not operationally active at '{target_branch.name}'.")

        # Package branch availability check
        pkg = membership.package
        if pkg:
            pkg_avail = PackageBranchAvailability.objects.using(alias).filter(package=pkg, branch=target_branch).first()
            if pkg_avail and pkg_avail.status == 'DISABLED':
                raise ValidationError(f"Package '{pkg.name}' is disabled at '{target_branch.name}'.")

        from_branch = membership.home_branch
        membership.home_branch = target_branch
        membership.save(using=alias, update_fields=['home_branch', 'updated_at'])

        profile = membership.user_profile
        if profile:
            profile.preferred_branch = target_branch
            profile.save(using=alias, update_fields=['preferred_branch', 'updated_at'])

        hist = MembershipBranchHistory.objects.using(alias).create(
            membership=membership,
            from_branch=from_branch,
            to_branch=target_branch,
            change_type='TRANSFER',
            reason=reason_text or f"Transferred home branch from {from_branch.name if from_branch else 'None'} to {target_branch.name}",
            changed_by_user=actor_user,
        )

        # Comprehensive Activity & Audit Log
        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = f"{member_user.first_name} {member_user.last_name}".strip() if member_user else str(membership.user_profile_id)
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.TRANSFERRED',
                action_category='MEMBERSHIP',
                action_verb='TRANSFERRED',
                module='MEMBERS',
                submodule='MEMBERSHIPS',
                entity_type='Membership',
                entity_id=str(membership.id),
                entity_name=f"{pkg_name} ({member_name})",
                actor_user=actor_user,
                actor_type='STAFF' if actor_user else 'SYSTEM',
                branch=target_branch,
                organization=membership.organization,
                before_state={'home_branch': from_branch.name if from_branch else None},
                after_state={'home_branch': target_branch.name},
                field_changes=[
                    {
                        'field_name': 'home_branch',
                        'field_label': 'Home Branch',
                        'old_value': from_branch.name if from_branch else 'None',
                        'new_value': target_branch.name,
                    }
                ],
                reason=reason_text or f"Transferred home branch to {target_branch.name}",
                event_description=f"Membership '{pkg_name}' for member {member_name} home branch transferred from {from_branch.name if from_branch else 'None'} to {target_branch.name}.",
                db_alias=alias,
            )
        except Exception as log_err:
            logger.warning(f"Failed to record branch transfer audit: {log_err}")

        return hist

    @classmethod
    @transaction.atomic
    def cancel_membership(
        cls,
        membership: Membership,
        reason_text: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Membership:
        """
        Cancels an active membership, expires active entitlements, and records status history.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        old_st = membership.status
        membership.status = 'CANCELLED'
        membership.cancelled_at = timezone.now()
        membership.save(using=alias, update_fields=['status', 'cancelled_at', 'updated_at'])

        # Expire entitlements and append forfeiture ledger records
        for ent in membership.entitlements.using(alias).filter(status='ACTIVE'):
            rem = ent.remaining_units or Decimal('0.00')
            if rem > Decimal('0.00'):
                MembershipEntitlementLedger.objects.using(alias).create(
                    membership_entitlement=ent,
                    transaction_type='EXPIRY',
                    units=-rem,
                    reason_code='MEMBERSHIP_CANCELLED',
                    reason_text=reason_text or "Forfeited remaining units upon membership cancellation",
                    balance_after=Decimal('0.00'),
                    created_by_user=actor_user,
                )
            ent.status = 'EXPIRED'
            ent.save(using=alias, update_fields=['status', 'updated_at'])

        # Cancel any upcoming bookings
        if membership.user_profile:
            try:
                from .models_bookings import Booking
                from .services_bookings import BookingAttendanceService
                now_dt = timezone.now()
                future_bookings = Booking.objects.using(alias).filter(
                    user_profile=membership.user_profile,
                    occurrence__start_at__gte=now_dt,
                    status__in=['CONFIRMED', 'RESERVED', 'WAITLISTED']
                )
                for bk in future_bookings:
                    BookingAttendanceService.cancel_booking(
                        booking=bk,
                        cancellation_source='ADMIN',
                        reason_text=f"Membership cancelled: {reason_text or 'Staff action'}",
                        actor_user=actor_user,
                        db_alias=alias,
                    )
            except Exception as e:
                logger.warning(f"Error cancelling bookings on membership cancellation: {e}")

        MembershipStatusHistory.objects.using(alias).create(
            membership=membership,
            from_status=old_st,
            to_status='CANCELLED',
            reason_code='MEMBER_CANCELLATION',
            reason_text=reason_text or "Membership cancelled by staff.",
            changed_by_user=actor_user,
        )

        # Comprehensive Activity & Audit Log
        try:
            from .audit_engine import UnifiedAuditEngine
            member_user = membership.user_profile.user if membership.user_profile else None
            member_name = f"{member_user.first_name} {member_user.last_name}".strip() if member_user else str(membership.user_profile_id)
            pkg_name = membership.package.name if membership.package else "Membership"
            UnifiedAuditEngine.record_activity(
                action_code='MEMBERSHIP.CANCELLED',
                action_category='MEMBERSHIP',
                action_verb='CANCELLED',
                module='MEMBERS',
                submodule='MEMBERSHIPS',
                entity_type='Membership',
                entity_id=str(membership.id),
                entity_name=f"{pkg_name} ({member_name})",
                actor_user=actor_user,
                actor_type='STAFF' if actor_user else 'SYSTEM',
                branch=membership.home_branch or membership.branch,
                organization=membership.organization,
                before_state={'status': old_st},
                after_state={'status': 'CANCELLED'},
                field_changes=[
                    {'field_name': 'status', 'field_label': 'Membership Status', 'old_value': old_st, 'new_value': 'CANCELLED'},
                ],
                reason=reason_text or 'Staff cancelled membership',
                event_description=f"Membership '{pkg_name}' for member {member_name} was cancelled.",
                db_alias=alias,
            )
        except Exception as log_err:
            logger.warning(f"Failed to record membership cancellation audit: {log_err}")

        return membership

    @classmethod
    def adjust_entitlement(
        cls,
        membership: Membership,
        entitlement_type: str,
        units_delta: Decimal,
        reason_code: str = 'ADMIN_ADJUSTMENT',
        reason_text: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        entitlement_id: Optional[str] = None,
        adjust_target: str = 'ALLOWANCE',
    ) -> MembershipEntitlementLedger:
        """
        Staff controlled adjustment of entitlement units with immutable ledger entry and balance_after.
        units_delta is always the change in the member's REMAINING balance (+ gives sessions, - takes).
        adjust_target='ALLOWANCE' changes the package total (allocated_units);
        adjust_target='CONSUMPTION' changes only the used count (consumed_units) and keeps the total.
        """
        from django.db.models import Q
        alias = db_alias or get_current_tenant_db_alias() or 'default'

        def _usable_first(qs):
            # A membership can carry duplicate pools of one type (e.g. an INACTIVE migration copy).
            # Always adjust the pool the member actually books from: ACTIVE, then EXHAUSTED, then any.
            return (
                qs.filter(status='ACTIVE').order_by('created_at').first()
                or qs.filter(status='EXHAUSTED').order_by('created_at').first()
                or qs.order_by('created_at').first()
            )

        with transaction.atomic(using=alias):
            ent = None
            if entitlement_id:
                ent = MembershipEntitlement.objects.using(alias).select_for_update().filter(
                    id=entitlement_id,
                    membership=membership,
                ).first()

            if not ent and entitlement_type:
                ent = _usable_first(MembershipEntitlement.objects.using(alias).select_for_update().filter(
                    membership=membership,
                    entitlement_type=entitlement_type,
                ))

            if not ent and entitlement_type:
                # Fallback for UI aliases: e.g. 'HOME_BRANCH_SESSION' -> 'CLASS_SESSION',
                # 'CROSS_BRANCH_SESSION' -> 'CROSS_BRANCH'. Cross/passport MUST be resolved BEFORE the
                # home/session catch-all: a passport alias contains "session", so if home is checked
                # first it wrongly resolves to the home CLASS_SESSION pool (adjusting passport would
                # then add/deduct home sessions). The home branch also excludes cross/passport pools.
                et_lower = (entitlement_type or '').lower()
                candidate_qs = MembershipEntitlement.objects.using(alias).select_for_update().filter(membership=membership)
                if 'cross' in et_lower or 'passport' in et_lower:
                    ent = _usable_first(candidate_qs.filter(
                        Q(entitlement_type__icontains='cross') |
                        Q(entitlement_type__icontains='passport')
                    ))
                elif 'personal' in et_lower or 'pt' in et_lower:
                    ent = _usable_first(candidate_qs.filter(
                        Q(entitlement_type__icontains='personal') |
                        Q(entitlement_type__icontains='pt')
                    ))
                elif 'assess' in et_lower:
                    ent = _usable_first(candidate_qs.filter(entitlement_type__icontains='assess'))
                elif 'home' in et_lower or 'session' in et_lower or 'class' in et_lower:
                    ent = _usable_first(candidate_qs.filter(
                        Q(entitlement_type__icontains='class') |
                        Q(entitlement_type__icontains='home') |
                        Q(entitlement_type__icontains='session') |
                        Q(entitlement_type__iexact='CLASS_SESSION')
                    ).exclude(
                        Q(entitlement_type__icontains='cross') | Q(entitlement_type__icontains='passport')
                    ))

            if not ent:
                now_dt = timezone.now()
                end_dt = timezone.make_aware(datetime.combine(membership.end_date, datetime.max.time()))
                ent = MembershipEntitlement.objects.using(alias).create(
                    membership=membership,
                    entitlement_type=entitlement_type or 'CLASS_SESSION',
                    allocated_units=Decimal('0.00'),
                    consumed_units=Decimal('0.00'),
                    is_unlimited=False,
                    valid_from=now_dt,
                    valid_until=end_dt,
                    status='ACTIVE',
                )

            if str(adjust_target or '').upper() == 'CONSUMPTION':
                used = ent.consumed_units or Decimal('0.00')
                new_used = used - units_delta
                if new_used < Decimal('0.00'):
                    raise ValidationError(
                        f"Cannot give back {abs(units_delta)} session(s): only {used} session(s) are marked as used."
                    )
                if not ent.is_unlimited and ent.allocated_units is not None and new_used > ent.allocated_units:
                    raise ValidationError(
                        f"Cannot mark {abs(units_delta)} session(s) as used: only {ent.allocated_units - used} session(s) left."
                    )
                ent.consumed_units = new_used
                if not ent.is_unlimited and ent.allocated_units is not None:
                    if new_used >= ent.allocated_units:
                        ent.status = 'EXHAUSTED'
                    elif ent.status == 'EXHAUSTED':
                        ent.status = 'ACTIVE'
            elif units_delta >= Decimal('0.00'):
                ent.allocated_units = (ent.allocated_units or Decimal('0.00')) + units_delta
                if ent.status == 'EXHAUSTED':
                    ent.status = 'ACTIVE'
            else:
                reduction = abs(units_delta)
                min_allowed = ent.consumed_units or Decimal('0.00')
                if ent.allocated_units is not None and (ent.allocated_units - reduction) < min_allowed:
                    raise ValidationError(
                        f"Cannot reduce allocation by {reduction} units. {ent.consumed_units} unit(s) have already been consumed. "
                        f"Maximum possible reduction is {ent.allocated_units - min_allowed} unit(s)."
                    )
                ent.allocated_units = (ent.allocated_units or Decimal('0.00')) - reduction
                if ent.allocated_units <= min_allowed:
                    ent.status = 'EXHAUSTED'

            ent.save(using=alias, update_fields=['allocated_units', 'consumed_units', 'status', 'updated_at'])
            balance_after = ent.remaining_units

            ledger = MembershipEntitlementLedger.objects.using(alias).create(
                membership_entitlement=ent,
                transaction_type='ADJUSTMENT',
                units=units_delta,
                reason_code=reason_code,
                reason_text=reason_text or f"Manual adjustment of {units_delta} units",
                balance_after=balance_after,
                created_by_user=actor_user,
            )
            if units_delta > Decimal('0.00'):
                cls._reactivate_if_restored(membership, alias, actor=actor_user)
            return ledger

    @classmethod
    def reserve_pt_session(
        cls,
        user_profile: UserProfile,
        appointment_id=None,
        db_alias: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
    ) -> Tuple[Membership, MembershipEntitlement, Decimal]:
        """
        Reserves 1:1 Personal Training entitlement or configurable CREDIT_WALLET PT credits
        from the member's active memberships.
        """
        from django.db.models import Q
        from .services_bookings import BookingWaitlistAttendanceService

        alias = db_alias or get_current_tenant_db_alias() or 'default'
        today = timezone.now().date()
        active_mems = list(
            Membership.objects.using(alias)
            .filter(user_profile=user_profile, status='ACTIVE', end_date__gte=today)
            .filter(Q(start_date__lte=today) | Q(start_date__isnull=True))
            .select_related('package', 'package_version')
            .prefetch_related('entitlements')
            .order_by('end_date', '-created_at')
        )

        # 1. Prefer dedicated PERSONAL_TRAINING_SESSION / PT_SESSION entitlements first
        for m in active_mems:
            pt_ent = m.entitlements.using(alias).filter(
                status='ACTIVE',
                entitlement_type__in=['PERSONAL_TRAINING_SESSION', 'PT_SESSION'],
            ).first()
            if pt_ent and (pt_ent.is_unlimited or (pt_ent.remaining_units or Decimal('0.00')) >= Decimal('1.00')):
                ledger = cls.consume_entitlement(
                    membership=m,
                    entitlement_type=pt_ent.entitlement_type,
                    units=Decimal('1.00'),
                    booking_id=appointment_id,
                    reason_text="Personal Training 1-on-1 appointment booking",
                    created_by_user=actor_user,
                    db_alias=alias,
                )
                if appointment_id:
                    ledger.reference_type = 'APPOINTMENT'
                    ledger.reference_id = appointment_id
                    ledger.save(using=alias, update_fields=['reference_type', 'reference_id'])
                return m, pt_ent, Decimal('1.00')

        # 2. Fallback to Elite CREDIT_WALLET memberships with UI-configured pt_enabled perk
        for m in active_mems:
            perks = BookingWaitlistAttendanceService.get_membership_effective_perks(m, db_alias=alias)
            if not perks.get('pt_enabled'):
                continue
            pt_units = Decimal(str(perks.get('pt_credits_per_session') or '1.00'))
            credit_ent = m.entitlements.using(alias).filter(status='ACTIVE', entitlement_type='CREDIT_WALLET').first()
            if credit_ent and (credit_ent.is_unlimited or (credit_ent.remaining_units or Decimal('0.00')) >= pt_units):
                ledger = cls.consume_entitlement(
                    membership=m,
                    entitlement_type='CREDIT_WALLET',
                    units=pt_units,
                    booking_id=appointment_id,
                    reason_text=f"Elite Personal Training booking ({pt_units} credits)",
                    created_by_user=actor_user,
                    db_alias=alias,
                )
                if appointment_id:
                    ledger.reference_type = 'APPOINTMENT'
                    ledger.reference_id = appointment_id
                    ledger.save(using=alias, update_fields=['reference_type', 'reference_id'])
                return m, credit_ent, pt_units

        raise ValidationError(
            "Personal Training requires an active PT entitlement or a credit package with Personal Training enabled.",
            code="PT_ENTITLEMENT_REQUIRED",
        )

    @classmethod
    def release_pt_session(
        cls,
        membership_id,
        entitlement_id,
        appointment_id,
        db_alias: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
    ) -> Decimal:
        """Restores consumed PT sessions/credits when a PT appointment is cancelled."""
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        if not membership_id or not entitlement_id:
            return Decimal('0.00')
        m = Membership.objects.using(alias).filter(id=membership_id).first()
        ent = MembershipEntitlement.objects.using(alias).filter(id=entitlement_id).first()
        if not m or not ent:
            return Decimal('0.00')

        consumed_sum = Decimal('0.00')
        if appointment_id:
            from django.db.models import Sum
            raw = MembershipEntitlementLedger.objects.using(alias).filter(
                membership_entitlement=ent,
                transaction_type='CONSUMPTION',
                booking_id=appointment_id,
            ).aggregate(total=Sum('units'))['total']
            if raw:
                consumed_sum = abs(Decimal(str(raw)))
        if consumed_sum <= Decimal('0.00'):
            consumed_sum = Decimal('1.00')

        cls.reverse_entitlement(
            membership=m,
            entitlement_type=ent.entitlement_type,
            units=consumed_sum,
            booking_id=appointment_id,
            reason_text="Personal Training appointment cancelled — credits restored",
            created_by_user=actor_user,
            db_alias=alias,
        )
        return consumed_sum

    @classmethod
    def expire_overdue_memberships(
        cls,
        db_alias: Optional[str] = None,
        as_of_date: Optional[date] = None,
        max_scan: int = 500,
    ) -> Dict[str, Any]:
        """
        Transitions overdue ACTIVE memberships (end_date < as_of_date) to EXPIRED,
        expires their active entitlements with ledger entries, and syncs profile status.
        Safe and idempotent for repeated periodic execution.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        cutoff_date = as_of_date or timezone.now().date()
        overdue_ids = list(
            Membership.objects.using(alias)
            .filter(status='ACTIVE', end_date__lt=cutoff_date)
            .order_by('end_date')
            .values_list('id', flat=True)[:max_scan]
        )
        expired_memberships = 0
        expired_entitlements = 0
        errors: list = []

        for mem_id in overdue_ids:
            try:
                with transaction.atomic(using=alias):
                    mem = (
                        Membership.objects.using(alias)
                        .select_for_update()
                        .select_related('user_profile')
                        .filter(id=mem_id)
                        .first()
                    )
                    if not mem or mem.status != 'ACTIVE' or not mem.end_date or mem.end_date >= cutoff_date:
                        continue

                    mem.status = 'EXPIRED'
                    mem.save(using=alias, update_fields=['status', 'updated_at'])
                    expired_memberships += 1

                    MembershipStatusHistory.objects.using(alias).create(
                        membership=mem,
                        from_status='ACTIVE',
                        to_status='EXPIRED',
                        reason_code='AUTO_EXPIRY',
                        reason_text=f"Membership expired automatically after end date {mem.end_date}.",
                        changed_by_user=None,
                    )

                    active_ents = list(
                        mem.entitlements.using(alias)
                        .select_for_update()
                        .filter(status='ACTIVE')
                    )
                    for ent in active_ents:
                        remaining = (
                            Decimal('0.00')
                            if ent.is_unlimited
                            else max(Decimal('0.00'), (ent.allocated_units or Decimal('0.00')) - (ent.consumed_units or Decimal('0.00')))
                        )
                        ent.status = 'EXPIRED'
                        ent.save(using=alias, update_fields=['status', 'updated_at'])
                        expired_entitlements += 1
                        if remaining > Decimal('0.00'):
                            MembershipEntitlementLedger.objects.using(alias).create(
                                membership_entitlement=ent,
                                transaction_type='EXPIRY',
                                units=-remaining,
                                reason_code='TERM_EXPIRED',
                                reason_text=f"Expired {remaining} remaining unit(s) upon membership {mem.membership_number} end date {mem.end_date}.",
                                balance_after=Decimal('0.00'),
                                created_by_user=None,
                            )

                    if mem.user_profile:
                        from django.db.models import Q
                        has_other_live = (
                            Membership.objects.using(alias)
                            .filter(
                                user_profile=mem.user_profile,
                                status__in=['ACTIVE', 'FROZEN'],
                            )
                            .filter(Q(end_date__gte=cutoff_date) | Q(end_date__isnull=True))
                            .exists()
                        )
                        if not has_other_live and mem.user_profile.member_status == 'ACTIVE':
                            mem.user_profile.member_status = 'EXPIRED'
                            mem.user_profile.save(using=alias, update_fields=['member_status', 'updated_at'])
            except Exception as exc:
                logger.error("Failed to expire overdue membership %s on %s: %s", mem_id, alias, exc, exc_info=True)
                errors.append({'membership_id': str(mem_id), 'error': str(exc)})

        return {
            'evaluated': len(overdue_ids),
            'expired_memberships': expired_memberships,
            'expired_entitlements': expired_entitlements,
            'errors': errors,
        }


def link_recent_parq_submission(membership, alias, max_age_days=None):
    """Mark a PENDING membership COMPLETED when the member submitted a PAR-Q recently."""
    from django.conf import settings as dj_settings
    from .models_crm import IntakeSubmission
    if not membership or membership.parq_status == 'COMPLETED' or not membership.user_profile_id:
        return None
    days = max_age_days if max_age_days is not None else int(getattr(dj_settings, 'PARQ_AUTO_LINK_DAYS', 30))
    since = timezone.now() - timedelta(days=days)
    sub = (
        IntakeSubmission.objects.using(alias)
        .filter(user_profile_id=membership.user_profile_id, status='COMPLETED', submitted_at__gte=since)
        .order_by('-submitted_at')
        .first()
    )
    if not sub:
        return None
    membership.parq_status = 'COMPLETED'
    membership.parq_submission = sub
    membership.parq_completed_at = sub.submitted_at
    membership.save(using=alias, update_fields=['parq_status', 'parq_submission', 'parq_completed_at'])
    return sub
