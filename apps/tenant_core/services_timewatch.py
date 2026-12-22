"""
TimeWatch (TWAPI 2.0) client — talks to the ASP.NET Web API gateway that fronts the
HT-Series face/QR turnstiles. Every call is POST + JSON body + `X-Api-Key` header.

Config comes from settings (which read env vars); the key must NEVER be committed:
  TIMEWATCH_API_BASE_URL  e.g. http://156.238.99.79:9600/TimeWatchAPI/
  TIMEWATCH_API_KEY       (set in the prod environment only)

Verified live 2026-12-07 on http://156.238.99.79:9600/TimeWatchAPI/ :
  GetDeviceList -> 9 devices (Andheri/Goregaon/Malad IN/OUT pairs, Online)
  GetPunchData  -> live Face punches (UserID/PunchTime/DeviceID/InOutMode/VerifyMode)

Only the read calls (GetDeviceList, GetPunchData) are used by the punch-sync "logging
half". AddUser/DeleteUser are provided for the registration half and write to live
access-control hardware — do not call them outside a reviewed registration flow.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 20


class TimeWatchError(Exception):
    """Raised for any TWAPI transport/auth/parse failure."""


def _base_url() -> str:
    url = (getattr(settings, 'TIMEWATCH_API_BASE_URL', '') or '').strip()
    if not url:
        raise TimeWatchError('TIMEWATCH_API_BASE_URL is not configured.')
    return url.rstrip('/') + '/'


def _headers() -> dict:
    key = (getattr(settings, 'TIMEWATCH_API_KEY', '') or '').strip()
    if not key:
        raise TimeWatchError('TIMEWATCH_API_KEY is not configured.')
    return {'Content-Type': 'application/json', 'X-Api-Key': key}


def _post(endpoint: str, payload: dict, timeout: int = DEFAULT_TIMEOUT, raise_on_failure: bool = False) -> dict:
    url = _base_url() + endpoint.lstrip('/')
    try:
        resp = requests.post(url, json=payload or {}, headers=_headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise TimeWatchError(f'TWAPI request failed ({endpoint}): {exc}') from exc
    if resp.status_code == 401:
        raise TimeWatchError('TWAPI auth failed (401) — invalid or missing X-Api-Key.')
    try:
        data = resp.json()
    except ValueError:
        raise TimeWatchError(
            f'TWAPI non-JSON response ({endpoint}, HTTP {resp.status_code}): {resp.text[:200]}'
        )
    if isinstance(data, dict) and data.get('Success') is False:
        # TWAPI returns Success=false with a Message for business errors (e.g. no data on reads).
        msg = data.get('Message') or str(data)
        if raise_on_failure:
            raise TimeWatchError(f'TWAPI {endpoint} failed: {msg}')
        logger.debug('TWAPI %s returned Success=false: %s', endpoint, msg)
    return data if isinstance(data, dict) else {}


def get_device_list(serial_number: str = '') -> list:
    """All devices when serial_number is empty. Returns the `Data` list."""
    return _post('GetDeviceList', {'SerialNumber': serial_number or ''}).get('Data', []) or []


def get_punch_data(from_date: str, to_date: str, device_id: str = None, user_id: str = None) -> list:
    """Punches between from_date/to_date ('yyyy-mm-dd', inclusive). Returns the `Data` list.
    Each punch: {UserID, PunchTime, DeviceID (serial), InOutMode, VerifyMode}."""
    payload = {'FromDate': from_date, 'ToDate': to_date}
    if device_id:
        payload['DeviceID'] = device_id
    if user_id:
        payload['UserID'] = user_id
    return _post('GetPunchData', payload).get('Data', []) or []


# --- registration half (writes to live hardware; not used by the logging half) -------------

def add_user(user_id, name: str, device_id: str, access_from: str = None,
             access_to: str = None, card: str = None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Register/update a user on a device. device_id = device serial.
    access_from/access_to: 'yyyy-mm-dd HH:mm' device-side access window. card: QR/card number."""
    payload = {'UserID': str(user_id), 'Name': name, 'DeviceID': device_id}
    if access_from:
        payload['AccesstimeFrom'] = access_from
    if access_to:
        payload['AccesstimeTo'] = access_to
    if card:
        payload['Card'] = card
    return _post('AddUser', payload, timeout=timeout, raise_on_failure=True)


def delete_user(user_id, device_id: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Remove a user from a device. device_id = device serial."""
    return _post('DeleteUser', {'UserID': str(user_id), 'DeviceID': device_id}, timeout=timeout, raise_on_failure=True)
