"""OCF-B2b — Confirm also writes the customer's details to the project, and the "edit site
fields" pop-up saves only what the person changed.

WHY THIS FILE EXISTS
--------------------
Two writers now share a site's details, so neither may put the other's value back. What is
pinned (Zuber's rulings D1-D13 and answers, 31 Dec 2026):
* D8, Q2. The pop-up saves only its changed boxes, compared as values, on the locked row. A
  changed box that changed in PMS meanwhile refuses the whole save. Without the hidden
  copies it behaves as before.

Run with:
    python manage.py test projects.tests_ocf_b2b --settings=solarpms.test_settings
The two-connection tests need Postgres and are skipped on SQLite:
    python manage.py test projects.tests_ocf_b2b.PopupAtOnceTests
"""
import threading
from datetime import date
from decimal import Decimal as D
from html.parser import HTMLParser
from unittest import mock, skipUnless

from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import views
from .models import ActivityLog, Project, ProjectFieldEditLog
from .tests_milestone_log import _client
from .tests_ocf_b1 import ON_POSTGRES, _people, _site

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
