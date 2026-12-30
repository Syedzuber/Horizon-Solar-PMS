from django.urls import path
from django.views.generic import RedirectView
from . import views
from . import design_views   # OPEX design workflow (Part 2) — separate module, no existing view changed
from . import report_views   # Read-only management reports — separate module, same pattern
from . import report_pages   # RPT-B2a Reports section (list + one report) — separate module, same pattern
from . import order_views    # O2 vendor orders — separate module, same pattern
from . import payment_views  # O5 Finance payments queue — separate module, same pattern
from . import purchases_views  # O8a purchases & payments workspace — separate module, same pattern
from . import approval_views  # Approvals S2a material approval screens — separate module, same pattern
from . import qaqc_views     # Closeout step 3 site QA/QC engineer screen — separate module, same pattern
from . import cod_views      # Closeout step 4 COD record screens — separate module, same pattern
from . import om_residential  # OM-R-B1 Residential handover + O&M list — separate module, same pattern
from . import om_equipment    # OM-R-B2 Residential equipment register — separate module, same pattern
from . import om_tickets      # OM-R-B3a Residential O&M tickets — separate module, same pattern
from . import om_schedules    # OM-R-B6a Residential O&M maintenance plan — separate module, same pattern
from . import om_visits       # OM-R-B6b Residential O&M visits — separate module, same pattern
from . import site_drawings_views  # DR-2 site drawings card and drawing open — separate module, same pattern
from . import design_boq_group_views  # B-5a design BOQ groups — separate module, same pattern
from . import formula_page_views  # DW-14C the Formulas page (read and try only) — separate module, same pattern
from . import notify_views   # T2 notification template Admin screens — separate module, same pattern
from . import attendance_views  # ATT-B1 contractor attendance screens — separate module, same pattern
from . import views_tender_documents  # TD-B2 tender documents manage page — separate module, same pattern
from . import views_site_dashboard  # DASH-B2 Site Dashboard page — separate module, same pattern
from . import views_tenders_gantt  # DASH-B3 Tenders Gantt page — separate module, same pattern
from . import views_finance_work  # FIN-M-B8a Finance work page — separate module, same pattern
from . import views_finance_head  # FIN-H-B3 Finance Head page — separate module, same pattern
from . import views_finance_dashboard  # FIN-D-B1 Finance dashboard — separate module, same pattern
from . import views_finance_residential  # FIN-D-B3a Finance Residential page — separate module, same pattern
from . import views_finance_resco  # FIN-D-B4a Finance RESCO page — separate module, same pattern
from . import views_finance_capex  # FIN-D-B4b Finance CAPEX page — separate module, same pattern
from . import views_epc_profit  # FIN-P-B2 EPC costs screen — separate module, same pattern
from . import views_receipts  # FIN-M-B5-3 record a client receipt — separate module, same pattern
from . import views_order_confirmation  # OCF-B1 Order Confirmation form — separate module, same pattern
from . import views_goods_received  # GR-B1 Goods received page — separate module, same pattern
from . import video_proto  # GRN-V0 throwaway video prototype — delete with the prototype

urlpatterns = [
    # ---------------------------------------------------------------------------
    # Auth — no login required
    # ---------------------------------------------------------------------------
    path('login/',  views.login_view,  name='login'),
    path('logout/', views.logout_view, name='logout'),

    # Context chooser (EPC Residential / Tenders) — CEO, Finance and SCM. DASH-B4: no
    # longer a post-login stop; every one of them is 302'd to the Site Dashboard.
    path('landing/', views.landing, name='landing'),

    # ---------------------------------------------------------------------------
    # Dashboards — each restricted to its own role via @role_required
    # DASH-B4 (R2): pm, finance, scm and bare ceo 302 every Site Dashboard role to
    # /dashboard/sites/ (decorators.retired_for_site_dashboard); other roles get 403 as
    # before. dashboard/ceo/?context=residential|tenders still serves CEO / Admin / System
    # Admin (ruling 5). Kept registered so bookmarks and stored links keep working.
    # ---------------------------------------------------------------------------
    path('dashboard/admin/',         views.dashboard_admin,         name='dashboard_admin'),
    path('dashboard/pm/',            views.dashboard_pm,            name='dashboard_pm'),
    path('dashboard/site-engineer/', views.dashboard_site_engineer, name='dashboard_site_engineer'),
    path('dashboard/design/',        views.dashboard_design,        name='dashboard_design'),
    path('dashboard/finance/',       views.dashboard_finance,       name='dashboard_finance'),
    path('dashboard/scm/',           views.dashboard_scm,           name='dashboard_scm'),
    path('dashboard/ceo/',           views.dashboard_ceo,           name='dashboard_ceo'),
    # S9: the sites behind one CEO Tenders count (read-only; CEO / Admin / System Admin).
    path('dashboard/ceo/tender-sites/', views.dashboard_ceo_tender_sites,
         name='dashboard_ceo_tender_sites'),
    # The tasks behind the CEO Tasks card's "Overdue" number (read-only; CEO / Admin /
    # System Admin, permissions.CEO_DASHBOARD_ROLES).
    path('dashboard/ceo/overdue-tasks/', views.dashboard_ceo_overdue_tasks,
         name='dashboard_ceo_overdue_tasks'),
    path('dashboard/bd/',            views.dashboard_bd,            name='dashboard_bd'),
    # DASH-B2 Site Dashboard — PM, Project Coordinator, CEO, Finance, SCM, Admin, System
    # Admin, Design Head (permissions.user_can_view_site_dashboard); everyone else 403.
    path('dashboard/sites/',         views_site_dashboard.site_dashboard, name='site_dashboard'),
    # DASH-B3 Tenders Gantt — the Site Dashboard's audience and site scope, OPEX sites with
    # a Program only (permissions.user_can_view_site_dashboard); everyone else 403.
    path('dashboard/tenders/gantt/', views_tenders_gantt.tenders_gantt, name='tenders_gantt'),
    # FIN-D-B1 Finance dashboard — the landing page of every Finance user, the Finance Head
    # included (FIN-D D1). Active Finance only (permissions.user_can_view_finance_dashboard);
    # everyone else 403. GET only. NOT the retired views.dashboard_finance above
    # (/dashboard/finance/, name 'dashboard_finance'), which only redirects here.
    path('finance/',                 views_finance_dashboard.finance_dashboard,
         name='finance_dashboard'),
    # FIN-M-B8a Finance work page — Finance works from it; CEO, Admin and System Admin read
    # it (permissions.user_can_view_finance_work); everyone else 403. GET only.
    path('finance/work/',            views_finance_work.finance_work, name='finance_work'),
    # FIN-D-B3a Finance Residential page — Finance (the Finance Head included), CEO, Admin
    # and System Admin with an active login and profile
    # (permissions.user_can_view_finance_type_pages, O3); everyone else 403. GET only.
    path('finance/residential/',     views_finance_residential.finance_residential,
         name='finance_residential'),
    # FIN-D-B3c Residential Money items — the Finance Head page's item list fixed to
    # Residential, for the Finance Head, CEO, Admin and System Admin only
    # (permissions.user_can_view_finance_head_page, D13); plain Finance and everyone else
    # 403. GET only.
    path('finance/residential/items/', views_finance_residential.finance_residential_items,
         name='finance_residential_items'),
    # FIN-D-B4a Finance RESCO page — Finance (the Finance Head included), CEO, Admin and
    # System Admin with an active login and profile
    # (permissions.user_can_view_finance_type_pages, O3); everyone else 403. GET only.
    path('finance/resco/',           views_finance_resco.finance_resco, name='finance_resco'),
    # FIN-D-B4a RESCO Money items — the Finance Head page's item list fixed to RESCO, for
    # the Finance Head, CEO, Admin and System Admin only
    # (permissions.user_can_view_finance_head_page, D13); plain Finance and everyone else
    # 403. GET only.
    path('finance/resco/items/',     views_finance_resco.finance_resco_items,
         name='finance_resco_items'),
    # FIN-D-B4b Finance CAPEX page — the live CAPEX sites, no money figures (D7). Finance
    # (the Finance Head included), CEO, Admin and System Admin with an active login and
    # profile (permissions.user_can_view_finance_type_pages, O3); everyone else 403. GET only.
    path('finance/capex/',           views_finance_capex.finance_capex, name='finance_capex'),
    # GR-B1 Goods received page — every challan on a live site with its GRNs, read only.
    # Finance, SCM, CEO, Admin and System Admin with an active login and profile
    # (permissions.user_can_view_goods_received); everyone else 403. GET only.
    path('deliveries/received/',     views_goods_received.goods_received, name='goods_received'),
    # FIN-H-B3 Finance Head page — the Finance Head, CEO, Admin and System Admin
    # (permissions.user_can_view_finance_head_page, H12); everyone else 403. GET only.
    path('finance/head/',            views_finance_head.finance_head, name='finance_head'),
    # FIN-P-B2 EPC costs screen — active Finance users only (permissions.
    # user_can_enter_epc_profit); CEO, Admin, System Admin and every other role 403. The
    # list and history are GET only; every write is a POST through epc_profit.py. Confirm
    # and undo are the Finance Head's (user_can_confirm_epc_profit). No money in any URL.
    path('finance/epc/',                  views_epc_profit.epc_costs, name='finance_epc'),
    path('finance/epc/save/',             views_epc_profit.epc_costs_save, name='finance_epc_save'),
    path('finance/epc/confirm/',          views_epc_profit.epc_costs_confirm, name='finance_epc_confirm'),
    path('finance/epc/undo/',             views_epc_profit.epc_costs_undo, name='finance_epc_undo'),
    path('finance/epc/leave-out/',        views_epc_profit.epc_costs_leave_out, name='finance_epc_leave_out'),
    path('finance/epc/bring-back/',       views_epc_profit.epc_costs_bring_back, name='finance_epc_bring_back'),
    path('finance/epc/<int:pk>/history/', views_epc_profit.epc_costs_history, name='finance_epc_history'),
    # FIN-P-B2b — the Excel upload of EPC costs: active Finance users only
    # (user_can_enter_epc_profit), every other role 403. The page and the sheet are GET;
    # the preview and Apply are POST. The file is never stored; no money in any URL.
    path('finance/epc/upload/',           views_epc_profit.epc_upload_page, name='finance_epc_upload'),
    path('finance/epc/upload/sheet/',     views_epc_profit.epc_upload_sheet, name='finance_epc_upload_sheet'),
    path('finance/epc/upload/preview/',   views_epc_profit.epc_upload_preview, name='finance_epc_upload_preview'),
    path('finance/epc/upload/apply/',     views_epc_profit.epc_upload_apply, name='finance_epc_upload_apply'),
    # FIN-P-B3 EPC revenue and expenses report and its Excel download — the Finance Head,
    # CEO and Admin only (permissions.user_can_view_epc_profit, F11); plain Finance,
    # System Admin and every other role 403. GET only, read only, same ?fy= period on both.
    # Not under /reports/ (F11).
    path('finance/epc/report/',           views_epc_profit.epc_report_page, name='finance_epc_report'),
    path('finance/epc/report/excel/',     views_epc_profit.epc_report_excel, name='finance_epc_report_excel'),

    # ---------------------------------------------------------------------------
    # User management — Admin only
    # ---------------------------------------------------------------------------
    path('users/',                    views.user_list,   name='user_list'),
    path('users/create/',             views.user_create, name='user_create'),
    path('users/<int:user_id>/edit/', views.user_edit,   name='user_edit'),

    # ---------------------------------------------------------------------------
    # Programs — OPEX tender / multi-site CAPEX contract parent (Admin, PM, CEO)
    # ---------------------------------------------------------------------------
    path('programs/',                 views.program_list,   name='program_list'),
    path('programs/create/',          views.program_create, name='program_create'),   # Admin/PM
    path('programs/<int:pk>/',        views.program_detail, name='program_detail'),
    path('programs/<int:pk>/edit/',   views.program_edit,   name='program_edit'),      # Admin/PM
    path('programs/<int:pk>/delete/', views.program_delete, name='program_delete'),    # Admin only, POST only
    path('programs/<int:pk>/sites/add/', views.opex_site_create, name='opex_site_create'),  # Admin/PM — OPEX programs only
    path("programs/<int:pk>/sites/bulk/", views.opex_site_bulk_upload, name='opex_site_bulk_upload'),
    path("programs/<int:pk>/sites/bulk/template/", views.opex_site_bulk_template, name='opex_site_bulk_template'),

    # ---------------------------------------------------------------------------
    # OPEX design workflow (Part 2) — survey, allocation, due-date handshake.
    # Design Head authority is UserProfile.is_design_head, not the role string.
    # All POST-only except the two screens and the signed-URL redirect.
    # ---------------------------------------------------------------------------
    path('programs/<int:pk>/design/',        design_views.design_head_sites,   name='design_head_sites'),
    path('programs/<int:pk>/design/allocate/', design_views.design_bulk_allocate, name='design_bulk_allocate'),
    path('design/my-sites/',                 design_views.design_my_sites,     name='design_my_sites'),
    path('design/<str:project_id>/survey/upload/',   design_views.design_survey_upload,   name='design_survey_upload'),
    path('design/<str:project_id>/survey/link/',     design_views.design_survey_link_set,  name='design_survey_link_set'),
    path('design/<str:project_id>/survey/',          design_views.design_survey_download, name='design_survey_download'),
    path('design/<str:project_id>/allocate/',        design_views.design_allocate,        name='design_allocate'),
    # Session B — names the gate-1 reviewer. Posting an empty qc_id clears it and returns
    # the site to the open pool, which is why there is no separate unassign route.
    path('design/<str:project_id>/assign-qc/',       design_views.design_assign_qc,       name='design_assign_qc'),
    path('design/<str:project_id>/due-date/propose/', design_views.design_due_date_propose, name='design_due_date_propose'),
    path('design/<str:project_id>/due-date/approve/', design_views.design_due_date_approve, name='design_due_date_approve'),
    path('design/<str:project_id>/due-date/reject/',  design_views.design_due_date_reject,  name='design_due_date_reject'),
    path('design/<str:project_id>/due-date/change/',  design_views.design_due_date_change,  name='design_due_date_change'),
    path('design/<str:project_id>/blocked/',          design_views.design_mark_blocked,     name='design_mark_blocked'),

    # ---------------------------------------------------------------------------
    # OPEX design workflow (Part 3) — Arka, CAD, BOQ and versioning.
    # NO NAVIGATION LINKS: these screens are URL-reachable only, exactly like the
    # Part 2 pair above. Wiring them into the dashboards is Part 4.5.
    # ---------------------------------------------------------------------------
    path('design/<str:project_id>/work/',           design_views.design_site_workspace,  name='design_site_workspace'),
    path('design/<str:project_id>/review/',         design_views.design_head_review,     name='design_head_review'),
    path('design/<str:project_id>/arka/submit/',    design_views.design_arka_submit,     name='design_arka_submit'),
    # The Arka's Design QC verdict — a Design QC reviewer only, never the allocated designer.
    # W-1 (21 Nov 2026): this is the Arka's ONLY gate. Part 9's two head/ routes (the Design
    # Head's separate Arka approve / reject) are removed; the Head rules on the Arka at the
    # package gate (design_head_qc_pass / _fail).
    path('design/<str:project_id>/arka/approve/',   design_views.design_arka_approve,    name='design_arka_approve'),
    path('design/<str:project_id>/arka/reject/',    design_views.design_arka_reject,     name='design_arka_reject'),
    # W-5a — Design QC or the Design Head revises the Arka during package review (the BOQ
    # correction window), with a reason. Never the designer; no status change.
    path('design/<str:project_id>/arka/revise/',    design_views.design_arka_revise,     name='design_arka_revise'),
    # W-5b — the same reviewers, the same window: a new CAD zip with a reason.
    path('design/<str:project_id>/cad/revise/',     design_views.design_cad_revise,      name='design_cad_revise'),
    path('design/<str:project_id>/artifact/upload/', design_views.design_artifact_upload, name='design_artifact_upload'),
    path('design/<str:project_id>/artifact/<int:pk>/', design_views.design_file_download, name='design_file_download'),
    path('design/<str:project_id>/boq/complete/',   design_views.design_boq_complete,    name='design_boq_complete'),

    # ---------------------------------------------------------------------------
    # OPEX design workflow (Part 4) — QC review, attempt lifecycle, deputy,
    # PM change requests, release.
    # QC authority is Head OR named deputy, minus the site's own designer:
    # permissions.user_can_qc_design(). Change requests route through the untouched
    # user_can_manage_project(). Still no navigation links — Part 4.5 integrates.
    # ---------------------------------------------------------------------------
    # Part 5 — the Design Head's read-only tender dashboard. Landing view for a tender;
    # the Part 2 site list at /programs/<pk>/design/ is now the drill-down target.
    path('programs/<int:pk>/design/dashboard/', design_views.design_tender_dashboard, name='design_tender_dashboard'),

    # Part 9 — the Design QC dashboard: a strict subset of the Head's, above.
    path('programs/<int:pk>/design/qc-dashboard/', design_views.design_qc_dashboard, name='design_qc_dashboard'),

    # ---------------------------------------------------------------------------
    # Part 10 — quality analytics. DESIGN HEAD ONLY (the flag itself, deputy excluded —
    # see the note above design_quality_analytics). Two routes onto ONE view: the same
    # screen scoped to one tender or to every OPEX tender combined, so there is no
    # second code path for the combined view to drift down.
    #
    # The two POST endpoints are the only writes in Part 10 and they write one
    # DesignAnalyticsPreference row. Neither touches a workflow model.
    # ---------------------------------------------------------------------------
    path('design/analytics/',                       design_views.design_quality_analytics, name='design_quality_analytics'),
    path('programs/<int:pk>/design/analytics/',     design_views.design_quality_analytics, name='design_quality_analytics_tender'),
    path('design/analytics/configure/',            design_views.design_analytics_configure, name='design_analytics_configure'),
    path('design/analytics/reset/',                design_views.design_analytics_reset,     name='design_analytics_reset'),

    # ---------------------------------------------------------------------------
    # Part 12 — the OPEX BOQ catalogue, managed by the Design Head. DESIGN HEAD ONLY
    # (the flag itself, deputy excluded — same helper and same reasoning as Part 10).
    #
    # NOT under portal-admin/. The Admin's own catalogue screen stays exactly where it is
    # and covers both templates; this one is a second, OPEX-scoped entry point onto the
    # same model for a different person. Neither knows about the other.
    #
    # Toggle is POST only and is the only removal — there is no delete route, because
    # BOQItem.item_master is SET_NULL and a hard delete would silently unlink live BOQ
    # rows from cross-site quantity aggregation.
    # ---------------------------------------------------------------------------
    path('design/boq-catalogue/',                       design_views.design_boq_catalogue,        name='design_boq_catalogue'),
    path('design/boq-catalogue/add/',                   design_views.design_boq_catalogue_create, name='design_boq_catalogue_create'),
    path('design/boq-catalogue/<int:item_id>/edit/',    design_views.design_boq_catalogue_edit,   name='design_boq_catalogue_edit'),
    path('design/boq-catalogue/<int:item_id>/toggle/',  design_views.design_boq_catalogue_toggle, name='design_boq_catalogue_toggle'),
    # DW-14C: the Formulas page. Design users only; nothing on it is saved. 'add/' comes
    # before '<code>/' so it is never read as an item code.
    path('design/formulas/',                            formula_page_views.design_formulas,       name='design_formulas'),
    path('design/formulas/add/',                        formula_page_views.design_formula_add,    name='design_formula_add'),
    # DW-14D: one formula change (review, submit, return, publish), and starting a change
    # that copies a formula (switch off or on, go back). 'change/<pk>/' has two segments, so
    # '<str:code>/' never reads it; it is listed first all the same.
    path('design/formulas/change/<int:pk>/',            formula_page_views.design_formula_change, name='design_formula_change'),
    # DW-14E-1: one formula group (read; the Design Head adds or removes a member).
    path('design/formulas/groups/<int:pk>/',            formula_page_views.design_formula_group,  name='design_formula_group'),
    # DW-14E-2: bring open BOQs up to date (the Design Head). Before '<str:code>/', which
    # would otherwise take 'check-open-boqs' as an item code.
    path('design/formulas/check-open-boqs/',            formula_page_views.design_formula_catch_up, name='design_formula_catch_up'),
    path('design/formulas/<str:code>/',                 formula_page_views.design_formula_detail, name='design_formula_detail'),
    path('design/formulas/<str:code>/start/',           formula_page_views.design_formula_start,  name='design_formula_start'),
    # DW-5 (M8): the Head's design settings (the default module wattage). Head only.
    path('design/settings/',                            design_views.design_settings,             name='design_settings'),

    path('design/qc/',                              design_views.design_qc_queue,        name='design_qc_queue'),
    path('design/<str:project_id>/qc/',             design_views.design_qc_review,       name='design_qc_review'),
    path('design/<str:project_id>/qc/start/',       design_views.design_qc_start,        name='design_qc_start'),
    # Gate 1 — Design QC. Same routes and names as Part 4; the fields they write are the
    # Design QC verdict, so they keep their URLs and change who may POST to them.
    path('design/<str:project_id>/qc/pass/',        design_views.design_qc_pass,         name='design_qc_pass'),
    path('design/<str:project_id>/qc/fail/',        design_views.design_qc_fail,         name='design_qc_fail'),
    # Gate 2 — the Design Head. His pass hands the package to the PM (prompt 3.1b-2c);
    # release is gate 3's, below.
    path('design/<str:project_id>/qc/head/pass/',   design_views.design_head_qc_pass,    name='design_head_qc_pass'),
    path('design/<str:project_id>/qc/head/fail/',   design_views.design_head_qc_fail,    name='design_head_qc_fail'),
    # Prompt 3.1b-1 — the PM's release approval (gate 3). The queue, and one POST per
    # verdict. Authority is permissions.can_approve_design_release(). Live since prompt
    # 3.1b-2c, 13 Sep 2026: the approve POST is where a design is released.
    path('design/pm-approval/',                     design_views.design_pm_approval_queue, name='design_pm_approval_queue'),
    path('design/<str:project_id>/pm/approve/',     design_views.design_pm_approve,      name='design_pm_approve'),
    path('design/<str:project_id>/pm/reject/',      design_views.design_pm_reject,       name='design_pm_reject'),
    # Prompt 3.1b-2b — the Design Head's two answers to a PM rejection. Both require
    # pm_rejected, which design_pm_reject() writes since prompt 3.1b-2c.
    path('design/<str:project_id>/pm-rejection/return/',    design_views.design_head_return_to_pm, name='design_head_return_to_pm'),
    path('design/<str:project_id>/pm-rejection/send-back/', design_views.design_head_send_back,     name='design_head_send_back'),
    path('design/<str:project_id>/change-request/', design_views.design_change_request_form, name='design_change_request_form'),
    path('design/<str:project_id>/change-request/raise/', design_views.design_change_request, name='design_change_request'),

    # Part 4.6 — the Design Head triages what the PM raised. Keyed by the request's own
    # pk, not by the site: the row is the thing being decided, and a site can carry more
    # than one over its life.
    path('design/change-request/<int:pk>/accept/', design_views.design_change_request_accept, name='design_change_request_accept'),
    path('design/change-request/<int:pk>/reject/', design_views.design_change_request_reject, name='design_change_request_reject'),
    # Session B2a — the SCM route through the PM (forward / PM reject / withdraw), and the
    # Head's third outcome. Same pk keying as accept and reject.
    path('design/change-request/<int:pk>/forward/', design_views.design_change_request_forward, name='design_change_request_forward'),
    path('design/change-request/<int:pk>/pm-reject/', design_views.design_change_request_pm_reject, name='design_change_request_pm_reject'),
    path('design/change-request/<int:pk>/withdraw/', design_views.design_change_request_withdraw, name='design_change_request_withdraw'),
    path('design/change-request/<int:pk>/corrected/', design_views.design_change_request_correct, name='design_change_request_correct'),

    # ---------------------------------------------------------------------------
    # OPEX site groups (Part 6) — grouped procurement, aggregated BOQ, BOQ lock.
    # WRITE is role='SCM' alone (permissions.user_can_manage_site_groups); READ adds
    # Admin and Design Head authority (user_can_view_site_groups). The group lock is
    # enforced caller-side in views.boq_detail / boq_submit via
    # permissions.project_boq_is_group_locked() — no Part 0.6 helper is modified.
    # ---------------------------------------------------------------------------
    path('programs/<int:pk>/site-groups/',        design_views.site_group_list,   name='site_group_list'),
    path('programs/<int:pk>/site-groups/create/', design_views.site_group_create, name='site_group_create'),
    path('site-groups/<int:pk>/',                 design_views.site_group_detail,      name='site_group_detail'),
    path('site-groups/<int:pk>/add-sites/',       design_views.site_group_add_sites,   name='site_group_add_sites'),
    path('site-groups/<int:pk>/remove-site/',     design_views.site_group_remove_site, name='site_group_remove_site'),
    path('site-groups/<int:pk>/lock/',            design_views.site_group_lock,        name='site_group_lock'),

    # ---------------------------------------------------------------------------
    # B-5a design BOQ groups — design users (role Design or Design Head authority,
    # permissions.user_can_use_design_boq_groups). Every per-group route also requires that
    # the user can open every site in the group (Zuber Q-B). No SCM lock is read or taken.
    # ---------------------------------------------------------------------------
    # Group list and create form — design users
    path('design/boq-groups/',                       design_boq_group_views.design_boq_group_list,        name='design_boq_group_list'),
    # Create a group (POST) — design users
    path('design/boq-groups/create/',                design_boq_group_views.design_boq_group_create,      name='design_boq_group_create'),
    # Group screen: sites, picker, consolidated BOQ — design users who can open every site
    path('design/boq-groups/<int:pk>/',              design_boq_group_views.design_boq_group_detail,      name='design_boq_group_detail'),
    # Rename (POST) — same access as the group screen
    path('design/boq-groups/<int:pk>/rename/',       design_boq_group_views.design_boq_group_rename,      name='design_boq_group_rename'),
    # Add picked sites, all or none (POST) — same access, and every site must be openable
    path('design/boq-groups/<int:pk>/add-sites/',    design_boq_group_views.design_boq_group_add_sites,   name='design_boq_group_add_sites'),
    # Remove one site (POST) — same access as the group screen
    path('design/boq-groups/<int:pk>/remove-site/',  design_boq_group_views.design_boq_group_remove_site, name='design_boq_group_remove_site'),
    # Live consolidated BOQ as .xlsx — same access as the group screen
    path('design/boq-groups/<int:pk>/excel/',        design_boq_group_views.design_boq_group_excel,       name='design_boq_group_excel'),
    # B-5b: delete a group with no snapshots, after typing its name (POST) — same access as the group screen
    path('design/boq-groups/<int:pk>/delete/',       design_boq_group_views.design_boq_group_delete,      name='design_boq_group_delete'),
    # B-5b: take a snapshot (POST) — same access as the group screen
    path('design/boq-groups/<int:pk>/snapshots/take/', design_boq_group_views.design_boq_group_snapshot_take, name='design_boq_group_snapshot_take'),
    # B-5b: one snapshot, read-only — design users who can open every site the snapshot STORES (S4)
    path('design/boq-groups/<int:pk>/snapshots/<int:snapshot_pk>/', design_boq_group_views.design_boq_group_snapshot_detail, name='design_boq_group_snapshot_detail'),
    # B-5b: one snapshot as .xlsx, from its stored copy — same access as the snapshot page
    path('design/boq-groups/<int:pk>/snapshots/<int:snapshot_pk>/excel/', design_boq_group_views.design_boq_group_snapshot_excel, name='design_boq_group_snapshot_excel'),

    # ---------------------------------------------------------------------------
    # Projects — PM (own projects only), Admin, CEO
    # ---------------------------------------------------------------------------
    path('projects/',                                          views.project_list,          name='project_list'),
    path('projects/create/',                                   views.project_create,        name='project_create'),       # PM only
    path('projects/<str:project_id>/',                         views.project_detail,        name='project_detail'),
    path('projects/<str:project_id>/delete/',                  views.project_delete,        name='project_delete'),        # Admin only, POST only
    # CX-B1 — the four close actions on a Residential site, POST only, behind
    # PROJECT_CLOSE_ACTIONS_LIVE. Cancel: the site's BD and the PM side. Undo, complete,
    # reopen: the CEO, the Admin and the PM side. The writer decides who.
    path('projects/<str:project_id>/cancel/',                  views.project_cancel,        name='project_cancel'),
    path('projects/<str:project_id>/cancel/undo/',             views.project_undo_cancel,   name='project_undo_cancel'),
    path('projects/<str:project_id>/complete/',                views.project_complete,      name='project_complete'),
    path('projects/<str:project_id>/reopen/',                  views.project_reopen,        name='project_reopen'),
    path('projects/<str:project_id>/edit/',                    views.project_edit,          name='project_edit'),          # PM only, Draft status only
    path('projects/<str:project_id>/fields/edit/',             views.project_field_edit,    name='project_field_edit'),    # PM/Coordinator, non-Draft only — capacity/contract/target date
    path('projects/<str:project_id>/bd/',                      views.project_set_bd,        name='project_set_bd'),        # FIN-M-B5-1: CEO/Admin/System Admin, Residential only — the site's BD
    path('projects/<str:project_id>/activate/',                views.project_activate,           name='project_activate'),           # PM only, POST only — RESIDENTIAL: creates phases/tasks/milestones, requires a designer
    path('projects/<str:project_id>/activate-site/',           views.opex_site_activate,         name='opex_site_activate'),         # PM only, POST only — OPEX/CAPEX: phases/tasks, NO designer, NO milestones (prompt 1.3c)
    path('projects/<str:project_id>/recalculate-dates/',       views.project_recalculate_dates,  name='project_recalculate_dates'),  # PM only, POST only
    path('projects/<str:project_id>/tasks/add/',               views.task_add,              name='task_add'),              # PM only
    path('projects/<str:project_id>/tasks/<int:task_id>/duplicate-locations/',        views.task_duplicate_locations,        name='task_duplicate_locations'),         # task_add's gate + can_duplicate_task_for_locations; GET panel
    path('projects/<str:project_id>/tasks/<int:task_id>/duplicate-locations/create/', views.task_duplicate_locations_create, name='task_duplicate_locations_create'),  # same gate; POST only
    path('projects/<str:project_id>/tasks/<int:task_id>/rename/',                     views.task_rename,                     name='task_rename'),                      # task_add's gate + can_rename_task; GET panel
    path('projects/<str:project_id>/tasks/<int:task_id>/rename/save/',                views.task_rename_save,                name='task_rename_save'),                 # same gate; POST only
    path('projects/<str:project_id>/phases/<int:phase_id>/reorder-tasks/',            views.phase_tasks_reorder,             name='phase_tasks_reorder'),              # task_add's gate + can_reorder_phase; POST only
    path('projects/<str:project_id>/tasks/<int:task_id>/update/',        views.task_status_update,        name='task_status_update'),        # Assigned role or PM
    path('projects/<str:project_id>/tasks/<int:task_id>/detail-status/', views.task_detail_status_update, name='task_detail_status_update'), # Assigned user only
    # Two-step completion (2.1) — OPEX only, POST only. The scope is enforced in the
    # views (and, for the completion itself, in _apply_task_status_change); these are
    # ordinary task URLs and a residential task_id reaching one is refused there.
    path('projects/<str:project_id>/tasks/<int:task_id>/submit-approval/', views.task_submit_for_approval, name='task_submit_for_approval'), # Assigned user or PM
    path('projects/<str:project_id>/tasks/<int:task_id>/approve/',         views.task_approve,             name='task_approve'),             # PM, site QA/QC engineer, or is_qaqc
    path('projects/<str:project_id>/tasks/<int:task_id>/reject/',          views.task_reject,              name='task_reject'),              # PM, site QA/QC engineer, or is_qaqc
    # Punch points (2.3a) — raised by a rejection or a QA/QC visit, waived by the PM or a
    # coordinator (Open or Rectified). The id is a PunchPoint pk, scoped to the project
    # in the URL by the view.
    path('projects/<str:project_id>/punch-points/<int:punch_point_id>/waive/', views.punch_point_waive, name='punch_point_waive'), # PM only, NOT is_qaqc
    # Phase-rule override reason (OPEX v1) — the site's PM and coordinators only, POST only
    path('projects/<str:project_id>/started-early/<int:override_id>/explain/', views.phase_rule_override_explain, name='phase_rule_override_explain'),
    # Not Applicable — one endpoint for BOTH directions; the form posts
    # not_applicable=1 to mark and anything else to un-mark, and a reason is
    # required either way. Assigned PM only; the status is never touched.
    path('projects/<str:project_id>/tasks/<int:task_id>/not-applicable/',
         views.task_set_not_applicable, name='task_set_not_applicable'),   # assigned PM only, NOT a coordinator
    path('projects/<str:project_id>/tasks/<int:task_id>/assign/',   views.task_assign,        name='task_assign'),        # PM only
    # site_qaqc — the site's PM and coordinators; RESCO (OPEX) sites only. Assign,
    # replace or end the site's QA/QC engineer (closeout step 3).
    path('projects/<str:project_id>/qaqc/', qaqc_views.site_qaqc, name='site_qaqc'),
    # QA/QC visits (closeout step 7) — RESCO (OPEX) sites only; 404 elsewhere. Start,
    # answer and submit: the site's assigned QA/QC engineer, on their own open visit.
    # Read: every viewer of the site once submitted; the engineer and the site's
    # managers while open or lapsed. Photos: a redirect to a link signed at the click.
    path('projects/<str:project_id>/qaqc/visits/start/', qaqc_views.qaqc_visit_start, name='qaqc_visit_start'),
    path('projects/<str:project_id>/qaqc/visits/<int:visit_pk>/', qaqc_views.qaqc_visit_detail, name='qaqc_visit_detail'),
    path('projects/<str:project_id>/qaqc/visits/<int:visit_pk>/points/<int:task_id>/<int:item_id>/', qaqc_views.qaqc_visit_point, name='qaqc_visit_point'),
    path('projects/<str:project_id>/qaqc/visits/<int:visit_pk>/submit/', qaqc_views.qaqc_visit_submit, name='qaqc_visit_submit'),
    path('projects/<str:project_id>/qaqc/visit-answers/<int:answer_pk>/photo/', qaqc_views.qaqc_visit_photo, name='qaqc_visit_photo'),
    # qaqc_visit_pdf — the visit page's readers; SUBMITTED visits only, 404 for open / lapsed
    path('projects/<str:project_id>/qaqc/visits/<int:visit_pk>/pdf/', qaqc_views.qaqc_visit_pdf, name='qaqc_visit_pdf'),
    # Punch point rectify / re-verify loop (closeout 7b) — QA/QC-raised points on RESCO
    # (OPEX) sites only; 404 elsewhere. POST only, from the task page's punch card.
    # punch_point_rectify — the task's assignee, the PM or a coordinator; never the site's QA/QC engineer
    path('projects/<str:project_id>/punch-points/<int:punch_point_id>/rectify/', qaqc_views.punch_point_rectify, name='punch_point_rectify'),
    # punch_point_reverify — the site's QA/QC engineer; PM / coordinator only when no engineer can act
    path('projects/<str:project_id>/punch-points/<int:punch_point_id>/reverify/', qaqc_views.punch_point_reverify, name='punch_point_reverify'),
    # punch_point_event_photo — every viewer of the site; a redirect to a link signed at the click
    path('projects/<str:project_id>/punch-points/rounds/<int:event_pk>/photo/', qaqc_views.punch_point_event_photo, name='punch_point_event_photo'),
    # COD record (closeout step 4) — RESCO (OPEX) sites only; 404 elsewhere. Record and
    # withdraw: the site's PM and coordinators. The PDF: every viewer of the site, as a
    # redirect to a link signed at the click.
    path('projects/<str:project_id>/cod/record/', cod_views.cod_record, name='cod_record'),
    path('projects/<str:project_id>/cod/<int:record_pk>/withdraw/', cod_views.cod_withdraw, name='cod_withdraw'),
    path('projects/<str:project_id>/cod/<int:record_pk>/pdf/', cod_views.cod_record_pdf, name='cod_record_pdf'),
    # OM-R-B1 — Residential handover record (RR-2) and the O&M Residential list (T5).
    path('projects/<str:project_id>/handover/record/', om_residential.handover_record, name='om_handover_record'),
    path('projects/<str:project_id>/handover/<int:record_pk>/withdraw/', om_residential.handover_withdraw, name='om_handover_withdraw'),
    path('projects/<str:project_id>/handover/<int:record_pk>/file/<str:which>/', om_residential.handover_file, name='om_handover_file'),
    path('om/residential/', om_residential.om_residential_list, name='om_residential_list'),
    # OM-R-B2 — Residential equipment register (RR-5): page, add / edit / void, the Excel
    # upload and its template. Keyed by the project_id string, as every site URL is.
    path('om/residential/<str:project_id>/equipment/', om_equipment.equipment_register, name='om_equipment_register'),
    path('om/residential/<str:project_id>/equipment/add/', om_equipment.equipment_add, name='om_equipment_add'),
    path('om/residential/<str:project_id>/equipment/<int:item_pk>/edit/', om_equipment.equipment_edit, name='om_equipment_edit'),
    path('om/residential/<str:project_id>/equipment/<int:item_pk>/void/', om_equipment.equipment_void, name='om_equipment_void'),
    path('om/residential/<str:project_id>/equipment/upload/', om_equipment.equipment_upload, name='om_equipment_upload'),
    path('om/residential/<str:project_id>/equipment/template/', om_equipment.equipment_template, name='om_equipment_template'),
    # OM-R-B3a — Residential O&M tickets. The ticket pages are gated by the ticket
    # helpers only (user_can_read_om_ticket and each action's own), never by a view of the
    # site: an assigned Site Engineer works from here (answer Q1 (c)). The queue, My O&M
    # tickets and the targets screen sit beside the O&M list.
    path('om/residential/tickets/', om_tickets.ticket_queue, name='om_ticket_queue'),
    path('om/residential/ticket-targets/', om_tickets.ticket_targets, name='om_ticket_targets'),
    # OM-R-B6b (B6b-P11): "My O&M tickets" became "My O&M work" (visits + tickets). The
    # old address is kept and serves the new page; om_tickets.my_tickets is unrouted
    # (answer 13, SECONDARY_FINDINGS).
    path('om/tickets/mine/', om_visits.my_work, name='om_my_tickets'),
    path('om/work/', om_visits.my_work, name='om_my_work'),
    path('om/residential/<str:project_id>/tickets/', om_tickets.site_tickets, name='om_site_tickets'),
    path('om/residential/<str:project_id>/tickets/raise/', om_tickets.ticket_raise, name='om_ticket_raise'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/', om_tickets.ticket_detail, name='om_ticket_detail'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/assign/', om_tickets.ticket_assign, name='om_ticket_assign'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/start/', om_tickets.ticket_start, name='om_ticket_start'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/update/', om_tickets.ticket_update, name='om_ticket_update'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/close/', om_tickets.ticket_close, name='om_ticket_close'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/reopen/', om_tickets.ticket_reopen, name='om_ticket_reopen'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/cancel/', om_tickets.ticket_cancel, name='om_ticket_cancel'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/photo/<int:photo_pk>/', om_tickets.ticket_photo, name='om_ticket_photo'),
    path('om/residential/<str:project_id>/tickets/<int:ticket_pk>/priority/', om_tickets.ticket_priority, name='om_ticket_priority'),
    # OM-R-B6a — Residential O&M maintenance plan (RR-8). The cross-site Planned visits
    # page, visit types and checklist are the O&M head's and Admin's
    # (user_can_manage_om_schedules / _checklist); a site's schedule is read by them, the
    # CEO and the site's PM / coordinators (user_can_view_om_schedule). Actions POST only.
    path('om/residential/visits/', om_schedules.planned_visits, name='om_planned_visits'),
    path('om/residential/visit-types/', om_schedules.visit_types, name='om_visit_types'),
    path('om/residential/visit-types/<int:type_pk>/rename/', om_schedules.visit_type_rename, name='om_visit_type_rename'),
    path('om/residential/visit-types/<int:type_pk>/active/', om_schedules.visit_type_active, name='om_visit_type_active'),
    path('om/residential/checklist/', om_schedules.checklist, name='om_checklist'),
    path('om/residential/checklist/confirm/', om_schedules.checklist_confirm, name='om_checklist_confirm'),
    path('om/residential/checklist/<int:point_pk>/edit/', om_schedules.checklist_edit, name='om_checklist_edit'),
    path('om/residential/checklist/<int:point_pk>/retire/', om_schedules.checklist_retire, name='om_checklist_retire'),
    path('om/residential/checklist/<int:point_pk>/move/', om_schedules.checklist_move, name='om_checklist_move'),
    path('om/residential/<str:project_id>/schedule/', om_schedules.site_schedule, name='om_site_schedule'),
    path('om/residential/<str:project_id>/schedule/lines/add/', om_schedules.schedule_line_add, name='om_schedule_line_add'),
    path('om/residential/<str:project_id>/schedule/lines/<int:line_pk>/edit/', om_schedules.schedule_line_edit, name='om_schedule_line_edit'),
    path('om/residential/<str:project_id>/schedule/lines/<int:line_pk>/end/', om_schedules.schedule_line_end, name='om_schedule_line_end'),
    path('om/residential/<str:project_id>/schedule/rebuild/', om_schedules.schedule_rebuild, name='om_schedule_rebuild'),
    path('om/residential/<str:project_id>/schedule/slots/<int:slot_pk>/move/', om_schedules.slot_move, name='om_slot_move'),
    path('om/residential/<str:project_id>/schedule/slots/<int:slot_pk>/cancel/', om_schedules.slot_cancel, name='om_slot_cancel'),
    # OM-R-B6b — Residential O&M visits (RR-4, RR-8). Assign / unassign are the O&M head's and
    # Admin's (user_can_assign_om_visit); the visit pages are gated by the visit helpers only
    # (user_can_read_om_visit and each action's own), never by a view of the site: the
    # assigned Site Engineer works from here. Actions POST only.
    path('om/residential/<str:project_id>/schedule/slots/<int:slot_pk>/assign/', om_visits.slot_assign, name='om_slot_assign'),
    path('om/residential/<str:project_id>/schedule/slots/<int:slot_pk>/unassign/', om_visits.slot_unassign, name='om_slot_unassign'),
    path('om/residential/<str:project_id>/visits/<int:slot_pk>/', om_visits.visit_page, name='om_visit'),
    path('om/residential/<str:project_id>/visits/<int:slot_pk>/start/', om_visits.visit_start, name='om_visit_start'),
    path('om/residential/<str:project_id>/visits/<int:slot_pk>/points/<int:point_pk>/answer/', om_visits.visit_answer, name='om_visit_answer'),
    path('om/residential/<str:project_id>/visits/<int:slot_pk>/submit/', om_visits.visit_submit, name='om_visit_submit'),
    path('om/residential/<str:project_id>/visits/<int:slot_pk>/note/', om_visits.visit_note, name='om_visit_note'),
    path('om/residential/<str:project_id>/visits/<int:slot_pk>/photo/<int:photo_pk>/', om_visits.visit_photo, name='om_visit_photo'),
    # TD-B2 tender documents (OPEX sites under a Program; 404 elsewhere) — Admin, or
    # anyone managing a site in the tender (403 for other viewers). Upload and void are
    # POST only and re-check the same gate.
    path('projects/<str:project_id>/tender-documents/', views_tender_documents.tender_documents_manage, name='tender_documents_manage'),
    path('projects/<str:project_id>/tender-documents/upload/', views_tender_documents.tender_documents_upload, name='tender_documents_upload'),
    path('projects/<str:project_id>/tender-documents/<int:doc_id>/void/', views_tender_documents.tender_documents_void, name='tender_documents_void'),
    # TD-B3 open one tender document (GET, signs a 300 s link per click). Every viewer of
    # the site for what their card shows; 404 for anything they may not open (B3-c).
    path('projects/<str:project_id>/tender-documents/<int:doc_id>/open/', views_tender_documents.tender_documents_open, name='tender_documents_open'),
    # Contractor attendance (ATT-B1), same day only. The page: every viewer of the site, plus
    # a Site Engineer moved off it today for their own entries. Add: a Site Engineer on the
    # site, the PM and coordinators. Edit / time out / void: the same, plus the entry's
    # recorder, today only. Photo: recorder, PM / coordinators, SCM, Admin, CEO.
    path('projects/<str:project_id>/attendance/', attendance_views.attendance_today, name='attendance_today'),
    path('projects/<str:project_id>/attendance/add/', attendance_views.attendance_add, name='attendance_add'),
    path('projects/<str:project_id>/attendance/<int:entry_pk>/edit/', attendance_views.attendance_edit, name='attendance_edit'),
    path('projects/<str:project_id>/attendance/<int:entry_pk>/time-out/', attendance_views.attendance_time_out, name='attendance_time_out'),
    path('projects/<str:project_id>/attendance/<int:entry_pk>/void/', attendance_views.attendance_void, name='attendance_void'),
    path('projects/<str:project_id>/attendance/<int:entry_pk>/photo/', attendance_views.attendance_photo, name='attendance_photo'),
    # ATT-B2, after the day: the site's PM, coordinators and Admin correct a past entry (void
    # goes through attendance_void above) and add a late entry 1-7 days back, with a reason.
    path('projects/<str:project_id>/attendance/<int:entry_pk>/correct/', attendance_views.attendance_correct, name='attendance_correct'),
    path('projects/<str:project_id>/attendance/late/', attendance_views.attendance_add_late, name='attendance_add_late'),
    # ATT-B3 — SCM / Admin map "Contractor not listed" entries: the queue (Map all per
    # site + typed name), and map / change mapping from an entry's card. POST-only for the two.
    path('scm/attendance/to-map/', attendance_views.attendance_to_map, name='attendance_to_map'),
    path('projects/<str:project_id>/attendance/<int:entry_pk>/map/', attendance_views.attendance_map, name='attendance_map'),
    path('projects/<str:project_id>/attendance/<int:entry_pk>/remap/', attendance_views.attendance_remap, name='attendance_remap'),
    # ATT-B6 — SCM / Admin "Vendor attendance": every site's crews for one day (?date=), read only.
    path('scm/attendance/vendors/', attendance_views.vendor_attendance, name='vendor_attendance'),
    # site_drawing_open (DR-2) — every viewer of an OPEX site; one released drawing PDF as a redirect to a link signed at the click
    path('site-drawings/<int:pk>/open/', site_drawings_views.site_drawing_open, name='site_drawing_open'),
    path('projects/<str:project_id>/tasks/<int:task_id>/assign-design/', views.task_assign_design_head, name='task_assign_design_head'),  # Design Head only (is_design_head flag)
    path('projects/<str:project_id>/tasks/<int:task_id>/due-date/', views.task_set_due_date,         name='task_set_due_date'),         # PM + role-owners, triggers cascade recalculation for PM only
    path('projects/<str:project_id>/enable-cascade/',              views.enable_cascade_scheduling,  name='enable_cascade_scheduling'), # PM only, irreversible, POST only
    path('projects/<str:project_id>/coordinators/',                views.assign_coordinators,        name='assign_coordinators'),        # PM or coordinator; manages coordinators M2M

    # ---------------------------------------------------------------------------
    # Vendors — SCM and Admin only
    # ---------------------------------------------------------------------------
    path('vendors/',                              views.vendor_list,          name='vendor_list'),
    path('vendors/add/',                          views.vendor_add,           name='vendor_add'),
    path('vendors/<int:vendor_id>/edit/',         views.vendor_edit,          name='vendor_edit'),
    path('vendors/<int:vendor_id>/toggle-status/', views.vendor_toggle_status, name='vendor_toggle_status'),  # Returns JSON {is_active: bool}

    # ---------------------------------------------------------------------------
    # Notifications — any logged-in user (their own notifications only)
    # ---------------------------------------------------------------------------
    path('notifications/', views.notifications_view, name='notifications'),

    # ---------------------------------------------------------------------------
    # BOQ (Bill of Quantities) — Design, SCM, PM, Admin
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/boq/',                   views.boq_detail,           name='boq_detail'),
    # PART 11 — OPEX BOQ entry. A separate screen, not a mode of boq_detail: the OPEX
    # catalogue is 207 items and is searched and added to, where the 37-item Residential
    # one is pre-populated. 404s on a Residential site; boq_detail redirects the OPEX
    # designer here, and everyone else on an OPEX site still reads the sheet on boq_detail.
    path('projects/<str:project_id>/boq/entry/',             views.opex_boq_entry,       name='opex_boq_entry'),        # OPEX Design only
    # SESSION E1 — the OPEX BOQ as a spreadsheet. A READ, so unlike boq/entry/ it takes
    # the BOQ read gate (designer, named QC reviewer, Design Head, PM, SCM/Admin/CEO) and
    # neither lock — a frozen BOQ is still one to read. 404s on a Residential site.
    path('projects/<str:project_id>/boq/download/',          views.opex_boq_download,    name='opex_boq_download'),     # OPEX, BOQ readers
    # DW-7 — the blank master BOQ in the site download's layout, for every design user
    # (role Design or Head authority, the B-5a Q-A rule). Carries no site data.
    path('boq/master/download/',                             views.opex_boq_master_download, name='opex_boq_master_download'),  # Design users
    # SESSION E2 — read the filled spreadsheet back. A WRITE, so unlike boq/download/ it
    # takes the W-narrow edit gate and both locks. Its own screen because rejecting a file
    # means listing every offending row, and boq/entry/ has no validation-error render.
    path('projects/<str:project_id>/boq/upload/',            views.opex_boq_upload,      name='opex_boq_upload'),       # OPEX Design only
    # B-3a — opex_boq_accb: add / save / duplicate / remove one configured ACCB. The site's
    # assigned designer only, neither BOQ lock on. POST only.
    path('projects/<str:project_id>/boq/accb/',              views.opex_boq_accb,        name='opex_boq_accb'),
    # B-2b — opex_boq_override: set or clear the designer's override on one calculated
    # line. The site's assigned designer only, inside the picker's edit window.
    path('projects/<str:project_id>/boq/override/',          views.opex_boq_override,    name='opex_boq_override'),
    # B-4 — opex_boq_copy: fill an empty BOQ from another RESCO site the designer can open
    # (choose, preview, copy). The site's assigned designer only, neither BOQ lock on.
    path('projects/<str:project_id>/boq/copy/',              views.opex_boq_copy,        name='opex_boq_copy'),
    # B-4 — opex_boq_clear: remove every line from an unsubmitted BOQ, confirmed by typing
    # the site code. The site's assigned designer only, neither lock on. POST only.
    path('projects/<str:project_id>/boq/clear/',             views.opex_boq_clear,       name='opex_boq_clear'),
    # SESSION B — the REVIEWER's correction screen, and the only BOQ write path that is
    # exempt from the design lock. It takes permissions.user_can_correct_boq() — verdict
    # authority at either design gate, which structurally excludes the site's own designer
    # — and the procurement lock still refuses it. Quantities and adding lines ONLY:
    # nothing on this endpoint can delete a row, and no action naming a delete exists.
    path('projects/<str:project_id>/boq/correct/',           views.boq_correct,          name='boq_correct'),           # OPEX design reviewers
    path('projects/<str:project_id>/boq/submit/',            views.boq_submit,           name='boq_submit'),            # Design only
    path('projects/<str:project_id>/boq/acknowledge/',       views.boq_acknowledge,      name='boq_acknowledge'),       # SCM only
    path('projects/<str:project_id>/boq/request-revision/',  views.boq_request_revision, name='boq_request_revision'),  # PM only
    path('projects/<str:project_id>/boq/history/',           views.boq_history,          name='boq_history'),           # PM, Design, SCM, Admin

    # ---------------------------------------------------------------------------
    # Payment milestones — Finance (invoice/receive), PM (create), BD/PM (set amounts)
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/milestone/<int:milestone_pk>/invoice/', views.milestone_invoice,     name='milestone_invoice'),     # Finance only
    path('projects/<str:project_id>/milestone/<int:milestone_pk>/receive/', views.milestone_receive,     name='milestone_receive'),     # Finance only
    path('projects/<str:project_id>/milestones/create/',                    views.milestone_create,      name='milestone_create'),      # PM only
    path('projects/<str:project_id>/milestones/set-amounts/',               views.set_milestone_amounts, name='set_milestone_amounts'), # BD + PM
    path('projects/<str:project_id>/milestone/<int:milestone_pk>/receipt/new/', views_receipts.receipt_record, name='receipt_record'),  # FIN-M-B5-3: site BD, PM side, Finance (M1-M3, FR44); 404 while CLIENT_RECEIPTS_LIVE is off
    # FIN-M-B5-4a receipt page — Finance, the recorder, whoever may record on its milestone now; 403 CEO/Admin/others on the site; 404 while CLIENT_RECEIPTS_LIVE is off
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/',             views_receipts.receipt_detail,     name='receipt_detail'),
    # FIN-M-B5-4a confirm / query / reject / undo — active Finance (each writer's own rule); POST only
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/confirm/',     views_receipts.receipt_confirm,    name='receipt_confirm'),
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/query/',       views_receipts.receipt_query,      name='receipt_query'),
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/reject/',      views_receipts.receipt_reject,     name='receipt_reject'),
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/unconfirm/',   views_receipts.receipt_unconfirm,  name='receipt_unconfirm'),
    # FIN-M-B5-4a answer a query — the recorder, or whoever may record on the milestone now, never the asker; POST only
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/answer/',      views_receipts.receipt_answer,     name='receipt_answer'),
    # FIN-M-B5-4a open the proof — the receipt page's audience; a link signed per click, each open logged
    path('projects/<str:project_id>/receipt/<int:receipt_pk>/proof/',       views_receipts.receipt_proof_open, name='receipt_proof_open'),

    # OCF-B1 Order Confirmation form — read: the site's BD, PM side, Finance, CEO, Admin, System Admin; save (POST): the site's own BD only; 404 while ORDER_CONFIRMATION_LIVE is off
    path('projects/<str:project_id>/order-confirmation/', views_order_confirmation.order_confirmation_form, name='order_confirmation_form'),

    # ---------------------------------------------------------------------------
    # Project overview — all roles with access to the project
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/overview/', views.project_overview, name='project_overview'),
    # project_task_rows (SCHED-2d) — anyone who can see the site; GET only: every phase's rows as OOB tbodies, fetched on datesRescheduled
    path('projects/<str:project_id>/tasks/rows/', views.project_task_rows, name='project_task_rows'),
    # project_plan_summary (SCHED-2d) — anyone who can see the site; GET only: the plan summary line alone, fetched on datesRescheduled
    path('projects/<str:project_id>/plan-summary/', views.project_plan_summary, name='project_plan_summary'),

    # ---------------------------------------------------------------------------
    # Vendor orders (O2) — SCM records a Residential order and its first payment;
    # the order page is read-only. order_views.py, a separate module.
    # Keyed on the project's pk, not project_id: an order is not a project page.
    # ---------------------------------------------------------------------------
    path('projects/<int:project_pk>/orders/new/', order_views.vendor_order_create,
         name='vendor_order_create'),
    path('orders/<int:order_pk>/',                order_views.vendor_order_detail,
         name='vendor_order_detail'),
    # O2b — a site's order list, a further payment, and appended documents.
    path('projects/<int:project_pk>/orders/',     order_views.vendor_order_list,
         name='vendor_order_list'),
    path('orders/<int:order_pk>/payments/new/',   order_views.vendor_order_add_payment,
         name='vendor_order_add_payment'),
    path('orders/<int:order_pk>/documents/new/',  order_views.vendor_order_add_documents,
         name='vendor_order_add_documents'),
    # O3 — one order sized against sites from several groups and several tenders, and a
    # tender's own order list. The raise takes NO scope in its URL: the sizing basis is
    # the form's, and `?program=` only says which tender the page was entered from.
    path('orders/new-group/',                     order_views.vendor_order_create_group,
         name='vendor_order_create_group'),
    path('programs/<int:program_pk>/orders/',     order_views.program_vendor_order_list,
         name='program_vendor_order_list'),
    # O8a — the purchases & payments workspace: every PO / PI record (SCM, CEO, Admin,
    # System Admin, Finance), and SCM's two doors — record a PO / PI, raise a payment
    # against one. purchases_views.py; every rule it applies is order_views' own.
    path('purchases/',                            purchases_views.purchases_workspace,
         name='purchases_workspace'),
    path('purchases/new/',                        purchases_views.purchases_new,
         name='purchases_new'),
    path('purchases/pay/',                        purchases_views.purchases_pay,
         name='purchases_pay'),
    # O4 — the approval gate on a payment request. POST only; each action its own
    # endpoint, because each has its own predicate and its own mandatory reason.
    # Keyed on the PaymentRequest pk alone: a payment belongs to an order. The order page
    # posts here directly; O5's queue reaches the same views via payment_queue_action.
    path('payments/<int:payment_pk>/approve/',        order_views.payment_approve,
         name='payment_approve'),
    path('payments/<int:payment_pk>/hold/',           order_views.payment_hold,
         name='payment_hold'),
    path('payments/<int:payment_pk>/reject/',         order_views.payment_reject,
         name='payment_reject'),
    path('payments/<int:payment_pk>/hold/respond/',   order_views.payment_hold_respond,
         name='payment_hold_respond'),
    # O5 — the Finance payments queue. payment_views.py, a separate module. The queue's
    # approve / hold / reject go through payment_queue_action, which calls the O4 view
    # above unchanged and only swaps where it lands afterwards; mark-paid is Finance's.
    path('payments/',                                 payment_views.payment_queue,
         name='payment_queue'),
    path('payments/<int:payment_pk>/queue/<slug:action>/',
         payment_views.payment_queue_action, name='payment_queue_action'),
    path('payments/<int:payment_pk>/mark-paid/',      payment_views.payment_mark_paid,
         name='payment_mark_paid'),

    # ---------------------------------------------------------------------------
    # Webhooks — unauthenticated, no login required
    # ---------------------------------------------------------------------------
    path('webhooks/zoho/deal-closed/',        views.zoho_deal_closed_webhook, name='zoho_webhook'),
    path('webhooks/interakt/delivery/',        views.interakt_webhook,         name='interakt_webhook'),

    # ---------------------------------------------------------------------------
    # Task detail — all roles with access to the project
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/tasks/<int:task_id>/',
         views.task_detail, name='task_detail'),

    # ---------------------------------------------------------------------------
    # File uploads — project documents (any role with project access)
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/documents/upload/',
         views.upload_project_document, name='upload_project_document'),
    path('projects/<str:project_id>/documents/<int:doc_pk>/delete/',
         views.delete_project_document, name='delete_project_document'),   # Uploader or Admin only

    # ---------------------------------------------------------------------------
    # File uploads — task attachments (any role with project access)
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/tasks/<int:task_id>/attachments/upload/',
         views.upload_task_attachment, name='upload_task_attachment'),
    path('projects/<str:project_id>/tasks/<int:task_id>/attachments/<int:attach_pk>/delete/',
         views.delete_task_attachment, name='delete_task_attachment'),     # Uploader or Admin only

    # ---------------------------------------------------------------------------
    # Checklist completion — on the task detail page (role-match or PM/coordinator).
    # Item authoring/assignment lives under portal-admin/ (see below).
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/tasks/<int:task_id>/checklist/<int:item_id>/complete/',
         views.checklist_item_complete, name='checklist_item_complete'),              # Role-match or PM/coordinator
    # Task checklist PDF download — anyone who can see the site (task_detail's access)
    path('projects/<str:project_id>/tasks/<int:task_id>/checklist/pdf/',
         views.task_checklist_pdf, name='task_checklist_pdf'),

    # ---------------------------------------------------------------------------
    # Issues — any role with project access can raise; PM closes
    # ---------------------------------------------------------------------------
    path('projects/<str:project_id>/issues/create/',
         views.create_project_issue, name='create_project_issue'),
    path('projects/<str:project_id>/tasks/<int:task_id>/issues/create/',
         views.create_task_issue, name='create_task_issue'),
    path('issues/<int:issue_id>/',
         views.issue_detail, name='issue_detail'),
    path('issues/<int:issue_id>/update-status/',
         views.update_issue_status, name='update_issue_status'),    # Open → In Progress; requires assignee
    path('issues/<int:issue_id>/resolve/',
         views.resolve_issue, name='resolve_issue'),                # Anyone → Resolved; notifies PM
    path('issues/<int:issue_id>/close/',
         views.close_issue, name='close_issue'),                    # PM only; Resolved → Closed
    path('issues/<int:issue_id>/reopen/',
         views.reopen_issue, name='reopen_issue'),                  # PM only; Resolved → Open
    path('issues/<int:issue_id>/assign/',
         views.assign_issue, name='assign_issue'),

    # ---------------------------------------------------------------------------
    # Comments — all roles; one level of replies only
    # ---------------------------------------------------------------------------
    # Task comment (all roles)
    path('projects/<str:project_id>/tasks/<int:task_id>/comments/create/',
         views.create_task_comment, name='create_task_comment'),
    # Issue comment (all roles)
    path('issues/<int:issue_id>/comments/create/',
         views.create_issue_comment, name='create_issue_comment'),
    # Comment soft delete — author or Admin only
    path('comments/<int:comment_id>/delete/',
         views.delete_comment, name='delete_comment'),

    # ---------------------------------------------------------------------------
    # Activity logs
    # ---------------------------------------------------------------------------
    # Project activity timeline — all roles, PM isolation applies
    path('projects/<str:project_id>/timeline/',
         views.project_timeline, name='project_timeline'),
    # Portal-wide activity log — Admin only
    # NOTE: /portal/ prefix used instead of /admin/ because Django admin
    # intercepts all /admin/* URLs before the projects URLconf can match them
    path('portal/whatsapp-log/',
         views.admin_whatsapp_log, name='admin_whatsapp_log'),

    # ---------------------------------------------------------------------------
    # Admin Panel — portal-admin/ prefix (Admin role only)
    # ---------------------------------------------------------------------------
    path('portal-admin/settings/',                      views.admin_master_switches,    name='admin_master_switches'),
    path('portal-admin/users/',                         views.admin_user_management,    name='admin_user_management'),
    path('portal-admin/notification-prefs/',            views.admin_notification_prefs, name='admin_notification_prefs'),
    path('portal-admin/departments/',                   views.admin_departments,         name='admin_departments'),
    path('portal-admin/departments/<int:user_id>/edit/', views.admin_user_edit,          name='admin_user_edit'),
    path('portal-admin/send-records/',                  views.admin_send_records,        name='admin_send_records'),
    path('portal-admin/audit-log/',                     views.admin_audit_log,           name='admin_audit_log'),
    path('portal-admin/projects/',                      views.admin_project_list,        name='admin_project_list'),
    path('portal-admin/projects/<str:project_id>/assign-pm/', views.admin_assign_pm,      name='admin_assign_pm'),
    path('portal-admin/pm-handover/',                   views.admin_pm_handover,         name='admin_pm_handover'),   # PM-2: Admin only
    path('portal-admin/task-durations/',                views.admin_task_durations,      name='admin_task_durations'),
    path('portal-admin/users/<int:user_id>/reset-password/', views.admin_reset_password, name='admin_reset_password'),

    # Reusable Checklists — author name + items, assign to (task_name, project_type). Admin only.
    path('portal-admin/checklists/',                    views.admin_checklists,          name='admin_checklists'),
    path('portal-admin/checklists/create/',             views.admin_checklist_create,    name='admin_checklist_create'),
    path('portal-admin/checklists/<int:checklist_id>/',        views.admin_checklist_edit,   name='admin_checklist_edit'),
    path('portal-admin/checklists/<int:checklist_id>/update/', views.admin_checklist_update, name='admin_checklist_update'),
    path('portal-admin/checklists/<int:checklist_id>/delete/', views.admin_checklist_delete, name='admin_checklist_delete'),
    path('portal-admin/checklists/<int:checklist_id>/items/add/',                    views.admin_checklist_item_add,    name='admin_checklist_item_add'),
    path('portal-admin/checklists/<int:checklist_id>/items/<int:item_id>/edit/',     views.admin_checklist_item_edit,   name='admin_checklist_item_edit'),
    path('portal-admin/checklists/<int:checklist_id>/items/<int:item_id>/delete/',   views.admin_checklist_item_delete, name='admin_checklist_item_delete'),
    path('portal-admin/checklists/<int:checklist_id>/items/<int:item_id>/move/',     views.admin_checklist_item_move,   name='admin_checklist_item_move'),
    path('portal-admin/checklists/<int:checklist_id>/links/add/',                    views.admin_checklist_link_add,    name='admin_checklist_link_add'),
    path('portal-admin/checklists/<int:checklist_id>/links/<int:link_id>/delete/',   views.admin_checklist_link_delete, name='admin_checklist_link_delete'),

    # BOQ Item Master — catalogue BOQ line items reference. Deactivate only, no delete. Admin only.
    path('portal-admin/boq-items/',                        views.admin_boq_items,       name='admin_boq_items'),
    path('portal-admin/boq-items/add/',                    views.admin_boq_item_create, name='admin_boq_item_create'),
    path('portal-admin/boq-items/<int:item_id>/edit/',     views.admin_boq_item_edit,   name='admin_boq_item_edit'),
    path('portal-admin/boq-items/<int:item_id>/toggle/',   views.admin_boq_item_toggle, name='admin_boq_item_toggle'),

    # Notification templates (T2) — Admin only (T-1). Events list, one event, and per
    # channel its switch, live test, draft editor and version history. Every POST action
    # redirects back with a message.
    path('portal-admin/notifications/',
         notify_views.admin_notification_events, name='admin_notification_events'),
    path('portal-admin/notifications/<str:event_code>/',
         notify_views.admin_notification_event, name='admin_notification_event'),
    path('portal-admin/notifications/<str:event_code>/named-recipients/add/',
         notify_views.admin_notification_named_add, name='admin_notification_named_add'),  # NTF-DCG 5b, Admin only
    path('portal-admin/notifications/<str:event_code>/named-recipients/<int:pk>/remove/',
         notify_views.admin_notification_named_remove, name='admin_notification_named_remove'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/state/',
         notify_views.admin_notification_set_state, name='admin_notification_set_state'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/test/',
         notify_views.admin_notification_test_live, name='admin_notification_test_live'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/draft/create/',
         notify_views.admin_notification_draft_create, name='admin_notification_draft_create'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/draft/<int:pk>/',
         notify_views.admin_notification_draft, name='admin_notification_draft'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/draft/<int:pk>/save/',
         notify_views.admin_notification_draft_save, name='admin_notification_draft_save'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/draft/<int:pk>/test/',
         notify_views.admin_notification_draft_test, name='admin_notification_draft_test'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/draft/<int:pk>/activate/',
         notify_views.admin_notification_draft_activate, name='admin_notification_draft_activate'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/draft/<int:pk>/discard/',
         notify_views.admin_notification_draft_discard, name='admin_notification_draft_discard'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/versions/<int:pk>/',
         notify_views.admin_notification_version, name='admin_notification_version'),
    path('portal-admin/notifications/<str:event_code>/<str:channel>/versions/<int:pk>/restore/',
         notify_views.admin_notification_version_restore, name='admin_notification_version_restore'),

    # Warehouses (StockLocation). Deactivate only, no delete. Admin / System Admin / SCM
    # via permissions.user_can_manage_stock_locations — hence portal/, not portal-admin/.
    path('portal/warehouses/',                             views.stock_locations,       name='stock_locations'),
    path('portal/warehouses/add/',                         views.stock_location_create, name='stock_location_create'),
    path('portal/warehouses/<int:location_id>/edit/',      views.stock_location_edit,   name='stock_location_edit'),
    path('portal/warehouses/<int:location_id>/toggle/',    views.stock_location_toggle, name='stock_location_toggle'),

    # Redirect old activity-log URL to the new audit-log screen
    path('portal/activity-log/',
         RedirectView.as_view(pattern_name='admin_audit_log', permanent=False),
         name='portal_activity_log_redirect'),

    # ---------------------------------------------------------------------------
    # Sub Admin Panel — sub-admin/ prefix (Sub Admin role only)
    # ---------------------------------------------------------------------------
    path('sub-admin/projects/',      views.subadmin_projects,      name='subadmin_projects'),
    path('sub-admin/task-durations/', views.subadmin_task_durations, name='subadmin_task_durations'),
    path('sub-admin/departments/',   views.subadmin_departments,    name='subadmin_departments'),

    # ---------------------------------------------------------------------------
    # Task drill-down — due-date filters for PM, Design, SCM dashboards
    # ---------------------------------------------------------------------------
    # ---------------------------------------------------------------------------
    # My Documents — personal record-keeping sub-page
    # ---------------------------------------------------------------------------
    path('profile/documents/',    views.my_documents,    name='my_documents'),
    path('profile/change-password/', views.change_password, name='change_password'),
    path('design-submissions/<int:pk>/', views.design_submission_detail, name='design_submission_detail'),
    # O6: a redirect to the payment's row on its order page; the page itself is retired.
    path('projects/<str:project_id>/payment-requests/<int:request_id>/',
         views.payment_request_detail, name='payment_request_detail'),

    path('tasks/due-today/', views.tasks_drill_down, {'filter_type': 'due-today'}, name='tasks_due_today'),
    path('tasks/due-soon/',  views.tasks_drill_down, {'filter_type': 'due-soon'},  name='tasks_due_soon'),
    path('tasks/overdue/',   views.tasks_drill_down, {'filter_type': 'overdue'},   name='tasks_overdue'),

    # ---------------------------------------------------------------------------
    # Reports — read-only management reporting (report_views.py)
    # ---------------------------------------------------------------------------
    # NOTE the '/reports/' prefix, NOT '/admin/': Django's admin URLconf is mounted
    # first and would intercept anything under /admin/ before it reached this file.
    # CEO daily report — CEO / Admin / System Admin only
    path('reports/user-status/', report_views.ceo_daily_report,
         name='ceo_daily_report'),
    # Reports list (RPT-B2a) — CEO / Admin / System Admin, active login and profile
    path('reports/', report_pages.reports_home, name='reports_home'),
    # One report for one period (RPT-B2a) — the same three roles. AFTER user-status/ on
    # purpose: URLs match in order, so the Daily Report keeps its address and is never
    # taken for a report slug (which would 404).
    path('reports/<slug:slug>/', report_pages.report_detail, name='report_detail'),

    # ---------------------------------------------------------------------------
    # Delivery Challans — SCM Delivery Tracker (Day 9)
    # ---------------------------------------------------------------------------
    # Create DC — SCM only
    path('projects/<str:project_id>/delivery-challans/create/',
         views.create_delivery_challan, name='create_delivery_challan'),
    # DC detail — SCM, PM, SE, Admin
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/',
         views.delivery_challan_detail, name='delivery_challan_detail'),
    # DC-B3 — correct a challan after creation (SCM/Admin)
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/edit/',
         views.delivery_challan_edit, name='delivery_challan_edit'),
    # BOS-B1 — SCM confirms that all BOS is delivered, or undoes it (SCM, POST only)
    path('projects/<str:project_id>/bos-delivery/confirm/',
         views.bos_delivery_confirm, name='bos_delivery_confirm'),
    path('projects/<str:project_id>/bos-delivery/<int:confirmation_id>/undo/',
         views.bos_delivery_undo, name='bos_delivery_undo'),
    # SE GRN confirmation — SE only
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/grn/',
         views.confirm_grn, name='confirm_grn'),
    # SCM GRN override — SCM only
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/grn/override/',
         views.override_grn, name='override_grn'),
    # Raise issue against a specific DC — all roles with project access
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/issues/create/',
         views.create_delivery_issue, name='create_delivery_issue'),
    # DC-B2 — open a vendor challan document (detail audience; withdrawn: SCM/Admin)
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/documents/<int:attachment_id>/',
         views.delivery_challan_attachment_open, name='delivery_challan_attachment_open'),
    # STOR-B1a — open a task file / project document / checklist photo through a 300 s
    # signed link (site viewers and the uploader; deleted files Admin / System Admin)
    path('files/<str:kind>/<int:pk>/', views.file_open, name='file_open'),
    # DC-B2 — withdraw a challan document (SCM/Admin, POST only)
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/documents/<int:attachment_id>/withdraw/',
         views.delivery_challan_attachment_withdraw,
         name='delivery_challan_attachment_withdraw'),
    # DG-B — open a GRN damage photo (project viewers; withdrawn: SCM/Admin)
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/damage-photos/<int:photo_id>/',
         views.dc_damage_photo_open, name='dc_damage_photo_open'),
    # DG-B — withdraw a GRN damage photo (SCM/Admin, POST only)
    path('projects/<str:project_id>/delivery-challans/<int:dc_id>/damage-photos/<int:photo_id>/withdraw/',
         views.dc_damage_photo_withdraw, name='dc_damage_photo_withdraw'),

    # ---------------------------------------------------------------------------
    # Approvals S2a — material approval before an order (approval_views.py)
    # ---------------------------------------------------------------------------
    # Every write goes through approvals.py; each POST view calls one entry point.
    # '/approvals/', never '/admin/': Django's admin URLconf would intercept it.
    path('approvals/',                               approval_views.approval_list,
         name='approval_list'),
    path('approvals/new/',                           approval_views.approval_create,
         name='approval_create'),
    # Approvals 2c — the aging list (SCM, CEO, Admin, System Admin). Read-only.
    path('approvals/aging/',                         approval_views.approval_aging,
         name='approval_aging'),
    path('approvals/<int:approval_pk>/',             approval_views.approval_detail,
         name='approval_detail'),
    path('approvals/<int:approval_pk>/resubmit/',    approval_views.approval_resubmit,
         name='approval_resubmit'),
    path('approvals/<int:approval_pk>/withdraw/',    approval_views.approval_withdraw,
         name='approval_withdraw'),
    path('approvals/<int:approval_pk>/request-payment/', approval_views.approval_bill_payment, name='approval_bill_payment'),  # Payments 5b: SCM forwards an approved bill to Finance
    path('approvals/steps/<int:step_pk>/decide/',    approval_views.approval_decide,
         name='approval_decide'),
    path('approvals/steps/<int:step_pk>/proxy/',     approval_views.approval_record_proxy,
         name='approval_record_proxy'),
    path('approvals/steps/<int:step_pk>/reassign/',  approval_views.approval_reassign,
         name='approval_reassign'),
    # Approvals 3b — PO/PI records covered by an approved pre-order request. POST only.
    path('approvals/<int:approval_pk>/links/',       approval_views.approval_link_order,
         name='approval_link_order'),
    path('approvals/links/<int:link_pk>/remove/',    approval_views.approval_unlink_order,
         name='approval_unlink_order'),

    # ---------------------------------------------------------------------------
    # GRN-V0 — THROWAWAY unboxing-video prototype (video_proto.py). Every route answers
    # 404 while VIDEO_PROTO_ENABLED is off; otherwise Admin role + VIDEO_PROTO_TESTERS only.
    # No menu link. Delete these routes with the prototype after the field test.
    # ---------------------------------------------------------------------------
    # Recording page — Admin role or a named tester
    path('video-proto/',             video_proto.video_proto_page,        name='video_proto_page'),
    # Signed upload URL for the caller's own folder — Admin role or a named tester, POST JSON
    path('video-proto/sign-upload/', video_proto.video_proto_sign_upload, name='video_proto_sign_upload'),
    # Signed 300 s read URL for the caller's own upload — Admin role or a named tester, POST JSON
    path('video-proto/sign-read/',   video_proto.video_proto_sign_read,   name='video_proto_sign_read'),
    # One ActivityLog line per try — Admin role or a named tester, POST JSON
    path('video-proto/log/',         video_proto.video_proto_log,         name='video_proto_log'),
    # Results table — Admin role or a named tester (Q1), read-only
    path('video-proto/results/',     video_proto.video_proto_results,     name='video_proto_results'),
    # Play one stored video through a fresh signed link — Admin role or a named tester
    path('video-proto/play/',        video_proto.video_proto_play,        name='video_proto_play'),
]
