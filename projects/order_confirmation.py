"""
OCF-B1 — the Order Confirmation of a Residential site: its fields, their rules, the
prefill from Project, and the ONE writer.

WHAT IT IS. The site's own BD types what the customer ordered into one form in PMS. One
record per site with versions (OCF12); this session makes and changes version 1's draft
only. There is no price, no payment term, no upload and no customer copy here yet.

THE SWITCH. order_confirmation_live() reads settings.ORDER_CONFIRMATION_LIVE, off by
default. The page and the two links ask it before anything else, so with it off no query
runs. The writer does not ask it: a command or a later screen must not be blocked by a
display setting (the receipts precedent).

THE WRITER. save_order_confirmation_draft() is the only code that writes the two tables. It
writes NOTHING to Project, PaymentMilestone or PaymentReceipt (A4). Its order, all in one
transaction:
  1. the site row, locked with no_key=True; the person re-read from the database;
  2. may this person still edit this site's form? (A1, asked again under the lock);
  3. the record and its newest version, locked; a version that is not a draft is refused
     (OCF13);
  4. is the page out of date? (A9) Before any field error, so an old page is told so first;
  5. the field rules; one wrong value refuses the whole save;
  6. the write, the source of each value (A5) and, on the first save only, one activity
     line without personal details (A10).
WHY no_key=True ON THE SITE. It makes two first saves wait for one another, and a BD change
or a cancellation wait for a save. The plain lock also blocks every insert that points at
the project (log rows, receipts), and it deadlocked with a receipt being recorded (OCF-0b).
WHY THE LOGIN AND PROFILE ARE RE-READ. request.user was loaded before the lock.

THE RULES ON NUMBERS (A6). "3.2 kW", "2x5", "3-5", "1,000" and "1e3" are refused beside the
field. Nothing is stripped or joined: a guessed size would reach the design and the price.
The one exception is the mobile number, which phones fill in as "+91 98765 43210": there
+91 or a leading 0, spaces and dashes are removed. views._safe_decimal (the Zoho webhook's
reader, which turns "3-5" into 35) is deliberately not used.

AADHAAR (A7). KYC is ten Yes/No answers. A 12-digit number typed in a text box is refused,
also as 4-4-4, and no message repeats it.
"""
import re
from dataclasses import dataclass, field as dataclass_field
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from .forms import check_typed_date
from .models import (
    OrderConfirmation, OrderConfirmationVersion as Version, Project, log_activity,
)
from .number_input import decimal_field_max, parse_decimal_input
from .permissions import (
    PROJECT_STATUS_CANCELLED, user_can_edit_order_confirmation,
    user_can_view_order_confirmation,
)
from .site_bd import OCR_TASK_CODE  # the Residential task this form belongs to

NEW_PAGE = 'new'  # the page token while the site has no form yet

AADHAAR_MESSAGE = 'Remove the 12-digit number. Aadhaar numbers are not stored here.'
#: Beside a field whose stored PMS value holds a 12-digit number: the number is not shown.
AADHAAR_NOTE = 'The value in PMS holds a 12-digit number, so it is not filled in.'
MOBILE_MESSAGE = 'Enter a 10-digit mobile number that starts with 6, 7, 8 or 9.'
PIN_MESSAGE = 'Enter the 6-digit PIN code.'
CHOICE_MESSAGE = 'Choose one of the options.'
FUTURE_ORDER_DATE = 'The order date cannot be after today.'
FROZEN_MESSAGE = ('Not saved. This form has been sent to the customer, so it can no longer '
                  'be changed.')
NOT_ALLOWED_MESSAGE = 'Not saved. You can no longer edit this form.'

STARTED_ACTION = 'Order Confirmation form started'

#: Twelve digits in one go, or 4-4-4 with spaces or dashes. A longer run of digits is not an
#: Aadhaar number. \u2010-\u2015 are the dashes phones and Word put in place of "-".
_TWELVE_DIGITS = re.compile(r'(?<!\d)\d{4}[\s\-\u2010-\u2015]{0,3}\d{4}[\s\-\u2010-\u2015]{0,3}\d{4}(?!\d)')
_PLAIN_NUMBER = re.compile(r'[+-]?\d*\.?\d*', re.ASCII)
_MOBILE = re.compile(r'(?:\+91|0)?([6-9][0-9]{9})')

#: Spellings of a state found in Project.state, written lower case with single spaces and
#: no dots, mapped onto models.INDIAN_STATES. A name already on the list needs no entry.
#: "uttar pradesh" has none on purpose: see _state_from_project().
STATE_SPELLINGS = {
    'new delhi': 'Delhi',
    'nct of delhi': 'Delhi',
    'mp': 'Madhya Pradesh',
    'rajsthan': 'Rajasthan',
    'up': 'Uttar Pradesh',
    'orissa': 'Odisha',
    'jk': 'Jammu and Kashmir',
    'j&k': 'Jammu and Kashmir',
}
UTTAR_PRADESH = 'Uttar Pradesh'


# ---------------------------------------------------------------------------
# The fields
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Field:
    """One field of the form. `kind` picks its rule in _clean_one() and its input on the
    page. `when` is (other field, value): the field applies only then, and is cleared on
    save otherwise. `counted` is False for a detail that is never listed as missing."""
    name: str
    label: str
    kind: str
    when: tuple = ()
    counted: bool = True
    hint: str = ''

    @property
    def choices(self):
        if self.kind == 'yesno':
            return [('yes', 'Yes'), ('no', 'No')]
        return list(Version._meta.get_field(self.name).choices or [])

    @property
    def max_length(self):
        if self.kind == 'textarea':
            return 1000   # the column is unlimited; a page of text is not an address
        return Version._meta.get_field(self.name).max_length


_FINANCING = ('payment_mode', Version.PAYMENT_FINANCING)

#: The form, in page order: (group title, its fields). The page, the rules, the missing
#: list and the writer all read this one list, so a field cannot be on one and not another.
GROUPS = (
    ('Customer', (
        Field('customer_name', 'Name', 'text'),
        Field('address', 'Address', 'textarea'),
        Field('pin_code', 'PIN code', 'pin'),
        Field('city', 'City', 'text'),
        Field('customer_state', 'State', 'select'),
        Field('mobile', 'Mobile', 'mobile'),
        Field('email', 'Email', 'email', counted=False, hint='Optional'),
        Field('order_date', 'Order date', 'date'),
        Field('bill_name', 'Name on electricity bill', 'text'),
        Field('property_owner', 'Property owner', 'text', hint="The owner's name"),
    )),
    ('Project', (
        Field('size_kw', 'Size (kW)', 'decimal'),
        Field('sanctioned_load', 'Sanctioned load', 'decimal'),
        Field('sanctioned_load_unit', 'Load unit', 'buttons', counted=False),
        Field('discom', 'Discom', 'select'),
        Field('discom_other', 'Name of the Discom', 'text',
              when=('discom', Version.DISCOM_OTHER)),
        Field('module_make', 'Module make', 'text'),
        Field('module_type', 'Module type', 'text'),
        Field('module_dcr', 'DCR or Non-DCR', 'buttons'),
        Field('module_rating_w', 'Module rating (W)', 'whole'),
        Field('inverter_make', 'Inverter make', 'text'),
        Field('inverter_rating_kw', 'Inverter rating (kW)', 'decimal'),
        Field('phase', 'Phase', 'buttons'),
        Field('roof_type', 'Roof type', 'text'),
        Field('structure_type', 'Structure type', 'text'),
        Field('installation_type', 'Installation type', 'buttons'),
        Field('om_promised', 'O&M promised', 'text'),
        Field('subsidy_required', 'Subsidy required', 'yesno'),
        Field('design_approved', 'Design approved', 'yesno'),
        Field('bill_correction', 'Bill correction', 'buttons'),
    )),
    ('Payment details', (
        Field('payment_mode', 'Payment mode', 'buttons'),
        Field('emi_status', 'EMI status', 'buttons', when=_FINANCING),
    )),
    ('Site', (
        Field('site_readiness', 'Site readiness', 'buttons'),
        Field('ready_expected_date', 'Expected date', 'date',
              when=('site_readiness', Version.SITE_UNDER_DEVELOPMENT)),
    )),
    ('KYC papers received', (
        Field('kyc_electricity_bill', 'Electricity bill', 'yesno'),
        Field('kyc_pan', 'PAN', 'yesno'),
        Field('kyc_aadhaar', 'Aadhaar', 'yesno'),
        Field('kyc_property_tax', 'Property tax receipt', 'yesno'),
        Field('kyc_cancelled_cheque', 'Cancelled cheque', 'yesno'),
        Field('kyc_photo', 'Photo', 'yesno'),
        Field('kyc_salary_slips', 'Salary slips', 'yesno', when=_FINANCING),
        Field('kyc_bank_statement', 'Bank statement', 'yesno', when=_FINANCING),
        Field('kyc_gst_certificate', 'GST certificate', 'yesno', when=_FINANCING),
        Field('kyc_itr', 'ITR', 'yesno', when=_FINANCING),
    )),
)
FIELDS = tuple(field for _title, fields in GROUPS for field in fields)
FIELD = {field.name: field for field in FIELDS}


def is_blank(value):
    """None and '' are "not filled". False is an answer ("No"), never blank."""
    return value is None or value == ''


def blank_of(name):
    """What an unfilled `name` is stored as: '' for a text column, None for the others."""
    return None if Version._meta.get_field(name).null else ''


def applies(field, values):
    """True when `field` applies given the other answers in `values`."""
    return not field.when or values.get(field.when[0]) == field.when[1]


def display(name, value):
    """A cleaned value as words for the page; '' when it is blank."""
    if is_blank(value):
        return ''
    field = FIELD[name]
    if field.kind == 'yesno':
        return 'Yes' if value else 'No'
    if field.kind == 'date':
        return f'{value.day} {value:%b %Y}'
    if field.choices:
        return dict(field.choices).get(value, value)
    return input_text(name, value)


def input_text(name, value):
    """A cleaned value as its input box, radio or select holds it."""
    if is_blank(value):
        return ''
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        # 5.00 reads "5" and 5.50 "5.5"; :f so 40 is never "4E+1".
        text = f'{value:f}'
        return text.rstrip('0').rstrip('.') if '.' in text else text
    return str(value)


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------

def _text(field, raw):
    """A text box: spaces tidied, line breaks kept in the address only."""
    raw = raw.replace('\r\n', '\n').replace('\r', '\n')
    lines = raw.split('\n') if field.kind == 'textarea' else [raw]
    text = '\n'.join(' '.join(line.split()) for line in lines).strip()
    if _TWELVE_DIGITS.search(text):
        raise ValidationError(AADHAAR_MESSAGE)
    if len(text) > field.max_length:
        raise ValidationError(f'{field.label} can be at most {field.max_length} characters.')
    return text


def _number(field, raw, places):
    """A6: one plain number above 0, or a refusal. Never a guess."""
    text = raw.strip()
    # Checked first so that no message below repeats such a number.
    if _TWELVE_DIGITS.search(text):
        raise ValidationError(AADHAAR_MESSAGE)
    # Decimal() would also take "1e3", "1_000" and digits of other scripts.
    if not _PLAIN_NUMBER.fullmatch(text):
        raise ValidationError(f'{field.label}: "{text[:30]}" is not a number. Type the '
                              f'number only.')
    limit = (decimal_field_max(Version, field.name) if places else Decimal(99999))
    value = parse_decimal_input(text, places=places, max_value=limit, field_label=field.label)
    if value <= 0:
        raise ValidationError(f'{field.label} must be more than 0.')
    return value if places else int(value)


def _clean_one(field, raw):
    """`raw` (posted text, or a value already cleaned) as its stored value. Raises
    ValidationError with the message shown beside the field."""
    raw = raw if isinstance(raw, str) else input_text(field.name, raw)
    if '\x00' in raw:   # Postgres refuses it, as a server error
        raise ValidationError(f'{field.label} holds a character that cannot be saved.')
    if not raw.strip():
        return blank_of(field.name)
    if field.kind in ('text', 'textarea'):
        return _text(field, raw)
    if field.kind == 'decimal':
        return _number(field, raw, places=2)
    if field.kind == 'whole':
        return _number(field, raw, places=0)
    raw = raw.strip()
    if field.kind == 'mobile':
        # The one box where characters are removed: phones fill in "+91 98765 43210".
        match = _MOBILE.fullmatch(re.sub(r'[\s\-\u2010-\u2015]', '', raw))
        if match is None:
            raise ValidationError(MOBILE_MESSAGE)
        return match.group(1)
    if field.kind == 'pin':
        if not re.fullmatch(r'[1-9][0-9]{5}', raw):   # no Indian PIN code starts with 0
            raise ValidationError(PIN_MESSAGE)
        return raw
    if field.kind == 'email':
        try:
            validate_email(raw)
        except ValidationError:
            raise ValidationError('Enter a full email address, like name@example.com.')
        if len(raw) > field.max_length:
            raise ValidationError(f'Email can be at most {field.max_length} characters.')
        return raw
    if field.kind == 'date':
        value, error = check_typed_date(raw)
        if error:
            raise ValidationError(error)
        # Today in India (TIME_ZONE), not the server's UTC day.
        if field.name == 'order_date' and value > timezone.localdate():
            raise ValidationError(FUTURE_ORDER_DATE)
        return value
    # select, buttons and yesno: only a listed option.
    if raw not in {value for value, _label in field.choices}:
        raise ValidationError(CHOICE_MESSAGE)
    return raw == 'yes' if field.kind == 'yesno' else raw


@dataclass
class Cleaned:
    """clean_values()'s answer. `values` holds every field, blank where it was refused."""
    values: dict
    errors: dict       # {field name: message}
    not_needed: list   # fields given a value that does not apply (Q5): dropped


def clean_values(raw):
    """Apply every rule to `raw` ({field name: posted text or value}; a name that is not
    there counts as blank). Asks no query."""
    values, errors = {}, {}
    for field in FIELDS:
        try:
            value = raw.get(field.name)
            values[field.name] = _clean_one(field, '' if value is None else value)
        except ValidationError as exc:
            values[field.name] = blank_of(field.name)
            errors[field.name] = exc.messages[0]
    not_needed = []
    for field in FIELDS:
        if applies(field, values):
            continue
        # Q5: hidden on the page, so whatever it holds, right or wrong, is dropped.
        if field.name in errors or not is_blank(values[field.name]):
            not_needed.append(field.name)
        errors.pop(field.name, None)
        values[field.name] = blank_of(field.name)
    # The unit alone means nothing; with a load, kW is the default.
    if 'sanctioned_load' not in errors:
        if is_blank(values['sanctioned_load']):
            values['sanctioned_load_unit'] = ''
        elif not values['sanctioned_load_unit'] and 'sanctioned_load_unit' not in errors:
            values['sanctioned_load_unit'] = Version.LOAD_UNIT_KW
    return Cleaned(values, errors, not_needed)


def missing_details(values, errors=()):
    """The fields still to be filled in (A8), in page order. Email and the load unit never
    count; a field that does not apply does not count; nor does one already shown as wrong."""
    return [field for field in FIELDS
            if field.counted and applies(field, values)
            and is_blank(values.get(field.name)) and field.name not in errors]


# ---------------------------------------------------------------------------
# The prefill
# ---------------------------------------------------------------------------

@dataclass
class Prefill:
    """What a new form starts with. `notes` is {field: line shown beside its empty box} for
    a stored value that is not filled in (Q3, Q4)."""
    values: dict = dataclass_field(default_factory=dict)
    notes: dict = dataclass_field(default_factory=dict)


#: Form field -> Project field.
PREFILL_FROM = {
    'customer_name': 'customer_name', 'mobile': 'customer_phone', 'email': 'customer_email',
    'address': 'site_address', 'city': 'city', 'customer_state': 'state',
    'size_kw': 'dc_capacity_kw',
}


def _state_from_project(stored):
    """`stored` as a state on the list, or '' when it is not one of them or is exactly
    "Uttar Pradesh". Q3: PMS writes that spelling itself when Zoho sends no state (and it is
    Project.state's default), so it may not be the customer's state. Another spelling of
    Uttar Pradesh was typed by a person and is used."""
    text = ' '.join(stored.split())
    if text == UTTAR_PRADESH:
        return ''
    plain = re.sub(r'\s*\([^)]*\)', '', text).replace('.', '').strip().lower()
    by_name = {name.lower(): name for name, _label in Version.CUSTOMER_STATE_CHOICES}
    return by_name.get(plain) or STATE_SPELLINGS.get(plain, '')


def prefill_from_project(project):
    """What Project already holds, each value put through the form's own rule. One that
    fails it (a size of 0, a short mobile) is left blank and shown beside the box. Reads
    loaded fields only; writes nothing."""
    prefill = Prefill()
    for name, source in PREFILL_FROM.items():
        stored = getattr(project, source)
        if is_blank(stored) or not str(stored).strip():
            continue
        try:
            value = (_state_from_project(stored) if name == 'customer_state'
                     else _clean_one(FIELD[name], stored))
        except ValidationError:
            value = ''
        if not is_blank(value):
            prefill.values[name] = value
        elif _TWELVE_DIGITS.search(str(stored)) and name != 'mobile':
            prefill.notes[name] = AADHAAR_NOTE
        else:
            prefill.notes[name] = f'PMS has: {" ".join(str(stored).split())}'
    return prefill


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def order_confirmation_live():
    """True when the Order Confirmation form is switched on (ORDER_CONFIRMATION_LIVE, A11).
    Read at call time so tests can switch it with override_settings."""
    return bool(getattr(settings, 'ORDER_CONFIRMATION_LIVE', False))


def newest_version(project):
    """The site's newest version with the person who saved it, or None. One query."""
    return (Version.objects
            .filter(order_confirmation__project_id=project.pk)
            .select_related('updated_by__user')
            .order_by('-number').first())


def form_is_open_to(user, project, can_manage=None):
    """Should `user` be shown the way to `project`'s form? The switch, the read rule, and on
    a Cancelled site only when a form exists (Q2). The project page's button and the task
    row's link ask this.

    No query except on a Cancelled site, for someone who may read it: one EXISTS, kept on
    the project object so the button and the row share it.
    """
    if not order_confirmation_live():
        return False
    # Who may read the form; everyone else is not told that it exists.
    if not user_can_view_order_confirmation(user, project, can_manage=can_manage):
        return False
    if project.status != PROJECT_STATUS_CANCELLED:
        return True
    if not hasattr(project, '_has_order_confirmation'):
        project._has_order_confirmation = (
            OrderConfirmation.objects.filter(project_id=project.pk).exists())
    return project._has_order_confirmation


def version_values(version):
    """{field: stored value} of a version."""
    return {field.name: getattr(version, field.name) for field in FIELDS}


def page_token(version):
    """What the page carries so a later save can tell whether it is out of date (A9)."""
    return NEW_PAGE if version is None else f'{version.number}.{version.save_count}'


def differing_fields(cleaned, version):
    """The fields the person can see whose typed value is not the one saved now, in page
    order. A value that breaks a rule always differs."""
    return [field for field in FIELDS
            if applies(field, cleaned.values)
            and (field.name in cleaned.errors
                 or cleaned.values[field.name] != getattr(version, field.name))]


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------

class OrderConfirmationRefused(Exception):
    """Nothing was saved. The message is written for the person who pressed Save."""


class NotAllowed(OrderConfirmationRefused):
    """This person may not edit this site's form now (their site, role or status changed)."""


class VersionFrozen(OrderConfirmationRefused):
    """The newest version is no longer a draft (OCF13)."""


class PageOutOfDate(OrderConfirmationRefused):
    """A9: the form was saved after this page was opened. `version` is the saved one."""

    def __init__(self, version):
        super().__init__('This form was saved after you opened this page.')
        self.version = version


class ValuesRefused(OrderConfirmationRefused):
    """At least one value breaks its rule. `errors` is {field name: message}."""

    def __init__(self, errors):
        super().__init__('Some details need correcting.')
        self.errors = errors


@dataclass
class SaveResult:
    version: Version
    created: bool     # the site's first save
    changed: list     # names whose value changed
    cleared: list     # Q5: fields dropped because they no longer apply


def _new_sources(old_sources, old_values, values, prefill):
    """A5: where each value came from, after a save.

    Unchanged keeps its source; changed becomes `typed`; blank has none. On the first save
    (`old_values` None) a value equal to what Project holds is `project`."""
    sources = {}
    for name, value in values.items():
        if is_blank(value):
            continue
        if old_values is None:
            from_project = prefill.values.get(name) == value
            sources[name] = Version.SOURCE_PROJECT if from_project else Version.SOURCE_TYPED
        elif old_values[name] == value:
            sources[name] = old_sources.get(name, Version.SOURCE_TYPED)
        else:
            sources[name] = Version.SOURCE_TYPED
    return sources


def save_order_confirmation_draft(user, project, raw, token):
    """Save the site's Order Confirmation draft. The only writer; see the module docstring
    for the order of its checks. Returns a SaveResult.

    Who may: the site's own active BD (user_can_edit_order_confirmation), asked here under
    the lock. `raw` is the WHOLE form, {field name: posted text or value}: a field left out
    is saved as blank. `token` is the page_token() the page was opened with.

    A save that changes nothing writes nothing, so it does not put another open page out
    of date.

    Raises NotAllowed, VersionFrozen, PageOutOfDate or ValuesRefused, in that order, and
    writes nothing then.
    """
    cleaned = clean_values(raw)
    with transaction.atomic():
        # no_key=True, NOT the plain lock: see the module docstring.
        site = (Project.objects.select_for_update(no_key=True)
                .filter(pk=project.pk).first())
        actor = User.objects.select_related('profile').get(pk=user.pk)
        # Only the site's own active BD, on the site as it is now: a BD replaced, or a site
        # cancelled, since the page was opened is refused here.
        if site is None or not user_can_edit_order_confirmation(actor, site):
            raise NotAllowed(NOT_ALLOWED_MESSAGE)
        record = OrderConfirmation.objects.select_for_update().filter(project=site).first()
        version = None
        if record is not None:
            # Newest first: a frozen newest version means there is no draft to change.
            version = (record.versions.select_for_update().order_by('-number').first())
        if version is not None and version.state != Version.DRAFT:
            raise VersionFrozen(FROZEN_MESSAGE)
        if page_token(version) != token:
            raise PageOutOfDate(version)
        if cleaned.errors:
            raise ValuesRefused(cleaned.errors)

        by, now, created = actor.profile, timezone.now(), record is None
        old_values = None if version is None else version_values(version)
        # Q5: a saved answer that no longer applies counts as cleared even if the page
        # did not post it.
        cleared = [field.name for field in FIELDS
                   if field.name in cleaned.not_needed
                   or (old_values is not None and not applies(field, cleaned.values)
                       and not is_blank(old_values[field.name]))]
        changed = [name for name, value in cleaned.values.items()
                   if (blank_of(name) if old_values is None else old_values[name]) != value]
        if created:
            record = OrderConfirmation.objects.create(project=site, created_by=by,
                                                      created_at=now)
        elif version is not None and not changed:
            return SaveResult(version, created=False, changed=[], cleared=cleared)
        if version is None:
            version = Version(order_confirmation=record, number=1, save_count=0,
                              created_by=by, created_at=now)
        version.sources = _new_sources(version.sources, old_values, cleaned.values,
                                       prefill_from_project(site))
        for name, value in cleaned.values.items():
            setattr(version, name, value)
        version.save_count += 1
        version.updated_by, version.updated_at = by, now
        version.save()
        if created:
            # A10: one line, on the first save only, and nothing about the customer:
            # everyone who can open the site reads the activity feed.
            log_activity(site, by, STARTED_ACTION, entity_type='OrderConfirmation',
                         entity_id=record.pk, action_code='order_confirmation_started')
    return SaveResult(version, created, changed, cleared)
