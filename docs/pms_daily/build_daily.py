import json,html
import sys,datetime as dt
ALL=json.load(open(sys.argv[1] if len(sys.argv)>1 else 'daily.json'))
d=ALL['main'];AS=ALL['assign'];MOB=ALL['mob']
DAY=dt.date.fromisoformat(d['date']);DL=DAY.strftime('%a %d %b %Y');DS=DAY.strftime('%d %b')
VIA={'Project.assigned_pm':'Site PM','Project.coordinators':'Coordinator','Project.assigned_design':'Designer','SitePmAssignment.pm':'PM (handover record)','SiteQaqcAssignment.engineer':'QA/QC'}
e=html.escape
L={'grn_confirmed':'GRN','project_file_uploaded':'Site file','task_file_uploaded':'Task file','checklist_item_answered':'Checklist','task_status_in_progress':'Task started','design_pm_approved':'Design approved','due_date_changed':'Date change','task_reassigned':'Task reassigned','task_assigned':'Task assigned','task_submitted_for_approval':'Sent for approval','task_rejected':'Task rejected','task_approved':'Task approved','task_status_done':'Task done','task_self_certified':'Self-certified','dc_created':'DC created','dc_edited':'DC edited','issue_created':'Issue raised','issue_commented':'Issue comment','task_commented':'Task comment','task_marked_not_applicable':'Marked N/A','project_coordinators_updated':'Coordinators updated','pm_assigned':'PM assigned'}
TR={'CIVIL':'Civil','STRUCTURE_MOUNTING':'Structure','OTHER':'Other'}
ab={'Site Engineer':'SE','PM':'PM','SCM':'SCM','Design':'DES','Project Coordinator':'PC'}
def status(p):
    if p['here']['actions']: return 0
    if p['elsewhere']: return 1
    return 2 if p['used_pms'] else 3
SL=[('Updated','g'),('Updated other tender','g2'),('Opened only','a'),('No use','r')]
teams=[('Delhi','IPGCL Green'),('Bhopal','MPUVNL')]
def team_html(city,t):
    T=d['teams'][t];A=d['attendance'][t]['entries']
    ppl=sorted([p for p in T['people'] if p['role']!='Design'],key=lambda p:(status(p),-p['here']['actions'],p['name']))
    used=sum(p['used_pms'] for p in ppl);upd=sum(1 for p in ppl if p['here']['actions'])
    updsites=set(s for p in ppl for s in p['here']['sites'])
    crew=sum(a['heads'] for a in A);openn=sum(1 for a in A if not a['out'])
    nocrewupd=[a['site'] for a in A if a['site'] not in updsites]
    tasknames={p['name'] for p in ppl}
    extra=[a for a in AS[t] if a['role']!='Design' and not a['has_tasks'] and a['name'] not in tasknames and any(v in VIA for v in a['via'])]
    for a in extra: a['as']=', '.join(dict.fromkeys(VIA[v] for v in a['via'] if v in VIA))
    mr=MOB[t]['result'];mc=MOB[t]['codes'];mob=mr['mobilized_ids'];mat=set(mr['active_today_ids'])
    mno=sorted((mc[str(i)] for i in mob if i not in mat),key=lambda x:(len(x),x))
    rows=''
    idle=[p for p in ppl if status(p)==3]
    xidle=[a for a in extra if not a['used_pms']]
    total=len(ppl)+len(extra); nouse=len(idle)+len(xidle)
    used=used+sum(1 for a in extra if a['used_pms'])
    for p in [x for x in ppl if status(x)<3]:
        st=status(p);h=p['here']
        what=' · '.join(f"{L.get(k,k.replace('_',' ').capitalize())} {c}" for k,c in h['kinds'])
        if st==1: what=f"{p['elsewhere']} on other tender"
        sites=', '.join(h['sites'][:4])+(f" +{len(h['sites'])-4}" if len(h['sites'])>4 else '')
        rows+=f"<tr><td>{e(p['name'])}</td><td class=c>{ab.get(p['role'],p['role'])}</td><td><span class='s {SL[st][1]}'>{SL[st][0]}</span></td><td class=n>{h['actions'] or ''}</td><td>{e(what)}</td><td class=m>{e(sites)}</td></tr>"
    arow=''
    for a in A:
        ok=a['site'] not in nocrewupd
        arow+=f"<tr><td><b>{e(a['site'])}</b></td><td>{e(a['contractor'])}</td><td>{TR.get(a['trade'],a['trade'])}</td><td class=n>{a['heads']}</td><td class=m>{a['in']}–{a['out'] or '<span class=w>open</span>'}</td><td><span class='s {'g' if ok else 'r'}'>{'Yes' if ok else 'No'}</span></td></tr>"
    return f'''<section><h2>{city} <span>{t}</span><em class=sc>Total {T['sites_exec']+T['sites_draft']} · Mobilised {len(mob)} · Active (civil started) {len(MOB[t]['result']['active_ids'])}</em></h2>
<div class=k>
<div><b>{used}<small>/{total}</small></b>team members used PMS</div>
<div><b>{upd}<small>/{total}</small></b>members recorded work</div>
<div><b>{len([i for i in mob if i in mat])}<small>/{len(mob)}</small></b>mobilised sites updated</div>
<div><b>{len(set(mr["active_ids"])&set(mr["attendance_today_ids"]))}<small>/{len(mr["active_ids"])}</small></b>active sites with crew{"".join("<br><span class=red>+ crew at "+", ".join(mc[str(i)] for i in sorted(set(mr["attendance_today_ids"])-set(mr["active_ids"])))+" (not active)</span>") if set(mr["attendance_today_ids"])-set(mr["active_ids"]) else ""}</div>
<div><b>{crew}</b>crew on site</div>
<div class=nut><b>{len(mno)}<small>/{len(mob)}</small></b>mobilised sites, no update</div>
</div>
<div class=idle><span class='s r'>Mobilised, no update · {len(mno)}</span> {', '.join(mno)}</div>
<table><tr><th>Person</th><th class=c>Role</th><th>Status</th><th class=n>Actions</th><th>What</th><th>Sites</th></tr>{rows}</table>
<div class='idle nouse'><span class='s r'>No use · {len(idle)}</span> {' · '.join(e(p['name'])+' <i>'+ab.get(p['role'],p['role'])+'</i>' for p in idle)}</div>
<div class=idle><span class='s gr'>No task assigned to following users · {len(extra)}</span> {' · '.join(e(a['name'])+' <i>'+ab.get(a['role'],a['role'])+', '+e(a['as'])+'</i>' for a in extra)}</div>
<h3>Vendor attendance · {len(A)} sites · {crew} crew · <span class=red>{openn} open (no time-out)</span></h3>
<table><tr><th>Site</th><th>Contractor</th><th>Trade</th><th class=n>Crew</th><th>In–Out</th><th>PMS updated</th></tr>{arow}</table></section>'''
def role_html(role):
    R=d['roles'][role];used=sum(r['used_pms'] for r in R);act=sum(r['actions'] for r in R)
    chips=' '.join(f"<span class='chip {'a' if r['used_pms'] else 'r'}'>{e(r['name'])}</span>" for r in sorted(R,key=lambda r:(not r['used_pms'],r['name'])))
    return used,act,len(R),chips
s_used,s_act,s_n,s_chips=role_html('SCM')
d_used,d_act,d_n,d_chips=role_html('Design')
dc=sum(d['teams'][t]['dc_created'] for _,t in teams);grn=sum(d['teams'][t]['grn_confirmed'] for _,t in teams)
css=open('style.css').read()
page=f'''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>PMS Daily {DL}</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
<style>{css}</style></head><body><div class="pg">
<div class="hd"><h1>PMS Daily · {DL}</h1><span>Horizon Solar PMS · IST full day</span></div>
{''.join(team_html(c,t) for c,t in teams)}
<div class="two">
<div class="box"><h2>Procurement (SCM)</h2><div class="big"><div><b class="red">{s_used}/{s_n}</b>used PMS</div><div><b>{s_act}</b>actions</div><div><b>{dc}</b>DCs created</div><div><b>{grn}</b>GRNs (by SEs)</div></div><div class=lg>Opened PMS</div>{s_chips}</div>
<div class="box"><h2>Design</h2><div class="big"><div><b class="red">{d_used}/{d_n}</b>used PMS</div><div><b>{d_act}</b>actions</div><div><b>{sum(c for t in teams for p in d['teams'][t[1]]['people'] for k,c in p['here']['kinds'] if k=='design_pm_approved')}</b>designs PM-approved</div></div>{d_chips}</div>
</div>
<div class="ft">Team = people with tasks on this tender plus those assigned to its sites, Design users excluded (shown under Design) · Total = live sites (test and Cancelled excluded) · Used PMS = any trace in PMS that day, incl. opening a page · Mobilised = DC created and design started (PMS rule, current state) · No use = no trace in PMS that day, not even opening a page · Updated = recorded work on this tender · Opened only = used PMS, recorded nothing. Procurement/Design names: grey = no use, amber = opened only. QA/QC and PM handover records may include ended assignments. Source: PMS activity log and attendance register; test sites excluded.</div>
</div></body></html>'''
out=f'pms-daily-{DAY.isoformat()}.html';open(out,'w').write(page);print(out)
