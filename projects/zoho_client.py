"""
Read-only client for Zoho CRM (LEAD-1). The only place PMS calls Zoho; the inbound deal
webhook (zoho_deal_closed_webhook) is separate and does not use this file.

ONE PUBLIC FUNCTION: coql_select(query) runs a COQL select and returns every row. There is
no write path: the function refuses anything but a select, and the connection's scopes are
read scopes only (ZohoCRM.coql.READ, modules.leads.READ, modules.deals.READ).

SECRETS (L3). ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET and ZOHO_REFRESH_TOKEN come from the
environment. They and the access token are sent in a request body or header, never in a
URL, because an HTTP library may put a URL in an error text or a log line. Every failure
is a ZohoError whose text is one of the fixed reasons below: no secret, no token, no part
of Zoho's answer and no exception text ever reaches the console or the log.

FAILURE (L11). A timeout, a dropped connection (Zuber, 30 Dec), a 429 or a 5xx is tried once
more after RETRY_WAIT_SECONDS; a second try is safe because this client only reads.
Anything else, or a second failure, raises. The caller then has no rows at all: a page that
fails after others succeeded never returns a partial list.
"""
import time

import requests
from django.conf import settings

# Both hosts are constants (L3): the credentials can only ever be sent to Zoho India.
TOKEN_URL = 'https://accounts.zoho.in/oauth/v2/token'
COQL_URL = 'https://www.zohoapis.in/crm/v8/coql'

TIMEOUT_SECONDS = 10       # as every other outbound call in PMS (notifications.py)
RETRY_WAIT_SECONDS = 5
PAGE_SIZE = 2000           # the most COQL returns in one call; the query's own limit
MAX_ROWS = 10000           # L1: reaching it with more to come is an error, never a cut
OFFSET = '{offset}'        # where the query takes each page's offset

SETTING_NAMES = ('ZOHO_CLIENT_ID', 'ZOHO_CLIENT_SECRET', 'ZOHO_REFRESH_TOKEN')

# Zoho's error codes that tell Zuber what to fix, in our words. Only these known codes are
# recognised; the code or message Zoho sent is never printed.
_REASONS = {
    'OAUTH_SCOPE_MISMATCH': 'the Zoho connection is missing a read scope (coql, leads or deals)',
    'INVALID_TOKEN': 'Zoho did not accept the access token',
    'NO_PERMISSION': 'the Zoho user may not read these records',
    'INVALID_QUERY': 'Zoho refused the query (check ZOHO_LEAD_NEXT_ACTION_FIELD, if set)',
    'SYNTAX_ERROR': 'Zoho refused the query (check ZOHO_LEAD_NEXT_ACTION_FIELD, if set)',
}


class ZohoError(Exception):
    """A read that did not succeed. str() is a fixed reason, safe to print and log."""


def coql_select(query):
    """Every row of one COQL select, as Zoho returns them.

    `query` must contain the marker {offset} in its limit clause ("limit {offset}, 2000");
    it is run once per page while Zoho says there are more records. Raises ZohoError.
    """
    # The read-only rule in code, not only in the scopes: nothing but a select is sent.
    if not query.startswith('select ') or OFFSET not in query:
        raise ValueError('coql_select takes a paged select only')
    token = _access_token()
    rows = []
    for offset in range(0, MAX_ROWS, PAGE_SIZE):
        page, more = _page(query.replace(OFFSET, str(offset)), token)
        rows += page
        if not more:
            return rows
        if not page:
            # "More to come" with nothing in the page: the list cannot be completed.
            raise ZohoError('Zoho sent an incomplete list')
    raise ZohoError(f'more than {MAX_ROWS:,} leads, which is over the limit of one read')


def _access_token():
    """A fresh one-hour access token, kept in memory for this run only."""
    values = {name: (getattr(settings, name, '') or '').strip() for name in SETTING_NAMES}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ZohoError(f'not set: {", ".join(missing)}')
    response = _post(TOKEN_URL, 'the Zoho login', data={
        'grant_type': 'refresh_token',
        'client_id': values['ZOHO_CLIENT_ID'],
        'client_secret': values['ZOHO_CLIENT_SECRET'],
        'refresh_token': values['ZOHO_REFRESH_TOKEN'],
    })
    # Zoho can refuse a login with HTTP 200 and an "error" key, so the token itself is
    # what is checked, not only the status.
    token = _json(response).get('access_token')
    if response.status_code != 200 or not isinstance(token, str) or not token:
        raise ZohoError('Zoho refused the login (check ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET '
                        'and ZOHO_REFRESH_TOKEN)')
    return token


def _page(query, token):
    """(rows, more to come) of one page."""
    response = _post(COQL_URL, 'the Zoho read', json={'select_query': query},
                     headers={'Authorization': f'Zoho-oauthtoken {token}'})
    if response.status_code == 204:     # no content: nothing matches
        return [], False
    body = _json(response)
    if response.status_code != 200:
        # str(): an unexpected answer may hold anything under "code", even a list.
        raise ZohoError(_REASONS.get(str(body.get('code')),
                                     f'Zoho answered HTTP {response.status_code}'))
    rows, info = body.get('data'), body.get('info')
    if not isinstance(rows, list) or not isinstance(info, dict) \
            or not isinstance(info.get('more_records'), bool):
        # Without a clear "no more records" the list may be cut, so it is not used.
        raise ZohoError('the answer from Zoho could not be read')
    return rows, info['more_records']


def _json(response):
    """The answer as a dict; {} when it is not one. Never raises with the body's text."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _post(url, what, **kwargs):
    """One POST, tried once more after a timeout, a dropped connection, a 429 or a 5xx
    (L11). `from None`, or a raise outside the except: the library's own exception can
    quote the request."""
    for attempt in (1, 2):
        try:
            # No redirects: the credentials go to the two hosts above and nowhere else.
            response = requests.post(url, timeout=TIMEOUT_SECONDS, allow_redirects=False,
                                     **kwargs)
            failure = None
            if response.status_code == 429 or response.status_code >= 500:
                failure = f'{what} failed twice: HTTP {response.status_code}'
        except requests.Timeout:
            failure = f'{what} timed out twice'
        except (requests.ConnectionError, requests.exceptions.ChunkedEncodingError):
            # Chunked: the connection dropped while the answer was arriving. Timeout is
            # caught first because a connect timeout is also a ConnectionError.
            failure = f'{what} failed twice: the connection dropped'
        except requests.RequestException:
            raise ZohoError(f'{what} failed') from None
        if failure is None:
            return response
        if attempt == 1:
            time.sleep(RETRY_WAIT_SECONDS)
    raise ZohoError(failure)
