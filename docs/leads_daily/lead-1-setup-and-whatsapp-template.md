# LEAD-1: Interakt template and Zoho setup

30 Dec 2026. Goes with `claude/lead-1-new-leads-daily-prompt.md`.

## 1. Interakt template: `daily_new_leads`

`daily_snapshot_pm` cannot be reused: its text says "Daily site status".

| Field | Value |
|---|---|
| Template name | `daily_new_leads` |
| Category | Utility |
| Language | English |
| Header | Image (upload `interakt-sample.png`; made-up names only) |
| Footer | `Horizon Renewable Power` |
| Buttons | None |

Body:
```
New leads report for {{1}}.

New leads received: {{2}}
Open leads overdue or without a follow-up date: {{3}}

The image shows source, status and next action. Figures are from Zoho CRM.

Thanks
```

| Variable | Sample | PMS sends |
|---|---|---|
| Header image | `interakt-sample.png` | `template_params[0]`, signed link |
| {{1}} | `29 Dec 2026` | `[1]` report day |
| {{2}} | `2` | `[2]` yesterday's new leads |
| {{3}} | `1` | `[3]` all open leads since 21 Dec that would show in red |

If Meta moves it to Marketing, resubmit as Utility: it is an internal staff report, not a message to customers.

## 2. Zoho connection (read only)

Use the login of a Zoho user who can see **all** leads; the report sees only what that user sees.

1. Open `https://api-console.zoho.in`, choose **Self Client**, and note the Client ID and Client Secret.
2. **Generate Code** tab. Scope: `ZohoCRM.coql.READ,ZohoCRM.modules.leads.READ,ZohoCRM.modules.deals.READ`. Duration: 10 minutes. Copy the code.
3. Within 10 minutes, paste this one line in PowerShell. It asks for the three values.
```
$i=Read-Host "Client ID"; $s=Read-Host "Client Secret"; $c=Read-Host "Code"; (Invoke-RestMethod -Method Post -Uri "https://accounts.zoho.in/oauth/v2/token" -Body @{grant_type="authorization_code";client_id=$i;client_secret=$s;code=$c}) | Format-List refresh_token,scope,api_domain,error
```
4. In Railway, add `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET` and `ZOHO_REFRESH_TOKEN` to the web service (for the dry run in its console) and to the new cron service. Never paste them in a chat or in the repo.

## 3. "Next Action" on Leads (recommended)

Deals already have this pick list; Leads do not. Without it, a lead shows only its follow-up date.
In Zoho: Setup > Modules and Fields > Leads > add a Pick List named `Next Action` with: Call back, Get bill copy, Get site details, Send proposal, Send quote, Site visit, Manager to call. Then set `ZOHO_LEAD_NEXT_ACTION_FIELD` in Railway to its API name (normally `Next_Action`).

## 4. Checked on 30 Dec against live Zoho data

- The single query in the kit returned all 31 leads created 21 to 29 Dec, including the 2 converted ones that a normal query leaves out.
- After removing 2 test leads and 1 repeat: 28 new, 7 in follow-up, 2 deals, 4 lost, 15 junk.
- Not tested: the Zoho login from Railway, and the PMS code itself (not built yet).
