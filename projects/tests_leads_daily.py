"""
LEAD-1 — the New Leads daily image: rules and drawing (leads_daily.py), the read-only Zoho
client (zoho_client.py), the event new_leads_daily and its command (send_new_leads).

WHAT THIS PINS (each test fails if its rule is wrong)
    Approved figures  the kit's fixture (docs/leads_daily/leads_fixture.json, made-up names)
                      gives the figures Zuber accepted on 30 Dec: counts, sources,
                      attention, tests and repeats; three needing attention at 9:45 PM
    Rules             converted leads are counted; a Closed Lost deal is lost; a repeat by
                      mobile; a follow-up before creation is no date; due exactly now is not
                      overdue; the counts turn monthly on 1 Feb 2027 and open rows do not
    One page          600 leads stay within 1080 x 1920 and 11 rows; an empty period and a
                      day with no new leads draw
    Names             styled letters are read, Hindi-only and emoji-only become "Name in
                      CRM", and every character painted exists in the font (no empty box)
    Privacy           a phone number or email typed into a name or next step is not drawn;
                      no secret, token, mobile, email, name or remark in output or logs
    Query             both converted and not are asked for; L5's field on, off, invalid
    Source line       never cut: what does not fit is added to "Other" and the counts still
                      add up; a small first letter for "Since 21 Dec" only
    Client            paging, the row limit, one retry, fixed reasons, secrets never in a URL,
                      hosts fixed, selects only
    Command           sends date, new, attention in order; dry run uploads and sends
                      nothing; paused is skipped with exit 0; any Zoho failure sends nothing
                      and exits non-zero; --date and --to

NO NETWORK. requests.post is one object shared by zoho_client and notifications, replaced
by FakeWeb, which answers only Zoho's two addresses and Interakt's and fails on any other.

Run with:
    python manage.py test projects.tests_leads_daily --settings=solarpms.test_settings
"""
import io
import json
import logging
import re
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from . import leads_daily as L
from . import zoho_client as Z
from .models import (Notification, NotificationEventRecipient, NotificationEventSetting,
                     NotificationLog, SystemSettings)
from .notify_admin import add_named_recipient
from .notify_registry import NEW_LEADS_WA_BODY, get_event
from .tests_two_step_completion import _profile

FIXTURE = Path(__file__).resolve().parent.parent / 'docs' / 'leads_daily' / 'leads_fixture.json'
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
EVENT = 'new_leads_daily'
DAY = date(2026, 12, 29)
NOW = datetime(2026, 12, 30, 9, 0, tzinfo=L.IST)
COMMAND = 'projects.management.commands.send_new_leads'
SECRETS = {'ZOHO_CLIENT_ID': 'id-SECRET-1', 'ZOHO_CLIENT_SECRET': 'cs-SECRET-2',
           'ZOHO_REFRESH_TOKEN': 'rt-SECRET-3', 'ZOHO_LEAD_NEXT_ACTION_FIELD': ''}
ACCESS_TOKEN = 'at-SECRET-4'


def fixture_rows():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


_ids = iter(range(1, 10 ** 6))


def lead(**changes):
    """One open lead of the report day as Zoho returns it, with `changes`."""
    row = {'id': str(next(_ids)), 'Full_Name': 'Asha Verma', 'Lead_Source': 'Meta Ads',
           'Lead_Status': 'Contacted', 'City': 'Gurgaon', 'State': 'Haryana',
           'Customer_Type': 'EPC - Residential', 'Capacity_kW': '5', 'Mobile': None,
           'Next_Follow_up': None, 'Latest_Call_Action': None, 'Reason_for_Loss': None,
           'Created_Time': '2026-12-29T10:00:00+05:30', 'Converted__s': False,
           'Converted_Deal.Stage': None, 'Converted_Deal.Next_Action': None,
           'Converted_Deal.Next_Step': None, 'Converted_Deal.Next_Follow_Up': None}
    unknown = set(changes) - set(row)
    assert unknown <= {'Next_Action'}, unknown
    return {**row, **changes}


def deal(stage, **changes):
    return lead(**{'Converted__s': True, 'Lead_Status': 'Pre-Qualified',
                   'Converted_Deal.Stage': stage, **changes})


def painted(report):
    """(image, every text painted on it). Measuring paints nothing."""
    from PIL import ImageDraw
    texts, real = [], ImageDraw.ImageDraw.text

    def text(self, xy, value, *args, **kwargs):
        texts.append(value)
        return real(self, xy, value, *args, **kwargs)
    with mock.patch.object(ImageDraw.ImageDraw, 'text', text):
        image = L.render(report, L.FONTS)
    return image, texts


class RulesTests(SimpleTestCase):

    def test_the_accepted_figures(self):
        d = L.build(fixture_rows(), DAY, NOW)
        self.assertEqual(d['y'], [2, 2, 0, 0, 0])
        self.assertEqual(d['p'], [28, 7, 2, 4, 15])
        self.assertEqual(d['src'], [('Google', 17), ('Meta', 9), ('Other', 1), ('WhatsApp', 1)])
        self.assertEqual((d['attention'], d['tests'], d['reps']), (1, 2, 1))

    def test_at_9_45_pm_three_need_attention(self):
        d = L.build(fixture_rows(), DAY, NOW.replace(hour=21, minute=45))
        self.assertEqual(d['attention'], 3)

    def test_the_params_order(self):
        d = L.build(fixture_rows(), DAY, NOW)
        self.assertEqual(L.whatsapp_params(d, 'URL'), ['URL', '29 Dec 2026', '2', '1'])
        self.assertEqual(L.report_values(d), {'report_day': '29 Dec 2026', 'new_leads': '2',
                                              'attention': '1'})

    def test_converted_leads_are_counted_and_closed_lost_is_lost(self):
        rows = [lead(), deal('Proposal/Price Quote'), deal('Closed Won'), deal('Closed Lost'),
                deal('Closed Lost to Competition'), lead(Lead_Status='Not Qualified'),
                lead(Lead_Status='Lost Lead'), lead(Lead_Status='Junk Lead')]
        d = L.build(rows, DAY, NOW)
        self.assertEqual(d['y'], [8, 1, 2, 4, 1])
        # A won deal is counted, not listed: nothing is left to do on it.
        self.assertEqual(d['n_new'], 2)

    def test_a_repeat_is_the_later_lead_with_the_same_mobile_however_written(self):
        first = lead(Mobile='+91 90000-00001', Created_Time='2026-12-22T10:00:00+05:30')
        d = L.build([lead(Mobile='9000000001'), first, lead(Mobile=None), lead(Mobile=None),
                     lead(Reason_for_Loss='Duplicate Lead')], DAY, NOW)
        self.assertEqual((d['y'][0], d['p'][0], d['reps']), (2, 3, 2))   # no mobile is no repeat

    def test_test_leads_are_not_counted(self):
        d = L.build([lead(Full_Name='Test Lead'), lead(Reason_for_Loss='Testing Lead'), lead()],
                    DAY, NOW)
        self.assertEqual((d['y'][0], d['tests']), (1, 2))

    def test_the_next_action_states(self):
        for due, act, red in (
                (None, 'No follow-up date', True),
                ('2026-12-29T09:59:59+05:30', 'No follow-up date', True),   # before creation
                ('2026-12-30T08:59:59+05:30', 'Overdue', True),
                ('2026-12-30T09:00:00+05:30', 'Call today, 9 AM', False),   # due exactly now
                ('2027-01-02T15:30:00+05:30', 'Call 2 Jan, 3:30 PM', False)):
            with self.subTest(due=due):
                row = L.line(lead(Next_Follow_up=due), NOW)
                self.assertEqual((row['act'], row['red']), (act, red))

    def test_a_deal_uses_its_own_date_and_next_action_else_next_step(self):
        later = {'Converted_Deal.Next_Follow_Up': '2027-01-04T15:00:00+05:30',
                 'Next_Follow_up': '2026-12-29T11:00:00+05:30',
                 'Converted_Deal.Next_Step': 'send quote'}
        row = L.line(deal('Site Visit', **later), NOW)
        self.assertEqual((row['act'], row['act2'], row['st2']),
                         ('Due 4 Jan, 3 PM', 'Send quote', 'Site Visit'))
        row = L.line(deal('Site Visit', **later, **{'Converted_Deal.Next_Action': 'Site visit'}), NOW)
        self.assertEqual(row['act2'], 'Site visit')

    def test_the_counts_turn_monthly_and_open_rows_do_not(self):
        old = lead(Full_Name='January Lead', Created_Time='2027-01-10T10:00:00+05:30')
        new = lead(Full_Name='February Lead', Created_Time='2027-02-01T10:00:00+05:30')
        d = L.build([old], date(2027, 1, 31), datetime(2027, 2, 1, 9, tzinfo=L.IST))
        self.assertEqual((d['label'], d['p'][0]), ('Since 21 Dec', 1))
        d = L.build([old, new], date(2027, 2, 1), datetime(2027, 2, 2, 9, tzinfo=L.IST))
        self.assertEqual((d['label'], d['p'][0], d['src']), ('Feb 2027', 1, [('Meta', 1)]))
        self.assertEqual([r['name'] for r in d['old']], ['January Lead'])
        self.assertEqual(d['attention'], 2)

    def test_the_rows_order(self):
        date_ = '2027-01-02T10:00:00+05:30'
        rows = [lead(Full_Name='Small', Next_Follow_up=date_, Capacity_kW='3'),
                lead(Full_Name='Blank', Next_Follow_up=date_, Capacity_kW=None),
                lead(Full_Name='Ten', Next_Follow_up=date_, Capacity_kW='10'),
                lead(Full_Name='Shop', Next_Follow_up=date_, Capacity_kW='4', Customer_Type='C&I'),
                lead(Full_Name='Red', Capacity_kW='2')]
        self.assertEqual([r['name'] for r in L.build(rows, DAY, NOW)['new']],
                         ['Red', 'Ten', 'Shop', 'Blank', 'Small'])


class QueryTests(SimpleTestCase):

    def test_the_query_always_starts_on_21_dec_and_asks_for_converted_leads_too(self):
        query = L.coql(date(2027, 3, 5))
        self.assertIn("between '2026-12-21T00:00:00+05:30' and '2027-03-05T23:59:59+05:30'", query)
        self.assertIn('((Converted__s = true) or (Converted__s = false))', query)
        self.assertTrue(query.endswith('limit {offset}, 2000'))
        self.assertNotIn('Email', query)
        self.assertNotIn('Description', query)

    def test_the_optional_field_on_off_and_invalid(self):
        self.assertIn('Converted_Deal.Next_Follow_Up from Leads', L.coql(DAY, ''))
        self.assertIn('Converted_Deal.Next_Follow_Up, Next_Action from Leads',
                      L.coql(DAY, ' Next_Action '))
        for bad in ('Next Action', 'a,Email', "x'", 'Converted_Deal.Stage', 'नाम', 'a\nb'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                L.coql(DAY, bad)
        row = lead(Next_Action='Get bill copy', Next_Follow_up='2026-12-31T10:00:00+05:30')
        self.assertEqual(L.line(row, NOW, 'Next_Action')['act2'], 'Get bill copy')
        self.assertEqual(L.line(row, NOW)['act2'], '')


class ImageTests(SimpleTestCase):

    def assertDrawable(self, texts):
        """Every character painted has a glyph in Inter: none can show as an empty box."""
        from PIL import ImageFont
        font = ImageFont.truetype(L.FONTS['r'], 30)

        def shape(char):
            mask = font.getmask(char)
            return mask.size, bytes(mask)
        box = shape('\U0010fffd')      # a character no font has: the empty box itself
        self.assertEqual(shape('आ'), box, 'the check can tell a missing letter')
        for char in set(''.join(texts)) - {' '}:
            self.assertNotEqual(shape(char), box, f'U+{ord(char):04X} has no glyph')

    def test_600_leads_stay_on_one_page_with_11_rows(self):
        names = 'Very Long Customer Name Private Limited Company'
        rows = []
        for i in range(600):
            made = datetime(2026, 12, 21, 8, tzinfo=L.IST) + timedelta(minutes=21 * i)
            due = (None, NOW - timedelta(hours=1), NOW + timedelta(days=3))[i % 3]
            rows.append(lead(Full_Name=f'{names} {i}', Created_Time=made.isoformat(),
                             Capacity_kW=str(i), Customer_Type='C&I',
                             Next_Follow_up=due.isoformat() if due else None))
        d = L.build(rows, DAY, NOW)
        self.assertGreater(d['n_new'], 8)
        self.assertEqual((len(d['new']), len(d['old'])), (8, 3))
        image, texts = painted(d)
        self.assertEqual(image.width, 1080)
        self.assertLessEqual(image.height, 1920)
        self.assertEqual(sum(1 for t in texts if re.fullmatch(r'\+\d+ more:', t)), 2)
        shown = sum(int(re.search(r'\d+', t).group()) for t in texts if t.endswith(' more:'))
        self.assertEqual(shown + 11, d['n_new'] + d['n_old'])

    def width(self, text):
        from PIL import ImageFont
        return ImageFont.truetype(L.FONTS['r'], 27).getlength(text)

    def source_text(self, counts, day=DAY):
        """The Source line drawn for {Zoho source: leads}, and its width."""
        rows = [lead(Lead_Source=s, Created_Time=f'{day}T10:00:00+05:30')
                for s, n in counts.items() for _ in range(n)]
        now = datetime(day.year, day.month, day.day, 9, tzinfo=L.IST) + timedelta(days=1)
        _, texts = painted(L.build(rows, day, now))
        text, = [t for t in texts if t.startswith('Source, ')]
        return text, self.width(text)

    def test_todays_source_line_is_unchanged(self):
        _, texts = painted(L.build(fixture_rows(), DAY, NOW))
        self.assertIn('Source, since 21 Dec: Google 17 · Meta 9 · Other 1 · WhatsApp 1', texts)

    def test_sources_that_do_not_fit_are_added_to_other(self):
        counts = {'Google Ads': 40, 'Meta Ads': 30, 'Justdial': 25, 'WhatsApp': 20, 'Website': 12,
                  'SolarPR': 9, 'Event': 7, 'Cold Call': 5, None: 3}
        text, width = self.source_text(counts)
        self.assertLessEqual(width, L.W - 2 * L.M)
        self.assertNotIn('…', text)
        shown = [part.rsplit(' ', 1) for part in text.split(': ')[1].split(' · ')]
        ranked = [('Google', 40), ('Meta', 30), ('WhatsApp', 20), ('Website', 12), ('Partner', 9),
                  ('Event', 7), ('Cold call', 5), ('Not set', 3)]
        kept = len(shown) - 1
        # The largest, in order; "Other" once, last, holding its own 25 and all the rest.
        self.assertEqual([(k, int(n)) for k, n in shown[:-1]], ranked[:kept])
        self.assertEqual(shown[-1], ['Other', str(25 + sum(n for _, n in ranked[kept:]))])
        self.assertEqual(sum(int(n) for _, n in shown), sum(counts.values()))
        # As many as fit: the same line with the next source named would be too wide.
        longer = ' · '.join(f'{k} {n}' for k, n in ranked[:kept + 1]
                            + [('Other', 25 + sum(n for _, n in ranked[kept + 1:]))])
        self.assertGreater(self.width(f'Source, since 21 Dec: {longer}'), L.W - 2 * L.M)

    def test_only_since_21_dec_starts_with_a_small_letter(self):
        self.assertEqual(self.source_text({'Meta Ads': 1}, date(2027, 9, 14))[0],
                         'Source, Sep 2027: Meta 1')
        self.assertEqual(self.source_text({'Meta Ads': 1}, date(2027, 2, 14))[0],
                         'Source, Feb 2027: Meta 1')
        self.assertEqual(self.source_text({'Meta Ads': 1}, date(2027, 1, 14))[0],
                         'Source, since 21 Dec: Meta 1')

    def test_yesterday_takes_the_rows_earlier_leads_leave(self):
        rows = [lead(Full_Name=f'New {i}') for i in range(20)]
        self.assertEqual(len(L.build(rows, DAY, NOW)['new']), 11)

    def test_an_empty_period_and_a_day_with_no_new_leads_draw(self):
        image, texts = painted(L.build([], DAY, NOW))
        self.assertIn('No new leads yesterday.', texts)
        self.assertIn('No earlier leads open.', texts)
        self.assertLessEqual(image.height, 1920)
        _, texts = painted(L.build([lead(Created_Time='2026-12-23T10:00:00+05:30')], DAY, NOW))
        self.assertIn('No new leads yesterday.', texts)
        self.assertIn('Earlier leads: 1 open', texts)
        _, texts = painted(L.build([lead(Lead_Status='Junk Lead')], DAY, NOW))
        self.assertIn('All 1 are already closed.', texts)

    def test_styled_hindi_and_emoji_names_have_no_empty_boxes(self):
        names = {'ᴀᴍɪᴛ ꜱɪɴɢʜ': 'Amit Singh', '𝓡𝓪𝓿𝓲 𝓚𝓾𝓶𝓪𝓻': 'Ravi Kumar', 'आशा शर्मा': 'Name in CRM',
                 '🌞🌞': 'Name in CRM', 'Neha 🌞 Gupta': 'Neha Gupta', 'आशा Sharma': 'Sharma',
                 'José Núñez': 'José Núñez', None: 'Name in CRM'}
        for given, shown in names.items():
            with self.subTest(shown=shown):
                self.assertEqual(L.name({'Full_Name': given}), shown)
        rows = [lead(Full_Name=n, City='गुड़गांव 🌞', State='हरियाणा') for n in names]
        _, texts = painted(L.build(rows, DAY, NOW))
        self.assertDrawable(texts)

    def test_the_fixture_image_is_drawable_png(self):
        d = L.build(fixture_rows(), DAY, NOW)
        image, texts = painted(d)
        self.assertEqual(image.size, (1080, 1477))      # as the accepted sample
        self.assertDrawable(texts)
        self.assertTrue(L.render_png(d).startswith(PNG_SIGNATURE))

    def test_a_phone_number_or_email_typed_into_a_text_is_not_drawn(self):
        rows = [lead(Full_Name='Ravi 98765 43210'), lead(Full_Name='ravi.k@example.com'),
                lead(Full_Name='+91-98765-43211'), lead(City='Delhi 9876543212'),
                deal('Site Visit', **{'Converted_Deal.Next_Step': 'Call 9876543213',
                                      'Converted_Deal.Next_Follow_Up': '2027-01-04T15:00:00+05:30'})]
        _, texts = painted(L.build(rows, DAY, NOW))
        drawn = '\n'.join(texts)
        self.assertNotIn('@', drawn)
        self.assertNotRegex(re.sub(r'[\s-]', '', drawn), r'98765|4321')
        self.assertIn('Ravi', texts)
        self.assertIn('Call', texts)
        self.assertEqual(L.clean('Plot 1234567, 180 kW'), 'Plot 1234567, 180 kW')


# ---------------------------------------------------------------------------
# The client and the command, with the web faked
# ---------------------------------------------------------------------------

def answer(status, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = b'' if body is None else json.dumps(body).encode()
    return response


TOKEN_OK = {'access_token': ACCESS_TOKEN, 'expires_in': 3600}


class FakeWeb:
    """requests.post for the test. `token` and `pages` are what Zoho answers, one per call:
    a Response, or an exception to raise. Anything but the three known addresses fails."""

    def __init__(self, token=None, pages=()):
        self.token, self.pages = list(token or [answer(200, TOKEN_OK)]), list(pages)
        self.zoho, self.interakt = [], []

    def post(self, url, **kwargs):
        if url.startswith('https://api.interakt.ai/'):
            self.interakt.append(kwargs['json'])
            return answer(200, {'result': True, 'id': 'm1'})
        queue = {Z.TOKEN_URL: self.token, Z.COQL_URL: self.pages}.get(url)
        if queue is None:
            raise AssertionError(f'unexpected address {url}')
        self.zoho.append((url, kwargs))
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def page(rows, more=False):
    return answer(200, {'data': rows, 'info': {'count': len(rows), 'more_records': more}})


class WebCase:
    """Runs `call` against a FakeWeb with the retry wait recorded, not slept."""

    def with_web(self, web, call, **settings):
        with override_settings(INTERAKT_API_KEY='test-key', **{**SECRETS, **settings}), \
                mock.patch('requests.post', side_effect=web.post), \
                mock.patch('projects.zoho_client.time.sleep') as sleep:
            try:
                return call()
            finally:
                self.waits = [c.args[0] for c in sleep.call_args_list]


class ClientTests(WebCase, SimpleTestCase):
    QUERY = 'select id from Leads limit {offset}, 2000'

    def select(self, web, **settings):
        return self.with_web(web, lambda: Z.coql_select(self.QUERY), **settings)

    def assertFails(self, web, reason, **settings):
        with self.assertRaisesRegex(Z.ZohoError, reason) as caught:
            self.select(web, **settings)
        self.assertNotRegex(str(caught.exception), '-SECRET-|quoted-by-zoho')
        self.assertTrue(caught.exception.__suppress_context__ or
                        caught.exception.__context__ is None)

    def test_one_call_when_there_is_one_page(self):
        web = FakeWeb(pages=[page([{'id': '1'}])])
        self.assertEqual(self.select(web), [{'id': '1'}])
        self.assertEqual([url for url, _ in web.zoho], [Z.TOKEN_URL, Z.COQL_URL])
        self.assertEqual(self.waits, [])

    def test_the_second_page_is_fetched_with_one_login(self):
        web = FakeWeb(pages=[page([{'id': '1'}], more=True), page([{'id': '2'}])])
        self.assertEqual(self.select(web), [{'id': '1'}, {'id': '2'}])
        self.assertEqual([k['json']['select_query'][-14:] for _, k in web.zoho[1:]],
                         [' limit 0, 2000', 'mit 2000, 2000'])
        self.assertEqual(len(web.zoho), 3)

    def test_no_leads_at_all_is_an_empty_list(self):
        self.assertEqual(self.select(FakeWeb(pages=[answer(204)])), [])
        self.assertEqual(self.select(FakeWeb(pages=[page([])])), [])

    def test_the_row_limit_is_an_error_not_a_cut(self):
        full = [page([{'id': str(n)}], more=True) for n in range(5)]
        self.assertFails(FakeWeb(pages=full), 'more than 10,000 leads')

    def test_a_later_page_that_fails_returns_nothing(self):
        self.assertFails(FakeWeb(pages=[page([{'id': '1'}], more=True), answer(400)]), 'HTTP 400')
        self.assertFails(FakeWeb(pages=[page([{'id': '1'}], more=True), page([], more=True)]),
                         'incomplete list')

    def test_secrets_are_never_in_a_url_and_go_to_zoho_india_only(self):
        web = FakeWeb(pages=[page([])])
        self.select(web)
        self.assertEqual((Z.TOKEN_URL, Z.COQL_URL),
                         ('https://accounts.zoho.in/oauth/v2/token',
                          'https://www.zohoapis.in/crm/v8/coql'))
        for url, kwargs in web.zoho:
            self.assertNotIn('SECRET', url)
            self.assertNotIn('params', kwargs)
            self.assertIs(kwargs['allow_redirects'], False)
            self.assertEqual(kwargs['timeout'], 10)
        self.assertEqual(web.zoho[0][1]['data']['refresh_token'], SECRETS['ZOHO_REFRESH_TOKEN'])
        self.assertEqual(web.zoho[1][1]['headers'],
                         {'Authorization': f'Zoho-oauthtoken {ACCESS_TOKEN}'})

    def test_a_first_failure_is_tried_once_more_after_5_seconds(self):
        for first in (requests.ReadTimeout('x'), requests.ConnectTimeout('x'), answer(429),
                      answer(503), requests.ConnectionError('x'),
                      requests.exceptions.ChunkedEncodingError('x')):
            with self.subTest(first=first):
                self.assertEqual(self.select(FakeWeb(pages=[first, page([{'id': '1'}])])),
                                 [{'id': '1'}])
                self.assertEqual(self.waits, [5])

    def test_a_second_failure_stops(self):
        timeout = lambda: requests.ReadTimeout('quoted-by-zoho rt-SECRET-3')
        self.assertFails(FakeWeb(pages=[timeout(), timeout()]), 'the Zoho read timed out twice')
        self.assertEqual(self.waits, [5])
        self.assertFails(FakeWeb(pages=[answer(500), answer(502)]), 'failed twice: HTTP 502')
        self.assertFails(FakeWeb(token=[timeout(), timeout()]), 'the Zoho login timed out twice')
        dropped = lambda: requests.ConnectionError('quoted-by-zoho rt-SECRET-3')
        self.assertFails(FakeWeb(pages=[dropped(), dropped()]),
                         'the Zoho read failed twice: the connection dropped')
        self.assertEqual(self.waits, [5])
        self.assertFails(FakeWeb(token=[dropped(), dropped()]),
                         'the Zoho login failed twice: the connection dropped')

    def test_a_refusal_is_not_retried_and_says_why(self):
        quoted = {'message': 'quoted-by-zoho', 'details': {'token': ACCESS_TOKEN}}
        self.assertFails(FakeWeb(token=[answer(200, {'error': 'quoted-by-zoho'})]),
                         'refused the login')
        self.assertFails(FakeWeb(token=[answer(400, TOKEN_OK)]), 'refused the login')
        for status, code, reason in ((401, 'OAUTH_SCOPE_MISMATCH', 'missing a read scope'),
                                     (400, 'INVALID_QUERY', 'refused the query'),
                                     (403, 'quoted-by-zoho', 'answered HTTP 403'),
                                     (400, ['quoted-by-zoho'], 'answered HTTP 400')):
            with self.subTest(code=code):
                self.assertFails(FakeWeb(pages=[answer(status, {**quoted, 'code': code})]), reason)
                self.assertEqual(self.waits, [])
        self.assertFails(FakeWeb(pages=[requests.exceptions.InvalidHeader('quoted-by-zoho')]),
                         'the Zoho read failed')
        self.assertEqual(self.waits, [])

    def test_an_answer_that_does_not_say_whether_more_follow_is_not_used(self):
        for body in ({'data': [{'id': '1'}]}, {'data': [{'id': '1'}], 'info': {}},
                     {'info': {'more_records': False}}, ['quoted-by-zoho']):
            with self.subTest(body=body):
                self.assertFails(FakeWeb(pages=[answer(200, body)]), 'could not be read')

    def test_a_missing_setting_is_named_and_nothing_is_called(self):
        web = FakeWeb()
        self.assertFails(web, 'not set: ZOHO_CLIENT_SECRET$', ZOHO_CLIENT_SECRET=' ')
        self.assertEqual(web.zoho, [])

    def test_only_a_select_is_ever_sent(self):
        for query in ('update Leads set x = 1 limit {offset}', 'select id from Leads'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                Z.coql_select(query)
        public = [n for n, v in vars(Z).items()
                  if callable(v) and getattr(v, '__module__', '') == Z.__name__
                  and not n.startswith('_') and not isinstance(v, type)]
        self.assertEqual(public, ['coql_select'])


class EventTests(SimpleTestCase):

    def test_the_event_is_whatsapp_only_paused_and_named(self):
        event = get_event(EVENT)
        spec = event.whatsapp
        self.assertEqual((event.label, event.channels, event.command_only, event.deferred,
                          event.named_recipients, event.default_state_for('whatsapp')),
                         ('New Leads (yesterday)', ('whatsapp',), True, False, True, 'paused'))
        self.assertEqual((spec.template, spec.language, spec.header_media, spec.param_count),
                         ('daily_new_leads', 'en', 'image', 4))
        self.assertEqual(NEW_LEADS_WA_BODY, (
            'New leads report for {{1}}.\n\nNew leads received: {{2}}\n'
            'Open leads overdue or without a follow-up date: {{3}}\n\n'
            'The image shows source, status and next action. Figures are from Zoho CRM.\n\n'
            'Thanks'))
        self.assertEqual(spec.params({'report_day': 'D', 'new_leads': 'N', 'attention': 'A'}),
                         ['D', 'N', 'A'])


class CommandTests(WebCase, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = _profile('l1_admin', 'Admin', phone_number='9876500001',
                             whatsapp_notifications=True)
        cls.other = _profile('l1_other', 'CEO', phone_number='9876500002',
                             whatsapp_notifications=True)

    def setUp(self):
        add_named_recipient(EVENT, self.admin, self.admin, 'New leads to Admin first')
        self.uploads = []

    def switch_on(self):
        NotificationEventSetting.objects.create(event_code=EVENT, channel='whatsapp',
                                                is_active=True, changed_by=self.admin,
                                                reason='switched on for the test')
        switches = SystemSettings.get()
        switches.whatsapp_enabled = True
        switches.save()

    def run_command(self, *args, web=None, upload_error='', **settings):
        """(output, error or None) of one run; everything written to any log is in self.logs."""
        self.web = web or FakeWeb(pages=[page(fixture_rows())])
        out, logs = io.StringIO(), io.StringIO()

        def upload(path, content):
            self.uploads.append((path, content))
            return {'path': path, 'error': upload_error,
                    'url': None if upload_error else f'https://files.example/{path}?token=LINK'}

        def call():
            with mock.patch('django.utils.timezone.now', return_value=NOW), \
                    mock.patch(f'{COMMAND}.upload_snapshot_image', side_effect=upload):
                call_command('send_new_leads', *args, stdout=out)
        handler = logging.StreamHandler(logs)
        root, level = logging.getLogger(), logging.getLogger().level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        error = None
        try:
            self.with_web(self.web, call, **settings)
        except CommandError as exc:
            error = str(exc)
        finally:
            root.removeHandler(handler)
            root.setLevel(level)
        self.logs = logs.getvalue()
        return out.getvalue(), error

    def assertNothingSent(self):
        self.assertEqual((self.web.interakt, self.uploads), ([], []))
        self.assertFalse(NotificationLog.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_the_run_sends_one_image_with_the_three_values_in_order(self):
        self.switch_on()
        out, error = self.run_command()
        self.assertIsNone(error)
        self.assertIn('Sent 1 WhatsApp message(s).', out)
        path = 'leads-daily/2026-12-29/new-leads-2026-12-29-20261230-090000.png'
        self.assertEqual([p for p, _ in self.uploads], [path])
        self.assertTrue(self.uploads[0][1].startswith(PNG_SIGNATURE))
        self.assertEqual(len(self.web.interakt), 1)
        sent = self.web.interakt[0]
        self.assertEqual(sent['phoneNumber'], '9876500001')
        self.assertEqual(sent['template'], {
            'name': 'daily_new_leads', 'languageCode': 'en',
            'headerValues': [f'https://files.example/{path}?token=LINK'],
            'bodyValues': ['29 Dec 2026', '2', '1']})
        row = NotificationLog.objects.get(channel='whatsapp')
        self.assertEqual((row.status, row.message),
                         ('sent', f'header: image {path} | body: 29 Dec 2026 | 2 | 1'))
        self.assertEqual(NotificationLog.objects.get(channel='in_app').message,
                         'New leads on 29 Dec 2026: 2. Open leads overdue or without a '
                         'follow-up date: 1.')

    def test_a_day_with_no_leads_is_still_sent(self):
        self.switch_on()
        _, error = self.run_command(web=FakeWeb(pages=[answer(204)]))
        self.assertIsNone(error)
        self.assertEqual(self.web.interakt[0]['template']['bodyValues'], ['29 Dec 2026', '0', '0'])

    def test_a_paused_event_is_skipped_with_exit_zero(self):
        out, error = self.run_command()
        self.assertIsNone(error)
        self.assertIn('WhatsApp skipped: event paused.', out)
        self.assertEqual((self.web.interakt, self.uploads), ([], []))
        # The in-app line still goes to the list (Zuber, 30 Dec).
        self.assertTrue(NotificationLog.objects.filter(channel='in_app', status='sent',
                                                       recipient=self.admin).exists())

    def test_the_master_switch_off_and_an_empty_list_are_skipped(self):
        self.switch_on()
        SystemSettings.objects.update(whatsapp_enabled=False)
        out, error = self.run_command()
        self.assertIsNone(error)
        self.assertIn('WhatsApp skipped: Master switch off.', out)
        self.assertEqual((self.web.interakt, self.uploads), ([], []))
        NotificationEventRecipient.objects.filter(event_code=EVENT).delete()
        out, error = self.run_command()
        self.assertIsNone(error)
        self.assertIn('skipped: nobody to send to', out)

    def test_a_dry_run_uploads_and_sends_nothing(self):
        self.switch_on()
        folder = tempfile.mkdtemp()
        out, error = self.run_command('--dry-run', '--out-dir', folder)
        self.assertIsNone(error)
        self.assertNothingSent()
        png = Path(folder) / 'new-leads-2026-12-29.png'
        self.assertTrue(png.read_bytes().startswith(PNG_SIGNATURE))
        self.assertIn(f'Wrote {png.resolve()}', out)
        self.assertIn('That day: new 2, follow-up 2, deals 0, lost 0, junk 0', out)
        self.assertIn('Since 21 Dec: new 28, follow-up 7, deals 2, lost 4, junk 15', out)
        self.assertIn('Google 17, Meta 9, Other 1, WhatsApp 1', out)
        self.assertIn('Needing attention: 1; not counted: 2 test, 1 repeat', out)
        self.assertIn('New leads report for 29 Dec 2026.', out)
        self.assertIn('l1_admin: header: signed URL for leads-daily/2026-12-29/', out)
        self.assertNotIn('as they are now', out)

    def test_every_zoho_failure_sends_nothing_and_exits_non_zero(self):
        self.switch_on()
        timeouts = [requests.ReadTimeout('rt-SECRET-3'), requests.ReadTimeout('rt-SECRET-3')]
        drops = [requests.ConnectionError('rt-SECRET-3'), requests.ConnectionError('rt-SECRET-3')]
        for web, reason in (
                (FakeWeb(token=[answer(200, {'error': 'invalid_code'})]), 'refused the login'),
                (FakeWeb(pages=timeouts), 'timed out twice'),
                (FakeWeb(pages=drops), 'the connection dropped'),
                (FakeWeb(pages=[answer(503), answer(503)]), 'failed twice: HTTP 503'),
                (FakeWeb(pages=[page(fixture_rows(), more=True), answer(400)]), 'HTTP 400')):
            with self.subTest(reason=reason):
                out, error = self.run_command(web=web)
                self.assertRegex(error, f'^New Leads failed, nothing sent: .*{reason}')
                self.assertEqual(len(error.splitlines()), 1)
                self.assertNothingSent()
                self.assertNotRegex(out + error + self.logs, '-SECRET-|invalid_code')

    def test_no_secret_mobile_email_name_or_remark_in_output_or_logs(self):
        self.switch_on()
        rows = [lead(Full_Name='Zubaida Qureshi', Mobile='+919811122233', City='Panipat'),
                deal('Site Visit', Mobile='9811122244', Full_Name='x@example.com',
                     **{'Converted_Deal.Next_Step': 'Remark about roof'})]
        for args in ((), ('--dry-run', '--out-dir', tempfile.mkdtemp())):
            with self.subTest(args=args):
                out, error = self.run_command(*args, web=FakeWeb(pages=[page(rows)]))
                self.assertIsNone(error)
                stored = ' '.join(f'{r.message} {r.error_detail}'
                                  for r in NotificationLog.objects.all())
                self.assertNotRegex(out + self.logs + stored,
                                    '-SECRET-|98111|@example|Zubaida|Qureshi|Panipat|roof|LINK')

    def test_a_fault_on_a_lead_does_not_quote_the_lead(self):
        self.switch_on()
        _, error = self.run_command(
            web=FakeWeb(pages=[page([lead(Next_Follow_up='call 9811122233')])]))
        self.assertRegex(error, r'^New Leads failed: ValueError at leads_daily\.py line \d+\.$')
        self.assertNotIn('98111', self.logs)
        self.assertNothingSent()

    def test_a_failed_upload_or_send_exits_non_zero(self):
        self.switch_on()
        out, error = self.run_command(upload_error='HTTP 500')
        self.assertIn('1 of 1 send(s) failed', error)
        self.assertIn('image not uploaded: HTTP 500', error)
        self.assertEqual(self.web.interakt, [])

    def test_to_sends_to_that_user_only(self):
        self.switch_on()
        _, error = self.run_command('--to', 'l1_other')
        self.assertIsNone(error)
        self.assertEqual([p['phoneNumber'] for p in self.web.interakt], ['9876500002'])
        self.assertFalse(NotificationLog.objects.filter(recipient=self.admin).exists())

    def test_date_shows_that_day_with_the_current_status(self):
        out, error = self.run_command('--date', '2026-12-23')
        self.assertIsNone(error)
        self.assertIn('New Leads for 2026-12-23', out)
        self.assertIn('Status and next action are as they are now', out)
        self.assertIn("'2026-12-23T23:59:59+05:30'",
                      self.web.zoho[1][1]['json']['select_query'])

    def test_bad_arguments_are_refused_before_zoho_is_asked(self):
        for args, message in ((('--date', '2026-12-30'), 'not a finished day'),
                              (('--date', '2026-12-20'), 'the report starts at 2026-12-21'),
                              (('--date', '29-12-2026'), 'not a YYYY-MM-DD date'),
                              (('--dry-run', '--to', 'l1_admin'), 'sends nothing'),
                              (('--out-dir', 'x'), 'for --dry-run only'),
                              (('--to', 'nobody'), 'there is no user')):
            with self.subTest(args=args):
                _, error = self.run_command(*args)
                self.assertIn(message, error)
                self.assertEqual(self.web.zoho, [])

    def test_the_optional_field_reaches_the_query_or_stops_the_run(self):
        _, error = self.run_command(ZOHO_LEAD_NEXT_ACTION_FIELD='Next_Action')
        self.assertIsNone(error)
        self.assertIn(', Next_Action from Leads', self.web.zoho[1][1]['json']['select_query'])
        _, error = self.run_command(ZOHO_LEAD_NEXT_ACTION_FIELD='Next Action')
        self.assertIn('only letters, digits and underscore', error)
        self.assertEqual(self.web.zoho, [])
