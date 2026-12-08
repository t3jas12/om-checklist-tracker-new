/**
 * Solar Liquid-Glass Analytics Dashboard
 * Renders Overview, Generation, Compliance, and Inverters tabs from live DGPR & Checklist data.
 */
(function (global) {
  'use strict';

  const CAT_COLORS = ['var(--cat-1)', 'var(--cat-2)', 'var(--cat-3)', 'var(--cat-4)', 'var(--cat-5)'];

  function fmtNum(v, dec = 1) {
    return Number(v || 0).toLocaleString('en-US', {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec,
    });
  }

  function fmtInt(v) {
    return Math.round(v || 0).toLocaleString('en-US');
  }

  function deltaBadge(cur, prev, unit, upIsGood = true, label = 'vs prior period') {
    if (!prev) {
      return `<span class="ixd-delta"><span class="vs">No prior baseline</span></span>`;
    }
    const diff = cur - prev;
    if (Math.abs(diff) < 0.01) {
      return `<span class="ixd-delta"><span class="vs">No change ${label}</span></span>`;
    }
    const pct = ((diff / prev) * 100).toFixed(1);
    const good = (diff > 0) === upIsGood;
    const sign = diff > 0 ? '+' : '';
    return `<span class="ixd-delta ${good ? 'good' : 'bad'}">${sign}${pct}% <span class="vs">${unit ? `(${sign}${fmtNum(diff, 1)} ${unit})` : label}</span></span>`;
  }

  class SolarAnalyticsApp {
    constructor(root, initialData) {
      this.root = root;
      this.data = initialData;
      this.activeTab = 'overview';
      this.barMetric = 'gen_mwh'; // 'gen_mwh' | 'net_billed_mwh' | 'specific_yield'
      this.selectedSiteIdx = null;
      this.selectedRange = initialData.range_days || 30;
      this.customStart = initialData.start_date || '';
      this.customEnd = initialData.end_date || '';
      this.isCustomRange = Boolean(initialData.custom_range);
      this.showCalendar = false;
      this.calNavView = 'days'; // 'days' | 'months' | 'years'
      this.calMonth = this._parseIso(initialData.end_date) || new Date();
      this.calYearAnchor = this.calMonth.getFullYear();
      this.calRange = {
        from: this._parseIso(initialData.start_date),
        to: this._parseIso(initialData.end_date),
      };
      this.selectedSiteId = '';
      this.invMonth = initialData.inv_month || '';
      this.invSort = 'sr_no'; // 'sr_no' | 'pct_desc' | 'pct_asc'
      this.cmp = {
        mode: 'year',
        year: initialData.year || new Date().getFullYear(),
        month: 9,
        quarter: 4,
        half: 2,
        from: 7,
        to: 9,
        years: 5,
      };

      this.viewEl = root.querySelector('[data-ixd-view]');
      this.tabsWrap = root.querySelector('[data-ixd-tabs]');
      this.pillEl = root.querySelector('[data-ixd-pill]');
      this.siteSelect = root.querySelector('[data-ixd-site-select]');
      this.frostInput = root.querySelector('[data-ixd-frost]');
      this.themeBtn = root.querySelector('[data-ixd-theme-btn]');

      this._bindChrome();
      this._placePill();
      this.render();
    }

    _bindChrome() {
      if (this.tabsWrap) {
        this.tabsWrap.querySelectorAll('button[data-tab]').forEach((btn) => {
          btn.addEventListener('click', () => {
            const tab = btn.getAttribute('data-tab');
            if (!tab || tab === this.activeTab) return;
            this.activeTab = tab;
            this.tabsWrap.querySelectorAll('button[data-tab]').forEach((b) => {
              b.setAttribute('aria-current', b === btn ? 'page' : 'false');
            });
            this._placePill();
            this.render();
          });
        });
      }

      if (this.siteSelect) {
        this.siteSelect.addEventListener('change', () => {
          this.selectedSiteId = this.siteSelect.value;
          this._fetchData();
        });
      }

      if (this.frostInput) {
        this.frostInput.addEventListener('input', () => {
          this.root.style.setProperty('--frost', this.frostInput.value);
        });
      }

      const syncLocalThemeUi = (theme) => {
        const isDark = theme === 'dark';
        this.root.setAttribute('data-theme', isDark ? 'dark' : 'light');
        if (this.themeBtn) {
          this.themeBtn.setAttribute('aria-label', isDark ? 'Switch to light glass' : 'Switch to dark glass');
          this.themeBtn.textContent = isDark ? '☀' : '☾';
        }
      };

      const initialTheme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
      syncLocalThemeUi(initialTheme);

      if (this.themeBtn) {
        this.themeBtn.addEventListener('click', () => {
          const isDark = this.root.getAttribute('data-theme') === 'dark';
          const next = isDark ? 'light' : 'dark';
          if (typeof global.__omSetTheme === 'function') {
            global.__omSetTheme(next, true);
          } else {
            syncLocalThemeUi(next);
          }
        });
      }

      global.addEventListener('om-theme-change', (ev) => {
        if (ev && ev.detail && ev.detail.theme) {
          syncLocalThemeUi(ev.detail.theme);
        }
      });

      global.addEventListener('resize', () => this._placePill());
    }

    _placePill() {
      if (!this.tabsWrap || !this.pillEl) return;
      const activeBtn = this.tabsWrap.querySelector('button[aria-current="page"]');
      if (!activeBtn) return;
      this.pillEl.style.width = `${activeBtn.offsetWidth}px`;
      this.pillEl.style.transform = `translateX(${activeBtn.offsetLeft - 4}px)`;
    }

    async _fetchData() {
      const params = new URLSearchParams({
        range: String(this.selectedRange),
        cmp_mode: this.cmp.mode,
        cmp_year: String(this.cmp.year),
        cmp_month: String(this.cmp.month),
        cmp_quarter: String(this.cmp.quarter),
        cmp_half: String(this.cmp.half),
        cmp_from: String(this.cmp.from),
        cmp_to: String(this.cmp.to),
        cmp_years: String(this.cmp.years),
      });
      if (this.selectedSiteId) params.set('site', this.selectedSiteId);
      if (this.invMonth) params.set('inv_month', this.invMonth);
      if (this.isCustomRange && this.customStart && this.customEnd) {
        params.set('start_date', this.customStart);
        params.set('end_date', this.customEnd);
      }
      try {
        const res = await fetch(`/api/analytics/?${params.toString()}`);
        if (!res.ok) return;
        this.data = await res.json();
        this.selectedSiteIdx = null;
        this.render();
      } catch (_err) {
        // Keep current data on transient error
      }
    }

    _parseIso(str) {
      if (!str || !/^\d{4}-\d{2}-\d{2}$/.test(str)) return null;
      const [y, m, d] = str.split('-').map(Number);
      return new Date(y, m - 1, d);
    }

    _toIso(dt) {
      if (!dt) return '';
      const y = dt.getFullYear();
      const m = String(dt.getMonth() + 1).padStart(2, '0');
      const d = String(dt.getDate()).padStart(2, '0');
      return `${y}-${m}-${d}`;
    }

    _sameDay(a, b) {
      return Boolean(a && b && a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate());
    }

    _renderCalendarPopoverHtml() {
      const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
      const WEEKDAYS = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];
      const disp = this.calMonth || new Date();
      const dispYear = disp.getFullYear();
      const dispMonth = disp.getMonth();
      const today = new Date();

      const first = new Date(dispYear, dispMonth, 1);
      const start = new Date(first);
      start.setDate(1 - first.getDay());
      const cells = Array.from({ length: 42 }, (_, i) => {
        const d = new Date(start);
        d.setDate(start.getDate() + i);
        return d;
      });

      const from = this.calRange.from;
      const to = this.calRange.to;
      const hasFullRange = Boolean(from && to && !this._sameDay(from, to));
      const fromT = from ? new Date(from.getFullYear(), from.getMonth(), from.getDate()).getTime() : 0;
      const toT = to ? new Date(to.getFullYear(), to.getMonth(), to.getDate()).getTime() : 0;
      const loT = Math.min(fromT, toT);
      const hiT = Math.max(fromT, toT);

      let bodyHtml = '';
      if (this.calNavView === 'days') {
        bodyHtml = `
          <div class="ixd-cal-weekdays">${WEEKDAYS.map((w) => `<span>${w}</span>`).join('')}</div>
          <div class="ixd-cal-days">
            ${cells
              .map((dt) => {
                const t = dt.getTime();
                const isStart = this._sameDay(dt, from);
                const isEnd = this._sameDay(dt, to);
                const isSel = isStart || isEnd;
                const inRange = hasFullRange && t > loT && t < hiT;
                const outside = dt.getMonth() !== dispMonth;
                const isToday = this._sameDay(dt, today);
                let bandHtml = '';
                if (hasFullRange && (inRange || isStart || isEnd)) {
                  const bandCls = isStart ? (fromT <= toT ? 'start' : 'end') : isEnd ? (fromT <= toT ? 'end' : 'start') : 'mid';
                  bandHtml = `<span class="ixd-cal-band ${bandCls}"></span>`;
                }
                return `<div class="ixd-cal-cell">
                  ${bandHtml}
                  <button type="button" class="ixd-cal-day ${outside ? 'outside' : ''} ${isSel ? 'selected' : ''} ${isToday ? 'today' : ''}" data-cal-day="${this._toIso(dt)}">${dt.getDate()}</button>
                </div>`;
              })
              .join('')}
          </div>
        `;
      } else if (this.calNavView === 'months') {
        bodyHtml = `
          <div class="ixd-cal-pick-grid">
            ${MONTHS.map(
              (m, idx) =>
                `<button type="button" class="ixd-cal-pick-btn ${idx === dispMonth ? 'active' : ''}" data-cal-pick-month="${idx}">${m.slice(0, 3)}</button>`
            ).join('')}
          </div>
        `;
      } else {
        const y0 = this.calYearAnchor - 5;
        bodyHtml = `
          <div class="ixd-cal-head" style="margin-bottom:4px;">
            <button type="button" class="ixd-cal-nav-btn" data-cal-decade="-12" aria-label="Previous years">‹</button>
            <span style="font-size:11px;color:var(--muted);font-weight:700;">${y0} – ${y0 + 11}</span>
            <button type="button" class="ixd-cal-nav-btn" data-cal-decade="12" aria-label="Next years">›</button>
          </div>
          <div class="ixd-cal-pick-grid">
            ${Array.from({ length: 12 }, (_, i) => y0 + i)
              .map(
                (yr) =>
                  `<button type="button" class="ixd-cal-pick-btn ${yr === dispYear ? 'active' : ''}" data-cal-pick-year="${yr}">${yr}</button>`
              )
              .join('')}
          </div>
        `;
      }

      const fmtShort = (d) =>
        d ? d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: '2-digit' }) : '—';
      const rangeSummary = from ? (to ? `${fmtShort(from)} → ${fmtShort(to)}` : `${fmtShort(from)} → Pick end`) : 'Pick start date';

      return `
        <div class="ixd-cal-popover" data-ixd-cal-popover>
          <div class="ixd-cal-head">
            <button type="button" class="ixd-cal-nav-btn" data-cal-step="-1" aria-label="Previous month">‹</button>
            <div class="ixd-cal-title-group">
              <button type="button" class="ixd-cal-title-btn ${this.calNavView === 'months' ? 'active' : ''}" data-cal-view="months">${MONTHS[dispMonth]}</button>
              <span class="ixd-cal-sep">|</span>
              <button type="button" class="ixd-cal-title-btn ${this.calNavView === 'years' ? 'active' : ''}" data-cal-view="years">${dispYear}</button>
            </div>
            <button type="button" class="ixd-cal-nav-btn" data-cal-step="1" aria-label="Next month">›</button>
          </div>
          ${bodyHtml}
          <div class="ixd-cal-foot">
            <span>${rangeSummary}</span>
            <div class="ixd-cal-actions">
              <button type="button" class="ixd-cal-clear" data-cal-clear>Clear</button>
              <button type="button" class="ixd-cal-btn" data-ixd-cal-apply ${from ? '' : 'disabled style="opacity:0.45;cursor:not-allowed;"'}>Apply</button>
            </div>
          </div>
        </div>
      `;
    }

    _rangeToolbarHtml(title, subtitle) {
      const ranges = [7, 14, 30, 90];
      return `
        <header class="ixd-toolbar">
          <div>
            <h1>${title}</h1>
            <p>${subtitle} • ${this.data.period_label}</p>
          </div>
          <div class="ixd-controls">
            <div class="ixd-cal-anchor">
              <div class="ixd-seg ixd-glass" role="group" aria-label="Date range" data-ixd-range-seg>
                ${ranges
                  .map(
                    (r) =>
                      `<button type="button" data-range="${r}" aria-pressed="${!this.isCustomRange && this.selectedRange === r}">${r}d</button>`
                  )
                  .join('')}
                <button type="button" data-cal-toggle aria-pressed="${this.isCustomRange || this.showCalendar}">📅 Calendar</button>
              </div>
              ${this.showCalendar ? this._renderCalendarPopoverHtml() : ''}
            </div>
          </div>
        </header>
      `;
    }

    _bindRangeButtons() {
      const seg = this.viewEl.querySelector('[data-ixd-range-seg]');
      if (seg) {
        seg.querySelectorAll('button[data-range]').forEach((btn) => {
          btn.addEventListener('click', () => {
            const r = parseInt(btn.getAttribute('data-range'), 10);
            if (!r || (!this.isCustomRange && r === this.selectedRange && !this.invMonth)) return;
            this.isCustomRange = false;
            this.showCalendar = false;
            this.selectedRange = r;
            if (this.activeTab === 'inverters') this.invMonth = '';
            this._fetchData();
          });
        });

        const calToggle = seg.querySelector('[data-cal-toggle]');
        if (calToggle) {
          calToggle.addEventListener('click', (e) => {
            e.stopPropagation();
            this.showCalendar = !this.showCalendar;
            this.calNavView = 'days';
            this.render();
          });
        }
      }

      const pop = this.viewEl.querySelector('[data-ixd-cal-popover]');
      if (!pop) return;

      pop.querySelectorAll('[data-cal-step]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const offset = parseInt(btn.getAttribute('data-cal-step'), 10);
          this.calMonth = new Date(this.calMonth.getFullYear(), this.calMonth.getMonth() + offset, 1);
          this.calNavView = 'days';
          this.render();
        });
      });

      pop.querySelectorAll('[data-cal-view]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const v = btn.getAttribute('data-cal-view');
          this.calNavView = this.calNavView === v ? 'days' : v;
          if (this.calNavView === 'years') this.calYearAnchor = this.calMonth.getFullYear();
          this.render();
        });
      });

      pop.querySelectorAll('[data-cal-pick-month]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const m = parseInt(btn.getAttribute('data-cal-pick-month'), 10);
          this.calMonth = new Date(this.calMonth.getFullYear(), m, 1);
          this.calNavView = 'days';
          this.render();
        });
      });

      pop.querySelectorAll('[data-cal-decade]').forEach((btn) => {
        btn.addEventListener('click', () => {
          this.calYearAnchor += parseInt(btn.getAttribute('data-cal-decade'), 10);
          this.render();
        });
      });

      pop.querySelectorAll('[data-cal-pick-year]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const y = parseInt(btn.getAttribute('data-cal-pick-year'), 10);
          this.calMonth = new Date(y, this.calMonth.getMonth(), 1);
          this.calNavView = 'months';
          this.render();
        });
      });

      pop.querySelectorAll('[data-cal-day]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const picked = this._parseIso(btn.getAttribute('data-cal-day'));
          if (!picked) return;
          const { from, to } = this.calRange;
          if (!from || (from && to)) {
            this.calRange = { from: picked, to: undefined };
          } else if (picked.getTime() < from.getTime()) {
            this.calRange = { from: picked, to: from };
          } else {
            this.calRange = { from, to: picked };
          }
          if (picked.getMonth() !== this.calMonth.getMonth() || picked.getFullYear() !== this.calMonth.getFullYear()) {
            this.calMonth = new Date(picked.getFullYear(), picked.getMonth(), 1);
          }
          this.render();
        });
      });

      const calClear = pop.querySelector('[data-cal-clear]');
      if (calClear) {
        calClear.addEventListener('click', () => {
          this.calRange = { from: undefined, to: undefined };
          this.isCustomRange = false;
          this.render();
        });
      }

      const calApply = pop.querySelector('[data-ixd-cal-apply]');
      if (calApply) {
        calApply.addEventListener('click', () => {
          const from = this.calRange.from;
          const to = this.calRange.to || from;
          if (!from) return;
          this.customStart = this._toIso(from);
          this.customEnd = this._toIso(to);
          this.isCustomRange = true;
          this.showCalendar = false;
          if (this.activeTab === 'inverters') this.invMonth = '';
          this._fetchData();
        });
      }
    }

    render() {
      if (!this.viewEl) return;
      if (this.activeTab === 'overview') this._renderOverview();
      else if (this.activeTab === 'generation') this._renderGeneration();
      else if (this.activeTab === 'compliance') this._renderCompliance();
      else if (this.activeTab === 'inverters') this._renderInverters();
      this._bindRangeButtons();
    }

    _renderOverview() {
      const s = this.data.summary;
      const sites = this.data.sites || [];
      const pct = Math.min(100, Math.max(0, s.target_pct || 0));
      const r = 50;
      const circ = 2 * Math.PI * r;
      const dash = ((pct / 100) * circ).toFixed(2);

      const metricLabels = {
        gen_mwh: { label: 'Inverter Gen (MWh)', unit: 'MWh' },
        net_billed_mwh: { label: 'Net Billed (MWh)', unit: 'MWh' },
        specific_yield: { label: 'Specific Yield (kWh/kWp)', unit: 'kWh/kWp' },
      };

      const maxSiteVal = Math.max(...sites.map((x) => x[this.barMetric] || 0), 1);
      const totalBarVal = sites.reduce((acc, x) => acc + (x[this.barMetric] || 0), 0);
      const activeSite = this.selectedSiteIdx !== null ? sites[this.selectedSiteIdx] : null;

      // Monthly / Multi-Year comparison
      const cmpData = this.data.comparison || {
        mode: 'year',
        title: `Monthly Generation (${this.data.year})`,
        subtitle: `Jan – Dec ${this.data.year}`,
        bars: (this.data.monthly || []).map((m) => ({
          label: m.label || m.month,
          total_mwh: m.total_mwh || 0,
          net_billed_mwh: m.net_billed_mwh || 0,
          avg_irr: m.avg_irr || 0,
        })),
      };
      const cmpBars = cmpData.bars || [];
      const maxCmp = Math.max(...cmpBars.map((b) => b.total_mwh || 0), 1);
      const monthNames = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      const monthOpts = (sel) =>
        monthNames.map((n, i) => `<option value="${i + 1}" ${sel === i + 1 ? 'selected' : ''}>${n}</option>`).join('');
      const anchorYear = this.data.year || new Date().getFullYear();
      const availYears = Array.isArray(this.data.available_years) && this.data.available_years.length
        ? this.data.available_years
        : [anchorYear, anchorYear - 1, anchorYear - 2, anchorYear - 3, anchorYear - 4];
      const yearOpts = availYears
        .map((y) => `<option value="${y}" ${this.cmp.year === y ? 'selected' : ''}>${y}</option>`)
        .join('');

      const monthlyGenerationCardHtml = `
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>${cmpData.title}</h2>
                  <p class="sub">${cmpData.subtitle}</p>
                </div>
              </div>
              <div class="ixd-cmp-tools">
                <select class="ixd-cmp-select" data-ixd-cmp="mode" aria-label="Comparison mode">
                  <option value="year" ${this.cmp.mode === 'year' ? 'selected' : ''}>Monthly (Full Year)</option>
                  <option value="month_yoy" ${this.cmp.mode === 'month_yoy' ? 'selected' : ''}>Same Month Across Years</option>
                  <option value="quarter_yoy" ${this.cmp.mode === 'quarter_yoy' ? 'selected' : ''}>Quarter Across Years</option>
                  <option value="half_yoy" ${this.cmp.mode === 'half_yoy' ? 'selected' : ''}>Half-Year Across Years</option>
                  <option value="custom_yoy" ${this.cmp.mode === 'custom_yoy' ? 'selected' : ''}>Custom Range Across Years</option>
                </select>
                ${
                  this.cmp.mode === 'year'
                    ? `<select class="ixd-cmp-select" data-ixd-cmp="year" aria-label="Select year">${yearOpts}</select>`
                    : ''
                }
                ${
                  this.cmp.mode === 'month_yoy'
                    ? `<select class="ixd-cmp-select" data-ixd-cmp="month" aria-label="Select month">${monthOpts(this.cmp.month)}</select>`
                    : ''
                }
                ${
                  this.cmp.mode === 'quarter_yoy'
                    ? `<select class="ixd-cmp-select" data-ixd-cmp="quarter" aria-label="Select quarter">
                        <option value="1" ${this.cmp.quarter === 1 ? 'selected' : ''}>Q1 (Jan–Mar)</option>
                        <option value="2" ${this.cmp.quarter === 2 ? 'selected' : ''}>Q2 (Apr–Jun)</option>
                        <option value="3" ${this.cmp.quarter === 3 ? 'selected' : ''}>Q3 (Jul–Sep)</option>
                        <option value="4" ${this.cmp.quarter === 4 ? 'selected' : ''}>Q4 (Oct–Dec)</option>
                      </select>`
                    : ''
                }
                ${
                  this.cmp.mode === 'half_yoy'
                    ? `<select class="ixd-cmp-select" data-ixd-cmp="half" aria-label="Select half year">
                        <option value="1" ${this.cmp.half === 1 ? 'selected' : ''}>H1 (Jan–Jun)</option>
                        <option value="2" ${this.cmp.half === 2 ? 'selected' : ''}>H2 (Jul–Dec)</option>
                      </select>`
                    : ''
                }
                ${
                  this.cmp.mode === 'custom_yoy'
                    ? `<select class="ixd-cmp-select" data-ixd-cmp="from" aria-label="From month">${monthOpts(this.cmp.from)}</select>
                       <span style="font-size:11px;color:var(--muted);">to</span>
                       <select class="ixd-cmp-select" data-ixd-cmp="to" aria-label="To month">${monthOpts(this.cmp.to)}</select>`
                    : ''
                }
                ${
                  this.cmp.mode !== 'year'
                    ? `<select class="ixd-cmp-select" data-ixd-cmp="years" aria-label="Years to compare">
                        <option value="2" ${this.cmp.years === 2 ? 'selected' : ''}>Last 2 Years</option>
                        <option value="3" ${this.cmp.years === 3 ? 'selected' : ''}>Last 3 Years</option>
                        <option value="5" ${this.cmp.years === 5 ? 'selected' : ''}>Last 5 Years</option>
                        <option value="10" ${this.cmp.years === 10 ? 'selected' : ''}>Last 10 Years</option>
                      </select>`
                    : ''
                }
              </div>
              <div class="ixd-b-chart" style="height:168px;">
                ${cmpBars
                  .map((b) => {
                    const h = b.total_mwh > 0 ? Math.max(6, Math.round((b.total_mwh / maxCmp) * 100)) : 2;
                    return `<div class="ixd-b-col" title="${b.label}: ${fmtNum(b.total_mwh, 2)} MWh (Net: ${fmtNum(b.net_billed_mwh, 2)} MWh)">
                      ${b.total_mwh > 0 ? `<span class="ixd-b-val-top">${fmtNum(b.total_mwh, 1)}</span>` : ''}
                      <div class="ixd-b-bar" style="height:${h}%; max-width:28px;"></div>
                    </div>`;
                  })
                  .join('')}
              </div>
              <div class="ixd-b-axis">
                ${cmpBars.map((b) => `<span>${b.label}</span>`).join('')}
              </div>
              <details class="twin">
                <summary>Show comparison table</summary>
                <table>
                  <thead>
                    <tr><th>Period</th><th>Gen (MWh)</th><th>Net Billed (MWh)</th><th>Avg Irr (kWh/m²)</th></tr>
                  </thead>
                  <tbody>
                    ${cmpBars
                      .map(
                        (b) =>
                          `<tr><td>${b.label}</td><td>${fmtNum(b.total_mwh, 2)}</td><td>${fmtNum(b.net_billed_mwh, 2)}</td><td>${fmtNum(b.avg_irr, 2)}</td></tr>`
                      )
                      .join('')}
                  </tbody>
                </table>
              </details>
            </article>
      `;

      const siteComparisonCardHtml = `
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Site Comparison</h2>
                  <p class="sub">Click or hover a bar to inspect site figures</p>
                </div>
                <div class="ixd-seg ixd-glass" role="group" data-ixd-bar-metric>
                  <button type="button" data-metric="gen_mwh" aria-pressed="${this.barMetric === 'gen_mwh'}">Gen (MWh)</button>
                  <button type="button" data-metric="net_billed_mwh" aria-pressed="${this.barMetric === 'net_billed_mwh'}">Net Billed</button>
                  <button type="button" data-metric="specific_yield" aria-pressed="${this.barMetric === 'specific_yield'}">Yield</button>
                </div>
              </div>
              <div class="ixd-b-cap">
                <span>${metricLabels[this.barMetric].label}</span>
                <span>${activeSite ? activeSite.name : 'Fleet Total'} <b>${fmtNum(activeSite ? activeSite[this.barMetric] : totalBarVal, 2)} ${metricLabels[this.barMetric].unit}</b></span>
              </div>
              <div class="ixd-b-chart" data-ixd-site-bars>
                ${
                  sites.length
                    ? sites
                        .map((site, idx) => {
                          const hPct = Math.max(4, Math.round(((site[this.barMetric] || 0) / maxSiteVal) * 100));
                          return `<div class="ixd-b-col ${this.selectedSiteIdx === idx ? 'on' : ''}" data-site-idx="${idx}" title="${site.name}: ${fmtNum(site[this.barMetric], 2)} ${metricLabels[this.barMetric].unit}">
                            <div class="ixd-b-bar" style="height:${hPct}%; background: linear-gradient(180deg, ${CAT_COLORS[idx % CAT_COLORS.length]}, color-mix(in srgb, ${CAT_COLORS[idx % CAT_COLORS.length]} 40%, transparent));"></div>
                          </div>`;
                        })
                        .join('')
                    : `<div style="margin:auto;color:var(--muted);font-size:13px;">No DGPR site data in this period.</div>`
                }
              </div>
              <div class="ixd-b-axis">
                ${sites.map((site) => `<span>${site.name}</span>`).join('')}
              </div>
              <details class="twin">
                <summary>Show site comparison table</summary>
                <table>
                  <thead>
                    <tr><th>Site</th><th>Gen (MWh)</th><th>Net Billed (MWh)</th><th>Yield (kWh/kWp)</th><th>PR %</th></tr>
                  </thead>
                  <tbody>
                    ${sites
                      .map(
                        (st) =>
                          `<tr><td>${st.name}</td><td>${fmtNum(st.gen_mwh, 2)}</td><td>${fmtNum(st.net_billed_mwh, 2)}</td><td>${fmtNum(st.specific_yield, 2)}</td><td>${fmtNum(st.pr_pct, 1)}%</td></tr>`
                      )
                      .join('')}
                  </tbody>
                </table>
              </details>
            </article>
      `;

      this.viewEl.innerHTML = `
        ${this._rangeToolbarHtml('Solar Assets Overview', 'Live DGPR generation, irradiation, and compliance across sites')}
        <div class="ixd-stack">
          <section class="ixd-grid-4">
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Inverter Generation</div>
              <div class="value">${fmtNum(s.gen_mwh, 2)} MWh</div>
              ${deltaBadge(s.gen_mwh, s.prev_gen_mwh, 'MWh')}
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Net Billed Energy</div>
              <div class="value">${fmtNum(s.net_billed_mwh, 2)} MWh</div>
              ${deltaBadge(s.net_billed_mwh, s.prev_net_billed_mwh, 'MWh')}
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Avg Daily Irradiation</div>
              <div class="value">${fmtNum(s.avg_irr, 2)} kWh/m²</div>
              ${deltaBadge(s.avg_irr, s.prev_avg_irr, 'kWh/m²')}
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Modules Cleaned</div>
              <div class="value">${fmtInt(s.modules_cleaned)}</div>
              ${deltaBadge(s.modules_cleaned, s.prev_modules_cleaned, '')}
            </article>
          </section>

          <div class="ixd-row-a">
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Fleet Target Achievement</h2>
                  <p class="sub">${fmtNum(s.gen_mwh, 2)} MWh vs ${fmtNum(s.target_mwh, 2)} MWh target</p>
                </div>
              </div>
              <div class="ixd-ring-box">
                <svg viewBox="0 0 124 124" aria-hidden="true">
                  <circle cx="62" cy="62" r="${r}" fill="none" stroke="var(--grid)" stroke-width="12"/>
                  <circle cx="62" cy="62" r="${r}" fill="none" stroke="var(--cat-1)" stroke-width="12"
                    stroke-linecap="round" stroke-dasharray="${dash} ${circ.toFixed(2)}"
                    transform="rotate(-90 62 62)"/>
                </svg>
                <div class="center">
                  <strong>${fmtNum(pct, 0)}%</strong>
                  <small>${fmtNum(s.gen_mwh, 1)} MWh</small>
                </div>
              </div>
              <div class="ixd-v-note">
                ${deltaBadge(s.gen_mwh, s.prev_gen_mwh, 'MWh')}
                <small>DC Capacity: ${fmtNum(s.total_dc_kwp, 1)} kWp • ${s.active_inverters} Inverters</small>
              </div>
            </article>

            ${monthlyGenerationCardHtml}
          </div>

          <div class="ixd-row-c">
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Site Health &amp; PR Breakdown</h2>
                  <p class="sub">Performance Ratio (PR %) and on-time DGPR compliance</p>
                </div>
              </div>
              <div class="ixd-rank-list">
                ${sites
                  .map(
                    (st, idx) => `
                    <div class="ixd-rk">
                      <span>${st.name}</span>
                      <span class="ixd-rk-val">PR ${fmtNum(st.pr_pct, 1)}% · DGPR ${fmtNum(st.on_time_dgpr_pct, 0)}%</span>
                      <span class="ixd-rk-bar"><i style="width:${Math.min(100, st.pr_pct)}%; background:${CAT_COLORS[idx % CAT_COLORS.length]};"></i></span>
                    </div>`
                  )
                  .join('')}
              </div>
            </article>

            ${siteComparisonCardHtml}
          </div>
        </div>
      `;

      // Bind bar metric toggle & bar selection
      const metricSeg = this.viewEl.querySelector('[data-ixd-bar-metric]');
      if (metricSeg) {
        metricSeg.querySelectorAll('button[data-metric]').forEach((btn) => {
          btn.addEventListener('click', () => {
            this.barMetric = btn.getAttribute('data-metric');
            this._renderOverview();
            this._bindRangeButtons();
          });
        });
      }
      this.viewEl.querySelectorAll('[data-site-idx]').forEach((col) => {
        col.addEventListener('click', () => {
          const idx = parseInt(col.getAttribute('data-site-idx'), 10);
          this.selectedSiteIdx = this.selectedSiteIdx === idx ? null : idx;
          this._renderOverview();
          this._bindRangeButtons();
        });
      });

      this.viewEl.querySelectorAll('[data-ixd-cmp]').forEach((sel) => {
        sel.addEventListener('change', () => {
          const key = sel.getAttribute('data-ixd-cmp');
          this.cmp[key] = key === 'mode' ? sel.value : parseInt(sel.value, 10);
          this._fetchData();
        });
      });
    }

    _renderGeneration() {
      const daily = this.data.daily || [];
      const sites = this.data.sites || [];
      const W = 720;
      const H = 220;
      const pad = { l: 48, r: 16, t: 18, b: 28 };
      const vals = daily.map((d) => d.gen_mwh || 0).concat(daily.map((d) => d.prev_gen_mwh || 0));
      const maxV = Math.max(...vals, 1);

      const xs = daily.map((_, i) =>
        daily.length > 1 ? pad.l + ((W - pad.l - pad.r) * i) / (daily.length - 1) : (W + pad.l - pad.r) / 2
      );
      const sy = (v) => pad.t + (H - pad.t - pad.b) * (1 - v / maxV);

      const linePath = xs.length
        ? 'M' + xs.map((x, i) => `${x.toFixed(1)},${sy(daily[i].gen_mwh || 0).toFixed(1)}`).join('L')
        : '';
      const prevPath = xs.length
        ? 'M' + xs.map((x, i) => `${x.toFixed(1)},${sy(daily[i].prev_gen_mwh || 0).toFixed(1)}`).join('L')
        : '';
      const areaPath = xs.length
        ? `${linePath}L${xs[xs.length - 1].toFixed(1)},${H - pad.b}L${xs[0].toFixed(1)},${H - pad.b}Z`
        : '';

      const totalSiteGen = Math.max(sites.reduce((a, b) => a + (b.gen_mwh || 0), 0), 0.01);
      const maxYield = Math.max(...sites.map((s) => s.specific_yield || 0), 1);

      this.viewEl.innerHTML = `
        ${this._rangeToolbarHtml('Generation Analysis', 'Daily output curve vs prior period and site-wise yield')}
        <div class="ixd-stack">
          <article class="ixd-card ixd-glass">
            <div class="ixd-card-head">
              <div>
                <h2>Daily Inverter Generation (MWh)</h2>
                <p class="sub">Solid line: current period • Dashed line: previous ${this.selectedRange}d</p>
              </div>
              <div style="font-weight:800;font-size:20px;">${fmtNum(this.data.summary.gen_mwh, 2)} MWh</div>
            </div>
            <div class="ixd-chart-wrap">
              <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;" aria-label="Daily generation curve">
                <defs>
                  <linearGradient id="ixd-genArea" x1="0" x2="0" y1="0" y2="1">
                    <stop offset="0" stop-color="var(--cat-1)" stop-opacity="0.32"/>
                    <stop offset="1" stop-color="var(--cat-1)" stop-opacity="0"/>
                  </linearGradient>
                </defs>
                ${[0, 0.5, 1]
                  .map((f) => {
                    const y = sy(maxV * f).toFixed(1);
                    return `<line x1="${pad.l}" x2="${W - pad.r}" y1="${y}" y2="${y}" stroke="var(--grid)" stroke-width="1"/>
                            <text x="${pad.l - 8}" y="${Number(y) + 4}" text-anchor="end" fill="var(--faint)" font-size="10.5">${fmtNum(maxV * f, 1)}</text>`;
                  })
                  .join('')}
                ${areaPath ? `<path d="${areaPath}" fill="url(#ixd-genArea)"/>` : ''}
                ${prevPath ? `<path d="${prevPath}" fill="none" stroke="var(--prev)" stroke-width="1.6" stroke-dasharray="4 4"/>` : ''}
                ${linePath ? `<path d="${linePath}" fill="none" stroke="var(--cat-1)" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>` : ''}
                ${daily
                  .filter((_, i) => i === 0 || i === daily.length - 1 || i === Math.floor(daily.length / 2))
                  .map((d) => {
                    const idx = daily.indexOf(d);
                    return `<text x="${xs[idx].toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="var(--faint)" font-size="10.5">${d.label}</text>`;
                  })
                  .join('')}
              </svg>
            </div>
          </article>

          <div class="ixd-row-c">
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Generation Share by Site</h2>
                  <p class="sub">Percentage of fleet MWh generated</p>
                </div>
              </div>
              <div class="ixd-rank-list">
                ${sites
                  .slice()
                  .sort((a, b) => b.gen_mwh - a.gen_mwh)
                  .map((st, idx) => {
                    const share = (st.gen_mwh / totalSiteGen) * 100;
                    return `<div class="ixd-rk">
                      <span>${st.name}</span>
                      <span class="ixd-rk-val">${fmtNum(st.gen_mwh, 2)} MWh (${fmtNum(share, 1)}%)</span>
                      <span class="ixd-rk-bar"><i style="width:${share.toFixed(1)}%; background:${CAT_COLORS[idx % CAT_COLORS.length]};"></i></span>
                    </div>`;
                  })
                  .join('')}
              </div>
            </article>

            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Specific Yield (kWh / kWp)</h2>
                  <p class="sub">Normalized by each plant's DC capacity</p>
                </div>
              </div>
              <div class="ixd-rank-list">
                ${sites
                  .slice()
                  .sort((a, b) => b.specific_yield - a.specific_yield)
                  .map((st, idx) => {
                    const w = (st.specific_yield / maxYield) * 100;
                    return `<div class="ixd-rk">
                      <span>${st.name} (${fmtNum(st.dc_kwp, 0)} kWp)</span>
                      <span class="ixd-rk-val">${fmtNum(st.specific_yield, 2)} kWh/kWp</span>
                      <span class="ixd-rk-bar"><i style="width:${w.toFixed(1)}%; background:${CAT_COLORS[(idx + 1) % CAT_COLORS.length]};"></i></span>
                    </div>`;
                  })
                  .join('')}
              </div>
            </article>
          </div>
        </div>
      `;
    }

    _renderCompliance() {
      const s = this.data.summary;
      const sites = this.data.sites || [];
      const daily = this.data.daily || [];
      const maxClean = Math.max(...daily.map((d) => d.cleaned || 0), 1);

      this.viewEl.innerHTML = `
        ${this._rangeToolbarHtml('O&M Compliance & Cleaning', 'On-time DGPR filings, daily checklists, and module cleaning progress')}
        <div class="ixd-stack">
          <section class="ixd-grid-3">
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">On-Time DGPR Rate</div>
              <div class="value">${fmtNum(s.on_time_dgpr_pct, 1)}%</div>
              <span class="ixd-delta good">${s.on_time_dgpr} / ${s.total_dgpr} logs on time</span>
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Checklists Submitted</div>
              <div class="value">${fmtInt(s.checklists)}</div>
              <span class="ixd-delta"><span class="vs">Across ${sites.length} active site${sites.length === 1 ? '' : 's'}</span></span>
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Total Modules Cleaned</div>
              <div class="value">${fmtInt(s.modules_cleaned)}</div>
              ${deltaBadge(s.modules_cleaned, s.prev_modules_cleaned, '')}
            </article>
          </section>

          <div class="ixd-row-c">
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Daily Modules Cleaned</h2>
                  <p class="sub">Module cleaning volume per day across selected sites</p>
                </div>
              </div>
              <div class="ixd-b-chart" style="height:160px;">
                ${daily
                  .map((d) => {
                    const h = Math.max(3, Math.round(((d.cleaned || 0) / maxClean) * 100));
                    return `<div class="ixd-b-col" title="${d.label}: ${fmtInt(d.cleaned)} modules">
                      <div class="ixd-b-bar" style="height:${h}%; max-width:14px; background:linear-gradient(180deg, var(--cat-2), color-mix(in srgb, var(--cat-2) 40%, transparent));"></div>
                    </div>`;
                  })
                  .join('')}
              </div>
              <div class="ixd-b-axis">
                <span>${daily[0]?.label || ''}</span>
                <span>${daily[Math.floor(daily.length / 2)]?.label || ''}</span>
                <span>${daily[daily.length - 1]?.label || ''}</span>
              </div>
            </article>

            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Site-Wise Filing &amp; Cleaning</h2>
                  <p class="sub">On-time DGPR % and checklist completion by site</p>
                </div>
              </div>
              <div class="ixd-rank-list">
                ${sites
                  .map(
                    (st, idx) => `<div class="ixd-rk">
                      <span>${st.name}</span>
                      <span class="ixd-rk-val">DGPR ${fmtNum(st.on_time_dgpr_pct, 0)}% · Checklist ${fmtNum(st.checklist_pct, 0)}%</span>
                      <span class="ixd-rk-bar"><i style="width:${st.on_time_dgpr_pct}%; background:${CAT_COLORS[idx % CAT_COLORS.length]};"></i></span>
                    </div>`
                  )
                  .join('')}
              </div>
            </article>
          </div>
        </div>
      `;
    }

    _renderInverters() {
      const s = this.data.summary;
      const siteGroups = this.data.inverters_by_site || [];
      const availMonths = this.data.available_inv_months || [];
      const PIE_COLORS = ['#08785e', '#0ea5e9', '#f59e0b', '#6366f1', '#ec4899', '#10b981', '#8b5cf6', '#f97316', '#14b8a6', '#e11d48'];

      const polar = (cx, cy, r, rad) => [cx + r * Math.sin(rad), cy - r * Math.cos(rad)];
      const arcPath = (cx, cy, r0, r1, a0, a1) => {
        if (a1 - a0 >= Math.PI * 1.999) a1 = a0 + Math.PI * 1.999;
        if (a1 - a0 < 0.002) return '';
        const large = a1 - a0 > Math.PI ? 1 : 0;
        const [x0, y0] = polar(cx, cy, r1, a0);
        const [x1, y1] = polar(cx, cy, r1, a1);
        const [x2, y2] = polar(cx, cy, r0, a1);
        const [x3, y3] = polar(cx, cy, r0, a0);
        return `M${x0.toFixed(2)},${y0.toFixed(2)}A${r1},${r1} 0 ${large} 1 ${x1.toFixed(2)},${y1.toFixed(2)}L${x2.toFixed(2)},${y2.toFixed(2)}A${r0},${r0} 0 ${large} 0 ${x3.toFixed(2)},${y3.toFixed(2)}Z`;
      };

      const renderSitePieCard = (group) => {
        const rawInvs = group.inverters || [];
        const invs = rawInvs.slice().sort((a, b) => {
          if (this.invSort === 'pct_desc') {
            return (b.share_pct - a.share_pct) || (b.gen_kwh - a.gen_kwh);
          }
          if (this.invSort === 'pct_asc') {
            return (a.share_pct - b.share_pct) || (a.gen_kwh - b.gen_kwh);
          }
          return ((a.sr_no ?? 0) - (b.sr_no ?? 0)) || a.name.localeCompare(b.name);
        });
        const totalKwh = group.total_kwh || 0;
        const cx = 95, cy = 95, R = 82, r0 = 48;
        let angle = 0;
        const gap = invs.length > 1 ? 0.025 : 0;

        const slicesHtml =
          totalKwh > 0
            ? invs
                .map((inv, idx) => {
                  const span = (inv.gen_kwh / totalKwh) * Math.PI * 2;
                  const a0 = angle + gap / 2;
                  const a1 = Math.max(a0, angle + span - gap / 2);
                  angle += span;
                  const d = arcPath(cx, cy, r0, R, a0, a1);
                  const col = PIE_COLORS[idx % PIE_COLORS.length];
                  return `<path class="ixd-inv-slice" data-inv-idx="${idx}" d="${d}" fill="${col}">
                    <title>${inv.name}: ${fmtNum(inv.gen_kwh, 1)} kWh (${fmtNum(inv.share_pct, 1)}%) • ${fmtNum(inv.specific_yield, 2)} kWh/kWp</title>
                  </path>`;
                })
                .join('')
            : `<circle cx="${cx}" cy="${cy}" r="${(R + r0) / 2}" fill="none" stroke="var(--grid)" stroke-width="${R - r0}" />`;

        const centerMain = totalKwh >= 1000 ? `${fmtNum(totalKwh / 1000, 1)}` : `${fmtNum(totalKwh, 0)}`;
        const centerUnit = totalKwh >= 1000 ? 'MWh' : 'kWh';

        return `
          <article class="ixd-card ixd-glass" data-site-pie-card>
            <div class="ixd-card-head">
              <div>
                <h2>${group.site_name}</h2>
                <p class="sub">${invs.length} Inverter${invs.length === 1 ? '' : 's'} • ${fmtNum(group.total_dc_kwp, 1)} kWp DC • ${this.data.inv_period_label}</p>
              </div>
            </div>
            <div class="ixd-inv-pie-wrap">
              <svg class="ixd-inv-pie-svg" viewBox="0 0 190 190" aria-label="${group.site_name} inverter share">
                ${slicesHtml}
                <text x="${cx}" y="${cy + 3}" text-anchor="middle" fill="var(--text)" font-size="22" font-weight="800" data-pie-center-val>${centerMain}</text>
                <text x="${cx}" y="${cy + 20}" text-anchor="middle" fill="var(--muted)" font-size="11" font-weight="600" data-pie-center-sub>${centerUnit}</text>
              </svg>
              <div class="ixd-inv-legend">
                ${invs
                  .map((inv, idx) => {
                    const col = PIE_COLORS[idx % PIE_COLORS.length];
                    return `<div class="ixd-inv-row" data-inv-idx="${idx}" title="${fmtNum(inv.specific_yield, 2)} kWh/kWp">
                      <span class="ixd-inv-name"><i class="ixd-inv-dot" style="background:${col};"></i>${inv.name}</span>
                      <span class="ixd-inv-meta">${fmtNum(inv.gen_kwh, 0)} kWh · <b>${fmtNum(inv.share_pct, 1)}%</b> · ${fmtNum(inv.specific_yield, 2)}</span>
                    </div>`;
                  })
                  .join('')}
              </div>
            </div>
          </article>
        `;
      };

      const renderRemarksColumnCard = () => {
        if (!this.invMonth || !siteGroups.length) return '';
        return `
          <article class="ixd-card ixd-glass">
            <div class="ixd-card-head">
              <div>
                <h2>Site's User Remark</h2>
                <p class="sub">Reason for lowest performing inverter • ${this.data.inv_period_label}</p>
              </div>
            </div>
            <div style="display:grid; gap:12px; margin-top:16px;">
              ${siteGroups
                .map((group) => {
                  const remarkText = (group.lowest_remark || '').trim();
                  return `
                    <div class="ixd-inv-remark-box">
                      <div class="ixd-inv-remark-head">
                        <span>${group.site_name}</span>
                        ${group.lowest_inverter_name ? `<span class="ixd-inv-lowest-tag">Lowest: ${group.lowest_inverter_name}</span>` : ''}
                      </div>
                      <div style="font-size:12.5px; line-height:1.55; color:${remarkText ? 'var(--text)' : 'var(--muted)'};">
                        ${remarkText || 'No remark submitted by site user for this month.'}
                      </div>
                    </div>
                  `;
                })
                .join('')}
            </div>
          </article>
        `;
      };

      const monthOptionsHtml = [
        `<option value="" ${!this.invMonth ? 'selected' : ''}>Range (${this.selectedRange}d)</option>`,
        ...availMonths.map(
          (m) => `<option value="${m.value}" ${this.invMonth === m.value ? 'selected' : ''}>${m.label}</option>`
        ),
      ].join('');

      this.viewEl.innerHTML = `
        <header class="ixd-toolbar">
          <div>
            <h1>Inverter Fleet Comparison</h1>
            <p>Site-wise inverter generation share (kWh, % &amp; kWh/kWp) • ${this.data.inv_period_label}</p>
          </div>
          <div class="ixd-controls">
            <div class="ixd-seg ixd-glass" role="group" aria-label="Sort inverters" data-ixd-inv-sort>
              <button type="button" data-inv-sort="sr_no" aria-pressed="${this.invSort === 'sr_no'}">Serial</button>
              <button type="button" data-inv-sort="pct_desc" aria-pressed="${this.invSort === 'pct_desc'}">Highest %</button>
              <button type="button" data-inv-sort="pct_asc" aria-pressed="${this.invSort === 'pct_asc'}">Lowest %</button>
            </div>
            <select class="ixd-select ixd-glass" data-ixd-inv-month aria-label="Filter inverters by month">
              ${monthOptionsHtml}
            </select>
            <div class="ixd-seg ixd-glass" role="group" aria-label="Date range" data-ixd-range-seg>
              ${[7, 14, 30, 90]
                .map(
                  (r) =>
                    `<button type="button" data-range="${r}" aria-pressed="${!this.invMonth && this.selectedRange === r}">${r}d</button>`
                )
                .join('')}
            </div>
          </div>
        </header>

        <div class="ixd-stack">
          <section class="ixd-grid-3">
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Active Inverters</div>
              <div class="value">${fmtInt(s.active_inverters)}</div>
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Total DC Capacity</div>
              <div class="value">${fmtNum(s.total_dc_kwp, 1)} kWp</div>
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Total AC Capacity</div>
              <div class="value">${fmtNum(s.total_ac_kw, 1)} kW</div>
            </article>
          </section>

          <div class="ixd-row-c">
            ${
              siteGroups.length
                ? siteGroups.map(renderSitePieCard).join('') + renderRemarksColumnCard()
                : `<article class="ixd-card ixd-glass"><p style="color:var(--muted);font-size:13px;">No active DGPR inverters found for the selected filter.</p></article>`
            }
          </div>
        </div>
      `;

      this.viewEl.querySelectorAll('[data-inv-sort]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const mode = btn.getAttribute('data-inv-sort');
          if (!mode || mode === this.invSort) return;
          this.invSort = mode;
          this._renderInverters();
          this._bindRangeButtons();
        });
      });

      const monthSel = this.viewEl.querySelector('[data-ixd-inv-month]');
      if (monthSel) {
        monthSel.addEventListener('change', () => {
          this.invMonth = monthSel.value;
          this._fetchData();
        });
      }

      this.viewEl.querySelectorAll('[data-site-pie-card]').forEach((card) => {
        const slices = card.querySelectorAll('.ixd-inv-slice');
        const rows = card.querySelectorAll('.ixd-inv-row');
        const setHot = (idx) => {
          slices.forEach((el) => el.classList.toggle('on', el.getAttribute('data-inv-idx') === idx));
          rows.forEach((el) => el.classList.toggle('on', el.getAttribute('data-inv-idx') === idx));
        };
        slices.forEach((el) => {
          el.addEventListener('pointerenter', () => setHot(el.getAttribute('data-inv-idx')));
          el.addEventListener('pointerleave', () => setHot(null));
        });
        rows.forEach((el) => {
          el.addEventListener('pointerenter', () => setHot(el.getAttribute('data-inv-idx')));
          el.addEventListener('pointerleave', () => setHot(null));
        });
      });
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    const root = document.querySelector('[data-ixd-root]');
    const dataEl = document.getElementById('analytics-initial-data');
    if (!root || !dataEl) return;
    try {
      const initialData = JSON.parse(dataEl.textContent);
      new SolarAnalyticsApp(root, initialData);
    } catch (err) {
      console.error('Failed to initialize SolarAnalyticsApp:', err);
    }
  });
})(window);
