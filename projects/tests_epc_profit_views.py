"""
FIN-P-B2 — the EPC costs screen (/finance/epc/, views_epc_profit).

Pins: every role on every URL, GET and POST (Finance only; confirm and undo the Finance
Head's, also by hand-made POST); a new site listed with no record, the page writing nothing
and the first save creating one record; pre-filled values saved with "PMS" as their source;
tabs, counts and search agreeing, every row in exactly one work tab except Cancelled sites
(All only); stale save, confirm, undo and leave out refused; bulk confirm with a good, an
incomplete and a stale row; warnings shown and never blocking; a refused save keeping what
was typed; the same query count at 3 and 60 sites on every tab; no ActivityLog or
StatusTransition row; every write passing a version (G9); and Zuber's B2 rulings 1, 2, 5,
8, 11 and 12. Plus the two links (G13) and the history page (G10).
"""
import re
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import epc_profit
from .epc_profit import NEW_VERSION, STALE_MESSAGE, record_version, save_figures
from .models import (
    ActivityLog, EpcProfitHistory, EpcProfitRecord, Project, ProjectPhase, StatusTransition,
    Task, TaskTemplate, TaskTemplatePhase, TaskTemplateTask, ResidentialHandover,
)
from .tests_epc_profit import _profile

D = Decimal
LIST = reverse('finance_epc')
SAVE = reverse('finance_epc_save')
CONFIRM = reverse('finance_epc_confirm')
UNDO = reverse('finance_epc_undo')
LEAVE = reverse('finance_epc_leave_out')
BACK = reverse('finance_epc_bring_back')
POSTS = (SAVE, CONFIRM, UNDO, LEAVE, BACK)

ROW_RE = re.compile(r'data-row="([pr]\d+)" data-tab="(\w+)"')
COUNT_RE = re.compile(r'data-tab="(\w+)">[^<]*<span class="num" data-count>(\d+)</span>')


def _client(profile):
    c = Client(SERVER_NAME='localhost')
    c.force_login(profile.user)
    return c


class ScreenBase(TestCase):

    def setUp(self):
        self.fin = _profile('sc_fin', 'Finance')
        self.fin2 = _profile('sc_fin2', 'Finance')
        self.head = _profile('sc_head', 'Finance', head=True)
        self.others = {
            'CEO': _profile('sc_ceo', 'CEO'),
            'Admin': _profile('sc_admin', 'Admin'),
            'System Admin': _profile('sc_sysadmin', 'System Admin'),
            'PM': _profile('sc_pm', 'PM'),
            'BD': _profile('sc_bd', 'BD'),
            'SCM': _profile('sc_scm', 'SCM'),
            'Project Coordinator': _profile('sc_coord', 'Project Coordinator'),
            'Site Engineer': _profile('sc_se', 'Site Engineer'),
            'Design': _profile('sc_design', 'Design'),
            'inactive Finance': _profile('sc_fin_off', 'Finance', active=False),
            'CEO flagged Head': _profile('sc_ceo_head', 'CEO', head=True),
        }
        template = TaskTemplate.objects.create(code='RES', label='Residential',
                                               project_type='Residential', version_no=1)
        phase = TaskTemplatePhase.objects.create(template=template, code='CLOSE',
                                                 label='Closure', sort_order=9)
        self.handover_tt = TaskTemplateTask.objects.create(
            phase=phase, code=ResidentialHandover.TASK_CODE, label='Customer Handover',
            sort_order=1)
        self.site = self.make_site('Kapil Acharya', dc='3.00', value='180000.00')

    # -- builders -------------------------------------------------------------

    def make_site(self, name='Customer', *, dc='5.00', value='300000.00', status='Active',
                  project_type='Residential', is_deleted=False, is_test=False):
        return Project.objects.create(
            customer_name=name, status=status, project_type=project_type,
            customer_phone='9876543210', site_address='1 Sun Road', city='Jaipur',
            state='Rajasthan', dc_capacity_kw=D(dc) if dc is not None else None,
            contract_value=D(value) if value is not None else None,
            is_deleted=is_deleted, is_test=is_test)

    def handover(self, site, status=Task.DONE, not_applicable=False):
        phase = ProjectPhase.objects.create(project=site, phase_name='Closure', phase_order=9)
        return Task.objects.create(phase=phase, task_name='Customer Handover', task_order=1,
                                   template_task=self.handover_tt, status=status,
                                   is_not_applicable=not_applicable)

    def complete(self, site, cost='150000', **values):
        figures = {'advance_month': '2026-05', 'sold_size_kw': '3', 'order_amount': '180000',
                   'direct_cost': cost}
        figures.update(values)
        return save_figures(self.fin.user, project=site, values=figures, complete=True)

    def get(self, profile=None, tab='fill', q='', **extra):
        params = {'tab': tab}
        if q:
            params['q'] = q
        return _client(profile or self.fin).get(LIST, params, **extra)

    def rows(self, response):
        return ROW_RE.findall(response.content.decode())

    def keys(self, response):
        return [key for key, _tab in self.rows(response)]

    def counts(self, response):
        return {tab: int(n) for tab, n in COUNT_RE.findall(response.content.decode())}

    def row_html(self, response, key):
        html = response.content.decode()
        start = html.index(f'id="row-{key}"')
        end = html.find('<div class="qitem', start + 1)
        return html[start:end if end != -1 else None]

    def save_post(self, site=None, record=None, profile=None, tab='fill', follow=True,
                  complete=False, **fields):
        """POST the row form as the page would: the version it was drawn with, and every
        field as shown (pre-fill included) unless overridden."""
        data = {'tab': tab, 'q': '', 'next': fields.pop('next', '')}
        if record is not None:
            data.update(record=record.pk, version=fields.pop('version', record_version(record)))
        else:
            data.update(project=site.pk, version=fields.pop('version', NEW_VERSION))
        data.update(fields)
        if complete:
            data['complete'] = 'on'
        return _client(profile or self.fin).post(SAVE, data, follow=follow)


# ---------------------------------------------------------------------------
# 1. Access: every role on every URL
# ---------------------------------------------------------------------------

class AccessTests(ScreenBase):

    def test_finance_and_the_head_open_the_list_and_history(self):
        rec = self.complete(self.site)
        for profile in (self.fin, self.head):
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.get(profile).status_code, 200)
                page = _client(profile).get(reverse('finance_epc_history', args=[rec.pk]))
                self.assertEqual(page.status_code, 200)

    def test_every_other_role_gets_403_on_every_url_get_and_post(self):
        rec = self.complete(self.site)
        history = reverse('finance_epc_history', args=[rec.pk])
        before = (EpcProfitRecord.objects.count(), EpcProfitHistory.objects.count())
        for label, profile in self.others.items():
            c = _client(profile)
            with self.subTest(role=label):
                self.assertEqual(c.get(LIST).status_code, 403)
                self.assertEqual(c.get(history).status_code, 403)
                for url in POSTS:
                    response = c.post(url, {'record': rec.pk, 'version': record_version(rec),
                                            'note': 'n', 'rows': [rec.pk],
                                            f'v{rec.pk}': record_version(rec),
                                            'direct_cost': '1'})
                    self.assertEqual(response.status_code, 403, url)
        self.assertEqual(before, (EpcProfitRecord.objects.count(),
                                  EpcProfitHistory.objects.count()))

    def test_anonymous_is_sent_to_login(self):
        c = Client(SERVER_NAME='localhost')
        for url in (LIST,) + POSTS:
            with self.subTest(url=url):
                response = c.post(url) if url != LIST else c.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], '/login/')

    def test_methods(self):
        c = _client(self.fin)
        self.assertEqual(c.post(LIST).status_code, 405)
        for url in POSTS:
            with self.subTest(url=url):
                self.assertEqual(c.get(url).status_code, 405)

    def test_a_finance_user_who_is_not_the_head_cannot_confirm_or_undo_by_hand(self):
        rec = self.complete(self.site)
        c = _client(self.fin)
        response = c.post(CONFIRM, {'rows': [rec.pk], f'v{rec.pk}': record_version(rec)})
        self.assertEqual(response.status_code, 403)
        rec.refresh_from_db()
        self.assertEqual(rec.status, EpcProfitRecord.ENTERED)
        epc_profit.confirm(self.head.user, rec)
        rec.refresh_from_db()
        response = c.post(UNDO, {'record': rec.pk, 'version': record_version(rec),
                                 'note': 'mine'})
        self.assertEqual(response.status_code, 403)
        rec.refresh_from_db()
        self.assertEqual(rec.status, EpcProfitRecord.CONFIRMED)

    def test_other_finance_users_see_ready_without_ticks(self):
        self.complete(self.site)
        plain = self.get(self.fin, tab='ready').content.decode()
        self.assertNotIn('data-tick', plain)
        self.assertNotIn('id="bulk-confirm"', plain)
        head = self.get(self.head, tab='ready').content.decode()
        self.assertIn('data-tick', head)
        self.assertIn('id="bulk-confirm"', head)
        self.assertIn('data-select-all', head)


# ---------------------------------------------------------------------------
# 2. The live list (F16) and saving (G5, G6)
# ---------------------------------------------------------------------------

class ListAndSaveTests(ScreenBase):

    def test_a_new_site_appears_with_no_record_and_opening_writes_nothing(self):
        new = self.make_site('Neha Gupta', value='250000.00')
        before = (EpcProfitRecord.objects.count(), EpcProfitHistory.objects.count(),
                  ActivityLog.objects.filter(action_code__startswith='epc').count())
        for tab in ('fill', 'ready', 'confirmed', 'left', 'all'):
            self.assertEqual(self.get(tab=tab).status_code, 200)
        response = self.get()
        self.assertIn(f'p{new.pk}', self.keys(response))
        self.assertIn('Neha Gupta', self.row_html(response, f'p{new.pk}'))
        self.assertIn('from PMS', self.row_html(response, f'p{new.pk}'))
        self.assertEqual(before, (EpcProfitRecord.objects.count(),
                                  EpcProfitHistory.objects.count(),
                                  ActivityLog.objects.filter(
                                      action_code__startswith='epc').count()))
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_the_first_save_creates_one_record_and_keeps_pms_as_the_source(self):
        response = self.save_post(self.site, customer_name='Kapil Acharya',
                                  sold_size_kw='3', order_amount='180000',
                                  direct_cost='150000', advance_month='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(EpcProfitRecord.objects.count(), 1)
        rec = EpcProfitRecord.objects.get()
        self.assertEqual(rec.project_id, self.site.pk)
        self.assertEqual(rec.sold_size_source, EpcProfitRecord.SOURCE_PMS)
        self.assertEqual(rec.order_amount_source, EpcProfitRecord.SOURCE_PMS)
        self.assertEqual(rec.direct_cost_source, EpcProfitRecord.SOURCE_TYPED)
        # The same form again (now with the record and its version) creates nothing more.
        self.save_post(record=rec, customer_name='Kapil Acharya', sold_size_kw='3',
                       order_amount='180000', direct_cost='150000')
        self.assertEqual(EpcProfitRecord.objects.count(), 1)

    def test_the_page_draws_prefill_into_the_form(self):
        html = self.row_html(self.get(), f'p{self.site.pk}')
        self.assertIn('name="order_amount" value="180000"', html)
        self.assertIn('name="sold_size_kw" value="3"', html)
        self.assertIn(f'name="version" value="{NEW_VERSION}"', html)
        self.assertIn(f'name="project" value="{self.site.pk}"', html)

    def test_a_refused_save_keeps_what_was_typed(self):
        response = self.save_post(self.site, customer_name='Kapil A.', advance_month='2019-06',
                                  sold_size_kw='3', order_amount='180000',
                                  direct_cost='123456.78', complete=True, follow=False)
        self.assertEqual(response.status_code, 200)   # re-drawn, not redirected (ruling 6)
        html = self.row_html(response, f'p{self.site.pk}')
        self.assertIn('before January 2020', html)
        self.assertIn('name="advance_month" value="2019-06"', html)
        self.assertIn('name="direct_cost" value="123456.78"', html)
        self.assertIn('name="customer_name" value="Kapil A."', html)
        self.assertRegex(html, r'name="complete" x-ref="complete" checked')
        self.assertIn('open: true', html)
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_saving_returns_to_the_same_tab_and_search(self):
        response = self.save_post(self.site, tab='all', q='', follow=False,
                                  order_amount='180000')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], LIST + '?tab=all#epc-msg')
        self.assertNotIn('180000', response['Location'])

    def test_warnings_show_and_do_not_block(self):
        loss = self.make_site('Loss Customer', value='175000.00')
        rich = self.make_site('Rich Customer', value='2606823.00')
        self.complete(loss, order_amount='175000', cost='181500')
        self.complete(rich, order_amount='2606823', cost='1780000')
        response = self.get(self.head, tab='ready')
        for site, figure in ((loss, '−₹6,500 · −3.71%'), (rich, '₹8,26,823 · 31.72%')):
            html = self.row_html(response, f'p{site.pk}')
            with self.subTest(site=site.customer_name):
                self.assertIn(figure, html)
                self.assertIn('Check: are all costs in?', html)
                self.assertIn('data-tick', html)
        recs = list(EpcProfitRecord.objects.filter(project__in=[loss, rich]))
        data = {'tab': 'ready', 'rows': [r.pk for r in recs]}
        data.update({f'v{r.pk}': record_version(r) for r in recs})
        _client(self.head).post(CONFIRM, data)
        self.assertEqual(EpcProfitRecord.objects.filter(status='confirmed').count(), 2)

    def test_margin_shows_two_places_and_paise_only_when_there_are_some(self):
        self.complete(self.site, cost='174664', order_amount='180000.50')
        html = self.row_html(self.get(tab='ready'), f'p{self.site.pk}')
        self.assertIn('₹5,336.50 · 2.96%', html)
        self.assertIn('₹1,80,000.50', html)
        self.assertIn('₹1,74,664<', html)


# ---------------------------------------------------------------------------
# 3. Tabs, counts and search (G2, G11)
# ---------------------------------------------------------------------------

class TabTests(ScreenBase):

    def setUp(self):
        super().setUp()
        self.ready = self.make_site('Ready Rao')
        self.complete(self.ready)
        self.confirmed = self.make_site('Confirmed Chand')
        epc_profit.confirm(self.head.user, self.complete(self.confirmed))
        self.left = self.make_site('Left Lal')
        epc_profit.leave_out_site(self.fin.user, self.left, 'Duplicate')
        self.cancelled = self.make_site('Cancelled Kumar', status='Cancelled')
        save_figures(self.fin.user, project=self.cancelled, values={'direct_cost': '1000'})
        self.gone = self.make_site('Gone Gupta')
        self.complete(self.gone)
        Project.objects.filter(pk=self.gone.pk).update(is_deleted=True)
        self.tested = self.make_site('Test Tiwari')
        save_figures(self.fin.user, project=self.tested, values={'direct_cost': '1000'})
        Project.objects.filter(pk=self.tested.pk).update(is_test=True)
        self.hand = epc_profit.add_by_hand(self.fin.user, 'Hand Added')
        self.draft = self.make_site('Draft Dutta', status='Draft')
        self.opex = self.make_site('OPEX site', project_type='OPEX')

    def test_every_row_is_in_exactly_one_work_tab_except_cancelled(self):
        tabs = {tab: set(self.keys(self.get(tab=tab)))
                for tab in ('fill', 'ready', 'confirmed', 'left', 'all')}
        work = [tabs[t] for t in ('fill', 'ready', 'confirmed', 'left')]
        for i, a in enumerate(work):
            for b in work[i + 1:]:
                self.assertEqual(a & b, set())
        cancelled = f'p{self.cancelled.pk}'
        self.assertEqual(set().union(*work), tabs['all'] - {cancelled})
        self.assertIn(cancelled, tabs['all'])
        self.assertEqual(tabs['ready'], {f'p{self.ready.pk}', f'p{self.gone.pk}'})
        self.assertEqual(tabs['confirmed'], {f'p{self.confirmed.pk}'})
        self.assertEqual(tabs['left'], {f'p{self.left.pk}'})
        self.assertEqual(tabs['fill'], {f'p{self.site.pk}', f'p{self.tested.pk}',
                                        f'r{self.hand.pk}', f'p{self.draft.pk}'})
        self.assertNotIn(f'p{self.opex.pk}', tabs['all'])

    def test_counts_agree_with_the_rows_with_and_without_a_search(self):
        for q in ('', 'gupta', 'HRP-RES', 'nobody-matches'):
            for tab in ('fill', 'ready', 'confirmed', 'left', 'all'):
                response = self.get(tab=tab, q=q)
                with self.subTest(q=q, tab=tab):
                    self.assertEqual(self.counts(response)[tab], len(self.keys(response)))
            counts = self.counts(self.get(q=q))
            self.assertEqual(counts['all'], sum(counts[t] for t in
                                                ('fill', 'ready', 'confirmed', 'left'))
                             + (1 if not q or q.casefold() in 'cancelled kumar hrp-res' else 0))

    def test_search_by_customer_or_project_code(self):
        self.assertEqual(self.keys(self.get(tab='all', q='gupta')), [f'p{self.gone.pk}'])
        code = self.ready.project_id.lower()
        self.assertEqual(self.keys(self.get(tab='all', q=code)), [f'p{self.ready.pk}'])
        response = self.get(tab='all', q='nobody-matches')
        self.assertContains(response, 'data-empty')

    def test_marks(self):
        html = self.get(tab='all').content.decode()
        for key, mark in ((f'p{self.cancelled.pk}', 'cancelled'), (f'p{self.gone.pk}', 'deleted'),
                          (f'p{self.tested.pk}', 'out-of-scope'), (f'r{self.hand.pk}', 'hand'),
                          (f'p{self.draft.pk}', 'draft'), (f'p{self.left.pk}', 'left')):
            with self.subTest(mark=mark):
                start = html.index(f'id="row-{key}"')
                self.assertIn(f'data-mark="{mark}"', html[start:html.find('class="qdet"', start)])

    def test_pms_change_after_confirmation_is_flagged(self):
        Project.objects.filter(pk=self.confirmed.pk).update(contract_value=D('190000'))
        html = self.row_html(self.get(tab='confirmed'), f'p{self.confirmed.pk}')
        self.assertIn('data-mark="pms-changed"', html)
        self.assertIn('data-pms-change', html)

    def test_same_query_count_at_3_and_60_sites(self):
        def counts():
            out = {}
            c = _client(self.head)
            for tab in ('fill', 'ready', 'confirmed', 'left', 'all'):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(c.get(LIST, {'tab': tab}).status_code, 200)
                out[tab] = len(ctx)
            return out

        small = counts()
        for i in range(57):
            site = self.make_site(f'Bulk {i}')
            if i % 3 == 0:
                self.complete(site)
            if i % 5 == 0:
                self.handover(site)
        large = counts()
        self.assertEqual(small, large)
        print(f'\nEPC costs queries per tab (head), small / large: {small} / {large}')


# ---------------------------------------------------------------------------
# 4. G9 — stale writes refused
# ---------------------------------------------------------------------------

class StaleTests(ScreenBase):

    def test_stale_save_is_refused_and_keeps_what_was_typed(self):
        rec = self.complete(self.site)
        old = record_version(rec)
        save_figures(self.fin2.user, record=rec, values={'direct_cost': '160000'},
                     complete=True)
        response = self.save_post(record=rec, version=old, follow=False, tab='ready',
                                  customer_name='Kapil Acharya', advance_month='2026-05',
                                  sold_size_kw='3', order_amount='180000',
                                  direct_cost='155555')
        self.assertEqual(response.status_code, 200)
        html = self.row_html(response, f'p{self.site.pk}')
        self.assertIn(STALE_MESSAGE, html)
        self.assertIn('name="direct_cost" value="155555"', html)
        rec.refresh_from_db()
        self.assertEqual(rec.direct_cost, D('160000'))

    def test_a_first_save_after_someone_else_saved_is_refused(self):
        save_figures(self.fin2.user, project=self.site, values={'direct_cost': '1000'})
        response = self.save_post(self.site, follow=False, direct_cost='2000')
        self.assertContains(response, STALE_MESSAGE)
        self.assertEqual(EpcProfitRecord.objects.get().direct_cost, D('1000'))

    def test_stale_undo_and_leave_out_are_refused(self):
        rec = epc_profit.confirm(self.head.user, self.complete(self.site))
        old = record_version(rec)
        epc_profit.undo_confirm(self.head.user, rec, 'recheck')
        epc_profit.confirm(self.head.user, EpcProfitRecord.objects.get())
        response = _client(self.head).post(UNDO, {'record': rec.pk, 'version': old,
                                                  'note': 'again', 'tab': 'confirmed'})
        self.assertContains(response, STALE_MESSAGE)
        self.assertContains(response, '>again</textarea>')
        self.assertEqual(EpcProfitRecord.objects.get().status, EpcProfitRecord.CONFIRMED)

        other = self.make_site('Other')
        mine = save_figures(self.fin.user, project=other, values={'direct_cost': '1'})
        stale = record_version(mine)
        save_figures(self.fin2.user, record=mine, values={'direct_cost': '2'})
        response = _client(self.fin).post(LEAVE, {'record': mine.pk, 'version': stale,
                                                  'note': 'dup'})
        self.assertContains(response, STALE_MESSAGE)
        mine.refresh_from_db()
        self.assertFalse(mine.left_out)

    def test_stale_leave_out_of_an_unsaved_row_is_refused(self):
        save_figures(self.fin2.user, project=self.site, values={'direct_cost': '1'})
        response = _client(self.fin).post(LEAVE, {'project': self.site.pk,
                                                  'version': NEW_VERSION, 'note': 'dup'})
        self.assertContains(response, STALE_MESSAGE)
        self.assertFalse(EpcProfitRecord.objects.get().left_out)

    def test_a_post_without_a_version_is_refused(self):
        rec = save_figures(self.fin.user, project=self.site, values={'direct_cost': '1'})
        response = _client(self.fin).post(SAVE, {'record': rec.pk, 'direct_cost': '2',
                                                 'customer_name': 'Kapil Acharya'})
        self.assertContains(response, STALE_MESSAGE)

    def test_bulk_confirm_with_a_good_an_incomplete_and_a_stale_row(self):
        good = self.complete(self.make_site('Good Goyal'))
        incomplete = save_figures(self.fin.user, project=self.make_site('Half Hans'),
                                  values={'order_amount': '1000', 'direct_cost': '900'})
        stale = self.complete(self.make_site('Stale Sen'))
        stale_version = record_version(stale)
        save_figures(self.fin2.user, record=stale, values={'direct_cost': '149000'},
                     complete=True)
        data = {'tab': 'ready', 'rows': [good.pk, incomplete.pk, stale.pk],
                f'v{good.pk}': record_version(good),
                f'v{incomplete.pk}': record_version(incomplete),
                f'v{stale.pk}': stale_version}
        response = _client(self.head).post(CONFIRM, data, follow=True)
        html = response.content.decode()
        self.assertIn('Confirmed 1 of 3.', html)
        self.assertEqual(html.count('data-result="success"'), 1)
        self.assertEqual(html.count('data-result="danger"'), 2)
        self.assertIn('Half Hans', html)
        self.assertIn('Enter the advance month, sold size before confirming.', html)
        self.assertIn(f'Stale Sen ({stale.project.project_id}): {STALE_MESSAGE}', html)
        statuses = dict(EpcProfitRecord.objects.values_list('customer_name', 'status'))
        self.assertEqual(statuses['Good Goyal'], 'confirmed')
        self.assertEqual(statuses['Half Hans'], 'entered')
        self.assertEqual(statuses['Stale Sen'], 'entered')

    def test_every_screen_write_passes_a_version(self):
        """B2 ruling 7: optional in the writer, always passed by this screen."""
        rec = self.complete(self.site)
        site2 = self.make_site('Second')
        calls = []

        def spy(name):
            real = getattr(epc_profit, name)

            def wrapper(*args, **kwargs):
                calls.append((name, kwargs.get('expected_version')))
                return real(*args, **kwargs)
            return wrapper

        names = ('save_figures', 'confirm', 'undo_confirm', 'leave_out', 'leave_out_site',
                 'bring_back')
        patches = [mock.patch.object(epc_profit, n, spy(n)) for n in names]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        head = _client(self.head)
        self.save_post(record=rec, profile=self.head, direct_cost='150001', complete=True)
        rec.refresh_from_db()
        head.post(CONFIRM, {'rows': [rec.pk], f'v{rec.pk}': record_version(rec)})
        rec.refresh_from_db()
        head.post(UNDO, {'record': rec.pk, 'version': record_version(rec), 'note': 'n'})
        rec.refresh_from_db()
        head.post(LEAVE, {'record': rec.pk, 'version': record_version(rec), 'note': 'n'})
        rec.refresh_from_db()
        head.post(BACK, {'record': rec.pk, 'version': record_version(rec), 'note': 'n'})
        head.post(LEAVE, {'project': site2.pk, 'version': NEW_VERSION, 'note': 'n'})
        self.assertEqual(sorted({n for n, _ in calls}), sorted(names))
        for name, version in calls:
            with self.subTest(name=name):
                self.assertIsNotNone(version)


# ---------------------------------------------------------------------------
# 5. Zuber's B2 rulings
# ---------------------------------------------------------------------------

class RulingTests(ScreenBase):

    # Ruling 1: leave out a row with nothing saved.
    def test_leave_out_an_unsaved_row(self):
        response = _client(self.fin).post(LEAVE, {'project': self.site.pk,
                                                  'version': NEW_VERSION,
                                                  'note': 'Order cancelled by phone',
                                                  'tab': 'fill'}, follow=True)
        rec = EpcProfitRecord.objects.get()
        self.assertTrue(rec.left_out)
        self.assertEqual(rec.left_out_note, 'Order cancelled by phone')
        self.assertEqual(list(EpcProfitHistory.objects.filter(record=rec)
                              .values_list('action', flat=True)), ['created', 'left_out'])
        self.assertContains(response, 'Left Kapil Acharya out of the report. It moved to Left out.')
        self.assertIn(f'p{self.site.pk}', self.keys(self.get(tab='left')))
        back = _client(self.fin).post(BACK, {'record': rec.pk, 'version': record_version(rec),
                                             'note': 'Order is on', 'tab': 'left'}, follow=True)
        self.assertContains(back, 'Brought Kapil Acharya back into the report.')
        self.assertIn(f'p{self.site.pk}', self.keys(self.get(tab='fill')))

    # Ruling 2 (+ G3, F13, ruling 4): costs needed first, then oldest; Draft last.
    def test_order_in_to_fill(self):
        older = self.make_site('Older Ojha')
        newer = self.make_site('Newer Nair')
        draft = self.make_site('Draft Dutta', status='Draft')
        # CX-B3 P5: "costs needed" starts at Completed. A site with Customer Handover Done
        # but still Active (Done Desai) no longer gets the mark.
        handed = self.make_site('Handed Hegde')
        Project.objects.filter(pk=handed.pk).update(status='Commissioned')
        done_active = self.make_site('Done Desai')
        self.handover(done_active)
        na = self.make_site('NA Naidu')
        self.handover(na, not_applicable=True)
        not_done = self.make_site('Busy Bose')
        self.handover(not_done, status=Task.IN_PROGRESS)
        # Same created_at for two sites: pk decides.
        Project.objects.filter(pk__in=[older.pk, newer.pk]).update(
            created_at=Project.objects.get(pk=self.site.pk).created_at)
        response = self.get()
        keys = self.keys(response)
        self.assertEqual(keys[0], f'p{handed.pk}')
        self.assertEqual(keys[-1], f'p{draft.pk}')
        self.assertLess(keys.index(f'p{self.site.pk}'), keys.index(f'p{older.pk}'))
        self.assertLess(keys.index(f'p{older.pk}'), keys.index(f'p{newer.pk}'))
        self.assertIn('data-mark="costs"', self.row_html(response, f'p{handed.pk}'))
        self.assertNotIn('data-mark="costs"', self.row_html(response, f'p{na.pk}'))
        self.assertNotIn('data-mark="costs"', self.row_html(response, f'p{not_done.pk}'))
        self.assertNotIn('data-mark="costs"', self.row_html(response, f'p{done_active.pk}'))
        self.assertIn('data-mark="draft"', self.row_html(response, f'p{draft.pk}'))
        # Costs complete: no longer "costs needed".
        self.complete(handed)
        self.assertNotIn('data-mark="costs"',
                         self.row_html(self.get(tab='ready'), f'p{handed.pk}'))

    # Ruling 5: message on the row; else above the row that followed it; else at the top.
    def test_message_stays_on_a_row_that_stays(self):
        following = self.make_site('Following Fernandes')
        response = self.save_post(self.site, next=f'p{following.pk}', order_amount='180000',
                                  customer_name='Kapil Acharya')
        html = self.row_html(response, f'p{self.site.pk}')
        self.assertIn('data-note="p', html)
        self.assertIn('Saved Kapil Acharya.', html)
        self.assertIn('id="epc-msg"', html)

    def test_message_goes_above_the_following_row_when_the_row_moves(self):
        following = self.make_site('Following Fernandes')
        response = self.save_post(self.site, next=f'p{following.pk}',
                                  customer_name='Kapil Acharya', advance_month='2026-05',
                                  sold_size_kw='3', order_amount='180000', direct_cost='150000',
                                  complete=True)
        html = response.content.decode()
        note = html.index(f'data-note-before="p{following.pk}"')
        self.assertLess(note, html.index(f'id="row-p{following.pk}"'))
        self.assertIn('Saved Kapil Acharya. It moved to Ready to confirm.', html[note:note + 300])
        self.assertNotIn(f'id="row-p{self.site.pk}"', html)

    def test_message_goes_to_the_top_when_no_row_followed(self):
        response = self.save_post(self.site, next='', customer_name='Kapil Acharya',
                                  advance_month='2026-05', sold_size_kw='3',
                                  order_amount='180000', direct_cost='150000', complete=True)
        html = response.content.decode()
        self.assertIn('data-page-message', html)
        top = html.index('data-page-message')
        self.assertIn('It moved to Ready to confirm.', html[top:top + 300])

    # Ruling 8: emptying a saved figure clears it, and the message says so.
    def test_emptying_a_saved_figure_clears_it(self):
        rec = self.complete(self.site)
        response = self.save_post(record=rec, tab='ready', customer_name='Kapil Acharya',
                                  advance_month='2026-05', sold_size_kw='',
                                  order_amount='180000', direct_cost='')
        rec.refresh_from_db()
        self.assertIsNone(rec.direct_cost)
        self.assertIsNone(rec.sold_size_kw)
        self.assertFalse(rec.direct_cost_complete)
        self.assertContains(response, 'Cleared the sold size and direct cost.')
        self.assertEqual(EpcProfitHistory.objects.filter(record=rec, action='cleared').count(), 2)

    def test_emptying_an_unsaved_prefill_clears_nothing(self):
        self.save_post(self.site, customer_name='Kapil Acharya', order_amount='',
                       sold_size_kw='', direct_cost='5')
        rec = EpcProfitRecord.objects.get()
        self.assertIsNone(rec.order_amount)
        self.assertFalse(EpcProfitHistory.objects.filter(action='cleared').exists())

    # Ruling 11: "X - X" pre-fills and saves once; the project keeps its own name.
    def test_repeated_name_is_shown_and_saved_once(self):
        site = self.make_site('Kapil Acharya - Kapil Acharya')
        response = self.get()
        self.assertIn('<b data-name>Kapil Acharya</b>', self.row_html(response, f'p{site.pk}'))
        self.save_post(site, customer_name='Kapil Acharya', direct_cost='1')
        self.assertEqual(EpcProfitRecord.objects.get(project=site).customer_name,
                         'Kapil Acharya')
        site.refresh_from_db()
        self.assertEqual(site.customer_name, 'Kapil Acharya - Kapil Acharya')

    # Ruling 12: the name is in the row form, so Finance can correct it.
    def test_finance_corrects_the_name_in_the_row_form(self):
        html = self.row_html(self.get(), f'p{self.site.pk}')
        self.assertIn('name="customer_name" value="Kapil Acharya"', html)
        self.save_post(self.site, customer_name='Kapil Acharya (Jaipur)', direct_cost='1')
        rec = EpcProfitRecord.objects.get()
        self.assertEqual(rec.customer_name, 'Kapil Acharya (Jaipur)')
        self.assertTrue(EpcProfitHistory.objects.filter(
            record=rec, field='customer_name', new_value='Kapil Acharya (Jaipur)').exists())
        rec2 = save_figures(self.fin.user, record=rec, values={'direct_cost': '2'})
        self.save_post(record=rec2, customer_name='Kapil Acharya', direct_cost='2')
        self.assertEqual(EpcProfitRecord.objects.get().customer_name, 'Kapil Acharya')

    # Ruling 9: the cost field unticks the box in the browser; the server takes the tick.
    def test_cost_field_unticks_and_server_takes_the_tick(self):
        html = self.row_html(self.get(), f'p{self.site.pk}')
        self.assertIn('@input="$refs.complete.checked = false"', html)
        rec = self.complete(self.site)
        self.save_post(record=rec, tab='ready', customer_name='Kapil Acharya',
                       advance_month='2026-05', sold_size_kw='3', order_amount='180000',
                       direct_cost='151000', complete=True)
        rec.refresh_from_db()
        self.assertEqual((rec.direct_cost, rec.direct_cost_complete), (D('151000'), True))


# ---------------------------------------------------------------------------
# 6. History (G10), links (G13), isolation (F12)
# ---------------------------------------------------------------------------

class HistoryLinksIsolationTests(ScreenBase):

    def test_history_page_newest_first_in_plain_words(self):
        rec = self.complete(self.site)
        epc_profit.confirm(self.head.user, rec)
        epc_profit.undo_confirm(self.head.user, EpcProfitRecord.objects.get(), 'Bill missed')
        page = _client(self.fin).get(reverse('finance_epc_history', args=[rec.pk]),
                                     {'tab': 'ready'})
        html = page.content.decode()
        lines = re.findall(r'<li data-line>\s*<div>(.*?)</div>', html)
        self.assertTrue(lines[0].startswith('Undid the confirmation Sc_Head Test made on'))
        self.assertTrue(lines[1].startswith('Confirmed the figures. PMS then held order '
                                            'amount ₹1,80,000 and advance month blank.'))
        self.assertIn('Set the order amount to ₹1,80,000 (PMS figure).', lines)
        self.assertIn('Set the advance month to May 2026 (typed).', lines)
        self.assertIn('Ticked “All costs are in”.', lines)
        self.assertEqual(lines[-1], 'Started the record for Kapil Acharya.')
        self.assertIn('Note: Bill missed', html)
        self.assertIn(f'href="{LIST}?tab=ready"', html)
        self.assertEqual(_client(self.fin).get(
            reverse('finance_epc_history', args=[999999])).status_code, 404)

    def test_the_two_links_show_only_to_finance(self):
        fw = reverse('finance_work')
        sd = reverse('site_dashboard')
        for profile, shown in ((self.fin, True), (self.head, True),
                               (self.others['CEO'], False), (self.others['Admin'], False),
                               (self.others['System Admin'], False)):
            with self.subTest(role=profile.role, head=profile.is_finance_head):
                page = _client(profile).get(fw)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(f'href="{LIST}" data-epc-costs' in page.content.decode(),
                                 shown)
                groups = {g['label']: g['links']
                          for g in _client(profile).get(sd).context['more_groups']}
                labels = [link['label'] for link in groups.get('Finance', [])]
                self.assertEqual('EPC costs' in labels, shown)

    def test_no_activity_log_or_status_transition_rows(self):
        before = (ActivityLog.objects.exclude(action_code='user_login').count(),
                  StatusTransition.objects.count())
        self.save_post(self.site, customer_name='Kapil Acharya', advance_month='2026-05',
                       sold_size_kw='3', order_amount='180000', direct_cost='150000',
                       complete=True)
        rec = EpcProfitRecord.objects.get()
        head = _client(self.head)
        head.post(CONFIRM, {'rows': [rec.pk], f'v{rec.pk}': record_version(rec)})
        rec.refresh_from_db()
        head.post(UNDO, {'record': rec.pk, 'version': record_version(rec), 'note': 'n'})
        rec.refresh_from_db()
        head.post(LEAVE, {'record': rec.pk, 'version': record_version(rec), 'note': 'n'})
        rec.refresh_from_db()
        head.post(BACK, {'record': rec.pk, 'version': record_version(rec), 'note': 'n'})
        other = self.make_site('Other')
        head.post(LEAVE, {'project': other.pk, 'version': NEW_VERSION, 'note': 'n'})
        # force_login writes a 'user_login' row (the login signal); that is the session,
        # not this screen, so it is left out of the count.
        self.assertEqual(ActivityLog.objects.exclude(action_code='user_login').count(),
                         before[0])
        self.assertEqual(StatusTransition.objects.count(), before[1])
        self.assertEqual(EpcProfitHistory.objects.filter(action='brought_back').count(), 1)
