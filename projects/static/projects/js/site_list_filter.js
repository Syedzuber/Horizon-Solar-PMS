/*
 * DW-10 — the tender / status / Site ID filter on the designer's site lists.
 * Markup: projects/design/_site_list_filter.html. Server side: projects/site_list_filter.py.
 *
 * Plain script, no Alpine: My design sites does not load Alpine, and the bar must work the
 * same on both pages. It filters the rows already in the page and never fetches anything.
 *
 * THE MATCH RULE IS REPEATED in site_list_filter_context() (for the counts the server
 * renders first). Tender AND status AND search; "Open" is every group in data-open-groups;
 * a row with no group (Residential) matches status "All" only.
 *
 * Rows are hidden with Bootstrap's d-none, not the hidden attribute: a .d-flex header would
 * win over [hidden] (both !important, and the utilities come later in the stylesheet).
 *
 * The choice is written back with replaceState, as on the Head's sites list: refresh, Back
 * to this page and a shared link reopen it (the server reads it back), and filter clicks
 * do not pile up in the history.
 */
(function () {
  'use strict';

  function init(bar) {
    var list = document.querySelector(bar.dataset.target);
    if (!list) { return; }
    var rows = Array.prototype.slice.call(list.querySelectorAll('[data-site-row]'));
    var openGroups = (bar.dataset.openGroups || '').split(' ');
    var input = bar.querySelector('[data-filter-q]');
    var state = {tender: bar.dataset.tender || '', status: bar.dataset.status || ''};

    function inTender(row) { return !state.tender || row.dataset.tender === state.tender; }
    function inStatus(row, status) {
      if (!status) { return true; }
      if (status === 'open') { return openGroups.indexOf(row.dataset.group) !== -1; }
      return row.dataset.group === status;
    }
    function inSearch(row, needle) { return !needle || row.dataset.search.indexOf(needle) !== -1; }

    function press(button, active) {
      button.classList.toggle('btn-brand', active);
      button.classList.toggle('btn-outline-secondary', !active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    }

    function syncUrl() {
      var params = new URLSearchParams(window.location.search);
      var values = {tender: state.tender, status: state.status, q: input.value.trim()};
      Object.keys(values).forEach(function (key) {
        if (values[key]) { params.set(key, values[key]); } else { params.delete(key); }
      });
      var query = params.toString();
      window.history.replaceState(null, '', window.location.pathname +
        (query ? '?' + query : '') + window.location.hash);
    }

    function apply() {
      var needle = input.value.trim().toLowerCase();
      var shown = 0;
      rows.forEach(function (row) {
        var visible = inTender(row) && inStatus(row, state.status) && inSearch(row, needle);
        row.classList.toggle('d-none', !visible);
        if (visible) { shown += 1; }
      });

      bar.querySelectorAll('[data-filter-tender]').forEach(function (button) {
        press(button, button.dataset.filterTender === state.tender);
      });
      // The status counts follow the chosen tender (F3), not the search.
      bar.querySelectorAll('[data-filter-status]').forEach(function (button) {
        var key = button.dataset.filterStatus;
        var count = rows.filter(function (row) { return inTender(row) && inStatus(row, key); }).length;
        var active = key === state.status;
        button.querySelector('[data-count]').textContent = count;
        press(button, active);
        // Greyed out, not hidden, so the row does not jump about (F2).
        button.disabled = count === 0 && !active;
      });

      bar.querySelector('[data-filter-shown]').textContent = shown;
      bar.querySelector('[data-filter-empty]').classList.toggle('d-none', shown !== 0);

      // Dashboard section headers (Tenders / EPC Residential): count what is visible below
      // each, and hide one with nothing left under it.
      var section = null;
      var counts = [];
      list.querySelectorAll('[data-site-section], [data-site-row]').forEach(function (el) {
        if (el.hasAttribute('data-site-section')) {
          section = {el: el, visible: 0};
          counts.push(section);
        } else if (section && !el.classList.contains('d-none')) {
          section.visible += 1;
        }
      });
      counts.forEach(function (s) {
        s.el.classList.toggle('d-none', s.visible === 0);
        var span = s.el.querySelector('[data-section-count]');
        if (span) { span.textContent = '(' + s.visible + ')'; }
      });

      syncUrl();
    }

    bar.querySelectorAll('[data-filter-tender]').forEach(function (button) {
      button.addEventListener('click', function () { state.tender = button.dataset.filterTender; apply(); });
    });
    bar.querySelectorAll('[data-filter-status]').forEach(function (button) {
      button.addEventListener('click', function () { state.status = button.dataset.filterStatus; apply(); });
    });
    bar.querySelectorAll('[data-filter-clear]').forEach(function (button) {
      button.addEventListener('click', function () {
        state.tender = ''; state.status = ''; input.value = ''; apply();
      });
    });
    input.addEventListener('input', apply);

    bar.classList.remove('d-none');
    apply();
  }

  function start() { document.querySelectorAll('[data-site-filter]').forEach(init); }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
