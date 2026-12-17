"""
OM-R-B1 — the O&M flag, the Residential handover record that drives Customer Handover,
the backfill pre-fill, and the O&M Residential list (docs/om-residential-rulings.md,
docs/om-r-b1-handover-prompt.md; go-ahead 4 Dec 2026).

WHAT IS PINNED HERE
-------------------
    T2     constraints: one active record per site; AMC dates exactly when there is an
           AMC, end after start; withdrawal fields together
    RR-2   recording completes Customer Handover through the status helper (ledger row
           REASON_HANDOVER_RECORDED), even from Blocked (answer 4); an already-Done task
           (B1-P4) is left alone; a site without the task drives nothing
    T4     by hand, nobody (Admin included) moves Customer Handover TO or OUT OF Done, on
           every path that reaches the status helper; Not Started / In Progress / Blocked
           moves stay allowed; marking it N/A is refused, un-marking is not (answer 5)
    B1-P3  withdrawing (reason required) moves the task back to In Progress through its
           own writer (REASON_HANDOVER_WITHDRAWN), sends nothing, and keeps history
    answer 2  the existing M3 "Invoice due" alert fires on recording, once per site even
           after withdraw + re-record
    answer 3  withdraw on a site whose M3 is Received leaves M3 Received and the Finance
           work page unchanged
    B1-P1/P2  who may record; Residential and Active only; open punch points block,
           Plant Commissioning / meter not Done only warn
    RR-3   the pre-fill is the IST day of completed_at, labelled; *_prefilled is decided
           on the server
    RR-4   is_om: PM / Coordinator only (form and helper); view-only grant on candidates
           only; user_works_on_site stays False; nobody else's visibility moves
    T5     the list's tabs and access, the card, the nav link, the signed file link

Storage is mocked at om_residential._client (upload / remove) and the signer.

Run with:
    python manage.py test projects.tests_om_r_b1 --settings=solarpms.test_settings
"""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from . import om_residential as om
from . import permissions as P
from .forms import AdminUserEditForm
from .models import (
    REASON_HANDOVER_RECORDED, REASON_HANDOVER_WITHDRAWN, ActivityLog, Notification,
    NotificationLog, PaymentMilestone, Project, PunchPoint, ResidentialHandover,
    StatusTransition, Task, UserProfile,
)
from .tests_notify_migration_a import GoldenBase
from .tests_residential_baseline import _client_for, _profile

BUCKET = 'handover-test-private'
SIGNED = 'https://storage.example/signed/handover?token=abc'
PDF = b'%PDF-1.4\n% net meter\n'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32

CH = ResidentialHandover.TASK_CODE
PC = om.PLANT_COMMISSIONING_CODE
METER = om.METER_INSTALLATION_CODE

# 20:00 UTC on 20 Nov is 01:30 IST on 21 Nov — the pre-fill must read the IST day.
CLICK_UTC = datetime(2026, 11, 20, 20, 0, tzinfo=dt_timezone.utc)
CLICK_IST_DAY = date(2026, 11, 21)


def _pdf(name='net-meter.pdf'):
    return SimpleUploadedFile(name, PDF, content_type='application/pdf')


def _png(name='signed.png'):
    return SimpleUploadedFile(name, PNG, content_type='image/png')


@override_settings(SUPABASE_DELIVERY_BUCKET=BUCKET)
class OmFixture(GoldenBase):
    """GoldenBase's two activated Residential projects (A: pm_a / coord_a / se_a; B:
    pm_b) plus the O&M head `sayan` (PM, is_om). Project A is commissioned (Plant
    Commissioning Done, clicked CLICK_UTC); B is not, so it is no O&M candidate.

    CX-B3 (P1, answer 1): an O&M site is a Completed one, so project A is Completed with
    no completion date yet — a day-one site, on which the handover form asks for the
    date and stores it on the site too (P4) — and activated 60 days ago, so the forms'
    past dates are not before activation. B stays Active."""

    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(
            status='Commissioned', commissioned_at=None,
            activated_at=timezone.now() - timedelta(days=60))
        self.project_a.refresh_from_db()
        self.sayan = _profile('sayan_om', 'PM', is_om=True)
        client_patch = mock.patch('projects.om_residential._client')
        self.storage = client_patch.start()
        self.addCleanup(client_patch.stop)
        signer_patch = mock.patch('projects.om_residential.get_design_file_url',
                                  return_value=SIGNED)
        self.signer = signer_patch.start()
        self.addCleanup(signer_patch.stop)

        self.today = timezone.localdate()
        self.set_task(self.project_a, PC, Task.DONE, completed_at=CLICK_UTC)
        # The Customer Handover task as the row screens need it: assigned (to the PM, as
        # activation leaves it) and dated, so In Progress moves are not refused for that.
        self.set_task(self.project_a, CH, None, assigned_to=self.pm_a,
                      due_date=self.today + timedelta(days=5))

    # -- fixture helpers ---------------------------------------------------------

    def task(self, project, code):
        return Task.objects.get(phase__project=project, template_task__code=code)

    def set_task(self, project, code, status, **fields):
        if status is not None:
            fields['status'] = status
        Task.objects.filter(phase__project=project, template_task__code=code).update(**fields)

    def record_url(self, project=None):
        return reverse('om_handover_record', args=[(project or self.project_a).project_id])

    def form_data(self, **over):
        data = {
            'commissioning_date': (self.today - timedelta(days=10)).isoformat(),
            'net_meter_date': (self.today - timedelta(days=5)).isoformat(),
            'customer_rep_name': 'R. Kumar',
            'amc_type': 'none', 'amc_start': '', 'amc_end': '', 'note': '',
        }
        data.update(over)
        data.setdefault('net_meter_document', _pdf())
        data.setdefault('customer_signed_sheet', _png())
        return data

    def record(self, actor=None, project=None, **over):
        client = _client_for(actor or self.pm_a)
        return self.act(lambda: client.post(self.record_url(project), self.form_data(**over)))

    def active(self, project=None):
        return ResidentialHandover.objects.filter(project=project or self.project_a,
                                                  withdrawn_at__isnull=True).first()

    def withdraw(self, actor=None, reason='Signed sheet was for another site', project=None):
        project = project or self.project_a
        row = self.active(project)
        client = _client_for(actor or self.pm_a)
        return self.act(lambda: client.post(
            reverse('om_handover_withdraw', args=[project.project_id, row.pk]),
            {'reason': reason}))

    def move(self, status, actor=None, project=None, detail=False, client=None):
        """A person moves Customer Handover from a task screen. Pass `client` to read the
        flash message on the next page with the same session."""
        project = project or self.project_a
        task = self.task(project, CH)
        name = 'task_detail_status_update' if detail else 'task_status_update'
        client = client or _client_for(actor or self.pm_a)
        return self.act(lambda: client.post(reverse(name, args=[project.project_id, task.pk]),
                                            {'status': status}))

    def helper(self, profile, new_status, *, task=None, project=None, post=None, **kw):
        """Call the status helper itself, for actors no screen lets through."""
        from .views import _apply_task_status_change
        project = Project.objects.get(pk=(project or self.project_a).pk)
        task = task or self.task(project, CH)
        request = RequestFactory().post('/', {'status': new_status, **(post or {})})
        request.user = profile.user
        request.session = {}
        request._messages = FallbackStorage(request)
        outcome = _apply_task_status_change(task, new_status, profile, request, project, **kw)
        return outcome, [str(m) for m in request._messages]

    def ledger(self, task):
        return list(StatusTransition.objects.filter(subject_type='task', subject_id=task.pk)
                    .order_by('pk'))


# ---------------------------------------------------------------------------
# T2 — constraints
# ---------------------------------------------------------------------------

class HandoverConstraintTests(OmFixture):

    def row(self, **over):
        values = dict(
            project=self.project_b, commissioning_date=self.today, net_meter_date=self.today,
            net_meter_document_name='n.pdf', net_meter_document_bucket=BUCKET,
            net_meter_document_path='handover/1/a.pdf', customer_rep_name='R',
            customer_signed_sheet_name='s.png', customer_signed_sheet_bucket=BUCKET,
            customer_signed_sheet_path='handover/1/b.png', amc_type='none',
            recorded_by=self.pm_b)
        values.update(over)
        with transaction.atomic():
            return ResidentialHandover.objects.create(**values)

    def test_one_active_record_per_site(self):
        self.row()
        with self.assertRaises(IntegrityError):
            self.row()

    def test_a_withdrawn_record_leaves_room_for_a_new_one(self):
        first = self.row()
        ResidentialHandover.objects.filter(pk=first.pk).update(
            withdrawn_at=timezone.now(), withdrawn_by=self.pm_b, withdraw_reason='wrong')
        self.row()
        self.assertEqual(ResidentialHandover.objects.filter(project=self.project_b).count(), 2)

    def test_no_amc_means_no_dates(self):
        with self.assertRaises(IntegrityError):
            self.row(amc_start=self.today)

    def test_an_amc_needs_both_dates_end_after_start(self):
        for over in ({'amc_start': self.today},
                     {'amc_start': self.today, 'amc_end': self.today},
                     {'amc_start': self.today, 'amc_end': self.today - timedelta(days=1)}):
            with self.subTest(**{k: str(v) for k, v in over.items()}):
                with self.assertRaises(IntegrityError):
                    self.row(amc_type='paid', **over)
        self.row(amc_type='complimentary', amc_start=self.today,
                 amc_end=self.today + timedelta(days=365))

    def test_withdrawal_needs_when_who_and_why(self):
        first = self.row()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResidentialHandover.objects.filter(pk=first.pk).update(withdrawn_at=timezone.now())

    def test_files_and_representative_required(self):
        for field in ('net_meter_document_path', 'customer_signed_sheet_bucket',
                      'customer_rep_name'):
            with self.subTest(field=field), self.assertRaises(IntegrityError):
                self.row(**{field: ''})


# ---------------------------------------------------------------------------
# RR-2 — recording drives the task
# ---------------------------------------------------------------------------

class HandoverRecordTests(OmFixture):

    def test_recording_completes_customer_handover_and_logs(self):
        response = self.record()
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].endswith('#handover-card'))
        row = self.active()
        self.assertIsNotNone(row)
        task = self.task(self.project_a, CH)
        self.assertEqual(task.status, Task.DONE)
        self.assertIsNotNone(task.completed_at)
        last = self.ledger(task)[-1]
        self.assertEqual((last.from_status, last.to_status, last.reason_code, last.actor_id),
                         (Task.NOT_STARTED, Task.DONE, REASON_HANDOVER_RECORDED, self.pm_a.pk))
        codes = set(ActivityLog.objects.filter(project=self.project_a)
                    .values_list('action_code', flat=True))
        self.assertIn(om.CODE_RECORDED, codes)
        self.assertIn('task_status_done', codes)
        # Both files went to the delivery bucket under handover/<project pk>/.
        uploads = self.storage.return_value.storage.from_.return_value.upload.call_args_list
        self.assertEqual(len(uploads), 2)
        for call in uploads:
            self.assertTrue(call.kwargs['path'].startswith(f'handover/{self.project_a.pk}/'))
        self.storage.return_value.storage.from_.assert_called_with(BUCKET)

    def test_a_blocked_task_reaches_done_and_unblocks(self):
        self.set_task(self.project_a, CH, Task.BLOCKED, blocked_since=timezone.now())
        self.assertEqual(self.record().status_code, 302)
        task = self.task(self.project_a, CH)
        self.assertEqual(task.status, Task.DONE)
        self.assertIsNone(task.blocked_since)
        self.assertEqual(self.ledger(task)[-1].from_status, Task.BLOCKED)

    def test_backfill_on_a_task_already_done_leaves_it_alone(self):
        self.set_task(self.project_a, CH, Task.DONE, completed_at=CLICK_UTC)
        before = len(self.ledger(self.task(self.project_a, CH)))
        self.assertEqual(self.record().status_code, 302)
        task = self.task(self.project_a, CH)
        self.assertEqual((task.status, task.completed_at), (Task.DONE, CLICK_UTC))
        self.assertEqual(len(self.ledger(task)), before)
        self.assertIsNotNone(self.active())

    def test_a_site_without_the_task_records_and_drives_nothing(self):
        Task.objects.filter(phase__project=self.project_a, template_task__code=CH).delete()
        page = _client_for(self.pm_a).get(self.record_url())
        self.assertContains(page, 'id="handover-no-task"')
        self.assertEqual(self.record().status_code, 302)
        self.assertIsNotNone(self.active())

    def test_second_record_is_refused_as_already_recorded(self):
        self.record()
        response = self.record(actor=self.coord_a)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already has a handover on record')
        self.assertEqual(ResidentialHandover.objects.filter(project=self.project_a).count(), 1)

    def test_amc_dates_required_and_kept(self):
        response = self.record(amc_type='paid')
        self.assertContains(response, 'Enter the AMC start date.')
        self.assertIsNone(self.active())
        start = self.today - timedelta(days=1)
        self.record(amc_type='paid', amc_start=start.isoformat(),
                    amc_end=(start + timedelta(days=365)).isoformat())
        row = self.active()
        self.assertEqual((row.amc_type, row.amc_start), ('paid', start))

    def test_future_dates_and_bad_files_are_refused_before_storage(self):
        response = self.record(commissioning_date=(self.today + timedelta(days=1)).isoformat(),
                               net_meter_document=SimpleUploadedFile(
                                   'x.pdf', b'not a pdf', content_type='application/pdf'))
        self.assertContains(response, 'This date cannot be in the future.')
        self.assertIsNone(self.active())
        self.storage.return_value.storage.from_.return_value.upload.assert_not_called()

    def test_future_commissioning_and_net_meter_dates_are_refused(self):
        tomorrow = (self.today + timedelta(days=1)).isoformat()
        for field in ('commissioning_date', 'net_meter_date'):
            with self.subTest(field=field):
                response = self.record(**{field: tomorrow})
                self.assertEqual(response.status_code, 200)
                self.assertIn('This date cannot be in the future.',
                              response.context['form'].errors[field])
                self.assertIsNone(self.active())
        self.storage.return_value.storage.from_.return_value.upload.assert_not_called()
        # Today itself is allowed: the bound is "not after today", not "before today".
        self.record(commissioning_date=self.today.isoformat(),
                    net_meter_date=self.today.isoformat())
        self.assertIsNotNone(self.active())

    def test_writer_refusal_after_upload_discards_both_files(self):
        with mock.patch('projects.om_residential.user_can_record_residential_handover',
                        side_effect=[True, False]):
            response = self.record()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.active())
        removed = self.storage.return_value.storage.from_.return_value.remove.call_args_list
        self.assertEqual(len(removed), 2)
        self.assertEqual(self.task(self.project_a, CH).status, Task.NOT_STARTED)

    def test_stored_content_type_is_the_checked_type_not_the_claim(self):
        # The browser claims octet-stream (or nothing); the object must still be stored
        # as the type its bytes were checked to be, so its signed link opens in place.
        self.record(net_meter_document=SimpleUploadedFile(
                        'net-meter.pdf', PDF, content_type='application/octet-stream'),
                    customer_signed_sheet=SimpleUploadedFile('signed.png', PNG,
                                                             content_type=''))
        self.assertIsNotNone(self.active())
        uploads = self.storage.return_value.storage.from_.return_value.upload.call_args_list
        self.assertEqual([c.kwargs['file_options']['content-type'] for c in uploads],
                         ['application/pdf', 'image/png'])

    def test_store_handover_file_refuses_an_unchecked_file_itself(self):
        # A caller that skipped the form still cannot store a file whose bytes are wrong.
        bad = SimpleUploadedFile('x.pdf', b'not a pdf', content_type='application/pdf')
        with self.assertRaises(om.DeliveryStorageError):
            om.store_handover_file(self.project_a, bad)
        self.storage.return_value.storage.from_.return_value.upload.assert_not_called()

    def test_form_drawn_back_after_post_asks_for_both_files_again(self):
        first = _client_for(self.pm_a).get(self.record_url())
        self.assertNotContains(first, 'id="handover-choose-files-again"')
        response = self.record(amc_type='paid')  # refused: AMC dates missing
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="handover-choose-files-again"')
        self.assertContains(response, 'Choose both files again')
        # Typed fields come back filled; only the files are lost.
        self.assertContains(response, 'value="R. Kumar"')

    def test_storage_refusal_also_asks_for_both_files_again(self):
        self.storage.return_value.storage.from_.return_value.upload.side_effect = \
            RuntimeError('bucket down')
        response = self.record()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Upload to storage failed')
        self.assertContains(response, 'id="handover-choose-files-again"')
        self.assertIsNone(self.active())

    def test_storage_off_offers_no_form_and_stores_nothing(self):
        with override_settings(SUPABASE_DELIVERY_BUCKET=''):
            page = _client_for(self.pm_a).get(self.record_url())
            self.assertContains(page, 'id="handover-storage-off"')
            self.record()
        self.assertIsNone(self.active())


class HandoverGateTests(OmFixture):
    """B1-P1 (who) and B1-P2 (where)."""

    def test_who_may_record(self):
        for profile in (self.pm_a, self.coord_a, self.admin, self.sayan):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(self.record_url()).status_code, 200)
        for profile in (self.se_a, self.bd, self.finance, self.ceo, self.scm):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(self.record_url()).status_code, 403)
        # The O&M head cannot see a site that is no candidate, so it does not exist for him.
        self.assertEqual(_client_for(self.sayan).get(self.record_url(self.project_b))
                         .status_code, 404)

    def test_the_o_and_m_head_records_and_the_record_names_him(self):
        self.assertEqual(self.record(actor=self.sayan).status_code, 302)
        self.assertEqual(self.active().recorded_by, self.sayan)

    def test_residential_only(self):
        opex = Project.objects.create(customer_name='Rooftop', project_type='OPEX',
                                      status='Active', assigned_pm=self.pm_a)
        self.assertEqual(_client_for(self.pm_a).get(self.record_url(opex)).status_code, 404)
        self.assertEqual(_client_for(self.admin).get(self.record_url(opex)).status_code, 404)

    def test_not_completed_is_refused(self):
        # CX-B3 P3: any status but Completed is refused, naming what to do.
        Project.objects.filter(pk=self.project_a.pk).update(status='On Hold')
        response = self.record()
        self.assertContains(response, 'This site is On Hold. Mark this site Completed first.')
        self.assertIsNone(self.active())

    def test_open_punch_point_blocks_and_is_named(self):
        PunchPoint.objects.create(task=self.task(self.project_a, PC), reason='Earthing loose',
                                  raised_by=self.pm_a)
        response = self.record()
        self.assertContains(response, '1 punch point is open')
        self.assertContains(response, 'Earthing loose')
        self.assertIsNone(self.active())
        self.storage.return_value.storage.from_.return_value.upload.assert_not_called()

    def test_tasks_not_done_warn_and_do_not_block(self):
        self.set_task(self.project_a, PC, Task.NOT_STARTED, completed_at=None)
        page = _client_for(self.pm_a).get(self.record_url())
        self.assertContains(page, om.PC_NOT_DONE_WARNING)
        self.assertContains(page, om.METER_NOT_DONE_WARNING)
        self.assertEqual(self.record().status_code, 302)

    def test_na_task_refuses_recording(self):
        self.set_task(self.project_a, CH, None, is_not_applicable=True)
        self.assertContains(self.record(), 'marked Not Applicable on this site')
        self.assertIsNone(self.active())


class PrefillTests(OmFixture):
    """RR-3: the IST day of completed_at, labelled; decided on the server."""

    def test_prefill_reads_the_ist_day_and_labels_it(self):
        # CX-B3 (Q5): only the net-meter date is pre-filled; the commissioning date is
        # the site's completion date and starts blank even with Plant Commissioning Done.
        self.set_task(self.project_a, METER, Task.DONE, completed_at=CLICK_UTC)
        page = _client_for(self.pm_a).get(self.record_url())
        state = page.context['alpine_state']
        self.assertEqual(state['cdPrefill'], '')
        self.assertEqual(state['cd'], '')
        self.assertEqual(state['nmPrefill'], CLICK_IST_DAY.isoformat())
        self.assertEqual(state['nm'], CLICK_IST_DAY.isoformat())
        self.assertNotContains(page, 'id="hoCommissioningPrefill"')
        self.assertContains(page, 'id="hoNetMeterPrefill"')
        self.assertContains(page, om.PREFILL_LABEL)

    def test_unchanged_prefill_is_flagged_changed_is_not(self):
        # CX-B3 (Q5): the commissioning date is never a pre-fill, so its flag is False
        # even when the typed day equals Plant Commissioning's click day.
        self.set_task(self.project_a, METER, Task.DONE, completed_at=CLICK_UTC)
        self.record(commissioning_date=CLICK_IST_DAY.isoformat(),
                    net_meter_date=CLICK_IST_DAY.isoformat())
        row = self.active()
        self.assertFalse(row.commissioning_date_prefilled)
        self.assertTrue(row.net_meter_date_prefilled)

    def test_no_prefill_when_not_done_or_no_click_time(self):
        self.set_task(self.project_a, PC, Task.DONE, completed_at=None)
        page = _client_for(self.pm_a).get(self.record_url())
        self.assertEqual(page.context['alpine_state']['cdPrefill'], '')
        self.assertEqual(page.context['alpine_state']['nmPrefill'], '')
        self.assertNotContains(page, 'id="hoCommissioningPrefill"')
        self.record()
        self.assertFalse(self.active().commissioning_date_prefilled)

    def test_typed_text_never_lands_in_the_alpine_expression(self):
        response = self.record(amc_type="none'+alert(1)+'", commissioning_date="x'+alert(1)+'")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        form_tag = body[body.index('<form method="post" enctype'):].split('>', 1)[0]
        self.assertNotIn('alert', form_tag)


# ---------------------------------------------------------------------------
# T4 — the human status path refuses Customer Handover to and from Done
# ---------------------------------------------------------------------------

class HandoverRungTests(OmFixture):

    def test_row_and_detail_screens_refuse_done_with_a_link(self):
        for detail in (False, True):
            with self.subTest(detail=detail):
                client = _client_for(self.pm_a)
                response = self.move(Task.DONE, detail=detail, client=client)
                self.assertEqual(self.task(self.project_a, CH).status, Task.NOT_STARTED)
                follow = client.get(response['Location'])
                self.assertContains(follow, 'is completed by recording the handover')
                self.assertContains(follow, f'href="{self.record_url()}"')

    def test_admin_is_refused_too(self):
        outcome, notes = self.helper(self.admin, Task.DONE)
        self.assertEqual(outcome, 'refused')
        self.assertIn('completed by recording the handover', notes[0])

    def test_moves_among_open_statuses_stay_allowed(self):
        self.move(Task.IN_PROGRESS)
        self.assertEqual(self.task(self.project_a, CH).status, Task.IN_PROGRESS)
        outcome, _ = self.helper(self.pm_a, Task.BLOCKED,
                                 post={'block_issue_title': 'Customer travelling'})
        self.assertEqual(outcome, 'applied')
        self.assertEqual(self.task(self.project_a, CH).status, Task.BLOCKED)
        outcome, _ = self.helper(self.pm_a, Task.IN_PROGRESS)
        self.assertEqual(self.task(self.project_a, CH).status, Task.IN_PROGRESS)

    def test_out_of_done_is_refused_and_points_at_withdraw(self):
        self.record()
        outcome, notes = self.helper(self.pm_a, Task.BLOCKED)
        self.assertEqual(outcome, 'refused')
        self.assertIn('withdraw the handover', notes[0])
        self.assertIn('#handover-card', notes[0])
        self.assertEqual(self.task(self.project_a, CH).status, Task.DONE)

    def test_done_before_b1_without_record_cannot_leave_done(self):
        self.set_task(self.project_a, CH, Task.DONE, completed_at=CLICK_UTC)
        outcome, notes = self.helper(self.admin, Task.BLOCKED)
        self.assertEqual(outcome, 'refused')
        self.assertIn('Record the handover', notes[0])

    def test_approval_paths_do_not_move_it(self):
        task = self.task(self.project_a, CH)
        for name in ('task_submit_for_approval', 'task_approve', 'task_reject'):
            with self.subTest(view=name):
                _client_for(self.pm_a).post(
                    reverse(name, args=[self.project_a.project_id, task.pk]),
                    {'remarks': 'x', 'submission_remarks': 'x', 'approval_remarks': 'x',
                     'rejection_reason': 'x'})
                self.assertEqual(self.task(self.project_a, CH).status, Task.NOT_STARTED)

    def test_marking_na_is_refused_unmarking_is_not(self):
        task = self.task(self.project_a, CH)
        url = reverse('task_set_not_applicable', args=[self.project_a.project_id, task.pk])
        _client_for(self.pm_a).post(url, {'not_applicable': '1',
                                          'not_applicable_reason': 'No handover'})
        self.assertFalse(self.task(self.project_a, CH).is_not_applicable)
        self.set_task(self.project_a, CH, None, is_not_applicable=True)
        _client_for(self.pm_a).post(url, {'not_applicable': '0',
                                          'not_applicable_reason': 'Applies after all'})
        self.assertFalse(self.task(self.project_a, CH).is_not_applicable)

    def test_other_tasks_are_untouched(self):
        meter = self.task(self.project_a, METER)
        Task.objects.filter(pk=meter.pk).update(assigned_to=self.pm_a)
        outcome, _ = self.helper(self.pm_a, Task.DONE, task=Task.objects.get(pk=meter.pk))
        self.assertEqual(outcome, 'applied')
        self.assertEqual(Task.objects.get(pk=meter.pk).status, Task.DONE)

    def test_from_handover_on_another_task_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            self.helper(self.pm_a, Task.DONE, task=self.task(self.project_a, METER),
                        from_handover=True)


class HandoverOtherWritersTests(OmFixture):
    """The pre-flight's remaining Done paths, one test each: the milestone sync, the
    mirror writer, the receipts writer and Django admin cannot complete Customer
    Handover either."""

    def test_milestone_sync_never_names_it_and_its_door_is_refused(self):
        # Lazy import: views.py imports this app's modules when it loads; importing its
        # private maps at the top of a test module is the same circular risk.
        from .views import _MILESTONE_TO_FINANCE_TASK, _MILESTONE_TO_INVOICE_TASK
        names = set(_MILESTONE_TO_FINANCE_TASK.values()) | set(_MILESTONE_TO_INVOICE_TASK.values())
        self.assertNotIn(ResidentialHandover.TASK_NAME, names)
        # Even if a map named it one day, from_milestone is not from_handover.
        outcome, notes = self.helper(self.admin, Task.DONE, from_milestone=True)
        self.assertEqual(outcome, 'refused')
        self.assertIn('completed by recording the handover', notes[0])
        self.assertEqual(self.task(self.project_a, CH).status, Task.NOT_STARTED)

    def test_mirror_writer_cannot_reach_it(self):
        """The mirror writer (design_views.apply_mirror_status) refuses every task that
        is not is_mirror; tests_design_mirror_derivation.TheWriterTests.
        test_01_refuses_a_task_that_is_not_a_mirror pins that refusal. It is not called
        from here: CallerDisciplineTests keeps its callers a closed, reviewed list, and a
        test is not a composition. What this test adds is the other half: Customer
        Handover is not a mirror task, in the template and on the site."""
        task = self.task(self.project_a, CH)
        self.assertFalse(task.is_mirror)
        self.assertFalse(Task.objects.filter(template_task__code=CH, is_mirror=True).exists())

    def test_receipts_writer_refuses_it(self):
        # Lazy import: no circular risk here (receipts imports views only inside its
        # functions); kept local so each writer's test names its own door.
        from .receipts import apply_confirmation_task_status
        task = self.task(self.project_a, CH)
        m3 = self.project_a.milestones.get(milestone_name='M3')
        with self.assertRaises(ValueError):
            apply_confirmation_task_status(task, m3, Task.DONE, self.admin)
        self.assertEqual(self.task(self.project_a, CH).status, Task.NOT_STARTED)

    def test_django_admin_cannot_write_status_or_delete(self):
        from django.contrib import admin as django_admin
        task_admin = django_admin.site._registry[Task]
        request = RequestFactory().get('/')
        request.user = self.admin.user
        self.assertIn('status', task_admin.get_readonly_fields(request,
                                                                self.task(self.project_a, CH)))
        self.assertFalse(task_admin.has_delete_permission(request,
                                                          self.task(self.project_a, CH)))


# ---------------------------------------------------------------------------
# B1-P3 — withdraw
# ---------------------------------------------------------------------------

class HandoverWithdrawTests(OmFixture):

    def test_withdraw_reopens_in_progress_logs_and_sends_nothing(self):
        self.record()
        response = self.withdraw()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.notes, [])
        self.assertEqual(self.logs, [])
        task = self.task(self.project_a, CH)
        self.assertEqual((task.status, task.completed_at), (Task.IN_PROGRESS, None))
        last = self.ledger(task)[-1]
        self.assertEqual((last.from_status, last.to_status, last.reason_code, last.remark),
                         (Task.DONE, Task.IN_PROGRESS, REASON_HANDOVER_WITHDRAWN,
                          'Signed sheet was for another site'))
        self.assertIsNone(self.active())
        self.assertTrue(ActivityLog.objects.filter(project=self.project_a,
                                                   action_code=om.CODE_WITHDRAWN).exists())

    def test_reason_is_required(self):
        self.record()
        response = self.withdraw(reason='  ')
        self.assertContains(response, 'Give a reason')
        self.assertIsNotNone(self.active())

    def test_re_record_keeps_history(self):
        self.record()
        self.withdraw()
        self.assertEqual(self.record().status_code, 302)
        self.assertEqual(ResidentialHandover.objects.filter(project=self.project_a).count(), 2)
        self.assertEqual(self.task(self.project_a, CH).status, Task.DONE)

    def test_site_engineer_cannot_withdraw(self):
        self.record()
        row = self.active()
        response = _client_for(self.se_a).post(
            reverse('om_handover_withdraw', args=[self.project_a.project_id, row.pk]),
            {'reason': 'x'})
        self.assertEqual(response.status_code, 403)
        self.assertIsNotNone(self.active())


class InvoiceDueTests(OmFixture):
    """Answers 2 and 3: the M3 alert keeps firing, once; withdraw leaves money alone."""

    def m3_alerts(self):
        return NotificationLog.objects.filter(event_code='invoice_due',
                                              template_name='invoice_due_m3').count()

    def test_recording_fires_m3_invoice_due_once_even_after_re_record(self):
        self.assertEqual(self.project_a.milestones.get(milestone_name='M3').status, 'Pending')
        self.record()                      # the real form view, POSTed
        rows = list(NotificationLog.objects.filter(event_code='invoice_due',
                                                   template_name='invoice_due_m3'))
        first = len(rows)
        self.assertGreater(first, 0)
        # Once: exactly one row per recipient and channel, none repeated.
        self.assertEqual(len({(r.recipient_id, r.channel) for r in rows}), first)
        self.assertTrue(any(n.recipient == self.finance for n in self.notes))
        self.withdraw()
        self.record()
        # The re-record sent nothing: no new log row and no new in-app note.
        self.assertEqual(self.m3_alerts(), first)
        self.assertEqual([n for n in self.notes if 'invoice is now due' in n.message], [])

    def finance_rows(self):
        page = _client_for(self.finance).get(reverse('finance_work'))
        return [(r.milestone.milestone_name, r.kind)
                for r in list(page.context['to_act']) + list(page.context['invoiced'])
                if r.project.pk == self.project_a.pk]

    def test_withdraw_on_m3_received_leaves_m3_and_finance_page_alone(self):
        m3 = self.project_a.milestones.get(milestone_name='M3')
        PaymentMilestone.objects.filter(pk=m3.pk).update(status='Received')
        self.record()
        self.assertEqual(self.m3_alerts(), 0)
        before = self.finance_rows()
        self.withdraw()
        self.assertEqual(PaymentMilestone.objects.get(pk=m3.pk).status, 'Received')
        self.assertEqual(self.finance_rows(), before)
        self.assertNotIn('M3', [name for name, _ in before])

    def test_withdraw_on_m3_pending_takes_it_off_the_due_list(self):
        self.record()
        self.assertIn(('M3', 'invoice'), self.finance_rows())
        self.withdraw()
        self.assertNotIn(('M3', 'invoice'), self.finance_rows())


# ---------------------------------------------------------------------------
# RR-4 — the flag and its view-only grant
# ---------------------------------------------------------------------------

class OmFlagAndGrantTests(OmFixture):

    def test_holder_sees_candidates_only_and_never_works_on_them(self):
        u = self.sayan.user
        self.assertTrue(P.user_can_view_project(u, self.project_a))
        self.assertFalse(P.user_works_on_site(u, self.project_a))
        self.assertFalse(P.user_can_manage_project(u, self.project_a))
        self.assertFalse(P.user_can_view_project(u, self.project_b))
        opex = Project.objects.create(customer_name='Rooftop', project_type='OPEX',
                                      status='Active')
        self.assertFalse(P.user_can_view_project(u, opex))

    def test_completed_alone_makes_an_o_and_m_site(self):
        # CX-B3 (answer 1): Completed decides, not the tasks or a record; the grant holds
        # before and after the handover is recorded.
        self.set_task(self.project_a, PC, Task.NOT_STARTED, completed_at=None)
        self.assertTrue(P.user_can_view_project(self.sayan.user, self.project_a))
        self.record()
        self.assertTrue(P.user_can_view_project(self.sayan.user, self.project_a))

    def test_holder_cannot_move_tasks_on_a_candidate(self):
        pc = self.task(self.project_a, PC)
        meter = self.task(self.project_a, METER)
        response = _client_for(self.sayan).post(
            reverse('task_status_update', args=[self.project_a.project_id, meter.pk]),
            {'status': Task.IN_PROGRESS})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Task.objects.get(pk=pc.pk).status, Task.DONE)

    def test_stale_flag_on_another_role_grants_nothing(self):
        se = _profile('se_flagged', 'Site Engineer', is_om=True)
        self.assertFalse(P.user_is_om(se.user))
        self.assertFalse(P.user_can_view_project(se.user, self.project_a))
        self.assertFalse(P.user_can_view_om_residential(se.user))

    def test_inactive_holder_grants_nothing(self):
        UserProfile.objects.filter(pk=self.sayan.pk).update(is_active=False)
        self.assertFalse(P.user_is_om(UserProfile.objects.get(pk=self.sayan.pk).user))

    def test_holder_who_is_the_site_pm_keeps_pm_rights(self):
        Project.objects.filter(pk=self.project_b.pk).update(assigned_pm=self.sayan)
        project_b = Project.objects.get(pk=self.project_b.pk)
        self.assertTrue(P.user_can_manage_project(self.sayan.user, project_b))
        self.assertTrue(P.user_works_on_site(self.sayan.user, project_b))

    def test_nobody_elses_visibility_moves(self):
        """Every fixture user on every project: the same answers with the O&M grant
        switched off — the grant adds the holder and nobody else (QA/QC, PM, SE,
        Finance, CEO, BD, SCM, Design, Admin)."""
        users = [p for p in UserProfile.objects.select_related('user') if p.pk != self.sayan.pk]
        projects = list(Project.objects.all())
        for profile in users:
            for project in projects:
                with self.subTest(user=profile.user.username, project=project.project_id):
                    with_grant = (P.user_can_view_project(profile.user, project),
                                  P.user_works_on_site(profile.user, project))
                    with mock.patch.object(P, 'user_has_om_view_grant', return_value=False):
                        without = (P.user_can_view_project(profile.user, project),
                                   P.user_works_on_site(profile.user, project))
                    self.assertEqual(with_grant, without)

    def test_candidate_q_matches_the_per_site_rule(self):
        self.record()
        Project.objects.filter(pk=self.project_b.pk).update(status='Active')
        by_q = set(Project.objects.filter(P.om_residential_candidates_q()).distinct()
                   .values_list('pk', flat=True))
        by_site = {p.pk for p in Project.objects.all() if P.om_residential_candidate(p)}
        self.assertEqual(by_q, by_site)
        self.assertEqual(by_q, {self.project_a.pk})


class AdminFormOmTests(OmFixture):
    """Answer 7: PM and Project Coordinator only; the Admin Panel saves it."""

    def post(self, target, role, **flags):
        data = {'first_name': 'Flag', 'last_name': 'Target', 'username': target.user.username,
                'email': 'om@example.com', 'phone_number': '9876543210', 'role': role,
                'new_password': '', 'confirm_password': ''}
        data.update({k: 'on' for k, v in flags.items() if v})
        return _client_for(self.admin).post(
            reverse('admin_user_edit', args=[target.user.pk]), data)

    def test_pm_and_coordinator_may_hold_it(self):
        for role in ('PM', 'Project Coordinator'):
            target = _profile(f'omtarget{role[:2].lower()}', role)
            with self.subTest(role=role):
                self.assertEqual(self.post(target, role, is_om=True).status_code, 302)
                self.assertTrue(UserProfile.objects.get(pk=target.pk).is_om)

    def test_other_roles_are_refused(self):
        target = _profile('omtargetse', 'Site Engineer')
        response = self.post(target, 'Site Engineer', is_om=True)
        self.assertContains(response, 'O&amp;M can only be set on a PM or Project Coordinator.')
        self.assertFalse(UserProfile.objects.get(pk=target.pk).is_om)

    def test_unticking_clears_it_and_the_box_is_drawn(self):
        page = _client_for(self.admin).get(reverse('admin_user_edit', args=[self.sayan.user.pk]))
        self.assertContains(page, 'id="id_is_om"')
        self.post(self.sayan, 'PM')
        self.assertFalse(UserProfile.objects.get(pk=self.sayan.pk).is_om)


# ---------------------------------------------------------------------------
# T5 — screens
# ---------------------------------------------------------------------------

class OmScreenTests(OmFixture):

    def list_page(self, profile, tab=''):
        url = reverse('om_residential_list') + (f'?tab={tab}' if tab else '')
        return _client_for(profile).get(url)

    def test_list_access(self):
        self.assertEqual(self.list_page(self.sayan).status_code, 200)
        self.assertEqual(self.list_page(self.admin).status_code, 200)
        for profile in (self.pm_a, self.finance, self.ceo, self.se_a):
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.list_page(profile).status_code, 403)

    def test_tabs_sort_the_sites(self):
        counts = {key: n for key, _, n in self.list_page(self.sayan).context['tabs']}
        self.assertEqual(counts, {'candidates': 1, 'done': 0, 'handed': 0})
        self.set_task(self.project_a, CH, Task.DONE, completed_at=CLICK_UTC)
        page = self.list_page(self.sayan, 'done')
        self.assertEqual([s.pk for s in page.context['rows']], [self.project_a.pk])
        self.record()
        page = self.list_page(self.sayan, 'handed')
        self.assertContains(page, 'No AMC')
        self.assertEqual([s.pk for s in page.context['rows']], [self.project_a.pk])

    def test_nav_link_for_holder_and_admin_only(self):
        dashboard = reverse('project_overview', args=[self.project_a.project_id])
        self.assertContains(_client_for(self.sayan).get(dashboard),
                            f'href="{reverse("om_residential_list")}"')
        self.assertNotContains(_client_for(self.pm_a).get(dashboard),
                               f'href="{reverse("om_residential_list")}"')

    def test_card_on_residential_with_buttons_per_helper(self):
        url = reverse('project_overview', args=[self.project_a.project_id])
        page = _client_for(self.pm_a).get(url)
        self.assertContains(page, 'id="handover-card"')
        self.assertContains(page, 'id="handover-record-btn"')
        self.assertContains(page, om.METER_NOT_DONE_WARNING)
        se_page = _client_for(self.se_a).get(url)
        self.assertContains(se_page, 'id="handover-card"')
        self.assertNotContains(se_page, 'id="handover-record-btn"')
        self.record()
        page = _client_for(self.pm_a).get(url)
        self.assertContains(page, 'id="handover-withdraw-btn"')
        self.assertContains(page, 'R. Kumar')

    def test_file_link_signs_per_click_for_viewers_only(self):
        self.record()
        row = self.active()
        url = reverse('om_handover_file', args=[self.project_a.project_id, row.pk, 'net-meter'])
        response = _client_for(self.se_a).get(url)
        self.assertEqual((response.status_code, response['Location']), (302, SIGNED))
        self.signer.assert_called_with(BUCKET, row.net_meter_document_path,
                                       expires_in=om.HANDOVER_LINK_SECONDS)
        self.assertEqual(_client_for(self.pm_b).get(url).status_code, 404)
        bad = reverse('om_handover_file', args=[self.project_a.project_id, row.pk, 'other'])
        self.assertEqual(_client_for(self.pm_a).get(bad).status_code, 404)
