"""Mobile Package History: single endpoint returning all memberships with an inline signed invoice_url each,
plus a public endpoint that renders the invoice as a PDF."""
import io
import uuid
from decimal import Decimal
from html import escape
from django.http import HttpResponse
from django.core import signing
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from rest_framework import status

from .models_commerce import MemberInvoice, OrderItem, PaymentTransaction
from .models_memberships import Membership, MembershipEntitlement
from .views_mobile import _resolve_mobile_tenant_and_db, _get_or_create_user_profile
from .context import get_tenant_db_alias, set_tenant_db_alias

INVOICE_SALT = 'sweat.invoice.v1'
MAX_AGE = 60 * 60 * 24 * 60  # 60 days


def _sign(invoice_id, alias):
    return signing.dumps({'i': str(invoice_id), 'a': alias}, salt=INVOICE_SALT)


def _member_name(profile):
    if not profile:
        return 'Member'
    v = getattr(profile, 'full_name', None)
    if v:
        return v
    u = getattr(profile, 'user', None)
    if u:
        fn = (getattr(u, 'full_name', None) or '').strip()
        if fn:
            return fn
        nm = ' '.join(p for p in [getattr(u, 'first_name', '') or '', getattr(u, 'last_name', '') or ''] if p).strip()
        if nm:
            return nm
    return 'Member'


def _invoice_for_order(alias, order):
    if not order:
        return None
    inv = MemberInvoice.objects.using(alias).filter(order=order).order_by('-issued_at').first()
    if inv:
        return inv
    return MemberInvoice.objects.using(alias).create(
        invoice_number=f"INV-{uuid.uuid4().hex[:8].upper()}",
        order=order, user_profile=order.user_profile, branch=order.branch,
        subtotal=order.subtotal or Decimal('0.00'),
        discount_amount=order.discount_amount or Decimal('0.00'),
        reward_amount=getattr(order, 'reward_amount', Decimal('0.00')) or Decimal('0.00'),
        tax_amount=order.tax_amount or Decimal('0.00'),
        total_amount=order.total_amount or Decimal('0.00'),
        currency=order.currency or 'INR',
        status='PAID' if order.status == 'PAID' else 'ISSUED',
        issued_at=timezone.now())


class MobileMembershipHistoryView(APIView):
    """GET /api/v1/mobile/memberships/history/ -> [{...membership..., invoice_url}]."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = get_tenant_db_alias() or 'default'
        set_tenant_db_alias(alias)
        profile = _get_or_create_user_profile(request.user, alias)
        today = timezone.now().date()
        mems = (Membership.objects.using(alias)
                .filter(user_profile=profile)
                .select_related('package', 'source_order', 'home_branch')
                .order_by('-start_date', '-created_at'))
        out = []
        for m in mems:
            total = 0.0
            used = 0.0
            unlimited = False
            is_credit_based = False
            for e in MembershipEntitlement.objects.using(alias).filter(membership=m):
                et_low = (getattr(e, 'entitlement_type', '') or '').lower()
                if 'credit' in et_low or 'wallet' in et_low:
                    is_credit_based = True
                if getattr(e, 'is_unlimited', False):
                    unlimited = True
                    continue
                total += float(getattr(e, 'allocated_units', 0) or 0)
                used += float(getattr(e, 'consumed_units', 0) or 0)
            total = round(total, 2)
            used = round(used, 2)
            rem = round(max(0.0, total - used), 2)
            total_disp = int(total) if total == int(total) else total
            used_disp = int(used) if used == int(used) else used
            rem_disp = int(rem) if rem == int(rem) else rem
            # Expired package: reactivation eligibility + pricing for the app (null when not expired)
            _is_exp = m.status == 'EXPIRED' or bool(m.end_date and m.end_date < today)
            _react = None
            if _is_exp and m.status not in ('CANCELLED', 'TERMINATED', 'REFUNDED'):
                try:
                    from .services_memberships import MembershipLifecycleService
                    _react = MembershipLifecycleService.reactivation_info_for_app(m, db_alias=alias)
                except Exception:
                    _react = None
            inv = _invoice_for_order(alias, getattr(m, 'source_order', None))
            invoice_url = None
            invoice_number = None
            if inv:
                invoice_number = inv.invoice_number
                base = request.build_absolute_uri('/api/v1/mobile/invoice/%s/' % inv.id)
                invoice_url = '%s?token=%s' % (base, _sign(inv.id, alias))
            out.append({
                'id': str(m.id),
                'membership_number': getattr(m, 'membership_number', None),
                'package_name': getattr(m.package, 'name', 'Membership'),
                'status': m.status,
                'is_active': m.status == 'ACTIVE' and (not m.end_date or m.end_date >= today),
                'is_credit_based': is_credit_based,
                'sessions_unlimited': unlimited,
                'sessions_total': total_disp,
                'sessions_used': used_disp,
                'sessions_remaining': rem_disp,
                'sessions_label': 'Unlimited' if unlimited else ('%s / %s used' % (used_disp, total_disp)),
                'start_date': m.start_date.isoformat() if m.start_date else None,
                'end_date': m.end_date.isoformat() if m.end_date else None,
                'branch_name': getattr(m.home_branch, 'name', '') if getattr(m, 'home_branch', None) else '',
                'invoice_number': invoice_number,
                'invoice_url': invoice_url,
                'is_expired': _is_exp,
                'reactivation': _react,
            })
        return Response({'history': out, 'count': len(out)}, status=status.HTTP_200_OK)


class MobileInvoiceRenderView(APIView):
    """GET /api/v1/mobile/invoice/<invoice_id>/?token=...  -> PDF invoice (public, signed)."""
    permission_classes = [AllowAny]

    def get(self, request, invoice_id):
        token = request.query_params.get('token') or ''
        try:
            data = signing.loads(token, salt=INVOICE_SALT, max_age=MAX_AGE)
        except Exception:
            return HttpResponse('Invalid or expired invoice link.', status=403, content_type='text/plain')
        if str(data.get('i')) != str(invoice_id):
            return HttpResponse('Invalid invoice link.', status=403, content_type='text/plain')
        alias = data.get('a') or get_tenant_db_alias() or 'default'
        set_tenant_db_alias(alias)
        inv = (MemberInvoice.objects.using(alias)
               .filter(id=invoice_id).select_related('order', 'user_profile', 'branch').first())
        if not inv:
            return HttpResponse('Invoice not found.', status=404, content_type='text/plain')
        items = list(OrderItem.objects.using(alias).filter(order=inv.order)) if inv.order else []
        html = _render_pdf_html(inv, items)
        # html fallback if requested
        if (request.query_params.get('format') or '').lower() == 'html':
            return HttpResponse(html, content_type='text/html')
        try:
            from xhtml2pdf import pisa
            buf = io.BytesIO()
            pisa.CreatePDF(src=html, dest=buf, encoding='utf-8')
            pdf = buf.getvalue()
            if not pdf:
                raise RuntimeError('empty pdf')
            resp = HttpResponse(pdf, content_type='application/pdf')
            resp['Content-Disposition'] = 'inline; filename="%s.pdf"' % (inv.invoice_number or 'invoice')
            return resp
        except Exception:
            return HttpResponse(html, content_type='text/html')


def _money(v, cur='INR'):
    pre = 'Rs. ' if cur == 'INR' else (cur + ' ')
    try:
        return '%s%0.2f' % (pre, float(v or 0))
    except Exception:
        return '%s0.00' % pre


# --- Seller (SWEAT legal/GST identity). Override via settings.SWEAT_INVOICE_SELLER. ---
def _seller():
    from django.conf import settings as _s
    base = {
        'legal_name': 'SWEATFIT WELLNESS PRIVATE LIMITED',
        'gstin': '27AAKCB0822E1Z1',
        'pan': 'AAKCB0822E',
        'cin': '',
        'address': ('244/1952, Gurunanak Sabha, Motilalnagar RD No 1, '
                    'Near Vibgyor School, Mumbai 400104, Maharashtra'),
        'sac': '999723',
        'state_code': '27',
        'signatory': 'For SWEATFIT WELLNESS PRIVATE LIMITED',
    }
    base.update(getattr(_s, 'SWEAT_INVOICE_SELLER', None) or {})
    return base


def _alias_of(obj):
    return getattr(getattr(obj, '_state', None), 'db', None) or get_tenant_db_alias() or 'default'


def _user_display_name(u):
    if not u:
        return ''
    for attr in ('full_name', 'get_full_name'):
        v = getattr(u, attr, None)
        if callable(v):
            try:
                v = v()
            except Exception:
                v = None
        if v:
            return str(v).strip()
    fn = ' '.join(x for x in [getattr(u, 'first_name', '') or '', getattr(u, 'last_name', '') or ''] if x).strip()
    return fn or (getattr(u, 'username', '') or getattr(u, 'phone', '') or '')


def _member_billing(inv):
    """Resolve (gstin, billing_name) for the customer: order's lead commercial profile first,
    then the member's own stored billing details (UserProfile.address_json['billing'])."""
    order = getattr(inv, 'order', None)
    try:
        lead = getattr(order, 'lead', None) if order else None
        cp = getattr(lead, 'commercial_profile', None) if lead else None
        if cp and (cp.gst_number or '').strip():
            return cp.gst_number.strip(), (cp.billing_name or '').strip()
    except Exception:
        pass
    try:
        aj = getattr(inv.user_profile, 'address_json', None) or {}
        billing = aj.get('billing') or {}
        g = (billing.get('gstin') or '').strip()
        if g:
            return g, (billing.get('billing_name') or '').strip()
    except Exception:
        pass
    return '', ''


def _membership_window(inv):
    try:
        m = Membership.objects.using(_alias_of(inv)).filter(source_order=inv.order).order_by('-created_at').first()
        if m:
            a = m.start_date.strftime('%d %b, %Y') if m.start_date else ''
            e = m.end_date.strftime('%d %b, %Y') if m.end_date else ''
            return a, e
    except Exception:
        pass
    return '', ''


def _payment_rows(inv, cur):
    rows = ''
    try:
        pays = (PaymentTransaction.objects.using(_alias_of(inv))
                .filter(order=inv.order)
                .exclude(status__in=['FAILED', 'INITIATED', 'CANCELLED', 'PENDING'])
                .order_by('created_at'))
        for p in pays:
            d = p.paid_at or p.created_at
            mode = escape((p.payment_method or p.provider or '').upper())
            rows += ('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td align="right">%s</td></tr>'
                     % (d.strftime('%d/%m/%Y') if d else '', escape(p.provider_transaction_id or ''),
                        mode, escape((p.status or '').title()), _money(p.amount, cur)))
    except Exception:
        pass
    if not rows:
        rows = '<tr><td colspan="5" align="center" class="muted">No payments recorded</td></tr>'
    return rows


def _fmt_pct(v):
    q = (Decimal(str(v or 0))).quantize(Decimal('0.01'))
    s = ('%f' % q).rstrip('0').rstrip('.')
    return s or '0'


def _render_pdf_html(inv, items):
    cur = inv.currency or 'INR'
    seller = _seller()
    member = escape(_member_name(inv.user_profile))
    member_id = escape(getattr(inv.user_profile, 'member_number', '') or '')
    branch = escape(getattr(inv.branch, 'name', '') or '')
    order_no = escape(getattr(inv.order, 'order_number', '') or '')
    bill_owner = escape(_user_display_name(getattr(inv.order, 'sold_by_user', None)))
    issued = inv.issued_at.strftime('%d %b, %y') if inv.issued_at else ''
    cust_gstin, _cust_billname = _member_billing(inv)
    activation, expiry = _membership_window(inv)
    sac = escape(seller.get('sac', '999723'))

    # Items table rows: Package | SAC | Activation | Expiry | Rate | Discount | Qty | Amount
    rows = ''
    if items:
        for it in items:
            nm = escape(getattr(it, 'item_name_snapshot', '') or 'Item')
            qty = '%0.0f' % float(getattr(it, 'quantity', 1) or 1)
            unit = _money(getattr(it, 'unit_price_snapshot', 0), cur)
            disc = _money(getattr(it, 'discount_amount', 0), cur)
            amt = _money(getattr(it, 'total_amount', 0), cur)
            rows += ('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td align="right">%s</td>'
                     '<td align="right">%s</td><td align="center">%s</td><td align="right">%s</td></tr>'
                     % (nm, sac, escape(activation), escape(expiry), unit, disc, qty, amt))
    else:
        rows = ('<tr><td>Membership</td><td>%s</td><td>%s</td><td>%s</td><td align="right">%s</td>'
                '<td align="right">%s</td><td align="center">1</td><td align="right">%s</td></tr>'
                % (sac, escape(activation), escape(expiry), _money(inv.subtotal, cur),
                   _money(inv.discount_amount, cur), _money(inv.total_amount, cur)))

    # GST split (intra-state, single Maharashtra GSTIN -> CGST + SGST). Taxable = total - tax.
    tax = Decimal(str(inv.tax_amount or 0))
    total = Decimal(str(inv.total_amount or 0))
    taxable = total - tax
    half_tax = (tax / Decimal('2')).quantize(Decimal('0.01'))
    rate_each = _fmt_pct((tax / taxable * 100 / 2) if taxable > 0 else 0)
    paid = Decimal('0')
    try:
        for p in (PaymentTransaction.objects.using(_alias_of(inv)).filter(order=inv.order)
                  .exclude(status__in=['FAILED', 'INITIATED', 'CANCELLED', 'PENDING'])):
            paid += Decimal(str(p.amount or 0))
    except Exception:
        paid = total if inv.status == 'PAID' else Decimal('0')
    balance = total - paid

    cust_gstin_row = ('<tr><td><b>Member GSTIN:</b> %s</td><td></td></tr>' % escape(cust_gstin)) if cust_gstin else ''
    pay_rows = _payment_rows(inv, cur)

    return """<!doctype html><html><head><meta charset="utf-8"><style>
@page { size: a4; margin: 1.3cm; }
body { font-family: Helvetica; color: #1a1a1a; font-size: 10px; }
.brand { font-size: 20px; font-weight: bold; color: #c0202a; }
.legal { font-size: 12px; font-weight: bold; }
.muted { color: #666; font-size: 9px; }
.big { font-size: 20px; font-weight: bold; }
table { width: 100%%; border-collapse: collapse; }
.meta td { padding: 2px 0; font-size: 10px; vertical-align: top; }
.items th { background-color: #1a1a2e; color: #fff; text-align: left; padding: 6px 6px; font-size: 9px; }
.items td { padding: 6px 6px; border-bottom: 1px solid #eee; font-size: 9px; }
.tot td { padding: 3px 6px; color: #333; }
.grand td { font-size: 12px; font-weight: bold; color: #111; border-top: 1px solid #999; }
.pay th { background:#f3f3f3; border:1px solid #ccc; padding:5px; font-size:8.5px; text-align:left; }
.pay td { border:1px solid #ddd; padding:5px; font-size:8.5px; }
.tag { font-weight: bold; }
.ft { color: #aaa; font-size: 8px; text-align: center; margin-top: 16px; }
</style></head><body>
<table><tr>
  <td width="60%%">
    <div class="brand">SWEAT</div>
    <div class="legal">%(legal)s</div>
    <div class="muted">%(address)s</div>
    <div class="muted"><b>GSTIN:</b> %(gstin)s &nbsp; <b>PAN:</b> %(pan)s</div>
    <div class="muted"><b>CIN:</b> %(cin)s</div>
  </td>
  <td align="right" valign="top">
    <div class="big">Tax Invoice</div>
    <div class="muted">%(inv_no)s</div>
    <div class="tag">%(status)s</div>
    <div class="muted"><b>Invoice Date:</b> %(issued)s</div>
    <div class="muted"><b>Bill Owner:</b> %(bill_owner)s</div>
    <div class="muted">%(branch)s</div>
  </td>
</tr></table>
<br/>
<table class="meta">
  <tr><td><b>Bill To</b></td><td align="right"><b>Order:</b> %(order_no)s</td></tr>
  <tr><td><b>Name:</b> %(member)s</td><td></td></tr>
  <tr><td><b>Member ID:</b> %(member_id)s</td><td></td></tr>
  %(cust_gstin_row)s
</table>
<br/>
<table class="items">
  <tr><th># Package</th><th>SAC Code</th><th>Activation Date</th><th>Expiry Date</th>
      <th align="right">Rate</th><th align="right">Discount</th><th align="center">Qty</th><th align="right">Amount</th></tr>
  %(rows)s
</table>
<br/>
<table><tr><td width="55%%"></td><td>
<table class="tot">
  <tr><td align="right">Sub Total</td><td align="right" width="110">%(subtotal)s</td></tr>
  <tr><td align="right">CGST %(rate_each)s%%</td><td align="right">%(half_tax)s</td></tr>
  <tr><td align="right">SGST %(rate_each)s%%</td><td align="right">%(half_tax)s</td></tr>
  <tr class="grand"><td align="right">Total</td><td align="right">%(total)s</td></tr>
  <tr><td align="right">Payment Made</td><td align="right">%(paid)s</td></tr>
  <tr><td align="right">Balance Due</td><td align="right">%(balance)s</td></tr>
</table>
</td></tr></table>
<br/>
<div class="muted"><b>Payments Received</b></div>
<table class="pay">
  <tr><th>Date</th><th>Payment ID</th><th>Payment Mode</th><th>Payment Status</th><th align="right">Amount</th></tr>
  %(pay_rows)s
</table>
<br/><br/>
<table><tr>
  <td class="muted"><b>Terms &amp; Conditions</b><br/>%(signatory)s<br/>Authorised Signatory: -</td>
  <td align="right" class="muted" valign="bottom">Member's Signature: -</td>
</tr></table>
<div class="ft">This is a computer-generated invoice.</div>
</body></html>""" % {
        'legal': escape(seller['legal_name']), 'address': escape(seller['address']),
        'gstin': escape(seller['gstin']), 'pan': escape(seller['pan']), 'cin': escape(seller.get('cin', '') or '-'),
        'signatory': escape(seller.get('signatory', '')),
        'inv_no': escape(inv.invoice_number or ''), 'order_no': order_no, 'issued': escape(issued),
        'member': member, 'member_id': member_id, 'branch': branch, 'bill_owner': bill_owner,
        'status': escape(inv.status or ''), 'cust_gstin_row': cust_gstin_row, 'rows': rows,
        'subtotal': _money(taxable, cur), 'rate_each': rate_each, 'half_tax': _money(half_tax, cur),
        'total': _money(total, cur), 'paid': _money(paid, cur), 'balance': _money(balance, cur),
        'pay_rows': pay_rows,
    }


class WebOrderInvoiceView(APIView):
    """GET /api/v1/tenant/invoice/order/<order_id>/ -> PDF invoice (authenticated CRM/web)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):
        from .models_commerce import Order
        alias = get_tenant_db_alias() or 'default'
        set_tenant_db_alias(alias)
        order = Order.objects.using(alias).filter(id=order_id).first()
        if not order:
            return HttpResponse('Order not found.', status=404, content_type='text/plain')
        inv = _invoice_for_order(alias, order)
        items = list(OrderItem.objects.using(alias).filter(order=order))
        html = _render_pdf_html(inv, items)
        if (request.query_params.get('format') or '').lower() == 'html':
            return HttpResponse(html, content_type='text/html')
        try:
            from xhtml2pdf import pisa
            buf = io.BytesIO()
            pisa.CreatePDF(src=html, dest=buf, encoding='utf-8')
            pdf = buf.getvalue()
            if not pdf:
                raise RuntimeError('empty pdf')
            resp = HttpResponse(pdf, content_type='application/pdf')
            resp['Content-Disposition'] = 'inline; filename="%s.pdf"' % (inv.invoice_number or 'invoice')
            return resp
        except Exception:
            return HttpResponse(html, content_type='text/html')


class WebInvoiceRenderView(APIView):
    """GET /api/v1/tenant/invoice/<invoice_id>/ -> PDF invoice by invoice id (authenticated CRM/web)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, invoice_id):
        alias = get_tenant_db_alias() or 'default'
        set_tenant_db_alias(alias)
        inv = (MemberInvoice.objects.using(alias)
               .filter(id=invoice_id).select_related('order', 'user_profile', 'branch').first())
        if not inv:
            return HttpResponse('Invoice not found.', status=404, content_type='text/plain')
        items = list(OrderItem.objects.using(alias).filter(order=inv.order)) if inv.order else []
        html = _render_pdf_html(inv, items)
        if (request.query_params.get('format') or '').lower() == 'html':
            return HttpResponse(html, content_type='text/html')
        try:
            from xhtml2pdf import pisa
            buf = io.BytesIO()
            pisa.CreatePDF(src=html, dest=buf, encoding='utf-8')
            pdf = buf.getvalue()
            if not pdf:
                raise RuntimeError('empty pdf')
            resp = HttpResponse(pdf, content_type='application/pdf')
            resp['Content-Disposition'] = 'inline; filename="%s.pdf"' % (inv.invoice_number or 'invoice')
            return resp
        except Exception:
            return HttpResponse(html, content_type='text/html')
