import hashlib
import logging

from django.conf import settings
from django.core.cache import caches
# reverse() resolves the URLconf only when called, so this import loads nothing from
# projects and is not circular (views imports this module).
from django.urls import reverse

logger = logging.getLogger(__name__)


def get_supabase_client(storage_timeout=None):
    """
    Build and return an authenticated Supabase client from Django settings.
    Settings read SUPABASE_URL / SUPABASE_KEY through python-decouple, which checks
    os.environ before .env, so Railway's variables still win and a local .env works.
    Raises ValueError if SUPABASE_URL or SUPABASE_KEY are not set — prevents
    silent failures where uploads appear to succeed but go nowhere.
    The supabase package is imported here (not at module level) so that the app
    can start and run migrations even when the package is not installed.

    `storage_timeout` (seconds) caps every storage call made through this client.
    Omitted, the library default applies (20 s) — what every uploader already used.
    STOR-B1a's signer passes SIGN_TIMEOUT_SECONDS so a slow storage service cannot
    hold a page render for 20 s.
    """
    url = settings.SUPABASE_URL
    key = settings.SUPABASE_KEY
    if not url or not key:
        raise ValueError("SUPABASE_URL and SUPABASE_KEY must be configured")
    # import inside function so missing supabase package raises at call time, not import time
    from supabase import create_client
    if storage_timeout is None:
        return create_client(url, key)
    # Lazy for the same reason as create_client above (no circular import involved).
    from supabase import ClientOptions
    return create_client(url, key,
                         options=ClientOptions(storage_client_timeout=storage_timeout))


#: STOR-B1b (Q6): the open-view kind (views._FILE_OPEN_KINDS) for each model whose rows
#: vendor_order_document_url() links, by Django model_name.
_OPEN_VIEW_KIND_BY_MODEL = {
    'vendororderdocument': 'order',
    'approvalattachment':  'approval',
}


def vendor_order_document_url(doc):
    """
    The link every page draws for a VendorOrderDocument (PO, PI, invoice) or an
    ApprovalAttachment (a round's file, a proxy's evidence, a bill's photo): PMS's open
    view, files/order/<pk>/ or files/approval/<pk>/.

    STOR-B1b (19 Dec 2026): this was the public storage link, and this function was kept
    as the single place to switch it — so the order page, the payments queue and the
    approval page changed with this body and nothing else. The open view checks who is
    asking, logs the open and redirects to a five-minute signed link (ST9), so nothing a
    page draws stops working when the bucket's Public switch goes off (ST1).

    The kind comes from the row's model (Q6). Any other object raises TypeError: a
    guessed kind would point the link at a different table's row with the same id —
    another file, under another permission check. The name stays, though it now serves
    approval attachments too, so its three callers are untouched.

    No database query and no storage call: reverse() only.
    """
    kind = _OPEN_VIEW_KIND_BY_MODEL.get(
        getattr(getattr(type(doc), '_meta', None), 'model_name', None))
    if kind is None:
        raise TypeError(
            f'vendor_order_document_url() links VendorOrderDocument or ApprovalAttachment '
            f'rows, not {type(doc).__name__}')
    return reverse('file_open', args=[kind, doc.pk])


# ---------------------------------------------------------------------------
# STOR-B1a (19 Dec 2026): signed links for task files, project documents and
# checklist photos — all three live in settings.SUPABASE_BUCKET.
# ---------------------------------------------------------------------------
# The bucket is still Public (ST1); these links are what every page shows from now on,
# so switching Public off later breaks nothing. NEVER fall back to a row's stored public
# file_url / photo_url when signing fails: that would hide the failure until the day
# Public is switched off, which is exactly when it must not surface for the first time.

#: Click-to-open (files/<kind>/<pk>/): the link the browser is redirected to (ST9).
OPEN_LINK_SECONDS = 300
#: Photos drawn inline on a page (ST9).
INLINE_LINK_SECONDS = 3600
#: How long an inline link stays in the cache: 50 of its 60 minutes, so a link served
#: from the cache always has at least 10 minutes left when the page reaches the browser.
INLINE_CACHE_SECONDS = 3000
#: Cap on one signing call (Q6). Past it the page still renders and says
#: "Couldn't load — open in PMS".
SIGN_TIMEOUT_SECONDS = 5
#: settings.CACHES alias (see the note there).
SIGNED_LINK_CACHE = 'signed_links'


def sign_paths(paths, expires_in, bucket=None):
    """Sign every path in ONE storage call. Returns {path: signed URL or None}.

    One POST (storage3 create_signed_urls) whatever the number of paths; an empty list
    makes no call at all. Paths go to storage exactly as stored — raw, never
    URL-encoded: create_signed_urls sends them in a JSON body and storage builds the
    encoded link itself, so a space or a non-ASCII letter in a file name signs as is.

    A path maps to None when its item came back with an error (e.g. the object is
    missing) or the whole call failed — a timeout, storage down, or a reply that is not
    the list storage3 documents (which is also what a test's MagicMock client returns,
    so a test that patches get_supabase_client() never reaches the network).
    """
    bucket = bucket or settings.SUPABASE_BUCKET
    # dict.fromkeys keeps the order and drops repeats and blanks: one entry per object.
    wanted = list(dict.fromkeys(p for p in paths if p))
    links = dict.fromkeys(wanted)
    if not wanted:
        return links
    try:
        client = get_supabase_client(storage_timeout=SIGN_TIMEOUT_SECONDS)
        items = client.storage.from_(bucket).create_signed_urls(wanted, expires_in)
    except Exception as exc:   # any failure: every path maps to None, the page still renders
        logger.warning('Signing %d storage path(s) failed: %s', len(wanted), type(exc).__name__)
        return links
    if not isinstance(items, list):
        logger.warning('Signing %d storage path(s) returned %s, not a list',
                       len(wanted), type(items).__name__)
        return links
    for item in items:
        if not isinstance(item, dict) or item.get('error'):
            continue
        path = item.get('path')
        url = item.get('signedURL') or item.get('signedUrl')
        # Matched on the path storage echoes back, not on position, so a reply that
        # skips or reorders an item can never hand one file's link to another.
        if path in links and isinstance(url, str) and url:
            links[path] = url
    return links


def _inline_cache_key(bucket, path):
    """(bucket, path, lifetime) as a cache key. Hashed because a stored path may hold
    spaces or non-ASCII letters, which cache backends warn about in keys."""
    digest = hashlib.sha256(f'{bucket}\0{path}'.encode('utf-8')).hexdigest()
    return f'stor-sign:{digest}:{INLINE_LINK_SECONDS}'


def inline_links(paths, bucket=None):
    """One-hour links for photos drawn on a page: {path: URL or None}.

    Cached links are reused; only the misses are signed, all in one call through
    sign_paths(), so a page costs at most ONE storage call and none when every photo is
    already cached or it has no photo. No database query: the cache is in memory.
    Failures are not cached, so the next render asks again.
    """
    bucket = bucket or settings.SUPABASE_BUCKET
    wanted = list(dict.fromkeys(p for p in paths if p))
    if not wanted:
        return {}
    cache = caches[SIGNED_LINK_CACHE]
    keys = {path: _inline_cache_key(bucket, path) for path in wanted}
    cached = cache.get_many(list(keys.values()))
    links = {path: cached.get(key) for path, key in keys.items()}
    missing = [path for path, url in links.items() if not url]
    if missing:
        signed = sign_paths(missing, INLINE_LINK_SECONDS, bucket)
        links.update(signed)
        cache.set_many({keys[path]: url for path, url in signed.items() if url},
                       timeout=INLINE_CACHE_SECONDS)
    return links


def open_link(path, bucket=None):
    """A fresh five-minute link for one click-to-open, or None on failure. Never cached:
    each open is checked and logged on its own (ST3), so each gets its own link."""
    if not path:
        return None
    return sign_paths([path], OPEN_LINK_SECONDS, bucket).get(path)
