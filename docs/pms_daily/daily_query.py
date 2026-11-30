import json
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict, Counter
from projects.models import ActivityLog, Project, Task, ContractorAttendance, UserProfile
from projects.site_dashboard import human_activity_q
IST = ZoneInfo('Asia/Kolkata'); D = datetime.now(IST).date() - timedelta(days=1)
s = datetime.combine(D, time.min, tzinfo=IST); e = s + timedelta(days=1)
nm = lambda p: (p.user.get_full_name() or p.user.username) if p else 'System'
lab = lambda p: p.site_code or str(p.project_id)
live = list(Project.objects.filter(is_deleted=False, is_test=False).exclude(status='Cancelled').select_related('program'))
tender = {p.pk: (p.program.name if p.program_id else p.project_type) for p in live}
draft = {p.pk for p in live if p.status == 'Draft'}
P = {p.pk: p for p in live}
allrows = list(ActivityLog.objects.filter(timestamp__gte=s, timestamp__lt=e).select_related('actor__user'))
act_ids = set(ActivityLog.objects.filter(timestamp__gte=s, timestamp__lt=e).filter(human_activity_q()).exclude(action_code__in=['user_login', 'user_logout']).values_list('pk', flat=True))
acts = [r for r in allrows if r.pk in act_ids]
seen = defaultdict(int)
for r in allrows:
    if r.actor_id and r.pk not in act_ids: seen[r.actor_id] += 1
def summ(rows):
    k = Counter(r.action_code or r.entity_type or 'other' for r in rows)
    st = sorted({lab(P[r.project_id]) for r in rows if r.project_id in P})
    return {'actions': len(rows), 'kinds': k.most_common(4), 'sites': st, 'last': max(r.timestamp for r in rows).astimezone(IST).strftime('%H:%M') if rows else None}
out = {'date': str(D), 'teams': {}, 'attendance': {}, 'roles': {}}
for t in ['IPGCL Green', 'MPUVNL']:
    sites = [pk for pk in P if tender[pk] == t]
    exe = [pk for pk in sites if pk not in draft]
    mem = set(Task.objects.filter(phase__project_id__in=sites, assigned_to__isnull=False).values_list('assigned_to_id', flat=True))
    mem |= {P[pk].assigned_pm_id for pk in sites if getattr(P[pk], 'assigned_pm_id', None)}
    trows = [r for r in acts if r.project_id in sites]
    mem |= {r.actor_id for r in trows if r.actor_id}
    people = []
    for prof in UserProfile.objects.filter(pk__in=mem, is_active=True, user__is_active=True).select_related('user'):
        mine = [r for r in trows if r.actor_id == prof.pk]
        allmine = [r for r in acts if r.actor_id == prof.pk]
        people.append({'name': nm(prof), 'role': prof.role, 'used_pms': bool(allmine) or seen[prof.pk] > 0, 'here': summ(mine), 'elsewhere': len(allmine) - len(mine)})
    att = ContractorAttendance.objects.filter(date=D, is_voided=False, project_id__in=exe).select_related('contractor')
    out['teams'][t] = {'sites_exec': len(exe), 'sites_draft': len(sites) - len(exe), 'sites_updated': len({r.project_id for r in trows if r.project_id in exe}), 'people': people,
        'dc_created': sum(1 for r in trows if r.action_code == 'dc_created'), 'grn_confirmed': sum(1 for r in trows if r.action_code == 'grn_confirmed')}
    out['attendance'][t] = {'exec_sites': len(exe), 'entries': [{'site': lab(P[a.project_id]), 'contractor': (a.contractor.name if a.contractor_id else a.unlisted_contractor_name), 'trade': a.trade, 'heads': a.headcount, 'in': str(a.time_in)[:5], 'out': str(a.time_out)[:5] if a.time_out else None} for a in att]}
for role in ['SCM', 'Design']:
    lst = []
    for prof in UserProfile.objects.filter(role=role, is_active=True, user__is_active=True).select_related('user'):
        mine = [r for r in acts if r.actor_id == prof.pk]
        bt = Counter(tender.get(r.project_id, 'no site') for r in mine)
        lst.append({'name': nm(prof), 'used_pms': bool(mine) or seen[prof.pk] > 0, 'by_tender': bt.most_common(), **summ(mine)})
    out['roles'][role] = lst
MAIN = out

import json
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict
from django.apps import apps
from projects.models import ActivityLog, Project, Task, UserProfile
from projects.site_dashboard import human_activity_q
s = datetime.combine(D, time.min, tzinfo=IST); e = s + timedelta(days=1)
UP = UserProfile; U = UserProfile.user.field.related_model
live = list(Project.objects.filter(is_deleted=False, is_test=False).exclude(status='Cancelled').select_related('program'))
out2 = {}
used = set(ActivityLog.objects.filter(timestamp__gte=s, timestamp__lt=e, actor__isnull=False).values_list('actor_id', flat=True))
acted = set(ActivityLog.objects.filter(timestamp__gte=s, timestamp__lt=e, actor__isnull=False).filter(human_activity_q()).exclude(action_code__in=['user_login', 'user_logout']).values_list('actor_id', flat=True))
def prof_ids(model_to, ids):
    if model_to is UP: return set(ids)
    return set(UP.objects.filter(user_id__in=ids).values_list('pk', flat=True))
for t in ['IPGCL Green', 'MPUVNL']:
    sites = [p.pk for p in live if p.program_id and p.program.name == t]
    via = defaultdict(set)
    for f in Project._meta.get_fields():
        rm = getattr(f, 'related_model', None)
        if rm not in (UP, U) or f.auto_created: continue
        if f.many_to_many:
            ids = Project.objects.filter(pk__in=sites).values_list(f.name, flat=True)
        else:
            ids = Project.objects.filter(pk__in=sites).values_list(f.name + '_id', flat=True)
        for pid in prof_ids(rm, [i for i in ids if i]): via[pid].add('Project.' + f.name)
    for m in apps.get_models():
        nm = m.__name__
        if 'assign' not in nm.lower() or m is Task: continue
        pf = [f for f in m._meta.get_fields() if getattr(f, 'related_model', None) is Project and f.many_to_one]
        uf = [f for f in m._meta.get_fields() if getattr(f, 'related_model', None) in (UP, U) and f.many_to_one]
        if not pf or not uf: continue
        qs = m.objects.filter(**{pf[0].name + '_id__in': sites})
        for f in uf:
            ids = [i for i in qs.values_list(f.name + '_id', flat=True) if i]
            for pid in prof_ids(f.related_model, ids): via[pid].add(nm + '.' + f.name)
    tasked = set(Task.objects.filter(phase__project_id__in=sites, assigned_to__isnull=False).values_list('assigned_to_id', flat=True))
    rows = []
    for prof in UP.objects.filter(pk__in=via.keys(), is_active=True, user__is_active=True).select_related('user'):
        rows.append({'name': prof.user.get_full_name() or prof.user.username, 'role': prof.role, 'via': sorted(via[prof.pk]), 'has_tasks': prof.pk in tasked, 'used_pms': prof.pk in used, 'acted': prof.pk in acted})
    out2[t] = rows
ASSIGN = out2

import json, dataclasses
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from projects.models import Project
from projects.site_breakdown import site_breakdown
now = datetime.combine(D, time(23, 59, 59), tzinfo=IST)
def plain(x):
    if dataclasses.is_dataclass(x): return {k: plain(v) for k, v in dataclasses.asdict(x).items()}
    if isinstance(x, dict): return {str(k): plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set, frozenset)): return [plain(v) for v in x]
    if hasattr(x, '__dict__') and not isinstance(x, (str, int, float)): return {k: plain(v) for k, v in vars(x).items() if not k.startswith('_')}
    return x if isinstance(x, (str, int, float, bool, type(None))) else str(x)
out3 = {}
for t in ['IPGCL Green', 'MPUVNL']:
    qs = Project.objects.filter(program__name=t, is_deleted=False, is_test=False)
    code = {p.pk: (p.site_code or str(p.project_id)) for p in qs}
    r = plain(site_breakdown(qs, now))
    out3[t] = {'result': r, 'codes': code}


EXCL = {'Anand Gupta'}
for t in MAIN['teams']: MAIN['teams'][t]['people'] = [p for p in MAIN['teams'][t]['people'] if p['name'] not in EXCL]
for t in ASSIGN: ASSIGN[t] = [p for p in ASSIGN[t] if p['name'] not in EXCL]
for r in MAIN['roles']: MAIN['roles'][r] = [p for p in MAIN['roles'][r] if p['name'] not in EXCL]
print(json.dumps({'main': MAIN, 'assign': ASSIGN, 'mob': out3}, default=str))
