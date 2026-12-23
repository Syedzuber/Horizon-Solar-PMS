"""
GRN-S — an old receipt page can no longer undo a newer correction.

What is pinned:
  * an old page is refused in both directions (engineer over SCM, SCM over engineer),
    with nothing written, no GRN number used and nothing uploaded;
  * the message names each changed line, old and new, and who changed it;
  * the page comes back with new figures in the boxes nobody typed in, typed ones kept;
  * a page refused for ANOTHER reason keeps the figures it was opened with, so it cannot
    slip past the check on the next save;
  * 4 / 4.00, blank / 0 and CRLF / LF notes compare without a false refusal;
  * missing figures are refused; the receipt's "before" never comes from the page.

Pages are opened with a real GET and their form fields posted back, so the templates are
part of what is tested. The row lock itself is a no-op on SQLite; a change made while a
GRN is saving is covered by tests_grn_damage.ChangedMeanwhileTests.

    python manage.py test projects.tests_grn_stale_page --settings=solarpms.test_settings
"""
from decimal import Decimal
from html.parser import HTMLParser

from django.urls import reverse

from .grn_damage import RECEIPTS_CHANGED, RECEIPTS_CHANGED_RECEIVED
from .models import (
    DCLineDamagePhoto, DCLineItem, DeliveryChallan, GoodsReceipt, GoodsReceiptLine, Task,
)
from .tests_grn_damage import (
    GrnDamageBase, _profile, grn_photo, jpg, with_receipt_answer,
)

LINE_FIELDS = ('received_qty_', 'damaged_qty_', 'grn_notes_', 'seen_')


class _Inputs(HTMLParser):
    """{name: value} of every GRN line input, as a browser would send it. A stored line
    break stays in a hidden input and is dropped from a one-line text box."""

    def __init__(self):
        super().__init__()
        self.values = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = attrs.get('name') or ''
        if tag != 'input' or not name.startswith(LINE_FIELDS):
            return
        value = (attrs.get('value') or '').replace('\r\n', '\n')
        self.values[name] = (value.replace('\n', '\r\n') if attrs.get('type') == 'hidden'
                             else value.replace('\n', ''))


class StalePageBase(GrnDamageBase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.se_b = _profile('gd_se_b', 'Site Engineer')
        phase = cls.site.phases.get()
        Task.objects.create(phase=phase, task_name='Second engineer', task_order=2,
                            assigned_role=Task.SITE_ENGINEER, assigned_to=cls.se_b)

    def open(self, profile):
        """The form fields of the challan page as `profile` sees it now."""
        self.login(profile)
        response = self.client.get(
            reverse('delivery_challan_detail', args=[self.site.project_id, self.dc.pk]))
        self.assertEqual(response.status_code, 200)
        parser = _Inputs()
        parser.feed(response.content.decode())
        return parser.values

    def save(self, profile, fields, photo=False, **extra):
        """Post `fields` as `profile`; its form is the engineer's or SCM's by role."""
        self.login(profile)
        view = 'confirm_grn' if profile.role == 'Site Engineer' else 'override_grn'
        data = {**fields, **extra}
        if photo:
            data.update(receipt_doc_1=grn_photo(), receipt_doc_type_1='delivery_photo')
        # BOS-B3: the answer and ticks only. The seen_* figures stay the page's own.
        return self.client.post(reverse(view, args=[self.site.project_id, self.dc.pk]),
                                with_receipt_answer(data))

    def state(self):
        return (list(DCLineItem.objects.filter(challan=self.dc).order_by('pk').values()),
                DeliveryChallan.objects.values().get(pk=self.dc.pk),
                GoodsReceipt.objects.count(), GoodsReceiptLine.objects.count(),
                DCLineDamagePhoto.objects.count())

    def field(self, name, line):
        return f'{name}_{line.pk}'

    def set(self, profile, line, received=None, damaged=None, notes=None, **kw):
        """A correction from a page opened now."""
        page = self.open(profile)
        for name, value in (('received_qty', received), ('damaged_qty', damaged),
                            ('grn_notes', notes)):
            if value is not None:
                page[self.field(name, line)] = value
        before = GoodsReceipt.objects.count()
        self.save(profile, page, photo=profile.role == 'Site Engineer', **kw)
        self.assertEqual(GoodsReceipt.objects.count(), before + 1)

    def assert_changed(self, response, *lines, closing='The GRN was not recorded.'):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.messages_of(response)[-len(lines) - 2:],
                         [RECEIPTS_CHANGED, *lines, closing])


class OldPageRefusedTests(StalePageBase):

    def test_an_engineers_old_page_does_not_undo_scms_correction(self):
        self.set(self.se, self.panels, '6')
        old = self.open(self.se)
        self.set(self.scm, self.panels, '4')
        last = GoodsReceipt.objects.last()
        before = self.state()
        self.bucket_api.upload.reset_mock()
        old[self.field('received_qty', self.inverter)] = '1'
        response = self.save(self.se, old, photo=True)
        name = self.scm.user.get_full_name() or self.scm.user.username
        self.assert_changed(response, f'Solar Modules — Panel 540Wp: received 6 → 4, '
                                      f'changed by {name} ({last.number}).')
        self.assertEqual(self.state(), before)
        self.assertEqual(self.uploads(), [])

        # S4: the untouched line shows 4, the typed one keeps 1, and the page now carries
        # the new figures, so checking and saving again goes through.
        page = self.open(self.se)
        self.assertEqual(page[self.field('received_qty', self.panels)], '4.00')
        self.assertEqual(page[self.field('seen_received', self.panels)], '4.00')
        self.assertEqual(page[self.field('received_qty', self.inverter)], '1')
        self.save(self.se, page, photo=True)
        self.refresh(self.panels, self.inverter)
        self.assertEqual((self.panels.received_quantity, self.inverter.received_quantity),
                         (Decimal('4'), Decimal('1')))
        # No GRN number was used by the refusal.
        self.assertEqual(GoodsReceipt.objects.last().pk, last.pk + 1)

    def test_scms_old_page_does_not_undo_the_engineers_receipt(self):
        self.set(self.se, self.panels, '5')
        old = self.open(self.scm)
        self.set(self.se, self.panels, '8')
        last = GoodsReceipt.objects.last()
        before = self.state()
        old[self.field('received_qty', self.inverter)] = '1'
        response = self.save(self.scm, old, grn_on_behalf_reason='Counted at site')
        name = self.se.user.get_full_name() or self.se.user.username
        self.assert_changed(response, f'Solar Modules — Panel 540Wp: received 5 → 8, '
                                      f'changed by {name} ({last.number}).',
                            closing='The GRN was not changed.')
        self.assertEqual(self.state(), before)
        self.assertEqual(self.client.session['grn_draft']['on_behalf_reason'], 'Counted at site')
        page = self.open(self.scm)
        self.assertEqual(page[self.field('received_qty', self.panels)], '8.00')
        self.assertEqual(page[self.field('received_qty', self.inverter)], '1')

    def test_a_changed_line_keeps_only_the_box_that_was_typed_in(self):
        self.set(self.se, self.panels, '6')
        old = self.open(self.scm)
        self.set(self.se, self.panels, '8')
        old[self.field('grn_notes', self.panels)] = 'SCM typed this'
        self.save(self.scm, old)
        page = self.open(self.scm)
        self.assertEqual((page[self.field('received_qty', self.panels)],
                          page[self.field('grn_notes', self.panels)]),
                         ('8.00', 'SCM typed this'))

    def test_a_typed_quantity_is_kept_on_a_line_that_changed(self):
        self.set(self.se, self.panels, '6')
        old = self.open(self.se)
        self.set(self.scm, self.panels, '4')
        old[self.field('received_qty', self.panels)] = '7'
        self.save(self.se, old, photo=True)
        page = self.open(self.se)
        self.assertEqual((page[self.field('received_qty', self.panels)],
                          page[self.field('seen_received', self.panels)]), ('7', '4.00'))

    def test_two_engineers_on_different_lines(self):
        page_a, page_b = self.open(self.se), self.open(self.se_b)
        page_a[self.field('received_qty', self.panels)] = '5'
        page_b[self.field('received_qty', self.inverter)] = '1'
        self.save(self.se, page_a, photo=True)
        response = self.save(self.se_b, page_b, photo=True)
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(response))
        again = self.open(self.se_b)
        self.assertEqual(again[self.field('received_qty', self.panels)], '5.00')
        self.save(self.se_b, again, photo=True)
        self.refresh(self.panels, self.inverter)
        self.assertEqual((self.panels.received_quantity, self.panels.grn_confirmed_by,
                          self.inverter.received_quantity, self.inverter.grn_confirmed_by),
                         (Decimal('5'), self.se, Decimal('1'), self.se_b))

    def test_the_same_form_saved_twice_says_changed_by_you(self):
        # Damaged with a photo: before GRN-S the second save wrote a second GRN and
        # stored the photo twice.
        page = self.open(self.se)
        page.update({self.field('received_qty', self.panels): '6',
                     self.field('damaged_qty', self.panels): '1'})
        extra = {'damage_description': 'One panel cracked in transit'}
        self.save(self.se, page, **extra, **{f'damage_photos_{self.panels.pk}': jpg()})
        before = self.state()
        number = GoodsReceipt.objects.get().number
        response = self.save(self.se, page, **extra,
                             **{f'damage_photos_{self.panels.pk}': jpg()})
        self.assert_changed(response, f'Solar Modules — Panel 540Wp: received blank → 6, '
                                      f'damaged 0 → 1, changed by you ({number}).')
        self.assertEqual(self.state(), before)


class OtherRefusalKeepsOpenedFiguresTests(StalePageBase):
    """The gap a lock-only check would leave: a refusal re-draws the page."""

    def test_refused_for_a_photo_then_corrected_then_saved_again(self):
        self.set(self.se, self.panels, '6')
        page = self.open(self.se)
        page[self.field('received_qty', self.inverter)] = '1'
        response = self.save(self.se, page)                      # no photo
        self.assertNotIn(RECEIPTS_CHANGED, self.messages_of(response))
        self.assertIn('The GRN was not recorded.', self.messages_of(response))
        # The correction lands before the refused page is drawn again.
        self.override({self.panels: ('4', '0', [])})
        self.login(self.se)
        session = self.client.session
        session['grn_draft'] = response.wsgi_request.session['grn_draft']
        session.save()
        page = self.open_kept()
        self.assertEqual(page[self.field('seen_received', self.panels)], '6.00')
        response = self.save(self.se, page, photo=True)
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(response))
        self.refresh(self.panels)
        self.assertEqual(self.panels.received_quantity, Decimal('4'))

    def open_kept(self):
        """The page again, without the re-login that would drop the session's draft."""
        response = self.client.get(
            reverse('delivery_challan_detail', args=[self.site.project_id, self.dc.pk]))
        parser = _Inputs()
        parser.feed(response.content.decode())
        return parser.values

    def test_an_old_page_without_a_photo_is_told_of_the_change_not_the_photo(self):
        self.set(self.se, self.panels, '6')
        old = self.open(self.se)
        self.set(self.scm, self.panels, '4')
        response = self.save(self.se, old)
        self.assertFalse(any('photo' in m for m in self.messages_of(response)[-3:]))
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(response))

    def test_an_empty_save_keeps_the_opened_figures(self):
        self.set(self.se, self.panels, '6')
        page = self.open(self.se)
        self.save(self.se, page)
        # Straight to the columns: the draft must not be read again from them.
        DCLineItem.objects.filter(pk=self.panels.pk).update(received_quantity=Decimal('4'))
        self.assertEqual(self.open_kept()[self.field('seen_received', self.panels)], '6.00')


class ComparisonTests(StalePageBase):

    def test_a_first_receipt_on_a_blank_challan_is_unaffected(self):
        page = self.open(self.se)
        self.assertEqual((page[self.field('seen_received', self.panels)],
                          page[self.field('seen_damaged', self.panels)],
                          page[self.field('damaged_qty', self.panels)]), ('', '0', ''))
        page[self.field('received_qty', self.panels)] = '10'
        response = self.save(self.se, page, photo=True)
        self.assertTrue(self.messages_of(response)[-1].startswith('GRN confirmed.'))

    def test_the_same_figures_in_another_format_are_accepted(self):
        self.set(self.se, self.panels, '4')
        for text, received in (('4', '5'), ('4.0', '6'), ('4.00', '7')):
            with self.subTest(seen=text):
                DCLineItem.objects.filter(pk=self.panels.pk).update(received_quantity=Decimal('4'))
                page = self.open(self.se)
                page.update({self.field('seen_received', self.panels): text,
                             self.field('received_qty', self.panels): received})
                self.save(self.se, page, photo=True)
                self.refresh(self.panels)
                self.assertEqual(self.panels.received_quantity, Decimal(received))

    def test_blank_is_not_zero(self):
        page = self.open(self.se)
        self.set(self.scm, self.panels, '0', grn_on_behalf_reason='None arrived')
        page[self.field('received_qty', self.inverter)] = '1'
        response = self.save(self.se, page, photo=True)
        self.assertTrue(any('received blank → 0' in m for m in self.messages_of(response)))

    def test_the_receipts_before_comes_from_the_database_not_the_page(self):
        self.set(self.se, self.panels, '4')
        page = self.open(self.se)
        page.update({self.field('seen_received', self.panels): '4.000',
                     self.field('received_qty', self.panels): '9'})
        self.save(self.se, page, photo=True)
        line = GoodsReceiptLine.objects.order_by('-pk').first()
        self.assertEqual((line.received_before, line.received_after), (Decimal('4'), Decimal('9')))

    def test_a_line_added_after_the_page_was_opened_is_left_alone(self):
        page = self.open(self.se)
        added = DCLineItem.objects.create(
            challan=self.dc, boq_category='BOS', item_description='DC cable',
            ordered_quantity=Decimal('50'), unit='m')
        page[self.field('received_qty', self.panels)] = '10'
        response = self.save(self.se, page, photo=True)
        self.assertTrue(self.messages_of(response)[-1].startswith('GRN confirmed.'))
        self.refresh(added)
        self.assertIsNone(added.received_quantity)

    def test_the_figures_cost_no_query_when_nothing_changed(self):
        # The early check reads the queryset the view evaluates anyway.
        from .grn_damage import check_page_figures
        lines = list(self.dc.line_items.all())
        page = self.open(self.se)
        with self.assertNumQueries(0):
            check_page_figures(page, lines, self.se)


class BackButtonTests(StalePageBase):

    def test_both_forms_switch_off_the_browsers_restore(self):
        # Seen in Chrome: Back fetched the page again (new hidden figures) and put the
        # typed figure back in the box, so the old figure passed the check.
        for profile, view in ((self.se, 'confirm_grn'), (self.scm, 'override_grn')):
            with self.subTest(view=view):
                self.login(profile)
                page = self.client.get(reverse(
                    'delivery_challan_detail', args=[self.site.project_id, self.dc.pk]))
                action = reverse(view, args=[self.site.project_id, self.dc.pk])
                self.assertRegex(page.content.decode(),
                                 rf'<form[^>]*action="{action}"[^>]*autocomplete="off"')


class NotesTests(StalePageBase):

    def test_an_old_note_does_not_replace_a_newer_one(self):
        self.set(self.se, self.panels, '6', notes='ok')
        old = self.open(self.se)
        self.set(self.scm, self.panels, notes='2 crates wet')
        old[self.field('received_qty', self.inverter)] = '1'
        response = self.save(self.se, old, photo=True)
        self.assertTrue(any('note “ok” → “2 crates wet”' in m
                            for m in self.messages_of(response)))
        self.refresh(self.panels)
        self.assertEqual(self.panels.grn_notes, '2 crates wet')
        self.assertEqual(self.open(self.se)[self.field('grn_notes', self.panels)], '2 crates wet')

    def test_a_typed_note_is_kept(self):
        self.set(self.se, self.panels, '6', notes='ok')
        old = self.open(self.se)
        self.set(self.scm, self.panels, notes='2 crates wet')
        old[self.field('grn_notes', self.panels)] = 'one crate opened'
        self.save(self.se, old)
        page = self.open(self.se)
        self.assertEqual((page[self.field('grn_notes', self.panels)],
                          page[self.field('seen_notes', self.panels)]),
                         ('one crate opened', '2 crates wet'))

    def test_line_breaks_are_not_a_change(self):
        self.set(self.se, self.panels, '6')
        for stored in ('crate 1 wet\ncrate 2 dry', 'crate 1 wet\r\ncrate 2 dry'):
            with self.subTest(stored=stored):
                DCLineItem.objects.filter(pk=self.panels.pk).update(grn_notes=stored)
                DCLineItem.objects.filter(pk=self.inverter.pk).update(received_quantity=None)
                page = self.open(self.se)
                self.assertIn('\r\n', page[self.field('seen_notes', self.panels)])
                page[self.field('received_qty', self.inverter)] = '1'
                response = self.save(self.se, page, photo=True)
                self.assertTrue(self.messages_of(response)[-1].startswith('GRN confirmed.'))

    def test_an_untouched_multi_line_note_is_not_taken_for_a_typed_one(self):
        self.set(self.se, self.panels, '6')
        DCLineItem.objects.filter(pk=self.panels.pk).update(grn_notes='crate 1\ncrate 2')
        old = self.open(self.se)
        self.set(self.scm, self.panels, notes='all dry')
        self.save(self.se, old)
        self.assertEqual(self.open(self.se)[self.field('grn_notes', self.panels)], 'all dry')


class MissingFiguresTests(StalePageBase):

    def without_figures(self, page):
        return {name: value for name, value in page.items() if not name.startswith('seen_')}

    def test_a_form_without_the_figures_is_refused(self):
        self.set(self.se, self.panels, '6')
        page = self.without_figures(self.open(self.se))
        page.update({self.field('received_qty', self.panels): '9',
                     self.field('received_qty', self.inverter): '1'})
        before = self.state()
        self.assert_changed(self.save(self.se, page, photo=True))
        self.assertEqual(self.state(), before)
        # Typed or old cannot be told apart on a recorded line, so it shows what is
        # stored; the never-recorded line keeps its figure.
        shown = self.open(self.se)
        self.assertEqual((shown[self.field('received_qty', self.panels)],
                          shown[self.field('received_qty', self.inverter)]), ('6.00', '1'))
        response = self.save(self.se, shown, photo=True)
        self.assertTrue(self.messages_of(response)[-1].startswith('GRN confirmed.'))

    def test_scms_form_and_unreadable_figures_are_refused_too(self):
        self.set(self.se, self.panels, '6')
        page = self.open(self.scm)
        page[self.field('received_qty', self.panels)] = '5'
        self.assert_changed(self.save(self.scm, self.without_figures(page)),
                            closing='The GRN was not changed.')
        for name, bad in (('seen_received', 'six'), ('seen_received', 'NaN'),
                          ('seen_damaged', '')):
            with self.subTest(field=name, value=bad):
                self.assert_changed(self.save(self.scm, {**page, self.field(name, self.panels): bad}),
                                    closing='The GRN was not changed.')
        self.refresh(self.panels)
        self.assertEqual(self.panels.received_quantity, Decimal('6'))


class ReceivedMeanwhileTests(StalePageBase):

    def complete(self):
        self.set(self.scm, self.panels, '10', grn_on_behalf_reason='Counted by SCM')
        self.set(self.scm, self.inverter, '2', grn_on_behalf_reason='Counted by SCM')
        self.refresh(self.dc)
        self.assertEqual(self.dc.status, DeliveryChallan.RECEIVED)

    def test_an_old_page_on_a_completed_challan_is_told_why(self):
        old = self.open(self.se)
        self.complete()
        old[self.field('received_qty', self.panels)] = '9'
        response = self.save(self.se, old, photo=True)
        self.assertEqual(response.status_code, 302)
        self.assertIn(RECEIPTS_CHANGED_RECEIVED, self.messages_of(response))
        self.refresh(self.panels)
        self.assertEqual(self.panels.received_quantity, Decimal('10'))

    def test_the_message_for_a_completed_challan_does_not_ask_to_save_again(self):
        # The page it lands on has no form; what changed is still listed. SCM keep theirs
        # on a Received challan, so their wording does not change.
        old, scm_old = self.open(self.se), self.open(self.scm)
        self.complete()
        first, second = GoodsReceipt.objects.order_by('pk')
        name = self.scm.user.get_full_name() or self.scm.user.username
        response = self.save(self.se, old)
        self.assertEqual(self.messages_of(response)[-4:], [
            'Receipts changed after you opened this page. This challan is now fully '
            'received. If a figure is wrong, ask SCM to correct it.',
            f'Inverter — Inverter 5kW: received blank → 2, changed by {name} ({second.number}).',
            f'Solar Modules — Panel 540Wp: received blank → 10, changed by {name} ({first.number}).',
            'The GRN was not recorded.'])
        page = self.client.get(response.url).content.decode()
        self.assertIn('ask SCM to correct it', page)
        self.assertNotIn(reverse('confirm_grn', args=[self.site.project_id, self.dc.pk]) + '"', page)
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(self.save(self.scm, scm_old)))

    def test_a_challan_completed_during_the_save_gets_the_same_ending(self):
        # The change lands during the upload, after the first check: the check under the
        # lock chooses the wording from the locked challan.
        from unittest import mock
        from . import grn_damage
        real = grn_damage.upload_planned_photos

        def complete_then_upload(plan, project):
            DCLineItem.objects.filter(pk=self.panels.pk).update(received_quantity=Decimal('10'))
            DeliveryChallan.objects.filter(pk=self.dc.pk).update(status=DeliveryChallan.RECEIVED)
            return real(plan, project)

        page = self.open(self.se)
        page[self.field('received_qty', self.panels)] = '9'
        with mock.patch('projects.views.upload_planned_photos', side_effect=complete_then_upload):
            response = self.save(self.se, page, photo=True)
        self.assertEqual(self.messages_of(response)[-3:], [
            RECEIPTS_CHANGED_RECEIVED,
            'Solar Modules — Panel 540Wp: received blank → 10.', 'The GRN was not recorded.'])

    def test_a_received_challan_is_still_403_when_the_figures_match(self):
        self.complete()
        self.refresh(self.panels)
        page = {self.field('received_qty', self.panels): '9',
                self.field('seen_received', self.panels): '10.00',
                self.field('seen_damaged', self.panels): '0',
                self.field('seen_notes', self.panels): self.panels.grn_notes}
        self.assertEqual(self.save(self.se, page, photo=True).status_code, 403)
        self.assertEqual(self.save(self.se, {}).status_code, 403)
