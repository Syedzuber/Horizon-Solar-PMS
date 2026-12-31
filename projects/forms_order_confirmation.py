"""
OCF-B1 — the Order Confirmation form as the page draws it.

NOT A django.forms.Form, ON PURPOSE. The fields, their order and their rules live once, in
order_confirmation.py, and the writer applies them; a Form class would be a second list of
the same fields. This class only carries the posted text back to the page, exactly as it
was typed, with the message beside each box, and turns values into rows for the template.

Who may submit it is the view's question, and the writer's again under the lock.

THE MONEY SECTION (OCF-B2a) is its own class, MoneySection, never part of groups(): the
view makes one only for a person who may see money, so the PM side's page is built without
any of it (M2, A6).
"""
from .money_format import format_rupees
from .order_confirmation import (
    AMOUNT_COLUMNS, FIELDS, GROUPS, MONEY_FIELDS, OTHER_TERMS, QUICK_TERMS, TERM_COLUMNS,
    applies, changed_elsewhere, changed_since_confirmed, clean_money, clean_values,
    detail_in_pms, differing_fields, display, input_text, milestones_now, money_plan, money_values,
    terms_choice, terms_text,
)

#: The phone keyboard each kind of box asks for (HTML inputmode).
KEYBOARDS = {'decimal': 'decimal', 'whole': 'numeric', 'pin': 'numeric', 'mobile': 'tel',
             'email': 'email'}
#: HTML input types. Numbers stay type="text": type="number" hides "3.2 kW" from the server
#: and sends an empty box, which would save as "missing" instead of being refused.
INPUT_TYPES = {'mobile': 'tel', 'email': 'email', 'date': 'date'}


class OrderConfirmationForm:
    """The form with its boxes filled, in one of three states:

      * opened: OrderConfirmationForm(values=…, notes=…) — the draft, or the prefill with
        its "PMS has: …" lines;
      * refused for wrong values: OrderConfirmationForm(request.POST, notes=…) — the posted
        text, a message beside each wrong box;
      * refused for an out-of-date page: the same with saved=<the version saved now> — no
        messages yet, and "Saved now: …" beside each field that differs (Q8). The messages
        come with the next save, so the two are never mixed on one page.

    `errors` adds a message to an opened form ("Check and confirm" found a problem).
    """

    def __init__(self, data=None, *, values=None, notes=None, saved=None, money=None,
                 errors=None):
        self.data = data
        self.money = money    # the page's MoneySection, for the lists of links at the top
        self.notes = notes or {}
        self.saved = saved
        self.errors = dict(errors or {})
        self.differing = []
        self.values = values or {}
        if data is not None:
            cleaned = clean_values(self.raw())
            self.values = cleaned.values
            if saved is None:
                self.errors = cleaned.errors
            else:
                self.differing = differing_fields(cleaned, saved)
                self.differing += money.differing if money is not None else []

    def raw(self):
        """{field: posted text}, the whole form, for the writer."""
        return {field.name: self.data.get(field.name, '') for field in FIELDS}

    def text(self, name):
        """What the box holds: the posted text exactly as typed, else the value."""
        if self.data is not None:
            return self.data.get(name, '')
        return input_text(name, self.values.get(name))

    def groups(self, remarks=None):
        """[(title, [row, …]), …] for the template, every field included: one that does not
        apply is drawn hidden, so the page can show it when the answer above it changes.
        `remarks` is {field name: [line, …]}, printed under the box."""
        differing = {field.name for field in self.differing}
        return [(title, [{**self._row(field, field.name in differing),
                          'remarks': (remarks or {}).get(field.name, [])}
                         for field in fields])
                for title, fields in GROUPS]

    def wrong_fields(self):
        """The fields with a message, in page order, for the jump links."""
        return [field for field in FIELDS if field.name in self.errors] + (
            self.money.wrong_fields() if self.money is not None else [])

    def _row(self, field, differs):
        text = self.text(field.name)
        if field.name == 'sanctioned_load_unit' and not text:
            text = 'kW'   # the default unit; stored only together with a load
        when_field, when_value = field.when or ('', '')
        return {
            'name': field.name, 'label': field.label, 'kind': field.kind, 'hint': field.hint,
            'text': text, 'choices': field.choices,
            'max_length': field.max_length if field.kind in ('text', 'textarea') else None,
            'input_type': INPUT_TYPES.get(field.kind, 'text'),
            'keyboard': KEYBOARDS.get(field.kind, ''),
            'error': self.errors.get(field.name, ''),
            'note': '' if text else self.notes.get(field.name, ''),
            'saved_now': ((display(field.name, getattr(self.saved, field.name)) or 'blank')
                          if differs else ''),
            'applies': applies(field, self.values),
            'when_field': when_field, 'when_value': when_value,
        }


def read_only_groups(values, remarks=None):
    """The page for a reader: [(title, [(field, words, remarks), …]), …]. Fields that do not
    apply are left out, and so is the load unit while there is no load; an unfilled one has
    '' for its words. `remarks` as in OrderConfirmationForm.groups()."""
    return [(title, [(field, display(field.name, values.get(field.name)),
                      (remarks or {}).get(field.name, []))
                     for field in fields if applies(field, values)
                     and (field.name != 'sanctioned_load_unit' or values.get(field.name))])
            for title, fields in GROUPS]


def posted_money(data):
    """The posted money section as {input name: text}, or None when the page had none. Only
    names that were posted are in it: see order_confirmation.clean_money()."""
    if 'money' not in data:
        return None
    names = ('project_cost', 'terms', *TERM_COLUMNS, *AMOUNT_COLUMNS.values())
    return {name: data[name] for name in names if name in data}


class MoneySection:
    """The price, terms and M1-M3 as the page draws them, for a person who may see them.

      * MoneySection(project, version) - as saved; also the reader's page;
      * data=request.POST - the posted text back in its boxes, with a message beside each
        wrong one;
      * data=…, saved=<the version saved now> - after an out-of-date page: "Saved now: …"
        beside each figure that differs, and no messages, as OrderConfirmationForm does;
      * asked=True - after "Check and confirm": what is still missing is said beside it.

    The amounts shown are always the server's (M6). Two queries: the milestones and their
    receipts.
    """

    def __init__(self, project, version, *, data=None, saved=None, asked=False):
        self.posted = posted_money(data) if data is not None else None
        cleaned = clean_money(self.posted)
        self.values = {**money_values(version), **cleaned.values}
        self.now = milestones_now(project)
        self.plan = money_plan(self.values, self.now)
        self.errors = dict(cleaned.errors) if saved is None else {}
        if asked:
            self.errors = {**self.plan.missing, **self.errors}
        self.differing = self._differing(cleaned, saved) if saved is not None else []
        self.version = version
        self.changed_since = version is not None and changed_since_confirmed(version)
        self.elsewhere = [(label, format_rupees(confirmed), format_rupees(current))
                          for label, confirmed, current
                          in changed_elsewhere(project, version, self.now)]

    def _differing(self, cleaned, saved):
        """The MONEY_FIELDS whose typed value is not the saved one. A wrong value differs."""
        out = []
        for field in MONEY_FIELDS:
            columns = TERM_COLUMNS if field.name == 'terms' else (field.name,)
            if field.name in cleaned.errors or any(
                    column in cleaned.values and cleaned.values[column] != getattr(saved, column)
                    for column in columns):
                out.append(field)
        self._saved_values = money_values(saved)
        return out

    def wrong_fields(self):
        return [field for field in MONEY_FIELDS if field.name in self.errors]

    def _text(self, name):
        """What the box holds: the posted text exactly as typed, else the value."""
        if self.posted is not None and name in self.posted:
            return self.posted[name]
        return input_text(name, self.values.get(name))

    def _saved_now(self, name):
        if name not in {field.name for field in self.differing}:
            return ''
        if name == 'terms':
            return terms_text(self._saved_values) or 'blank'
        return format_rupees(self._saved_values[name])

    # -- the form's boxes --

    def price(self):
        return {'text': self._text('project_cost'), 'error': self.errors.get('project_cost', ''),
                'saved_now': self._saved_now('project_cost')}

    def terms(self):
        chosen = (self.posted.get('terms', '') if self.posted is not None
                  else terms_choice(self.values))
        choices = [(key, key) for key, _quick in QUICK_TERMS] + [(OTHER_TERMS, 'Other')]
        # A quick choice's figures are not repeated in the boxes under "Other".
        boxes = [{'name': column, 'label': f'M{number} %',
                  'text': self._text(column) if chosen == OTHER_TERMS else ''}
                 for number, column in enumerate(TERM_COLUMNS, start=1)]
        return {'choices': choices, 'chosen': chosen, 'other': OTHER_TERMS, 'boxes': boxes,
                'error': self.errors.get('terms', ''), 'saved_now': self._saved_now('terms')}

    def rows(self):
        """One row per milestone. `box` says whether an amount can be typed: not on a
        locked milestone with an agreed amount, nor on the balance."""
        out = []
        for line in self.plan.lines:
            column = AMOUNT_COLUMNS[line.name]
            out.append({
                'name': line.name, 'column': column, 'kind': line.kind,
                'state': line.now.state, 'own': line.own,
                'box': line.kind in ('open', 'typed'),
                'text': self._text(column) if line.kind in ('open', 'typed') else '',
                'amount': '' if line.amount is None else format_rupees(line.amount),
                'received': line.now.received_text if line.now.locked else '',
                'error': self.errors.get(column, ''), 'saved_now': self._saved_now(column),
            })
        return out

    # -- the reader's words --

    def price_words(self):
        price = self.values['project_cost']
        return '' if price is None else format_rupees(price)

    def terms_words(self):
        return terms_text(self.values)


def check_rows(project, plan):
    """The check page's table (M11): [(label, PMS now, after confirming, note), …]."""
    def text(value):
        return 'blank' if value is None else format_rupees(value)

    rows = [('Contract price', text(project.contract_value), text(plan.price), '')]
    for line in plan.lines:
        note = ''
        if line.kind == 'kept':
            note = f'{line.now.state}, cannot be changed'
        elif line.kind == 'typed':
            note = f'{line.now.state}. {line.now.received_text}'
        rows.append((line.name, text(line.now.stored), text(line.amount), note))
    return rows


def detail_rows(details, needs):
    """The check page's second part (D4): one row per detail that would change, with its tick
    where one is needed. `needs` are the page's needs as drawn (views)."""
    ticks = {need['detail']: need for need in needs if need['detail']}
    return [{'name': change.name, 'label': change.label,
             'now': detail_in_pms(change.name, change.old),
             'after': detail_in_pms(change.name, change.new), 'need': ticks.get(change.name)}
            for change in details.changes]
