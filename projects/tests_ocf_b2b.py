"""OCF-B2b — Confirm also writes the customer's details to the project, and the "edit site
fields" pop-up saves only what the person changed.

WHY THIS FILE EXISTS
--------------------
Two writers now share a site's details, so neither may put the other's value back. What is
pinned (Zuber's rulings D1-D13 and answers, 31 Dec 2026):
* D1, D2, D3. One Confirm writes money and details, all or nothing; a blank writes nothing.
* D5, A5. Name, mobile and size have their own tick, and a missing one says what to do.
* D6. The address is "address, PIN", with the PIN once.   * D7. The masked mobile line.
* D9. The log holds old and new, the feed only names.     * D10, D13. Changed elsewhere.
* A4. A later Confirm of the mobile alone touches no money.
* D8, Q2. The pop-up saves only its changed boxes, compared as values, on the locked row. A
  changed box that changed in PMS meanwhile refuses the whole save. Without the hidden
  copies it behaves as before.

Run with:
    python manage.py test projects.tests_ocf_b2b --settings=solarpms.test_settings
The two-connection tests need Postgres and are skipped on SQLite:
    python manage.py test projects.tests_ocf_b2b.PopupAtOnceTests projects.tests_ocf_b2b.PopupAndConfirmTests
"""
import threading
from datetime import date
from decimal import Decimal as D
from html.parser import HTMLParser
from unittest import mock, skipUnless

from django.contrib.messages import get_messages
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import order_confirmation as oc, views
from .models import (
    ActivityLog, OrderConfirmationVersion as Version, PaymentMilestone, Project,
    ProjectFieldEditLog,
)
from .site_bd import display_name
from .tests_milestone_log import _client, _profile
from .tests_ocf_b1 import FULL, LIVE, ON_POSTGRES, _people, _site
from .tests_ocf_b2a import MONEY, Money

HX = {'HTTP_HX_REQUEST': 'true'}


class _Inputs(HTMLParser):
    """{name: value} of every input on a page: what a browser would post back."""

    def __init__(self, html):
        super().__init__()
        self.values = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and attrs.get('name', 'csrf') != 'csrfmiddlewaretoken':
            self.values[attrs['name']] = attrs.get('value', '')


class Popup:
    """The pop-up, opened and saved as a browser does it."""

    BOXES = ('dc_capacity_kw', 'ac_capacity_kw', 'ivrs_no', 'site_name', 'latitude',
             'longitude', 'target_commissioning_date')

    def popup_url(self):
        return reverse('project_field_edit', args=[self.site.project_id])

    def open_popup(self):
        page = _client(self.pm).get(self.popup_url(), **HX)
        return _Inputs(page.content.decode()).values

    def save_popup(self, opened, **typed):
        return _client(self.pm).post(self.popup_url(), {**opened, 'reason': '', **typed}, **HX)

    def meanwhile(self, **values):
        # A test-only write standing in for another user; no race to guard.
        Project.objects.filter(pk=self.site.pk).update(**values)

    def stored(self, *names):
        return Project.objects.values_list(*names).get(pk=self.site.pk)

    def logs(self):
        return list(ProjectFieldEditLog.objects.order_by('pk')
                    .values_list('field_name', 'old_value', 'new_value'))

    def assertSaved(self, response, words):
        self.assertEqual((response.status_code, response.get('HX-Trigger')),
                         (200, 'fieldEditDone'))
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)], [words])

    def assertRefused(self, response, *texts):
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('HX-Trigger', response)
        for text in ('Nothing was saved.', *texts):
            self.assertContains(response, text)


# ---------------------------------------------------------------------------
# D8, Q2 — the pop-up
# ---------------------------------------------------------------------------

class PopupTests(Popup, TestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self, dc_capacity_kw=D('5.00'), contract_value=D(300000),
                          target_commissioning_date=date(2027, 1, 15))

    def test_each_box_carries_the_value_it_showed(self):
        opened = self.open_popup()
        self.assertEqual(set(opened), {*self.BOXES, *(f'initial-{b}' for b in self.BOXES)})
        for box in self.BOXES:
            self.assertEqual(opened[f'initial-{box}'], opened[box], box)

    def test_only_the_changed_box_is_saved(self):
        """Opened, everything else changed in PMS, then saved: nothing is put back."""
        opened = self.open_popup()
        changes = dict(contract_value=D(410000), dc_capacity_kw=D('6.50'),
                       ac_capacity_kw=D('6.00'), ivrs_no='IV-9', latitude=D('28.500000'),
                       customer_name='Meera Rao', customer_phone='9811111112',
                       site_address='New Road', city='Agra', state='Haryana', site_name='New')
        self.meanwhile(**changes)
        with CaptureQueriesContext(connection) as queries:
            response = self.save_popup(opened, target_commissioning_date='2027-02-20')
        self.assertSaved(response, 'Updated 1 field.')
        self.assertEqual(self.stored(*changes), tuple(changes.values()))
        self.assertEqual(self.logs(),
                         [('target_commissioning_date', '2027-01-15', '2027-02-20')])
        writes = [q['sql'] for q in queries if q['sql'].startswith('UPDATE "projects_project" ')]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0].split('WHERE')[0].count('='), 1, writes)

    def test_the_page_shown_afterwards_is_the_site_as_it_is_now(self):
        opened = self.open_popup()
        self.meanwhile(dc_capacity_kw=D('6.50'))
        self.assertContains(self.save_popup(opened, site_name='Roof B'), '6.50 kWp DC')

    def test_a_box_changed_by_both_refuses_the_whole_save(self):
        for box, theirs, typed, words in (
                ('dc_capacity_kw', D('6.50'), '7', 'DC Capacity (kWp) was changed in PMS'),
                ('dc_capacity_kw', None, '7', 'PMS now has it blank'),
                ('target_commissioning_date', date(2027, 3, 4), '2027-05-01',
                 'PMS now has 4 Mar 2027'),
                ('site_name', 'Roof A', 'Roof B', 'PMS now has Roof A')):
            with self.subTest(box=box, theirs=theirs):
                self.site = _site(self, dc_capacity_kw=D('5.00'))
                opened = self.open_popup()
                self.meanwhile(**{box: theirs})
                before = Project.objects.values().get(pk=self.site.pk)
                response = self.save_popup(opened, **{box: typed}, ivrs_no='IV-1')
                self.assertRefused(response, words)
                self.assertEqual(Project.objects.values().get(pk=self.site.pk), before)
                self.assertFalse(ProjectFieldEditLog.objects.exists())
                self.assertFalse(ActivityLog.objects.filter(
                    action_code='project_fields_edited').exists())
                # The page drawn again keeps the first copies, so a second press is refused
                # too; a fresh copy would let it overwrite the other person's value.
                again = _Inputs(response.content.decode()).values
                self.assertEqual({k: v for k, v in again.items() if k.startswith('initial-')},
                                 {k: v for k, v in opened.items() if k.startswith('initial-')})
                self.assertRefused(self.save_popup(again), words)
                self.assertEqual(Project.objects.values().get(pk=self.site.pk), before)

    def test_without_htmx_the_refusal_is_a_message(self):
        opened = self.open_popup()
        self.meanwhile(dc_capacity_kw=D('6.50'))
        response = _client(self.pm).post(self.popup_url(), {**opened, 'dc_capacity_kw': '7'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('PMS now has 6.50', [str(m) for m in
                                           get_messages(response.wsgi_request)][0])

    def test_both_typed_the_same_value(self):
        opened = self.open_popup()
        self.meanwhile(dc_capacity_kw=D('6.50'))
        self.assertSaved(self.save_popup(opened, dc_capacity_kw='6.5'), 'No changes to save.')
        self.assertEqual(self.logs(), [])

    def test_values_are_compared_not_text(self):
        opened = self.open_popup()
        self.meanwhile(dc_capacity_kw=D('6.50'))
        for same in ('5', '5.0', ' 5.00 ', '05'):
            with self.subTest(same):
                self.assertSaved(self.save_popup(opened, dc_capacity_kw=same),
                                 'No changes to save.')
        self.assertEqual(self.stored('dc_capacity_kw'), (D('6.50'),))

    def test_the_log_takes_the_old_value_from_the_site(self):
        opened = self.open_popup()
        opened['initial-dc_capacity_kw'] = '5'
        self.assertSaved(self.save_popup(opened, dc_capacity_kw='7'), 'Updated 1 field.')
        self.assertEqual(self.logs(), [('dc_capacity_kw', '5.00', '7')])
        # A copy the page never showed is not believed: the site has 7.
        opened['initial-dc_capacity_kw'] = '1'
        self.assertRefused(self.save_popup(opened, dc_capacity_kw='9'), 'PMS now has 7.00')

    def test_a_wrong_value_keeps_the_first_copies(self):
        opened = self.open_popup()
        response = self.save_popup(opened, dc_capacity_kw='-1', site_name='Roof B')
        self.assertContains(response, 'greater than zero')
        again = _Inputs(response.content.decode()).values
        self.assertEqual((again['dc_capacity_kw'], again['initial-dc_capacity_kw'],
                          again['initial-site_name']), ('-1', '5.00', ''))
        self.meanwhile(dc_capacity_kw=D('6.50'))
        self.assertRefused(self.save_popup(again, dc_capacity_kw='8'), 'PMS now has 6.50')

    def test_a_box_can_be_emptied(self):
        self.assertSaved(self.save_popup(self.open_popup(), dc_capacity_kw=''),
                         'Updated 1 field.')
        self.assertEqual(self.logs(), [('dc_capacity_kw', '5.00', '')])

    def test_without_the_hidden_copies_it_saves_every_box_as_before(self):
        self.meanwhile(site_name='Roof A', dc_capacity_kw=D('6.50'), contract_value=D(410000))
        response = _client(self.pm).post(self.popup_url(), {'dc_capacity_kw': '7'}, **HX)
        self.assertSaved(response, 'Updated 2 fields.')      # the size, and the date emptied
        self.assertEqual(self.stored('dc_capacity_kw', 'site_name', 'contract_value',
                                     'target_commissioning_date'),
                         (D('7.00'), None, D(410000), None))
        # Refused without copies, the page drawn again has none either.
        response = _client(self.pm).post(self.popup_url(), {'dc_capacity_kw': '-1'}, **HX)
        self.assertNotContains(response, 'initial-')

    def test_the_seven_boxes_and_nothing_else(self):
        """The customer's details, sent by hand, are not the pop-up's to write."""
        before = self.stored('customer_name', 'customer_phone', 'city', 'contract_value')
        self.save_popup(self.open_popup(), dc_capacity_kw='7', customer_name='X',
                        customer_phone='9', city='X', contract_value='1')
        self.assertEqual(self.stored('customer_name', 'customer_phone', 'city',
                                     'contract_value'), before)
        self.assertEqual([name for name, _old, _new in self.logs()], ['dc_capacity_kw'])

    def test_a_resco_site_is_rescheduled_only_when_its_size_changes(self):
        self.site = _site(self, project_type='OPEX', dc_capacity_kw=D('40.00'))
        for typed, calls in ((dict(site_name='Roof B'), 0), (dict(dc_capacity_kw='120'), 1)):
            with self.subTest(typed), mock.patch.object(views, 'schedule_site_safely') as run, \
                    self.captureOnCommitCallbacks(execute=True):
                self.save_popup(self.open_popup(), **typed)
            self.assertEqual(run.call_count, calls)
        self.assertEqual(run.call_args.args[0].dc_capacity_kw, D('120'))

    def test_a_named_save_leaves_no_automatic_field_behind(self):
        """save(update_fields=…) skips an auto_now field. Project has none; whoever adds one
        must add it to the pop-up's and Confirm's named saves."""
        self.assertEqual([f.name for f in Project._meta.fields if getattr(f, 'auto_now', False)],
                         [])


@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
class PopupAtOnceTests(Popup, TransactionTestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self, dc_capacity_kw=D('5.00'))

    def together(self, *jobs):
        """Each job on its own connection. The first holds the site's lock until the second
        has had a second to reach it."""
        holding, results, real = threading.Event(), {}, views._site_fields_to_save
        first = threading.local()

        def hold(form, locked):
            if getattr(first, 'yes', False):
                holding.set()
                threading.Event().wait(1)
            return real(form, locked)

        def run(number, job):
            try:
                if number:
                    holding.wait(10)
                else:
                    first.yes = True
                results[number] = job()
            except Exception as exc:          # surfaced by the caller's assertions
                results[number] = repr(exc)
            finally:
                connection.close()            # this thread's own connection

        with mock.patch.object(views, '_site_fields_to_save', hold):
            threads = [threading.Thread(target=run, args=item) for item in enumerate(jobs)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        print(f'\n[two connections] {self._testMethodName}: {results}')
        return results

    def saver(self, **typed):
        client, opened = _client(self.pm), self.open_popup()

        def save():
            response = client.post(self.popup_url(), {**opened, **typed}, **HX)
            return response.status_code, response.get('HX-Trigger')
        return save

    def test_two_popups_on_different_boxes_keep_both(self):
        saved = (200, 'fieldEditDone')
        self.assertEqual(self.together(self.saver(dc_capacity_kw='7'),
                                       self.saver(site_name='Roof B')), {0: saved, 1: saved})
        self.assertEqual(self.stored('dc_capacity_kw', 'site_name'), (D('7.00'), 'Roof B'))

    def test_two_popups_on_the_same_box_the_second_is_refused(self):
        self.assertEqual(self.together(self.saver(dc_capacity_kw='7'),
                                       self.saver(dc_capacity_kw='8')),
                         {0: (200, 'fieldEditDone'), 1: (200, None)})
        self.assertEqual(self.logs(), [('dc_capacity_kw', '5.00', '7')])


# ---------------------------------------------------------------------------
# D2-D6 — what Confirm would write, without a page
# ---------------------------------------------------------------------------

#: The project's columns Confirm may write, in the order it names them.
COLUMNS = tuple(oc.PREFILL_FROM.values())
#: Another value than FULL's in every one of them.
OTHER = dict(customer_name='M Shah', customer_phone='9811111112', customer_email='old@example.com',
             site_address='Old Road', city='Agra', state='Uttar Pradesh',
             dc_capacity_kw=D('3.00'))
#: The form's own values, as Confirm writes them.
WRITTEN = ('Meera Shah', '9876543210', 'meera@example.com',
           '12 Sun Road\nNear the park, 110001', 'Delhi', 'Delhi', D('5.50'))
BLANKS = dict.fromkeys(('customer_name', 'mobile', 'email', 'address', 'pin_code', 'city',
                        'customer_state', 'size_kw'), '')


class DetailPlanTests(SimpleTestCase):

    def plan(self, stored=None, **typed):
        values = {**oc.clean_values({}).values, **oc.clean_values(typed).values}
        return oc.detail_plan(values, Project(**{**OTHER, **(stored or {})}))

    def address(self, address, pin, stored=''):
        plan = self.plan(dict(site_address=stored), address=address, pin_code=pin)
        return plan.problem or [change.new for change in plan.changes]

    def test_the_pin_is_added_once(self):
        for address, pin, written in (
                ('12 Sun Road', '110001', '12 Sun Road, 110001'),
                ('12 Sun Road,', '110001', '12 Sun Road, 110001'),
                ('12 Sun Road\nDelhi', '110001', '12 Sun Road\nDelhi, 110001'),
                ('12 Sun Road, Delhi 110001', '110001', '12 Sun Road, Delhi 110001'),
                ('12 Sun Road, 110 001.', '110001', '12 Sun Road, 110 001.'),
                ('110001 Delhi, Sun Road', '110001', '110001 Delhi, Sun Road'),
                ('Plot 9811000112', '110001', 'Plot 9811000112, 110001'),
                ('12 Sun Road', '', '12 Sun Road'),
                ('12 Sun Road, 110001', '', '12 Sun Road, 110001')):
            with self.subTest(address=address, pin=pin):
                self.assertEqual(self.address(address, pin), [written])
                # What was written, confirmed again, is no change.
                self.assertEqual(self.address(address, pin, written), [])

    def test_a_changed_pin_replaces_the_old_one(self):
        self.assertEqual(self.address('12 Sun Road', '110002', '12 Sun Road, 110001'),
                         ['12 Sun Road, 110002'])

    def test_an_address_that_ends_with_another_pin_is_a_problem(self):
        for address in ('12 Sun Road, 110002', '12 Sun Road 110 002'):
            self.assertEqual(self.address(address, '110001'),
                             'The address ends with PIN 110002, but the PIN code box has '
                             '110001. Correct one of them.')

    def test_a_blank_pin_keeps_the_one_pms_has_while_the_address_is_the_same(self):
        self.assertEqual(self.address('12 Sun  Road', '', '12 Sun Road, 110001'), [])
        self.assertEqual(self.address('14 Sun Road', '', '12 Sun Road, 110001'), ['14 Sun Road'])

    def test_a_pin_without_an_address_writes_nothing(self):
        plan = self.plan(pin_code='110001')
        self.assertEqual((plan.changes, plan.pin_alone), ([], True))
        self.assertFalse(self.plan(dict(site_address='Old Road, 110001'),
                                   pin_code='110001').pin_alone)

    def test_the_same_value_written_another_way_is_no_change(self):
        for stored, typed in (
                (dict(customer_name='Meera   Shah '), dict(customer_name='Meera Shah')),
                (dict(customer_phone='+91 98765 43210'), dict(mobile='9876543210')),
                (dict(customer_phone='09876543210'), dict(mobile='9876543210')),
                (dict(customer_phone='98765 43210'), dict(mobile='+91-9876543210')),
                (dict(customer_email='Meera@Example.com'), dict(email='meera@example.com')),
                (dict(site_address='12 Sun Road\r\n Delhi'), dict(address='12 Sun Road\nDelhi')),
                (dict(dc_capacity_kw=D('5.00')), dict(size_kw='5'))):
            with self.subTest(stored):
                self.assertEqual(self.plan(stored, **typed).changes, [])

    def test_which_changes_need_a_tick(self):
        plan = self.plan(customer_name='A', mobile='9876543210', email='a@example.com',
                         address='B', city='C', customer_state='Delhi', size_kw='5')
        self.assertEqual({c.name for c in plan.changes if c.needs_tick},
                         {'customer_name', 'mobile', 'size_kw'})
        self.assertEqual(len(plan.changes), 7)
        for blank in (dict(customer_name=' ', customer_phone='', dc_capacity_kw=None),
                      dict(customer_name='', customer_phone=' ', dc_capacity_kw=D('0.00'))):
            plan = self.plan(blank, customer_name='A', mobile='9876543210', size_kw='5')
            self.assertEqual([c.needs_tick for c in plan.changes], [False] * 3)

    def test_the_mask(self):
        for number, shown in (('9811111112', '98xxxxxx12'), ('12345', 'xxxxx'),
                              ('981111112', '98xxxxx12')):
            self.assertEqual(oc._masked(number), shown)


# ---------------------------------------------------------------------------
# D1-D13 — Confirm, through the page
# ---------------------------------------------------------------------------

TICKS = {'ok_customer_name': '1', 'ok_mobile': '1', 'ok_size_kw': '1'}


class Details(Popup, Money):

    def details(self):
        return self.stored(*COLUMNS)

    def names(self, page, key='details'):
        return [row['name'] for row in page.context[key]]

    def feed(self):
        return list(ActivityLog.objects.filter(project=self.site)
                    .exclude(action_code__in=('user_login', 'order_confirmation_started'))
                    .order_by('pk').values_list('action', flat=True))


@LIVE
class ConfirmDetailsTests(Details, TestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self, contract_value=D(300000), **OTHER)

    def test_every_detail_is_written_named_and_logged(self):
        self.save()
        page = self.check()
        self.assertEqual(self.names(page), ['customer_name', 'mobile', 'email', 'address',
                                            'city', 'customer_state', 'size_kw'])
        for text in ('Customer and project details', 'M Shah', '9811111112', 'Old Road',
                     '12 Sun Road<br>Near the park, 110001', '3 kW', '5.5 kW',
                     'Confirm price, amounts and details'):
            self.assertContains(page, text)
        self.assertConfirmed(self.press(page, **TICKS))
        self.assertEqual(self.details(), WRITTEN)
        self.assertEqual(self.logs(), [
            (column, str(OTHER[column]), str(new)) for column, new in zip(COLUMNS, WRITTEN)])
        self.assertEqual(set(ProjectFieldEditLog.objects.values_list('edited_by', 'reason')),
                         {(self.bd.pk, '')})
        # D9: the names only.
        self.assertEqual(self.feed()[0], 'Edited project fields: ' + ', '.join(COLUMNS))
        for line in self.feed():
            for value in (*map(str, OTHER.values()), *map(str, WRITTEN), '110001'):
                self.assertNotIn(value, line)

    def test_the_price_and_the_details_share_one_line(self):
        self.change_site(contract_value=None)
        self.save(**{**BLANKS, 'city': 'Delhi'})
        self.assertConfirmed(self.press())
        self.assertEqual(self.feed()[0], 'Edited project fields: contract_value, city')

    def test_a_blank_never_overwrites(self):
        """D3, one field at a time and all together."""
        for blanks in (*({**({'pin_code': ''} if name == 'address' else {}), name: ''}
                         for name in oc.PREFILL_FROM), BLANKS):
            with self.subTest(blanks):
                self.site = _site(self, contract_value=D(300000), **OTHER)
                self.save(**blanks)
                page = self.check()
                self.assertFalse(set(blanks) & set(self.names(page)))
                self.assertConfirmed(self.press(page, **TICKS))
                now = dict(zip(oc.PREFILL_FROM, self.details()))
                for name in set(blanks) - {'pin_code'}:
                    self.assertEqual(now[name], OTHER[oc.PREFILL_FROM[name]])
        self.assertContains(page, 'No detail in PMS will change.')

    def test_a_blank_in_pms_is_filled_without_a_tick(self):
        for size in (None, D(0)):
            with self.subTest(size=size):
                self.site = _site(self, contract_value=D(300000), customer_name='',
                                  customer_phone='', customer_email=None, site_address='',
                                  city='', state='', dc_capacity_kw=size)
                self.save()
                page = self.check()
                self.assertEqual(page.context['needs'], [])
                self.assertConfirmed(self.press(page))
                self.assertEqual(self.details(), WRITTEN)
                self.assertNotContains(self.open(self.pm), 'Mobile changed')

    def test_name_mobile_and_size_each_need_their_own_tick(self):
        """D5, A5."""
        self.save()
        page, before = self.check(), self.everything()
        for tick, words in (('ok_customer_name', 'name'), ('ok_mobile', 'mobile number'),
                            ('ok_size_kw', 'size')):
            with self.subTest(tick):
                sent = {name: '1' for name in TICKS if name != tick}
                response = self.press(page, **sent)
                self.assertContains(response, 'Not confirmed.')
                self.assertContains(response, f'Tick to change the {words}. To keep the {words} '
                                              f'PMS has, go back and correct the form.')
                self.assertEqual(response.content.count(b'data-error'), 1)
                self.assertEqual(response.content.count(b'value="1" checked'), 2)
                self.assertEqual(self.everything(), before)
        self.assertConfirmed(self.press(page, **TICKS))

    def test_the_price_tick_says_how_to_keep_pms_price(self):
        self.change_site(contract_value=D(250000))
        self.save()
        self.assertContains(self.press(reason='More', **TICKS),
                            'Tick to change the contract price. To keep the contract price PMS '
                            'has, go back and correct the form.')

    def test_a_failure_after_the_money_is_written_keeps_nothing(self):
        self.change_site(contract_value=None)
        self.save()
        page, before = self.check(), self.everything()
        seen = []

        def fail(version, **kwargs):
            seen.append((self.price(), self.amounts(), self.details()))
            raise RuntimeError('relation "secret" broke')

        with mock.patch.object(Version, 'save', fail), \
                self.assertLogs('projects.order_confirmation', 'ERROR'):
            self.assertConfirmed(self.press(page, **TICKS),
                                 'Not confirmed. PMS could not save it')
        self.assertEqual(seen, [(D(300000), [60000, 210000, 30000], WRITTEN)])
        self.assertEqual(self.everything(), before)

    def test_confirming_again_writes_nothing(self):
        self.save()
        page = self.check()
        self.assertConfirmed(self.press(page, **TICKS))
        before = self.everything()
        self.assertConfirmed(self.press(page, **TICKS), 'Already confirmed.')
        self.save()          # nothing changed, so nothing to confirm either
        self.assertContains(self.check(), 'Already confirmed. PMS holds these figures.')
        self.assertEqual(self.everything(), before)

    def test_a_corrected_pin_replaces_the_old_one(self):
        self.save()
        self.press(**TICKS)
        self.save(pin_code='110002')
        page = self.check()
        self.assertEqual((self.names(page), page.context['needs']), (['address'], []))
        self.assertConfirmed(self.press(page))
        self.assertEqual(self.stored('site_address'), ('12 Sun Road\nNear the park, 110002',))

    def test_the_longest_name_and_address_are_kept_whole(self):
        """A3 as well: the log holds them in full."""
        name, address = 'M' * 200, 'A' * 1000
        self.save(customer_name=name, address=address)
        self.assertConfirmed(self.press(**TICKS))
        self.assertEqual(self.stored('customer_name', 'site_address'),
                         (name, f'{address}, 110001'))
        logs = {column: new for column, _old, new in self.logs()}
        self.assertEqual((logs['customer_name'], logs['site_address']),
                         (name, f'{address}, 110001'))
        for field, text in (('customer_name', 'M' * 201), ('address', 'A' * 1001)):
            response = self.post(self.bd, {**FULL, **MONEY, field: text})
            self.assertIn('can be at most', self.errors(response)[field])

    def test_two_decimals_of_a_size_are_kept(self):
        self.save(size_kw='8.68')
        self.assertConfirmed(self.press(**TICKS))
        self.assertEqual(self.stored('dc_capacity_kw'), (D('8.68'),))

    def test_a_pin_alone(self):
        self.save(address='')
        page = self.check()
        self.assertContains(page, 'PIN not saved: type the address too.')
        self.assertConfirmed(self.press(page, **TICKS))
        self.assertEqual(self.stored('site_address'), ('Old Road',))

    def test_two_different_pins_are_refused_on_check_and_on_confirm(self):
        self.save(address='12 Sun Road 110002')
        page = self.check()
        self.assertContains(page, 'not ready to confirm')
        self.assertContains(page, 'The address ends with PIN 110002, but the PIN code box has '
                                  '110001.')
        self.assertContains(page, 'href="#f-address"')
        self.assertNotContains(page, 'oc-confirm-btn')
        before = self.everything()
        response = _client(self.bd).post(self.url(), {
            'action': 'confirm', 'fingerprint': self.fingerprint(), **TICKS})
        self.assertConfirmedTo(response, 'Not confirmed. The address ends with PIN 110002')
        self.assertEqual(self.everything(), before)

    def assertConfirmedTo(self, response, words):
        self.assertRedirects(response, self.url() + '?check=1', fetch_redirect_response=False)
        self.assertIn(words, [str(m) for m in get_messages(response.wsgi_request)][0])

    def test_each_project_value_changed_after_the_check_page(self):
        """D13."""
        self.save()
        for column, value in dict(
                customer_name='Third', customer_phone='9800000001', customer_email=None,
                site_address='Third Road', city='Pune', state='Goa',
                dc_capacity_kw=D('4.00')).items():
            with self.subTest(column):
                page = self.check()
                self.change_site(**{column: value})
                before = self.everything()
                self.assertConfirmedTo(self.press(page, **TICKS), 'changed after this page was')
                self.assertEqual(self.everything(), before)

    def test_only_the_mobile_changed_after_a_confirm(self):
        """A4, also with M1 received and with a price per kW that was ticked before."""
        for paid, price, first in ((False, '300000', {}), (True, '300000', {}),
                                   (True, '1500000', {'ok_rate': '1'})):
            with self.subTest(paid=paid, price=price):
                self.site = _site(self)
                self.save(project_cost=price)
                self.assertConfirmed(self.press(**first))
                if paid:
                    # A test-only write standing in for Finance; no race to guard.
                    PaymentMilestone.objects.filter(project=self.site, milestone_name='M1') \
                        .update(status='Received', amount_received=D(price) / 5)
                self.save(project_cost=price, mobile='+91 98111 11112')
                page = self.check()
                self.assertEqual((self.names(page), self.names(page, 'needs')),
                                 (['mobile'], ['ok_mobile']))
                before, feed = self.everything(), self.feed()
                self.assertConfirmed(self.press(page, ok_mobile='1'))
                after = self.everything()
                self.assertEqual(after['PaymentMilestone'], before['PaymentMilestone'])
                self.assertEqual(after['StatusTransition'], before['StatusTransition'])
                self.assertEqual(self.feed(), feed + ['Edited project fields: customer_phone'])
                self.assertEqual(self.logs()[-1],
                                 ('customer_phone', '9876543210', '9811111112'))
                self.assertEqual(len(after['ProjectFieldEditLog']),
                                 len(before['ProjectFieldEditLog']) + 1)

    def test_a_completed_site(self):
        """A8."""
        self.change_site(status='Commissioned')
        self.save()
        self.assertConfirmed(self.press(**TICKS))
        self.assertEqual(self.details(), WRITTEN)

    def test_a_popup_opened_before_a_confirm_and_saved_after_it(self):
        self.change_site(contract_value=None)
        self.save()
        opened = self.open_popup()
        self.assertConfirmed(self.press(**TICKS))
        self.assertSaved(self.save_popup(opened, target_commissioning_date='2027-02-20'),
                         'Updated 1 field.')
        self.assertEqual((self.price(), self.details()), (300000, WRITTEN))
        # A size typed in that old pop-up is refused: Confirm changed it meanwhile.
        self.assertRefused(self.save_popup(opened, dc_capacity_kw='9'), 'PMS now has 5.50')
        self.assertEqual(self.details(), WRITTEN)


@LIVE
class ReaderTests(Details, TestCase):
    """D7, D10, D11."""

    def setUp(self):
        _people(self)
        self.site = _site(self, contract_value=D(300000), customer_phone='9811111112')
        self.readers = (self.bd, self.pm, self.pc, self.finance, _profile('b2b_ceo', 'CEO'),
                        _profile('b2b_admin', 'Admin'), _profile('b2b_sys', 'System Admin'))
        self.line = (f'Mobile changed from 98xxxxxx12 by {display_name(self.bd)} on '
                     f'{timezone.localdate().day} {timezone.localdate():%b %Y}')

    def test_the_masked_line_for_every_reader(self):
        self.save()
        for who in self.readers:
            self.assertNotContains(self.open(who), 'Mobile changed')
        self.assertConfirmed(self.press(ok_mobile='1'))
        for who in self.readers:
            with self.subTest(who.role):
                page = self.open(who)
                self.assertContains(page, self.line, count=1)
                self.assertNotContains(page, '9811111112')

    def test_only_the_latest_change(self):
        self.save()
        self.press(ok_mobile='1')
        self.save(mobile='9700000034')
        self.press(ok_mobile='1')
        page = self.open(self.pm)
        self.assertContains(page, 'Mobile changed from 98xxxxxx10 by', count=1)
        self.assertNotContains(page, '98xxxxxx12')

    def test_what_pms_has_is_said_only_after_a_confirm(self):
        self.save()
        self.change_site(city='Agra')
        for who in self.readers:
            self.assertNotContains(self.open(who), 'PMS has: ')
        self.press(ok_mobile='1')
        for who in self.readers:
            self.assertNotContains(self.open(who), 'PMS has: ')
        self.change_site(city='Pune', site_address='1234 5678 9012 Road', customer_email=None,
                         dc_capacity_kw=D('7.00'))
        for who in self.readers:
            with self.subTest(who.role):
                page = self.open(who)
                for words in ('Pune', 'blank', '7 kW',
                              'a value with a 12-digit number, not shown here'):
                    self.assertContains(page, f'PMS has: {words}')
                self.assertNotContains(page, '1234 5678')

    def test_the_pm_side_sees_the_details_and_no_money(self):
        self.save(project_cost='333333.33')
        self.press(ok_price='1', ok_mobile='1', reason='More')
        self.change_site(city='Pune')
        for who in (self.pm, self.pc):
            page = self.open(who)
            self.assertContains(page, 'PMS has: Pune')
            for text in ('Contract price', 'Payment terms', 'data-money', '333333', '3,33,333',
                         '66,667', 'onfirmed by', '₹'):
                self.assertNotContains(page, text)

    def test_the_page_costs_one_more_query_and_only_after_a_confirm(self):
        def cost():
            client = _client(self.pm)
            with CaptureQueriesContext(connection) as queries:
                client.get(self.url())
            return len(queries)
        self.save()
        before = cost()
        self.press(ok_mobile='1')
        self.assertEqual(cost(), before + 1)


@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
@LIVE
class PopupAndConfirmTests(Details, TransactionTestCase):
    """D12: the pop-up and Confirm take the same site lock, so each waits for the other."""

    def setUp(self):
        _people(self)
        self.site = _site(self, contract_value=D(250000), **OTHER)
        self.save()

    def both(self, first, **typed):
        """Run the two at once, `first` holding the site until the other has reached it."""
        holding, results = threading.Event(), {}
        here, site = threading.local(), Project.objects.get(pk=self.site.pk)
        mark, opened, client = self.fingerprint(), self.open_popup(), _client(self.pm)
        real_popup, real_confirm = views._site_fields_to_save, oc.check_fingerprint

        def pause():
            if getattr(here, 'name', '') == first:
                holding.set()
                threading.Event().wait(1)

        def popup_step(form, locked):
            pause()
            return real_popup(form, locked)

        def confirm_step(*args):
            pause()
            return real_confirm(*args)

        def confirm():
            oc.confirm_order_confirmation(self.bd.user, site, mark, reason='More',
                                          ticks=['ok_price', *TICKS])
            return 'confirmed'

        def popup():
            response = client.post(self.popup_url(), {**opened, **typed}, **HX)
            return 'saved' if 'HX-Trigger' in response else 'refused'

        def run(name, job):
            here.name = name
            try:
                if name != first:
                    holding.wait(10)
                results[name] = job()
            except oc.OrderConfirmationRefused as refused:
                results[name] = type(refused).__name__
            except Exception as exc:          # surfaced by the caller's assertions
                results[name] = repr(exc)
            finally:
                connection.close()            # this thread's own connection

        with mock.patch.object(views, '_site_fields_to_save', popup_step), \
                mock.patch.object(oc, 'check_fingerprint', confirm_step):
            threads = [threading.Thread(target=run, args=item)
                       for item in (('confirm', confirm), ('popup', popup))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        print(f'\n[two connections] {self._testMethodName} first={first}: {results}')
        return results

    def test_both_changes_are_kept_whoever_is_first(self):
        for first in ('confirm', 'popup'):
            with self.subTest(first=first):
                self.site = _site(self, contract_value=D(250000), **OTHER)
                self.save()
                self.assertEqual(self.both(first, site_name='Roof B'),
                                 {'confirm': 'confirmed', 'popup': 'saved'})
                self.assertEqual((self.price(), self.details(), self.stored('site_name')),
                                 (300000, WRITTEN, ('Roof B',)))

    def test_both_change_the_size(self):
        """The second to reach the site is refused, and nothing of it is written."""
        self.assertEqual(self.both('confirm', dc_capacity_kw='9'),
                         {'confirm': 'confirmed', 'popup': 'refused'})
        self.assertEqual(self.stored('dc_capacity_kw'), (D('5.50'),))
        self.site = _site(self, contract_value=D(250000), **OTHER)
        self.save()
        self.assertEqual(self.both('popup', dc_capacity_kw='9'),
                         {'confirm': 'CheckOutOfDate', 'popup': 'saved'})
        self.assertEqual((self.stored('dc_capacity_kw', 'customer_name'), self.price()),
                         ((D('9.00'), 'M Shah'), 250000))
