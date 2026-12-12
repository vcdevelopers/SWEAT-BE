"""
Gate (TimeWatch turnstile) health -> PulseCube.

Every couple of minutes ask the TimeWatch gateway for each gate's status. A gate that has not
been connected for GATE_OFFLINE_ALERT_MIN minutes raises one OPEN PulseCube item (admins get the
sound / browser alert); while it stays offline the same item is updated (no repeat alerts); when
the gate is back the item is resolved automatically. If the gateway itself cannot be reached,
one GATE_SERVER_UNREACHABLE item is raised instead.

Why it matters: a disconnected gate never receives new class QRs, so members booked after the
drop are refused at the door ("Please try again later").
"""
import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

IST = timezone.get_fixed_timezone(330)


def _offline_after_min():
    return int(getattr(settings, 'GATE_OFFLINE_ALERT_MIN', 5))


def _parse_last(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s)[:19])
        return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt
    except ValueError:
        return None


def _open_event(alias, org, reason, key):
    from .models_govern import PulseCubeEvent
    return (PulseCubeEvent.objects.using(alias)
            .filter(organization=org, reason_code=reason, status='OPEN', context__dedupe_key=key)
            .order_by('-last_seen_at').first())


def check_gate_health(alias, now=None):
    from . import services_timewatch as tw
    from .models_devices import TurnstileDevice
    from .services_pulsecube import PulseCubeService

    now = now or timezone.now()
    devices = list(TurnstileDevice.objects.using(alias).filter(is_active=True).exclude(device_serial='')
                   .select_related('branch', 'branch__organization'))
    if not devices:
        return {'devices': 0}
    orgs = {d.branch.organization_id: d.branch.organization for d in devices if d.branch_id}
    out = {'devices': len(devices), 'offline': 0, 'alerted': 0, 'recovered': 0}

    try:
        listing = tw.get_device_list() or []
    except Exception as exc:
        for org in orgs.values():
            PulseCubeService.record_system_event(
                organization=org, reason_code='GATE_SERVER_UNREACHABLE', category='GATES', status='OPEN',
                title='Gate server (TimeWatch)',
                message=('Could not reach the TimeWatch gate server, so no gate can receive new class QRs. '
                         'Check that the TimeWatch PC/service is running. ' + str(exc)[:150]),
                context={'dedupe_key': 'gate_server'}, source='TIMEWATCH', action='GATE_HEALTH', db_alias=alias)
        out['server_unreachable'] = True
        return out
    for org in orgs.values():
        ev = _open_event(alias, org, 'GATE_SERVER_UNREACHABLE', 'gate_server')
        if ev:
            PulseCubeService.resolve(ev, note=f'Gate server reachable again at {now.astimezone(IST):%H:%M}.', db_alias=alias)

    status = {str(d.get('SerialNumber')): d for d in listing if isinstance(d, dict)}
    limit = timedelta(minutes=_offline_after_min())
    for dev in devices:
        info = status.get(dev.device_serial)
        if info is None:
            continue
        last = _parse_last(info.get('LastConnected'))
        offline = str(info.get('Status', '')).lower() != 'online' or (last is not None and now - last > limit)
        org = dev.branch.organization if dev.branch_id else None
        if org is None:
            continue
        key = f'gate:{dev.device_serial}'
        branch_name = dev.branch.name
        if offline:
            out['offline'] += 1
            mins = int((now - last).total_seconds() // 60) if last else None
            if mins is not None and mins < _offline_after_min():
                continue
            since = last.astimezone(IST).strftime('%d %b %H:%M') if last else 'unknown'
            dur = (f'{mins // 60}h {mins % 60}m' if mins and mins >= 60 else f'{mins} min') if mins is not None else ''
            PulseCubeService.record_system_event(
                organization=org, reason_code='GATE_OFFLINE', category='GATES', status='OPEN',
                title=f'{dev.name} gate ({dev.device_serial[-4:]}) - {branch_name}',
                message=(f'{dev.name} ({dev.device_serial}) at {branch_name} is offline since {since}'
                         f'{f" ({dur})" if dur else ""}. New class QRs cannot reach it, so members booked '
                         f'after the drop are refused. Check the studio internet/router and the gate power and cable.'),
                context={'dedupe_key': key, 'device_serial': dev.device_serial, 'branch': branch_name,
                         'direction': dev.direction, 'last_connected': since, 'offline_minutes': mins},
                source='TIMEWATCH', action='GATE_HEALTH', db_alias=alias)
            out['alerted'] += 1
        else:
            ev = _open_event(alias, org, 'GATE_OFFLINE', key)
            if ev:
                PulseCubeService.resolve(ev, note=f'Gate back online at {now.astimezone(IST):%H:%M}.', db_alias=alias)
                out['recovered'] += 1
    return out
