"""
OCF-B1 — the Order Confirmation form as the page draws it.

NOT A django.forms.Form, ON PURPOSE. The fields, their order and their rules live once, in
order_confirmation.py, and the writer applies them; a Form class would be a second list of
the same fields. This class only carries the posted text back to the page, exactly as it
was typed, with the message beside each box, and turns values into rows for the template.

Who may submit it is the view's question, and the writer's again under the lock.
"""
from .order_confirmation import (
    FIELDS, GROUPS, applies, clean_values, differing_fields, display, input_text,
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
    """

    def __init__(self, data=None, *, values=None, notes=None, saved=None):
        self.data = data
        self.notes = notes or {}
        self.saved = saved
        self.errors = {}
        self.differing = []
        self.values = values or {}
        if data is not None:
            cleaned = clean_values(self.raw())
            self.values = cleaned.values
            if saved is None:
                self.errors = cleaned.errors
            else:
                self.differing = differing_fields(cleaned, saved)

    def raw(self):
        """{field: posted text}, the whole form, for the writer."""
        return {field.name: self.data.get(field.name, '') for field in FIELDS}

    def text(self, name):
        """What the box holds: the posted text exactly as typed, else the value."""
        if self.data is not None:
            return self.data.get(name, '')
        return input_text(name, self.values.get(name))

    def groups(self):
        """[(title, [row, …]), …] for the template, every field included: one that does not
        apply is drawn hidden, so the page can show it when the answer above it changes."""
        differing = {field.name for field in self.differing}
        return [(title, [self._row(field, field.name in differing) for field in fields])
                for title, fields in GROUPS]

    def wrong_fields(self):
        """The fields with a message, in page order, for the jump links."""
        return [field for field in FIELDS if field.name in self.errors]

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


def read_only_groups(values):
    """The page for a reader: [(title, [(field, words), …]), …]. Fields that do not apply
    are left out, and so is the load unit while there is no load; an unfilled one has ''
    for its words."""
    return [(title, [(field, display(field.name, values.get(field.name)))
                     for field in fields if applies(field, values)
                     and (field.name != 'sanctioned_load_unit' or values.get(field.name))])
            for title, fields in GROUPS]
