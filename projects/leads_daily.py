"""New Leads daily report: rules + Pillow image (LEAD-1). Pure functions, no network, no Django.
Input: rows exactly as Zoho COQL returns them, from zoho_client.coql_select().

THE RULES ARE THE KIT'S (docs/leads_daily/leads_daily.py, 30 Dec 2026), copied as tested; its
own text and compact style are kept so the two files can be compared. What PMS adds:
  * clean() also removes an email address and a run of 10 or more digits (L6), because
    people type a phone number into a lead's name or a deal's next step;
  * the Source line is never cut: source_line() adds the sources that do not fit to
    "Other"; and only the label "Since 21 Dec" is written with a small first letter
    (Zuber, 30 Dec);
  * coql(), check_field(), render_png() and report_values() at the end, which the command
    calls;
  * comments.

PRIVACY (L6). Mobile is read only by split(), to find repeats, and is in no returned value.
Reason_for_Loss is read only to leave out tests and repeats. Nothing here logs or prints.
"""
import io, re, unicodedata
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
IST = timezone(timedelta(hours=5, minutes=30))
START = date(2026, 12, 21)  # the first day the report covers (Zuber, 30 Dec)
ROWS, CAP_NEW = 11, 8       # rows in the image; the most yesterday takes when earlier leads need room
# "(Converted__s = true) or (Converted__s = false)" looks redundant and is not: without it Zoho
# leaves converted leads out. Do not simplify it (L4).
COQL = ("select id, Full_Name, Lead_Source, Lead_Status, City, State, Customer_Type, Capacity_kW, Mobile, "
  "Next_Follow_up, Latest_Call_Action, Reason_for_Loss, Created_Time, Converted__s, Converted_Deal.Stage, "
  "Converted_Deal.Next_Action, Converted_Deal.Next_Step, Converted_Deal.Next_Follow_Up{extra} from Leads "
  "where (((Converted__s = true) or (Converted__s = false)) and (Created_Time between '{a}T00:00:00+05:30' "
  "and '{b}T23:59:59+05:30')) order by Created_Time desc limit {offset}, 2000")

def period(day):
    """Counts only: (first day, label). Since 21 Dec until 31 Jan 2027, then the report day's month.
    The query and the open-lead rows always go back to START, so an old open lead never drops off."""
    if day < date(2027, 2, 1): return START, 'Since 21 Dec'
    return day.replace(day=1), day.strftime('%b %Y')

def _dt(v): return datetime.fromisoformat(v).astimezone(IST) if v else None
def _kw(v):
    m = re.search(r'\d+(?:\.\d+)?', str(v or '')); f = float(m.group()) if m else 0
    return f or None
def _when(d, now):
    t = (d.strftime('%I:%M').lstrip('0') if d.minute else str(int(d.strftime('%I')))) + d.strftime(' %p')
    return ('today' if d.date() == now.date() else f'{d.day} {d:%b}') + ', ' + t
# L6: never in the image, wherever it was typed. Ten digits or more, spaces and dashes allowed
# between them, is a phone number; a size, a date or a pin code is shorter.
_EMAIL = re.compile(r'\S+@\S+')
_PHONE = re.compile(r'\+?\d(?:[\s().-]*\d){9,}')
# Small-capital letters people use to style a name; NFKC does not turn them into letters.
_SC = dict(zip('ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ', 'ABCDEFGHIJKLMNOPRSTUVWYZ'))
def clean(s, cap=40):
    """Printable Latin text only: styled letters mapped, emoji and other scripts dropped."""
    s = unicodedata.normalize('NFKC', ''.join(_SC.get(c, c) for c in str(s or '')))
    s = ''.join(c for c in s if c.isascii() and c.isprintable() or 0xC0 <= ord(c) < 0x250)
    s = _PHONE.sub(' ', _EMAIL.sub(' ', s))
    s = re.sub(r'\s+', ' ', s).strip(' ?-_.,/')
    if re.fullmatch(r'(?:\w )+\w', s): s = s.replace(' ', '')
    return (s if len(s) <= cap else s[:cap - 1].rstrip() + '…')
def name(r):
    """The lead's name; one with no Latin letters left (Hindi, emoji, a number) is "Name in CRM"."""
    n = clean(re.sub(r'\(.*?\)', '', r.get('Full_Name') or ''))
    if not re.search(r'[A-Za-z]{2}', n): return 'Name in CRM'
    return n.title() if n.islower() or n.isupper() else n
def source(v):
    u = (v or '').upper()
    for k, out in (('GOOGLE', 'Google'), ('META ADS', 'Meta'), ('SMM - META', 'Meta'), ('FACEBOOK', 'Meta'),
                   ('WHATSAPP', 'WhatsApp'), ('WEBSITE', 'Website'), ('SOLARPR', 'Partner'),
                   ('EVENT', 'Event'), ('COLD CALL', 'Cold call')):
        if k in u: return out
    return 'Other' if v else 'Not set'
def group(r):
    """junk / lost / deal / open (Follow-up). A converted lead is judged by its deal, not its own status."""
    if r.get('Converted__s'):
        return 'lost' if str(r.get('Converted_Deal.Stage') or '').startswith('Closed Lost') else 'deal'
    s = r.get('Lead_Status')
    return 'junk' if s == 'Junk Lead' else 'lost' if s in ('Lost Lead', 'Not Qualified') else 'open'
def split(rows):
    """(counted, tests, repeats). Repeat = marked duplicate, or same mobile as an earlier counted lead."""
    keep, tests, reps, seen = [], [], [], set()
    for r in sorted(rows, key=lambda r: r['Created_Time']):
        mob = re.sub(r'\D', '', r.get('Mobile') or '')[-10:]
        if r.get('Reason_for_Loss') == 'Testing Lead' or (r.get('Full_Name') or '').strip().lower() in ('test', 'test lead'): tests.append(r)
        elif r.get('Reason_for_Loss') == 'Duplicate Lead' or (mob and mob in seen): reps.append(r)
        else: keep.append(r); mob and seen.add(mob)
    return keep, tests, reps
CALL = {'Missed': 'Last call missed', 'Contacted': 'Call answered', 'Contact in Future': 'Contact later',
        'Client will call later': 'Will call back', 'Interested': 'Interested', 'Call Back': 'Asked to call back'}
def line(r, now, action_field=''):
    """One table row: dict(name, sub, src, st, st2, act, act2, red, kw)."""
    kw, ct = _kw(r.get('Capacity_kW')), (r.get('Customer_Type') or '')
    big = 'C&I' in ct or 'Commercial' in ct or 'RESCO' in ct
    city = clean(r.get('City'), 18); city = city if len(city) > 2 and city != 'Other' else clean(r.get('State'), 18)
    sub = ' · '.join(x for x in (f'{kw:g} kW' if kw else 'No kW', 'C&I' if big else '', city.title() if city.islower() else city) if x)
    o = dict(name=name(r), sub=sub, src=source(r.get('Lead_Source')), red=False, kw=kw, big=big or (kw or 0) >= 10)
    deal = group(r) == 'deal'
    if deal:
        stage = r.get('Converted_Deal.Stage') or ''
        o.update(st='Deal', st2={'Negotiation/Review': 'Negotiation', 'Proposal/Price Quote': 'Quote sent'}.get(stage, stage))
        due, todo = _dt(r.get('Converted_Deal.Next_Follow_Up')), r.get('Converted_Deal.Next_Action') or r.get('Converted_Deal.Next_Step')
    else:
        s = r.get('Lead_Status') or 'Not set'
        o.update(st='Not reached' if s.startswith('Missed') else {'Not Contacted': 'Not called', 'Contact in Future': 'Later', 'Pre-Qualified': 'Qualified'}.get(s, s), st2=CALL.get(r.get('Latest_Call_Action'), ''))
        due, todo = _dt(r.get('Next_Follow_up')), r.get(action_field) if action_field else None
    todo = clean(todo, 24).capitalize()
    if not due or due < _dt(r['Created_Time']): o.update(act='No follow-up date', act2=todo, red=True, bad='nodate')
    elif due < now: o.update(act='Overdue', act2='Was due ' + (_when(due, now) if due.date() == now.date() else f'{due.day} {due:%b}'), red=True, bad='overdue')
    else: o.update(act=('Due ' if deal else 'Call ') + _when(due, now), act2=todo, bad='')
    o['due'] = due
    return o
def _rank(o):  # red first; then C&I or 10 kW+; then size missing; then the rest by size, earliest due first
    tier = 0 if o['big'] else 1 if o['kw'] is None else 2
    return (not o['red'], tier, -(o['kw'] or 0), o['due'] or datetime.max.replace(tzinfo=IST), o['name'])
def _more(rest):
    if not rest: return ''
    c = lambda b: sum(o['bad'] == b for o in rest)
    bits = [f'{c("overdue")} overdue'] * bool(c('overdue')) + [f'{c("nodate")} without a date'] * bool(c('nodate')) + [f'{c("")} with a follow-up date'] * bool(c(''))
    return f'+{len(rest)} more:', ' · '.join(bits)
def build(rows, day, now, action_field=''):
    first, label = period(day)
    keep, tests, reps = split([r for r in rows if START <= _dt(r['Created_Time']).date() <= day])
    inp = lambda rs: [r for r in rs if _dt(r['Created_Time']).date() >= first]
    per = inp(keep)
    y = [r for r in keep if _dt(r['Created_Time']).date() == day]
    def cnt(rs): g = [group(r) for r in rs]; return [len(g)] + [g.count(k) for k in ('open', 'deal', 'lost', 'junk')]
    # Rows are the leads still to be worked: a won deal is counted under Deals but needs no row.
    live = lambda r: group(r) == 'open' or group(r) == 'deal' and r.get('Converted_Deal.Stage') != 'Closed Won'
    new = sorted((line(r, now, action_field) for r in y if live(r)), key=_rank)
    old = sorted((line(r, now, action_field) for r in keep if live(r) and r not in y), key=_rank)
    a = new[:max(CAP_NEW, ROWS - len(old))]; b = old[:ROWS - len(a)]
    src = {}
    for r in per: src[source(r.get('Lead_Source'))] = src.get(source(r.get('Lead_Source')), 0) + 1
    return dict(day=day, now=now, label=label, y=cnt(y), p=cnt(per), src=sorted(src.items(), key=lambda k: (-k[1], k[0])),
        new=a, old=b, n_new=len(new), n_old=len(old), more_new=_more(new[len(a):]), more_old=_more(old[len(b):]),
        attention=sum(o['red'] for o in new + old), tests=len(inp(tests)), reps=len(inp(reps)))
def whatsapp_params(d, image_url):
    return [image_url, f"{d['day'].day} {d['day']:%b %Y}", str(d['y'][0]), str(d['attention'])]

def source_line(d, fits):
    """The Source line, whole. When the full list does not fit, the largest sources that do,
    and all the rest added into "Other" (last), so the counts still add up to the total.
    `fits(text)` says whether a text fits the width."""
    text = lambda src: ('Source, ' + ('since 21 Dec' if d['label'] == 'Since 21 Dec' else d['label'])
                        + ': ' + ' · '.join(f'{k} {v}' for k, v in src))
    if fits(text(d['src'])): return text(d['src'])
    named = [(k, v) for k, v in d['src'] if k != 'Other']; total = sum(v for _, v in d['src'])
    for n in range(len(named) - 1, -1, -1):
        out = text(named[:n] + [('Other', total - sum(v for _, v in named[:n]))])
        if fits(out): break
    return out

# ---------- image ----------
W, M = 1080, 36
INK, GREY, GREEN, RED, LINE, RULE = '#1f2933', '#5b6770', '#1a7a4a', '#b03a2e', '#e3e8e6', '#9fb0a8'
def render(d, fonts):
    """fonts: dict(r=path, s=path, b=path). Returns a PIL image, 1080 px wide, at most 1920 px high."""
    from PIL import Image, ImageDraw, ImageFont
    cache = {}
    def F(k, s): return cache.setdefault((k, s), ImageFont.truetype(fonts[k], s))
    im = Image.new('RGB', (W, 2600), '#ffffff'); g = ImageDraw.Draw(im)
    def T(x, y, s, k='r', z=30, c=INK, w=None, a='l'):
        f = F(k, z)
        if w:
            t = s
            while t and g.textlength(s, font=f) > w: t = t[:-1]; s = t.rstrip() + '…'
        g.text((x, y), s, font=f, fill=c, anchor=a + 's')
    g.rectangle((0, 0, W, 138), fill=GREEN)
    T(M, 66, f"New Leads · {d['day']:%a} {d['day'].day} {d['day']:%b %Y}", 'b', 46, '#ffffff')
    n = d['now']; T(M, 108, f"Horizon Renewable Power · CRM status at {n.day} {n:%b}, {n.strftime('%I:%M %p').lstrip('0')}", 'r', 27, '#d8efe2')
    xs = [372, 522, 671, 820, 969]
    for x, h in zip(xs, ('New', 'Follow-up', 'Deals', 'Lost', 'Junk')): T(x, 190, h, 's', 26, GREY, a='m')
    g.line((M, 207, W - M, 207), fill=RULE, width=2); y = 207
    for lab, v in (('Yesterday', d['y']), (d['label'], d['p'])):
        T(M, y + 41, lab, 's', 28)
        for x, q in zip(xs, v): T(x, y + 46, str(q), 'b', 40, a='m')
        y += 66; g.line((M, y, W - M, y), fill=LINE, width=2)
    T(M, y + 36, source_line(d, lambda s: g.textlength(s, font=F('r', 27)) <= W - 2 * M), 'r', 27, GREY)
    y += 58; cols = ((M, 330), (379, 150), (540, 200), (752, 292))
    def table(title, rows, more, empty, y):
        T(M, y + 42, title, 'b', 34); y += 56
        if not rows: T(M, y + 36, empty, 'r', 28, GREY); return y + 56
        for (x, _), h in zip(cols, ('Lead', 'Source', 'Status', 'Next action')): T(x, y + 28, h, 's', 26, GREY)
        y += 44; g.line((M, y, W - M, y), fill=RULE, width=2)
        for o in rows:
            (a, wa), (b, wb), (c, wc), (e, we) = cols
            T(a, y + 38, o['name'], 'b', 30, w=wa); T(a, y + 72, o['sub'], 'r', 26, GREY, wa)
            T(b, y + 38, o['src'], w=wb); T(c, y + 38, o['st'], w=wc); T(c, y + 72, o['st2'], 'r', 26, GREY, wc)
            T(e, y + 38, o['act'], 's' if o['red'] else 'r', 30, RED if o['red'] else INK, we); T(e, y + 72, o['act2'], 'r', 26, GREY, we)
            y += 90; g.line((M, y, W - M, y), fill=LINE, width=2)
        if more:
            g.rounded_rectangle((M, y + 10, W - M, y + 64), 8, fill='#f1f5f3')
            T(M + 16, y + 47, more[0], 'b', 28); T(M + 16 + g.textlength(more[0] + ' ', font=F('b', 28)), y + 47, more[1], 'r', 28); y += 64
        return y + 8
    closed = d['y'][0] - d['n_new']
    y = table(f"Yesterday: {d['n_new']} open", d['new'], d['more_new'], 'No new leads yesterday.' if not d['y'][0] else f'All {closed} are already closed.', y)
    y = table(f"Earlier leads: {d['n_old']} open", d['old'], d['more_old'], 'No earlier leads open.', y)
    p = [f"{n} {w}{'s' if n > 1 else ''}" for n, w in ((d['tests'], 'test lead'), (d['reps'], 'repeat entry')) if n]
    foot = 'Source: Zoho CRM.' + (' Not counted: ' + ', '.join(p).replace('entrys', 'entries') + '.' if p else '')
    T(M, y + 34, foot, 'r', 25, GREY); y += 54
    # A taller image would be scaled down on a phone until it cannot be read: fail instead.
    if y > 1920: raise ValueError(f'image {y}px, limit 1920')
    return im.crop((0, 0, W, y))


# ---------- added by PMS ----------
FONT_DIR = Path(__file__).resolve().parent / 'fonts' / 'inter'
FONTS = dict(r=str(FONT_DIR / 'Inter-Regular.ttf'), s=str(FONT_DIR / 'Inter-SemiBold.ttf'),
             b=str(FONT_DIR / 'Inter-Bold.ttf'))


def check_field(value):
    """ZOHO_LEAD_NEXT_ACTION_FIELD, trimmed ('' = not used). Refused unless it is only
    letters, digits and underscore (L5): it is written into the query, so anything else
    could change what the query asks for."""
    value = (value or '').strip()
    if value and not re.fullmatch(r'[A-Za-z0-9_]+', value):
        raise ValueError('ZOHO_LEAD_NEXT_ACTION_FIELD may hold only letters, digits and underscore')
    return value


def coql(day, action_field=''):
    """The query for `day`, from START to the end of `day`. {offset} stays in it for
    zoho_client.coql_select(), which fills it for each page."""
    extra = f', {check_field(action_field)}' if check_field(action_field) else ''
    return COQL.format(extra=extra, a=START, b=day, offset='{offset}')


def render_png(d):
    """The report as PNG bytes, in the repository's Inter fonts."""
    out = io.BytesIO()
    render(d, FONTS).save(out, format='PNG', optimize=True)
    return out.getvalue()


def report_values(d):
    """The event's variables, in the WhatsApp text's order. Taken from the kit's
    whatsapp_params() so the message and the image cannot disagree; its first value, the
    image link, is supplied by the command for each send."""
    return dict(zip(('report_day', 'new_leads', 'attention'), whatsapp_params(d, '')[1:]))
