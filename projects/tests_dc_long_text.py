"""
BOS-B0b: text longer than its column is refused with a message on the New Delivery
Challan and Edit DC forms, never cut.

WHAT IS PINNED HERE, for description (255), unit (20), DC number (100), PO number (100):
  * at the limit the value is saved whole; one over is refused with the limit and the
    count typed, nothing is written, and the text is still in its box;
  * neither page carries a maxlength, rows added by the script included: the browser cuts
    a longer paste to it with no message, so the server's message would never be seen;
  * a message names an existing line by its SAVED description, so a refused long
    description is counted in the message, not printed back.

Run with:
    python manage.py test projects.tests_dc_long_text --settings=solarpms.test_settings
"""
import html

from django.contrib.messages import get_messages

from .models import DCLineItem, DeliveryChallan, DeliveryChallanRevision
from .tests_dc_create_lines import CreateLinesBase, FormReader, line
from .tests_dc_edit import DcEditBase


def _text(length):
    """`length` characters whose last one differs, so a value cut by one is noticed."""
    return 'x' * (length - 1) + 'Z'


def _form_and_script(page, form_id):
    """The challan form and its script. base.html is left out: its "task is blocked" box,
    on every page, has a maxlength of its own."""
    content = page.content.decode()
    return content[content.index(f'id="{form_id}"'):content.index("getElementById('" + form_id)]


class CreateFormTests(CreateLinesBase):

    # (posted name, limit, how the message names the box)
    BOXES = (
        ('dc_number', 100, 'DC Number'),
        ('po_number', 100, 'PO Number'),
        ('line_item_description_1', 255, 'Line 2: description'),
        ('line_item_unit_1', 20, 'Line 2: unit'),
    )

    def test_one_over_the_limit_is_refused_and_kept(self):
        for name, limit, label in self.BOXES:
            with self.subTest(box=name):
                typed = _text(limit + 1)
                page = self.assert_refused(
                    self.post(line(0), line(1), **{name: typed}),
                    f'{label}: at most {limit} characters ({limit + 1} typed).')
                self.assertEqual(page.fields[name], typed)

    def test_at_the_limit_every_box_is_saved_whole(self):
        values = {name: _text(limit) for name, limit, _label in self.BOXES}
        self.assertEqual(self.post(line(0), line(1), **values).status_code, 302)
        challan = DeliveryChallan.objects.get()
        second = challan.line_items.order_by('pk').last()
        self.assertEqual(
            [challan.dc_number, challan.po_number, second.item_description, second.unit],
            list(values.values()))

    def test_the_page_has_no_maxlength(self):
        # follow: a GET without a ?key= is redirected to one (DC-K).
        form = _form_and_script(self.client.get(self.url, follow=True), 'dcForm')
        for name in ('dc_number"', 'po_number"', 'line_item_description_0"',
                     'line_item_unit_0"', "line_item_description_' + i",
                     "line_item_unit_' + i"):
            self.assertIn(f'name="{name}', form)
        self.assertNotIn('maxlength', form)


class EditFormTests(DcEditBase):

    NEW_LINE = {'new_line_category_0': 'BOS', 'new_line_description_0': 'Cable',
                'new_line_qty_0': '1', 'new_line_unit_0': 'Nos'}

    def boxes(self):
        """(posted name, limit, how the message names the box, the row's other fields):
        the header, a line without a receipt, a received line and a line added here."""
        return (
            ('dc_number', 100, 'DC Number', {}),
            ('po_number', 100, 'PO Number', {}),
            (f'line_{self.expected.pk}_description', 255,
             'Line "5 kW string inverter": description', {}),
            (f'line_{self.expected.pk}_unit', 20, 'Line "5 kW string inverter": unit', {}),
            (f'line_{self.received.pk}_description', 255,
             'Line "Mono 540 Wp": description', {}),
            (f'line_{self.received.pk}_unit', 20, 'Line "Mono 540 Wp": unit', {}),
            ('new_line_description_0', 255, 'New line 1: description', self.NEW_LINE),
            ('new_line_unit_0', 20, 'New line 1: unit', self.NEW_LINE),
        )

    def test_one_over_the_limit_is_refused_and_kept(self):
        before = self.snapshot_db()
        for name, limit, label, row in self.boxes():
            with self.subTest(box=name):
                typed = _text(limit + 1)
                response = self.post(self.form(**{**row, name: typed}))
                self.assertRedirects(response, self.url(), fetch_redirect_response=False)
                page = self.client.get(self.url())
                # The exact message, so the typed text is not in it.
                self.assertEqual(
                    [str(m) for m in get_messages(page.wsgi_request)],
                    [f'{label}: at most {limit} characters ({limit + 1} typed).'])
                self.assertEqual(FormReader(page.content.decode()).fields[name], typed)
                self.assertEqual(self.snapshot_db(), before)
                self.assertFalse(DeliveryChallanRevision.objects.exists())

    def test_a_long_description_is_on_the_page_once_in_its_own_box(self):
        name, typed = f'line_{self.expected.pk}_description', _text(256)
        self.post(self.form(**{name: typed}))
        page = html.unescape(self.client.get(self.url()).content.decode())
        self.assertEqual(page.count(typed), 1)

    def test_at_the_limit_every_box_is_saved_whole(self):
        values = {name: _text(limit) for name, limit, _label, _row in self.boxes()}
        response = self.post(self.form(**{**self.NEW_LINE, **values}))
        self.assertRedirects(response, self.detail_url(), fetch_redirect_response=False)
        self.dc.refresh_from_db()
        self.assertEqual((self.dc.dc_number, self.dc.po_number), (_text(100), _text(100)))
        self.assertEqual(
            list(DCLineItem.objects.filter(challan=self.dc)
                 .values_list('item_description', 'unit')),
            [(_text(255), _text(20))] * 3)

    def test_the_page_has_no_maxlength(self):
        # A refused new line, so the page shows all three kinds of row and the script's.
        self.post(self.form(**{**self.NEW_LINE, 'new_line_unit_0': _text(21)}))
        form = _form_and_script(self.client.get(self.url()), 'dcEditForm')
        for name in ('dc_number"', 'po_number"', f'line_{self.expected.pk}_unit"',
                     f'line_{self.received.pk}_unit"', 'new_line_unit_0"',
                     "new_line_description_' + i", "new_line_unit_' + i"):
            self.assertIn(f'name="{name}', form)
        self.assertNotIn('maxlength', form)
