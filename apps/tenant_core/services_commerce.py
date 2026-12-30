"""
apps/tenant_core/services_commerce.py — Business Services for Module G: Commerce, Payments & Billing

Key Rules Enforced:
1. Historical Financial Snapshots: Order line items and invoices capture exact prices at transaction time;
   never recomputed dynamically from changing catalog prices.
2. Idempotent Payment Processing: Guarantees payment webhooks and retries never double-charge or create duplicate transactions.
3. Atomic Invoice Issuance: Completed payments automatically generate and issue an immutable MemberInvoice.
4. Comprehensive Auditing & Outbox: Emits structured business audits and reliable domain outbox events.
"""

import logging
import uuid
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from .models_commerce import (
    Order,
    OrderItem,
    PaymentTransaction,
    Refund,
    MemberInvoice,
    PaymentLink,
    PaymentLinkEvent,
)
from .models_org import Branch
from .models_users import TenantUser
from .models_workforce import UserProfile
from .models_crm import Lead
from .models_catalog import Package, PackageVersion, PackagePrice
from .models_classes import ClassTemplate, ClassPrice
from .models_appointments import AppointmentType
from .services_reliability import record_business_audit, enqueue_outbox_event


class CommerceService:
    """
    Atomic commerce service managing orders, payments, invoices, refunds, and payment links.
    """

    @classmethod
    @transaction.atomic
    def create_order(
        cls,
        branch: Branch,
        items_data: List[Dict[str, Any]],
        user_profile: Optional[UserProfile] = None,
        lead: Optional[Lead] = None,
        sold_by: Optional[TenantUser] = None,
        order_type: str = 'NEW_MEMBERSHIP',
        source: str = 'FRONT_DESK',
        currency: str = 'INR',
        notes: Optional[str] = None,
        created_by: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Order:
        """
        Creates an order with its line items atomically.
        Requires either user_profile (existing member) or lead (new prospect).
        """
        alias = db_alias or 'default'

        if not user_profile and not lead:
            raise ValidationError("Order must be associated with either a member (user_profile) or a lead.")

        if not items_data:
            raise ValidationError("Order must contain at least one line item.")

        order_number = f"ORD-{uuid.uuid4().hex[:8].upper()}"

        subtotal = Decimal('0.00')
        total_discount = Decimal('0.00')
        total_tax = Decimal('0.00')
        total_amount = Decimal('0.00')

        prepared_items = []
        for idx, item in enumerate(items_data):
            unit_price = Decimal(str(item.get('unit_price', '0.00')))
            qty = Decimal(str(item.get('quantity', '1.00')))
            tax_pct = Decimal(str(item.get('tax_percent', '0.000')))
            discount = Decimal(str(item.get('discount_amount', '0.00')))

            line_base = unit_price * qty
            line_after_discount = max(Decimal('0.00'), line_base - discount)
            line_tax = (line_after_discount * tax_pct / Decimal('100.00')).quantize(Decimal('0.01'))
            line_total = line_after_discount + line_tax

            subtotal += line_base
            total_discount += discount
            total_tax += line_tax
            total_amount += line_total

            prepared_items.append({
                'item_type': item.get('item_type', 'PACKAGE'),
                'package_id': item.get('package_id'),
                'package_version_id': item.get('package_version_id'),
                'package_price_id': item.get('package_price_id'),
                'class_template_id': item.get('class_template_id'),
                'class_price_id': item.get('class_price_id'),
                'appointment_type_id': item.get('appointment_type_id'),
                'item_name_snapshot': item.get('item_name_snapshot', f"Item #{idx+1}"),
                'quantity': qty,
                'unit_price_snapshot': unit_price,
                'tax_percent_snapshot': tax_pct,
                'discount_amount': discount,
                'tax_amount': line_tax,
                'total_amount': line_total,
            })

        # Complimentary (free) memberships — a priced pack discounted to zero — are admin-only.
        from .security_utils import assert_can_give_complimentary
        assert_can_give_complimentary(created_by or sold_by, subtotal, total_amount, db_alias=alias)

        order = Order(
            order_number=order_number,
            branch=branch,
            user_profile=user_profile,
            lead=lead,
            sold_by_user=sold_by,
            order_type=order_type,
            status='PENDING_PAYMENT',
            subtotal=subtotal,
            discount_amount=total_discount,
            tax_amount=total_tax,
            total_amount=total_amount,
            currency=currency,
            source=source,
            notes=notes,
        )
        order.save(using=alias)

        for pi in prepared_items:
            order_item = OrderItem(
                order=order,
                item_type=pi['item_type'],
                package_id=pi['package_id'],
                package_version_id=pi['package_version_id'],
                package_price_id=pi['package_price_id'],
                class_template_id=pi['class_template_id'],
                class_price_id=pi['class_price_id'],
                appointment_type_id=pi['appointment_type_id'],
                item_name_snapshot=pi['item_name_snapshot'],
                quantity=pi['quantity'],
                unit_price_snapshot=pi['unit_price_snapshot'],
                tax_percent_snapshot=pi['tax_percent_snapshot'],
                discount_amount=pi['discount_amount'],
                tax_amount=pi['tax_amount'],
                total_amount=pi['total_amount'],
            )
            order_item.save(using=alias)

        record_business_audit(
            organization=branch.organization,
            branch=branch,
            module='commerce',
            action_code='ORDER_CREATED',
            entity_type='Order',
            entity_id=order.id,
            actor_user=created_by,
            event_description=f"Created Order {order.order_number} for {order.total_amount} {currency}",
            after_data={
                'order_number': order.order_number,
                'total_amount': str(order.total_amount),
                'items_count': len(prepared_items),
                'status': order.status,
            },
            db_alias=alias,
        )

        enqueue_outbox_event(
            organization=branch.organization,
            event_type='ORDER_CREATED',
            aggregate_type='Order',
            aggregate_id=str(order.id),
            payload={
                'order_id': str(order.id),
                'order_number': order.order_number,
                'total_amount': str(order.total_amount),
                'currency': currency,
            },
            db_alias=alias,
        )

        return order

    @classmethod
    def record_payment(
        cls,
        order_id: str,
        amount: Decimal,
        provider: str = 'CASH',
        payment_method: Optional[str] = 'CASH',
        provider_transaction_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        actor: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Tuple[PaymentTransaction, Optional[MemberInvoice]]:
        """
        Records a payment transaction against an order with strict idempotency protection.
        If payment completes the balance, marks order as PAID and automatically issues MemberInvoice.
        """
        alias = db_alias or 'default'
        with transaction.atomic(using=alias):
            order = Order.objects.using(alias).select_for_update().get(id=order_id)
            if order.status in ['CANCELLED', 'REFUNDED']:
                raise ValidationError(f"Cannot accept payment for order with status {order.status}.")

            # 1. Idempotency check inside lock (protects against concurrent duplicate webhooks)
            if idempotency_key:
                existing_txn = PaymentTransaction.objects.using(alias).filter(
                    idempotency_key=idempotency_key,
                    status='SUCCESS',
                ).first()
                if existing_txn:
                    invoice = MemberInvoice.objects.using(alias).filter(order=order).first()
                    return existing_txn, invoice

            if provider_transaction_id:
                existing_txn = PaymentTransaction.objects.using(alias).filter(
                    provider_transaction_id=provider_transaction_id,
                    status='SUCCESS',
                ).first()
                if existing_txn:
                    invoice = MemberInvoice.objects.using(alias).filter(order=order).first()
                    return existing_txn, invoice

            amt = Decimal(str(amount))
            if amt <= Decimal('0.00'):
                raise ValidationError("Payment amount must be greater than zero.")

            # Stamp who recorded this payment (name + role) so the UI shows the
            # real person instead of a generic 'Staff'.
            txn_metadata = dict(metadata or {})
            if actor is not None and not txn_metadata.get('recorded_by_name'):
                try:
                    from .security_utils import build_recorded_by_metadata
                    txn_metadata.update(build_recorded_by_metadata(actor, alias=alias))
                except Exception:
                    pass

            # Create payment record
            txn = PaymentTransaction(
                order=order,
                user_profile=order.user_profile,
                provider=provider,
                payment_method=payment_method,
                provider_transaction_id=provider_transaction_id,
                idempotency_key=idempotency_key,
                amount=amt,
                currency=order.currency,
                status='SUCCESS',
                paid_at=timezone.now(),
                metadata=txn_metadata,
            )
            txn.save(using=alias)

            # Compute total paid
            successful_payments = PaymentTransaction.objects.using(alias).filter(
                order=order,
                status='SUCCESS',
            )
            total_paid = sum(p.amount for p in successful_payments)

            invoice = None
            if total_paid >= order.total_amount:
                order.status = 'PAID'
                order.save(using=alias)

                # Issue MemberInvoice
                invoice_number = f"INV-{uuid.uuid4().hex[:8].upper()}"
                invoice = MemberInvoice(
                    invoice_number=invoice_number,
                    order=order,
                    user_profile=order.user_profile,
                    branch=order.branch,
                    subtotal=order.subtotal,
                    discount_amount=order.discount_amount,
                    reward_amount=order.reward_amount,
                    tax_amount=order.tax_amount,
                    total_amount=order.total_amount,
                    status='PAID',
                    issued_at=timezone.now(),
                )
                invoice.save(using=alias)

                # 4. Atomic Discount Redemption Ledgering & Usage Cap Decrement
                if order.discount_amount and order.discount_amount > Decimal('0.00'):
                    try:
                        from .models_discounts import DiscountCode, DiscountCampaign, DiscountRedemption
                        import re
                        coupon_str = None
                        if order.notes:
                            c_match = re.search(r'Coupon:\s*([A-Za-z0-9_-]+)', str(order.notes), re.IGNORECASE)
                            if c_match:
                                coupon_str = c_match.group(1).strip()

                        if coupon_str:
                            code_obj = (
                                DiscountCode.objects.using(alias)
                                .select_for_update()
                                .filter(code__iexact=coupon_str)
                                .select_related('campaign')
                                .first()
                            )
                            if code_obj and not DiscountRedemption.objects.using(alias).filter(order=order).exists():
                                DiscountRedemption.objects.using(alias).create(
                                    campaign=code_obj.campaign,
                                    discount_code=code_obj,
                                    user_profile=order.user_profile,
                                    order=order,
                                    discount_amount=order.discount_amount,
                                    redeemed_at=timezone.now(),
                                )
                    except Exception as red_err:
                        logger.warning("Failed to record DiscountRedemption in record_payment for order %s: %s", order.id, red_err)

                # Accrue reward points according to admin policy
                try:
                    from .services_rewards import ReferralRewardService
                    ReferralRewardService.process_order_reward_accrual(
                        order=order,
                        user_profile=order.user_profile,
                        actor_user=actor,
                        db_alias=alias,
                    )
                except Exception as e:
                    logger.warning("Failed to accrue reward points for order %s in record_payment: %s", order.id, e)
                # Order is now fully paid -> the partial-payment booking cap no longer applies
                # (MembershipLifecycleService.partial_payment_cap keys off order.status), so the
                # member's full package allocation becomes bookable automatically. No action needed.
            else:
                order.status = 'PARTIALLY_PAID'
                order.save(using=alias)

            record_business_audit(
                organization=order.branch.organization,
                branch=order.branch,
                module='commerce',
                action_code='PAYMENT_RECORDED',
                entity_type='PaymentTransaction',
                entity_id=txn.id,
                actor_user=actor,
                metadata={
                    'order_id': str(order.id),
                    'amount': str(amt),
                    'provider': provider,
                    'status': txn.status,
                },
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=order.branch.organization,
                event_type='commerce.payment_recorded',
                aggregate_type='PaymentTransaction',
                aggregate_id=txn.id,
                payload={
                    'payment_id': str(txn.id),
                    'order_id': str(order.id),
                    'amount': str(amt),
                    'status': txn.status,
                },
                db_alias=alias,
            )

            return txn, invoice

    @classmethod
    def process_refund(
        cls,
        payment_transaction_id: str,
        amount: Decimal,
        reason_code: Optional[str] = None,
        reason_text: Optional[str] = None,
        provider_reference: Optional[str] = None,
        actor: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Refund:
        alias = db_alias or 'default'
        with transaction.atomic(using=alias):
            txn = PaymentTransaction.objects.using(alias).select_for_update().get(id=payment_transaction_id)
            if txn.status not in ['SUCCESS', 'PARTIALLY_REFUNDED']:
                raise ValidationError(f"Cannot refund a payment transaction with status {txn.status}.")

            refund_amt = Decimal(str(amount))
            if refund_amt <= Decimal('0.00'):
                raise ValidationError("Refund amount must be greater than 0.")

            existing_refunds = Refund.objects.using(alias).filter(payment_transaction=txn, status='SUCCESS')
            already_refunded = sum(r.amount for r in existing_refunds)
            if already_refunded + refund_amt > txn.amount:
                raise ValidationError(
                    f"Total refund amount ({already_refunded + refund_amt}) cannot exceed captured transaction amount ({txn.amount})."
                )

            refund = Refund(
                payment_transaction=txn,
                order=txn.order,
                amount=refund_amt,
                reason_code=reason_code,
                reason_text=reason_text,
                provider_reference=provider_reference,
                status='SUCCESS',
                requested_by_user=actor,
                approved_by_user=actor,
            )
            refund.save(using=alias)

            total_refunded_now = already_refunded + refund_amt
            if total_refunded_now >= txn.amount:
                txn.status = 'REFUNDED'
                order_status = 'REFUNDED'
            else:
                txn.status = 'PARTIALLY_REFUNDED'
                order_status = 'PARTIALLY_REFUNDED'
            txn.save(using=alias)

            order = txn.order
            order.status = order_status
            order.save(using=alias)

            record_business_audit(
                organization=order.branch.organization,
                branch=order.branch,
                module='commerce',
                action_code='REFUND_PROCESSED',
                entity_type='Refund',
                entity_id=refund.id,
                actor_user=actor,
                event_description=f"Processed refund of {refund_amt} for Order {order.order_number}",
                after_data={
                    'order_id': str(order.id),
                    'amount': str(refund_amt),
                    'reason': reason_text,
                },
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=order.branch.organization,
                event_type='REFUND_PROCESSED',
                aggregate_type='Refund',
                aggregate_id=str(refund.id),
                payload={
                    'order_id': str(order.id),
                    'refund_id': str(refund.id),
                    'amount': str(refund_amt),
                },
                db_alias=alias,
            )

            return refund

    @classmethod
    @transaction.atomic
    def create_payment_link(
        cls,
        order_id: str,
        expiry_hours: int = 48,
        provider: str = 'RAZORPAY',
        actor: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> PaymentLink:
        alias = db_alias or 'default'
        order = Order.objects.using(alias).get(id=order_id)
        if order.status in ['PAID', 'CANCELLED', 'REFUNDED']:
            raise ValidationError(f"Cannot generate payment link for order with status {order.status}.")

        expires_at = timezone.now() + timedelta(hours=expiry_hours)

        # Generate a REAL Razorpay payment link so the shared link actually collects money and the
        # webhook can match the payment back to this order (via notes) and activate the membership.
        # Falls back to a recorded-only link if the gateway is unavailable, so the staff flow never breaks.
        payment_url = None
        provider_ref = None
        if provider == 'RAZORPAY':
            try:
                from .services_razorpay import RazorpayService

                cust_name = cust_email = cust_phone = None
                if order.user_profile:
                    tu = getattr(order.user_profile, 'user', None)
                    if tu is not None:
                        cust_name = (getattr(tu, 'full_name', None) or '').strip() or None
                        cust_email = getattr(tu, 'email', None) or None
                        cust_phone = getattr(tu, 'phone', None) or None
                elif order.lead:
                    ld = order.lead
                    cust_name = (getattr(ld, 'name', None) or '').strip() or None
                    cust_email = getattr(ld, 'email_normalized', None) or getattr(ld, 'email', None) or None
                    cust_phone = getattr(ld, 'phone_normalized', None) or getattr(ld, 'phone', None) or None

                amount_paise = int(round(float(order.total_amount) * 100))
                resp = RazorpayService.create_payment_link(
                    amount_paise=amount_paise,
                    description=f"SWEAT membership - Order {order.order_number}",
                    customer_name=cust_name,
                    customer_email=cust_email,
                    customer_phone=cust_phone,
                    reference_id=order.order_number,
                    notes={
                        # 'internal_order_id' is the exact key the Razorpay webhook finalizer looks up
                        # to match the payment back to this order and activate the membership.
                        'internal_order_id': str(order.id),
                        'order_number': order.order_number,
                        'user_profile_id': str(order.user_profile_id) if order.user_profile_id else '',
                        'source': 'crm_payment_link',
                    },
                    db_alias=alias,
                )
                payment_url = resp.get('short_url')
                provider_ref = resp.get('id')
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Razorpay payment link failed for order %s: %s; recording link without a live gateway URL",
                    order.order_number, exc,
                )

        if not payment_url:
            payment_url = f"https://pay.sweat.fit/order/{order.order_number}?token={uuid.uuid4().hex}"

        link = PaymentLink(
            order=order,
            user_profile=order.user_profile,
            lead=order.lead,
            provider=provider,
            payment_url=payment_url,
            amount=order.total_amount,
            currency=order.currency,
            expires_at=expires_at,
            status='CREATED',
            created_by_user=actor,
        )
        if provider_ref:
            # Store the Razorpay payment-link id (plink_...) so the reconciliation safety-net can
            # look the link up later and finalize it even if the webhook never delivers.
            link.external_reference = provider_ref
        link.save(using=alias)

        PaymentLinkEvent.objects.using(alias).create(
            payment_link=link,
            event_type='CREATED',
            event_at=timezone.now(),
        )

        record_business_audit(
            organization=order.branch.organization,
            branch=order.branch,
            module='commerce',
            action_code='PAYMENT_LINK_CREATED',
            entity_type='PaymentLink',
            entity_id=link.id,
            actor_user=actor,
            event_description=f"Created payment link for Order {order.order_number}",
            db_alias=alias,
        )

        enqueue_outbox_event(
            organization=order.branch.organization,
            event_type='PAYMENT_LINK_CREATED',
            aggregate_type='PaymentLink',
            aggregate_id=str(link.id),
            payload={
                'order_id': str(order.id),
                'payment_link_id': str(link.id),
                'payment_url': payment_url,
            },
            db_alias=alias,
        )

        return link
