"""
OCF-B1 — the Order Confirmation of a Residential site: its fields, their rules, the
prefill from Project, and the ONE writer. OCF-B2a adds the price, the payment terms and
M1-M3, and Confirm, which writes them to the project. OCF-B2b: the same Confirm also writes
the customer's name, mobile, email, address, city, state and the size.

WHAT IT IS. The site's own BD types what the customer ordered into one form in PMS. One
record per site with versions (OCF12); only version 1's draft exists so far. There is no
upload and no customer copy here yet.

THE SWITCH. order_confirmation_live() reads settings.ORDER_CONFIRMATION_LIVE, off by
default. The page and the two links ask it before anything else, so with it off no query
runs. The writer does not ask it: a command or a later screen must not be blocked by a
display setting (the receipts precedent).

TWO WRITERS, AND THEY DIFFER (M4). save_order_confirmation_draft() writes the draft and
NOTHING to Project, PaymentMilestone or PaymentReceipt (A4). confirm_order_confirmation()
writes the saved draft's price to Project.contract_value, its amounts to M1-M3 and the
customer's details to Project, all or nothing, and stamps the version; its own docstring
gives its locks and logs. After that the
project's figures are the true ones and the form only compares itself with them (M12).

THE DRAFT'S ORDER, all in one transaction:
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
import json
import logging
import re
from dataclasses import dataclass, field as dataclass_field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .forms import check_typed_date
from .milestone_amounts import finish_amounts, write_amounts
from .models import (
    OrderConfirmation, OrderConfirmationVersion as Version, PaymentMilestone, PaymentReceipt,
    Project, ProjectFieldEditLog, log_activity,
)
from .money_format import format_rupees
from .number_input import decimal_field_max, parse_decimal_input
from .permissions import (
    PROJECT_STATUS_CANCELLED, user_can_confirm_order_confirmation,
    user_can_edit_order_confirmation, user_can_view_order_confirmation,
)
from .site_bd import OCR_TASK_CODE, display_name  # OCR_TASK_CODE: this form's task

logger = logging.getLogger(__name__)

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
            .select_related('updated_by__user', 'confirmed_by__user')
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
# OCF-B2a — price, payment terms and M1-M3: reading what was typed
# ---------------------------------------------------------------------------

MILESTONE_NAMES = (PaymentMilestone.M1, PaymentMilestone.M2, PaymentMilestone.M3)
TERM_COLUMNS = ('payment_term_1_pct', 'payment_term_2_pct', 'payment_term_3_pct')
AMOUNT_COLUMNS = {'M1': 'm1_amount', 'M2': 'm2_amount', 'M3': 'm3_amount'}
MONEY_COLUMNS = ('project_cost', *TERM_COLUMNS, *AMOUNT_COLUMNS.values())

#: The usual terms (M5). None is chosen beforehand; "Other" opens three boxes.
QUICK_TERMS = (('20/70/10', (Decimal(20), Decimal(70), Decimal(10))),
               ('30/60/10', (Decimal(30), Decimal(60), Decimal(10))),
               ('30/65/5', (Decimal(30), Decimal(65), Decimal(5))))
OTHER_TERMS = 'other'


@dataclass(frozen=True)
class MoneyField:
    """A box or choice of the money section, for its message and its jump link. These are
    kept out of GROUPS and FIELDS on purpose: everything built from those (the reader's
    page, the "still missing" count) is shown to the PM side, who see no money (M2, A6)."""
    name: str
    label: str


MONEY_FIELDS = (MoneyField('project_cost', 'Contract price (with GST)'),
                MoneyField('terms', 'Payment terms'),
                MoneyField('m1_amount', 'M1 amount'), MoneyField('m2_amount', 'M2 amount'),
                MoneyField('m3_amount', 'M3 amount'))

#: M10: plain digits, or Indian grouping (12,34,567), with up to two decimals.
_AMOUNT = re.compile(r'(?:[0-9]+|[1-9][0-9]?(?:,[0-9]{2})*,[0-9]{3})(?:\.[0-9]{1,2})?')
_PERCENT = re.compile(r'[0-9]{1,3}(?:\.[0-9]{1,2})?')

AMOUNT_MESSAGE = 'Type the amount in digits, like 195000 or 1,95,000.'
PERCENT_MESSAGE = 'Type each percentage as a number, like 20 or 12.5.'
PERCENT_ZERO_MESSAGE = 'Each percentage must be more than 0.'
TERMS_TOTAL_MESSAGE = 'The three percentages must add up to 100. Now they add up to {}.'


def _read_amount(raw, column):
    """A typed amount as a Decimal, or None for an empty box. Refuses, never guesses. No
    amount on this form may be 0: not the price, and not a milestone."""
    text = raw.strip()
    if not text:
        return None
    if not _AMOUNT.fullmatch(text):
        raise ValidationError(AMOUNT_MESSAGE)
    value = Decimal(text.replace(',', ''))
    if value > decimal_field_max(Version, column):
        raise ValidationError('This amount is too large.')
    if value <= 0:
        raise ValidationError('The amount must be more than ₹0.')
    return value


def _read_terms(raw):
    """The three percentages from the choice, or from the boxes under "Other"."""
    choice = raw.get('terms', '')
    if not choice:
        return (None, None, None)
    if choice != OTHER_TERMS:
        quick = dict(QUICK_TERMS).get(choice)
        if quick is None:
            raise ValidationError(CHOICE_MESSAGE)
        return quick
    terms = []
    for column in TERM_COLUMNS:
        text = raw.get(column, '').strip()
        if text and not _PERCENT.fullmatch(text):
            raise ValidationError(PERCENT_MESSAGE)
        terms.append(Decimal(text) if text else None)
    if 0 in terms:
        raise ValidationError(PERCENT_ZERO_MESSAGE)
    # A draft may leave one blank; three filled ones must be right (M5).
    if None not in terms and sum(terms) != 100:
        raise ValidationError(TERMS_TOTAL_MESSAGE.format(plain_number(sum(terms))))
    if any(term is not None and term > 100 for term in terms):
        raise ValidationError(PERCENT_MESSAGE)
    return tuple(terms)


@dataclass
class CleanedMoney:
    values: dict = dataclass_field(default_factory=dict)   # {column: value}, posted ones only
    errors: dict = dataclass_field(default_factory=dict)   # {MoneyField name: message}


def clean_money(raw):
    """Apply M5 and M10 to the posted money section. `raw` is {input name: text}, or None
    when the page had no such section.

    AN AMOUNT BOX THAT WAS NOT ON THE PAGE IS LEFT OUT OF `values`, so the saved figure
    stays. The page draws no box for a balance or an agreed locked amount; reading that as
    "blank" would drop what was confirmed and call the form changed. Asks no query."""
    cleaned = CleanedMoney()
    if raw is None:
        return cleaned
    values, errors = cleaned.values, cleaned.errors
    try:
        values['project_cost'] = _read_amount(raw.get('project_cost', ''), 'project_cost')
    except ValidationError as exc:
        values['project_cost'], errors['project_cost'] = None, exc.messages[0]
    try:
        terms = _read_terms(raw)
    except ValidationError as exc:
        terms, errors['terms'] = (None, None, None), exc.messages[0]
    values.update(zip(TERM_COLUMNS, terms))
    for column in AMOUNT_COLUMNS.values():
        if column not in raw:
            continue
        try:
            values[column] = _read_amount(raw[column], column)
        except ValidationError as exc:
            values[column], errors[column] = None, exc.messages[0]
    return cleaned


def money_values(version):
    """{column: stored value} of a version's money, all blank when there is no version."""
    return {column: getattr(version, column) if version is not None else None
            for column in MONEY_COLUMNS}


def plain_number(value):
    """20.00 as "20" and 12.50 as "12.5"."""
    text = f'{value:f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def terms_text(values):
    """The terms as words, '' while any is blank."""
    terms = [values[column] for column in TERM_COLUMNS]
    return '' if None in terms else ' / '.join(f'{plain_number(term)}%' for term in terms)


def terms_choice(values):
    """Which choice the stored terms are: a quick one, "other", or '' when none is typed."""
    terms = tuple(values[column] for column in TERM_COLUMNS)
    if terms == (None, None, None):
        return ''
    return next((key for key, quick in QUICK_TERMS if quick == terms), OTHER_TERMS)


# ---------------------------------------------------------------------------
# OCF-B2b — the customer's details: what Confirm would write to the project
# ---------------------------------------------------------------------------

#: D5: replacing one of these, when PMS already holds it, needs its own tick: {field: the
#: word used in the tick}. The other details need none.
TICKED_DETAILS = {'customer_name': 'name', 'mobile': 'mobile number', 'size_kw': 'size'}

#: A PIN at the very end of an address: 110001 or 110 001. A longer number is not one.
_PIN_AT_END = re.compile(r'(?<!\d)([1-9][0-9]{2})\s?([0-9]{3})[\s.,;]*$')

PIN_ALONE = 'PIN not saved: type the address too.'


@dataclass(frozen=True)
class DetailChange:
    """One detail Confirm would write. `held` is False when it only fills a blank."""
    name: str
    column: str              # the Project field
    old: object
    new: object
    held: bool

    @property
    def label(self):
        return FIELD[self.name].label

    @property
    def needs_tick(self):
        return self.held and self.name in TICKED_DETAILS


@dataclass
class DetailPlan:
    """What Confirm would do with the details (D2-D6)."""
    changes: list
    problem: str = ''        # the address ends with another PIN than the PIN box
    pin_alone: bool = False  # a PIN without an address: nothing to save it with


def _blank_in_pms(stored):
    """Nothing is held in PMS: null, spaces only, or a size of 0 (D5)."""
    return is_blank(stored) or not str(stored).strip() or (
        isinstance(stored, Decimal) and stored <= 0)


def _same_detail(name, one, other):
    """The same value to a person: spaces, and capitals in an email, make no difference, and
    nor does the way ten digits of a mobile are written."""
    if name == 'size_kw':
        return one == other
    one, other = (' '.join(str(value).split()) for value in (one, other))
    if name == 'email':
        return one.casefold() == other.casefold()
    if name == 'mobile':
        try:
            return _clean_one(FIELD[name], one) == _clean_one(FIELD[name], other)
        except ValidationError:
            pass    # what PMS holds is not a mobile number: compared as text
    return one == other


def _pin_at_end(address):
    match = _PIN_AT_END.search(address)
    return ''.join(match.groups()) if match else ''


def _address_for_pms(values, stored):
    """(address as PMS stores it, problem). PMS has no PIN field, so it is "address, PIN"
    (D6), always built from the form and never from what PMS holds: confirming again adds
    no second PIN, and a corrected PIN replaces the old one."""
    address, pin = values['address'], values['pin_code']
    ends_with = _pin_at_end(address)
    if pin and ends_with and ends_with != pin:
        return '', (f'The address ends with PIN {ends_with}, but the PIN code box has {pin}. '
                    f'Correct one of them.')
    if pin and not re.search(rf'(?<!\d){pin[:3]}\s?{pin[3:]}(?!\d)', address):
        without = address.rstrip(' ,;\n')
        return f'{without}, {pin}', ''
    if not pin and not ends_with and _pin_at_end(stored):
        # A blank PIN box never removes the PIN that PMS has, while the address is the same.
        without = _PIN_AT_END.sub('', stored).rstrip(' ,;\n')
        if _same_detail('address', address.rstrip(' ,;\n'), without):
            return stored, ''
    return address, ''


def detail_plan(values, project):
    """The DetailPlan for the form's `values` on `project` as it is now. A blank on the form
    changes nothing (D3). Asks no query."""
    plan = DetailPlan([])
    for name, column in PREFILL_FROM.items():
        new, old = values.get(name), getattr(project, column)
        if is_blank(new):
            continue
        if name == 'address':
            new, plan.problem = _address_for_pms(values, old)
            if plan.problem:
                continue
        held = not _blank_in_pms(old)
        if not held or not _same_detail(name, new, old):
            plan.changes.append(DetailChange(name, column, old, new, held))
    plan.pin_alone = bool(is_blank(values.get('address')) and values.get('pin_code')
                          and _pin_at_end(project.site_address) != values['pin_code'])
    return plan


def detail_in_pms(name, stored):
    """A stored detail in words. A 12-digit number is not repeated (A7)."""
    if _blank_in_pms(stored):
        return 'blank'
    text = str(stored).strip()
    if name != 'mobile' and _TWELVE_DIGITS.search(text):
        return 'a value with a 12-digit number, not shown here'
    return f'{plain_number(stored)} kW' if name == 'size_kw' else text


def details_pms_has(version, values, project):
    """D10: {field: words} for each detail that, after a Confirm, is not what PMS holds,
    whether PMS or the form was changed since. A blank on the form is not compared."""
    if version is None or version.confirmed_save is None:
        return {}
    return {change.name: detail_in_pms(change.name, change.old)
            for change in detail_plan(values, project).changes}


def _masked(number):
    """98xxxxxx12. All x when it is too short to hide anything in the middle."""
    if len(number) < 7:
        return 'x' * len(number)
    return number[:2] + 'x' * (len(number) - 4) + number[-2:]


def mobile_change_line(project):
    """D7: "Mobile changed from 98xxxxxx12 by Name on 3 Jan 2027", or ''. The latest change
    only; filling a blank is not a change. For every person who may open the page, always
    masked: the customer will accept the order by a code sent to the new number, so a change
    must be seen. One query.

    Read from the field-edit log, which only Confirm writes for the mobile; no screen shows
    the log itself."""
    log = (ProjectFieldEditLog.objects
           .filter(project_id=project.pk, field_name=PREFILL_FROM['mobile'])
           .exclude(old_value='')
           .select_related('edited_by__user').order_by('-edited_at', '-pk').first())
    if log is None:
        return ''
    day = timezone.localtime(log.edited_at)
    return (f'Mobile changed from {_masked(log.old_value)} by {display_name(log.edited_by)} '
            f'on {day.day} {day:%b %Y}')


# ---------------------------------------------------------------------------
# OCF-B2a — what PMS holds now, and what Confirm would write
# ---------------------------------------------------------------------------

@dataclass
class MilestoneNow:
    """One milestone as PMS holds it. A site with no row for it reads as Pending, blank."""
    name: str
    row: object = None       # the PaymentMilestone, or None
    receipts: list = dataclass_field(default_factory=list)   # (pk, status, amount) of each

    @property
    def stored(self):
        return self.row.amount if self.row is not None else None

    def _sum(self, statuses):
        """The amounts of the receipts in `statuses`, or None when there are none."""
        amounts = [amount or Decimal(0) for _pk, status, amount in self.receipts
                   if status in statuses]
        return sum(amounts, Decimal(0)) if amounts else None

    @property
    def locked(self):
        """M7: money was asked for or has come in, so the agreed amount is not reopened. A
        rejected receipt is not money and does not lock."""
        return self.row is not None and (
            self.row.status != PaymentMilestone.PENDING or self.row.received_before_receipts
            or any(status != PaymentReceipt.REJECTED for _pk, status, _a in self.receipts))

    @property
    def state(self):
        if self.row is None or self.row.status == PaymentMilestone.PENDING:
            return 'Payment recorded' if self.locked else 'Pending'
        return self.row.status

    @property
    def received(self):
        """A1: money already received: confirmed receipts, else the amount recorded before
        receipts existed; None when no figure was kept."""
        confirmed = self._sum((PaymentReceipt.CONFIRMED,))
        if confirmed is not None or self.row is None:
            return confirmed
        if self.row.legacy_amount_received is not None:
            return self.row.legacy_amount_received
        return self.row.amount_received

    @property
    def received_text(self):
        if self.received is not None:
            return f'{format_rupees(self.received)} already received'
        waiting = self._sum((PaymentReceipt.RECORDED, PaymentReceipt.QUERIED))
        if waiting is not None:
            # "Not recorded" would be untrue here: a receipt is waiting for Finance.
            return f'{format_rupees(waiting)} recorded, not yet confirmed by Finance'
        return 'Amount received not recorded'


def milestones_now(project, *, lock=False):
    """{'M1': MilestoneNow, …} in two queries.

    `lock` is for the writer, inside its transaction and after the site lock (M14): the rows
    are taken in name order, so two writers of one site cannot wait on each other. A
    receipt is recorded or changed only under its milestone's lock, so once the three are
    held the receipts read here cannot change until the commit."""
    rows = PaymentMilestone.objects.filter(project_id=project.pk).order_by('milestone_name')
    if lock:
        rows = rows.select_for_update()
    now = {name: MilestoneNow(name) for name in MILESTONE_NAMES}
    by_pk = {}
    for row in rows:
        now[row.milestone_name] = by_pk[row.pk] = MilestoneNow(row.milestone_name, row)
    # Every receipt of the site's milestones, rejected ones too: M11 watches all of them.
    for milestone_pk, *receipt in (
            PaymentReceipt.objects.filter(milestone__project_id=project.pk).order_by('pk')
            .values_list('milestone_id', 'pk', 'status', 'amount')):
        by_pk[milestone_pk].receipts.append(tuple(receipt))
    return now


@dataclass
class Line:
    """One milestone of a Plan. `kind`: kept (locked and agreed), typed (locked, its amount
    blank in PMS), balance (what is left of the price) or open (from the terms, or the BD's
    own figure). `amount` is None while it cannot be worked out."""
    now: MilestoneNow
    kind: str
    amount: object = None
    own: bool = False        # open, and the BD typed it

    @property
    def name(self):
        return self.now.name

    @property
    def writes(self):
        return self.amount is not None and self.amount != self.now.stored


@dataclass
class Plan:
    """What Confirm would write, worked out by the server from the saved draft."""
    price: object
    lines: list
    missing: dict            # {MoneyField name: message}: what is still to be typed
    problem: str = ''        # M6, M7: why the figures cannot stand
    differs: bool = False    # M6: the amounts are not the ones the terms give

    @property
    def ready(self):
        return not self.missing and not self.problem

    def amounts(self):
        return {line.name: line.amount for line in self.lines}

    def changes(self):
        """{name: amount} for the milestones Confirm would write."""
        return {line.name: line.amount for line in self.lines if line.writes}


def _share(price, percent):
    """M6: whole rupees."""
    return (price * percent / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)


def _in_the_way(lines):
    return 'In the way: ' + ', '.join(
        f'{line.name} ({line.now.state}, {format_rupees(line.amount)})' for line in lines
    ) + '. A milestone with an invoice or a payment keeps its agreed amount.'


def _zero_problem(line):
    """Why a milestone at ₹0 stops the Confirm."""
    if line.kind == 'kept':
        # M7: the form may not reopen a locked amount, so it says who can.
        return (f'{line.name} is {line.now.state} with an agreed amount of ₹0 in PMS. Every '
                f'milestone must be more than ₹0. Ask the PM to correct {line.name} on the '
                f'project page.')
    return (f'{line.name} works out to ₹0. Every milestone must be more than ₹0. Change the '
            f'price, the terms or the amounts.')


def money_plan(values, now):
    """The Plan for the typed `values` ({column: value}) on milestones `now`. No query.

    THE BALANCE is M3: the price less M1 and M2, never typed (M6). When M3 is locked its
    amount is fixed, so the balance is the last milestone still open: M2, else M1 (M7).
    With all three locked nothing can give way, and they must add up to the price.

    NO MILESTONE MAY BE 0, typed, worked out or already in PMS."""
    price = values['project_cost']
    terms = [values[column] for column in TERM_COLUMNS]
    lines, missing = [], {}
    if price is None:
        missing['project_cost'] = 'Enter the contract price.'
    if None in terms:
        missing['terms'] = 'Choose the payment terms.'
    known = not missing
    # What the terms alone give, for "differs from the terms".
    by_terms = {}
    if known:
        by_terms = {'M1': _share(price, terms[0]), 'M2': _share(price, terms[1])}
        by_terms['M3'] = price - by_terms['M1'] - by_terms['M2']
    balance = next((name for name in reversed(MILESTONE_NAMES) if not now[name].locked), None)
    for name in MILESTONE_NAMES:
        typed = values[AMOUNT_COLUMNS[name]]
        if now[name].locked and now[name].stored is not None:
            line = Line(now[name], 'kept', now[name].stored)
        elif now[name].locked:
            line = Line(now[name], 'typed', typed)
            if typed is None:
                missing[AMOUNT_COLUMNS[name]] = f'Type the agreed amount of {name}.'
        elif name == balance:
            line = Line(now[name], 'balance')
        else:
            line = Line(now[name], 'open', by_terms.get(name) if typed is None else typed,
                        own=typed is not None)
        lines.append(line)
    plan = Plan(price, lines, missing)
    fixed = [line for line in lines if line.kind != 'balance']
    if price is None or any(line.amount is None for line in fixed):
        return plan
    left = price - sum(line.amount for line in fixed)
    locked = [line for line in lines if line.now.locked]
    at_zero = next((line for line in fixed if line.amount <= 0), None)
    if at_zero is not None:
        plan.problem = _zero_problem(at_zero)
    elif balance is None:
        if left:
            plan.problem = (
                f'M1, M2 and M3 add up to {format_rupees(price - left)}, which is '
                f'{format_rupees(abs(left))} {"less" if left > 0 else "more"} than the '
                f'contract price of {format_rupees(price)}. {_in_the_way(locked)}')
    elif left <= 0:
        plan.problem = (f'{balance} is the rest of the price and would be '
                        f'{format_rupees(left)}. It must be more than ₹0. '
                        + (_in_the_way(locked) if locked else
                           'Lower the other amounts or change the terms.'))
    else:
        next(line for line in lines if line.kind == 'balance').amount = left
    plan.differs = known and not plan.problem and plan.amounts() != by_terms
    return plan


TICK_MESSAGE = 'Tick this to confirm.'


@dataclass(frozen=True)
class Need:
    """A tick the BD must give before Confirm. `name` is the tick's input name."""
    name: str
    text: str
    reason: bool = False     # also needs the reason box
    replaces: str = ''       # what of PMS's it replaces, in words; '' = it replaces nothing
    detail: str = ''         # the customer or project detail it belongs to, or ''

    @property
    def message(self):
        """Said beside the box when the tick is missing."""
        if not self.replaces:
            return TICK_MESSAGE
        return (f'Tick to change the {self.replaces}. To keep the {self.replaces} PMS has, go '
                f'back and correct the form.')


#: M9: the usual price per kW.
RATE_LOW, RATE_HIGH = Decimal(25000), Decimal(150000)


def _size_for_rate(version, project):
    """(kW, where it is from): the form's size, else PMS's, else (None, '')."""
    if version.size_kw:
        return version.size_kw, 'this form'
    if project.dc_capacity_kw and project.dc_capacity_kw > 0:
        return project.dc_capacity_kw, 'PMS'
    return None, ''


def price_is_replaced(project, plan):
    """M8: PMS already holds another price. Blank, or 0 (Q5), is not a price."""
    return bool(project.contract_value) and project.contract_value != plan.price


def _rate_was_confirmed(project, version, plan, size):
    """This price for this size is what the last Confirm wrote and PMS still holds, so its
    price per kW was already answered for: a later change of a detail does not ask again."""
    return (version.confirmed_price == plan.price == project.contract_value
            and size == project.dc_capacity_kw)


def confirm_needs(project, version, plan):
    """The ticks this Confirm needs. The check page draws them and the writer asks again
    under the locks (A4), so what the browser sent cannot leave one out."""
    needs = []
    if price_is_replaced(project, plan):
        needs.append(Need('ok_price', f'PMS holds another contract price: '
                          f'{format_rupees(project.contract_value)}. Change it to '
                          f'{format_rupees(plan.price)}.', reason=True,
                          replaces='contract price'))
    size, source = _size_for_rate(version, project)
    if (size is not None and not RATE_LOW <= plan.price / size <= RATE_HIGH
            and not _rate_was_confirmed(project, version, plan, size)):
        needs.append(Need('ok_rate', f'The price is {format_rupees(_share(plan.price / size, 100))} '
                          f'per kW, for {plain_number(size)} kW ({source}). The usual range is '
                          f'{format_rupees(RATE_LOW)} to {format_rupees(RATE_HIGH)}. The price '
                          f'is right.'))
    for line in plan.lines:
        # A2: an agreed amount below money already in. Allowed, but never unnoticed.
        if line.writes and line.now.received is not None and line.amount < line.now.received:
            needs.append(Need(f'ok_{line.name.lower()}',
                              f'{line.name} of {format_rupees(line.amount)} is less than the '
                              f'{format_rupees(line.now.received)} already received on it. '
                              f'The amount is right.'))
    # D5: a name, mobile or size that PMS already holds is never replaced unnoticed.
    for change in detail_plan(version_values(version), project).changes:
        if change.needs_tick:
            words = TICKED_DETAILS[change.name]
            needs.append(Need(f'ok_{change.name}', f'Change the {words}', replaces=words,
                              detail=change.name))
    return needs


def rate_is_unchecked(project, version):
    return _size_for_rate(version, project)[0] is None


def _money_text(value):
    """One spelling per figure, so 0, 0.0 and 0.00 give one fingerprint."""
    return None if value is None else f'{value:.2f}'


def check_fingerprint(project, version, now):
    """M11: what the check page was made from, as one keyed hash: which form and save, the
    contract value, the seven details as PMS holds them (D13), and every milestone and
    receipt. The writer works it out again under the locks and refuses when it differs. The
    page sends back only this, never a figure."""
    state = [project.pk, version.pk, version.save_count, _money_text(project.contract_value),
             [_money_text(value) if isinstance(value, Decimal) else value
              for value in (getattr(project, column) for column in PREFILL_FROM.values())]]
    for name in MILESTONE_NAMES:
        row = now[name].row
        state.append([name] if row is None else [
            name, row.pk, row.status, row.received_before_receipts, _money_text(row.amount),
            _money_text(row.amount_received), _money_text(row.legacy_amount_received),
            [[pk, status, _money_text(amount)] for pk, status, amount in now[name].receipts]])
    return salted_hmac('projects.order_confirmation.check', json.dumps(state)).hexdigest()


# -- after a Confirm (M12) --

def confirmed_figures(version):
    """{'price': …, 'M1': …, 'M2': …, 'M3': …} as the last Confirm wrote them."""
    return {'price': version.confirmed_price,
            **{name: getattr(version, f'confirmed_{column}')
               for name, column in AMOUNT_COLUMNS.items()}}


def changed_since_confirmed(version):
    """A later draft save changed the price, the terms or an amount."""
    return version.confirmed_save is not None and version.money_save > version.confirmed_save


def changed_elsewhere(project, version, now):
    """[(label, confirmed, in PMS now)] for each figure someone changed in PMS after the
    Confirm. PMS's figure is the true one (M12)."""
    if version is None or version.confirmed_save is None:
        return []
    confirmed = confirmed_figures(version)
    current = {'price': project.contract_value,
               **{name: now[name].stored for name in MILESTONE_NAMES}}
    return [('Contract price' if key == 'price' else key, confirmed[key], current[key])
            for key in confirmed if confirmed[key] != current[key]]


def nothing_to_confirm(project, version, now, plan):
    """Already confirmed, unchanged since, and PMS holds exactly these figures and details."""
    details = detail_plan(version_values(version), project)
    return (version.confirmed_save is not None and not changed_since_confirmed(version)
            and not details.changes and not details.problem
            and not changed_elsewhere(project, version, now)
            and plan.price == project.contract_value and not plan.changes())


# ---------------------------------------------------------------------------
# The draft's writer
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


def save_order_confirmation_draft(user, project, raw, token, money=None):
    """Save the site's Order Confirmation draft; see the module docstring for the order of
    its checks. Returns a SaveResult.

    Who may: the site's own active BD (user_can_edit_order_confirmation), asked here under
    the lock. `raw` is the WHOLE form, {field name: posted text or value}: a field left out
    is saved as blank. `token` is the page_token() the page was opened with. `money` is the
    posted money section (clean_money's `raw`); None leaves the saved money as it is.

    A save that changes nothing writes nothing, so it does not put another open page out
    of date.

    Raises NotAllowed, VersionFrozen, PageOutOfDate or ValuesRefused, in that order, and
    writes nothing then.
    """
    cleaned, cleaned_money = clean_values(raw), clean_money(money)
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
        if cleaned.errors or cleaned_money.errors:
            raise ValuesRefused({**cleaned.errors, **cleaned_money.errors})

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
        old_money = money_values(version)
        money_changed = [name for name, value in cleaned_money.values.items()
                         if old_money[name] != value]
        changed += money_changed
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
        for name, value in cleaned_money.values.items():
            setattr(version, name, value)
        version.save_count += 1
        if money_changed:
            version.money_save = version.save_count   # M12: "changed since confirmed"
        version.updated_by, version.updated_at = by, now
        version.save()
        if created:
            # A10: one line, on the first save only, and nothing about the customer:
            # everyone who can open the site reads the activity feed.
            log_activity(site, by, STARTED_ACTION, entity_type='OrderConfirmation',
                         entity_id=record.pk, action_code='order_confirmation_started')
    return SaveResult(version, created, changed, cleared)


# ---------------------------------------------------------------------------
# OCF-B2a, OCF-B2b — Confirm: the price, M1-M3 and the customer's details reach the project
# ---------------------------------------------------------------------------

REASON_LIMIT = Version._meta.get_field('price_change_reason').max_length
CONFIRM_NOT_ALLOWED = 'Not confirmed. You can no longer confirm this form.'
CONFIRM_FROZEN = ('Not confirmed. This form has been sent to the customer, so it can no longer '
                  'be changed.')
CONFIRM_FAILED = ('Not confirmed. PMS could not save it, and nothing was changed. Try again; '
                  'if it happens again, tell Admin.')
REASON_MESSAGE = 'Say why the price changes.'


class CheckOutOfDate(OrderConfirmationRefused):
    """M11: something changed after the check page was made."""


class NotReady(OrderConfirmationRefused):
    """The draft's price, terms or amounts are not complete or cannot stand, or its address
    and PIN code contradict each other."""


class TicksMissing(OrderConfirmationRefused):
    """A4: a tick or the reason is missing. `errors` is {input name: message}."""

    def __init__(self, errors):
        super().__init__('Not confirmed. Something still needs your answer.')
        self.errors = errors


@dataclass
class ConfirmResult:
    already: bool = False    # nothing was left to confirm, and nothing was written
    failed: list = dataclass_field(default_factory=list)   # milestones whose status could not follow


def _clean_reason(raw):
    """The reason as one line of text. Kept off the activity feed: it may name the price."""
    text = ' '.join(raw.split())
    if '\x00' in text:   # Postgres refuses it, as a server error
        raise ValidationError('The reason holds a character that cannot be saved.')
    if _TWELVE_DIGITS.search(text):
        raise ValidationError(AADHAAR_MESSAGE)
    if len(text) > REASON_LIMIT:
        raise ValidationError(f'The reason can be at most {REASON_LIMIT} characters.')
    if not text:
        raise ValidationError(REASON_MESSAGE)
    return text


def _asked_and_answered(needs, ticks, reason):
    """The cleaned reason ('' when none is needed). Raises TicksMissing."""
    errors, text = {need.name: need.message for need in needs if need.name not in ticks}, ''
    if any(need.reason for need in needs):
        try:
            text = _clean_reason(reason)
        except ValidationError as exc:
            errors['reason'] = exc.messages[0]
    if errors:
        raise TicksMissing(errors)
    return text


def confirm_order_confirmation(user, project, fingerprint, ticks=(), reason=''):
    """Write the saved draft's price to Project.contract_value, its amounts to M1-M3 and the
    customer's details to Project, all or nothing (M4, D1). Everything comes from the saved
    draft, never from the browser.

    ONLY WHAT DIFFERS IS WRITTEN AND LOGGED, field by field (D8): a blank on the form leaves
    PMS's value alone (D3), and a Confirm where only the mobile changed touches no money.

    Who may: the site's own active BD (user_can_confirm_order_confirmation), asked here under
    the lock (A5). `fingerprint` is the check page's check_fingerprint(); `ticks` the names
    ticked there; `reason` why another price is replaced.

    LOCKS (M14): the site with no_key=True, the record and its version, then the milestones
    by name. A receipt being recorded holds one milestone and then needs the site for its log
    rows; the plain site lock would refuse it that and Postgres would fail one of the two.

    In the transaction: the contract value and the details, each with its field-edit log
    (M13, D9: old and new, and the reason for the price; the one feed line names the fields
    only), the amounts, the version's confirmed figures. After the commit: the milestone line and the recompute from receipts, as after
    an amounts save (milestone_amounts.finish_amounts).

    Raises an OrderConfirmationRefused, with nothing written, when it cannot be done."""
    try:
        with transaction.atomic():
            done = _confirm_locked(user, project, fingerprint, ticks, reason)
    except OrderConfirmationRefused:
        raise
    except Exception:
        # The block has rolled everything back. The database's own words are for Admin.
        logger.exception('Order Confirmation: confirm failed on project %s', project.project_id)
        raise OrderConfirmationRefused(CONFIRM_FAILED)
    if done is None:
        return ConfirmResult(already=True)
    return ConfirmResult(failed=finish_amounts(*done, keep_going=True))


def _confirm_locked(user, project, fingerprint, ticks, reason):
    """The body of the transaction. Returns finish_amounts()'s arguments, or None when
    nothing was left to confirm."""
    site = Project.objects.select_for_update(no_key=True).filter(pk=project.pk).first()
    actor = User.objects.select_related('profile').get(pk=user.pk)
    # Only the site's own active BD, on the site as it is now: a BD replaced, or a site
    # cancelled, after the check page was made is refused here (A5).
    if site is None or not user_can_confirm_order_confirmation(actor, site):
        raise NotAllowed(CONFIRM_NOT_ALLOWED)
    record = OrderConfirmation.objects.select_for_update().filter(project=site).first()
    version = (record.versions.select_for_update().order_by('-number').first()
               if record is not None else None)
    if version is None:
        raise NotReady('Not confirmed. This form has not been saved yet.')
    if version.state != Version.DRAFT:
        raise VersionFrozen(CONFIRM_FROZEN)
    now = milestones_now(site, lock=True)
    plan = money_plan(money_values(version), now)
    if plan.ready and nothing_to_confirm(site, version, now, plan):
        return None    # a second press: no write and no log line
    if not constant_time_compare(check_fingerprint(site, version, now), fingerprint):
        raise CheckOutOfDate('Not confirmed. The form or the figures in PMS changed after '
                             'this page was made. Check them again.')
    if not plan.ready:
        raise NotReady('Not confirmed. The price, terms or amounts are not complete.')
    details = detail_plan(version_values(version), site)
    if details.problem:
        raise NotReady(f'Not confirmed. {details.problem}')
    why = _asked_and_answered(confirm_needs(site, version, plan), ticks, reason)

    by, old_price = actor.profile, site.contract_value
    # [(Project field, old, new, reason)]: the price first, then the details in form order.
    edits = []
    if old_price != plan.price:
        edits.append((ProjectFieldEditLog.CONTRACT_VALUE, old_price, plan.price, why))
        version.price_change_reason = why
    edits += [(change.column, change.old, change.new, '') for change in details.changes]
    if edits:
        columns = [column for column, _old, _new, _reason in edits]
        for column, _old, new, _reason in edits:
            setattr(site, column, new)
        # Named fields only (D8), so nothing else on the site can be put back.
        site.save(update_fields=columns)
        for column, old, new, edit_reason in edits:
            ProjectFieldEditLog.objects.create(
                project=site, field_name=column,
                old_value='' if old is None else str(old).strip(),
                new_value=str(new), edited_by=by, reason=edit_reason)
        # M13, D9: the fields' names only. Everyone who can open the site reads this line.
        log_activity(site, by, f'Edited project fields: {", ".join(columns)}',
                     entity_type='Project', entity_id=site.pk,
                     action_code='project_fields_edited')
    previous = {name: now[name].stored for name in MILESTONE_NAMES}
    amounts = plan.changes()
    saved_rows = write_amounts(site, amounts)
    version.confirmed_by, version.confirmed_at = by, timezone.now()
    version.confirmed_save = version.save_count
    version.confirmed_price = plan.price
    for name, amount in plan.amounts().items():
        setattr(version, f'confirmed_{AMOUNT_COLUMNS[name]}', amount)
    version.save(update_fields=[
        'price_change_reason', 'confirmed_by', 'confirmed_at', 'confirmed_save',
        'confirmed_price', 'confirmed_m1_amount', 'confirmed_m2_amount', 'confirmed_m3_amount'])
    return site, by, previous, amounts, saved_rows
