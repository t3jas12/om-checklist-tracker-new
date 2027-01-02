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

  function fmtPowerKpi(v, baseUnit = 'kW', dec = 1) {
    const num = Number(v || 0);
    if (Math.abs(num) >= 100000000) {
      const unitMap = { kw: 'MW', kwp: 'MWp', kwh: 'MWh' };
      const mwUnit = unitMap[String(baseUnit).toLowerCase()] || 'MW';
      return `${fmtNum(num / 1000, 3)} ${mwUnit}`;
    }
    return `${fmtNum(num, dec)} ${baseUnit}`;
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
      this.barMetric = 'specific_yield'; // 'specific_yield' | 'export_yield'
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
        metrics: ['gen', 'irr'], // up to 3 active from: 'gen' | 'net_billed' | 'pr' | 'revenue' | 'irr'
        year: initialData.year || new Date().getFullYear(),
        month: 9,
        quarter: 4,
        half: 2,
        from: 7,
        to: 9,
        years: 5,
      };
      this.cmpColorPopoverOpen = false;
      this.cleanSiteId = '';
      this.cleanWindow = (initialData.cleaning_impact && initialData.cleaning_impact.window_days) || 3;
      this.taMetrics = new Set(['export', 'irr']);
      this.taDdOpen = false;
      this.taHoverKey = null;
      this.cleanMetrics = ['pr']; // up to 3 active from: 'pr' | 'gen' | 'export' | 'irr' | 'money'
      this.cleanColorPopoverOpen = false;
      this.defaultCleanColors = {
        pr_pre: '#64748b',
        pr_post: '#10b981',
        gen_pre: '#f59e0b',
        gen_post: '#0ea5e9',
        export_pre: '#818cf8',
        export_post: '#14b8a6',
        irr_pre: '#b45309',
        irr_post: '#ef4444',
        money_pos: '#10b981',
        money_neg: '#ef4444',
      };
      try {
        const savedCleanCols = JSON.parse(localStorage.getItem('ixd-clean-colors-v1') || '{}');
        this.cleanColors = { ...this.defaultCleanColors, ...(savedCleanCols && typeof savedCleanCols === 'object' ? savedCleanCols : {}) };
      } catch (err) {
        this.cleanColors = { ...this.defaultCleanColors };
      }
      this.defaultCmpColors = {
        gen_proj: '#f59e0b',
        gen_act: '#10b981',
        net_billed_proj: '#6366f1',
        net_billed_act: '#14b8a6',
        pr_proj: '#94a3b8',
        pr_act: '#06b6d4',
        revenue_proj: '#a855f7',
        revenue_act: '#ec4899',
        irr_proj: '#b45309',
        irr_act: '#991b1b',
      };
      try {
        const savedColors = JSON.parse(localStorage.getItem('ixd-cmp-colors-v1') || '{}');
        this.cmpColors = { ...this.defaultCmpColors, ...(savedColors && typeof savedColors === 'object' ? savedColors : {}) };
      } catch (err) {
        this.cmpColors = { ...this.defaultCmpColors };
      }

      this.viewEl = root.querySelector('[data-ixd-view]');
      this.tabsWrap = root.querySelector('[data-ixd-tabs]');
      this.pillEl = root.querySelector('[data-ixd-pill]');
      this.siteSelect = root.querySelector('[data-ixd-site-select]');
      this.frostInput = root.querySelector('[data-ixd-frost]');
      this.themeBtn = root.querySelector('[data-ixd-theme-btn]');

      this._bindChrome();
      this._placePill();
      // Default to MTD (Month Till Date) when opening Analytics without a custom range
      if (!this.isCustomRange && this.activeTab === 'overview') {
        const endDt = this._parseIso(initialData.end_date) || new Date();
        const startDt = new Date(endDt.getFullYear(), endDt.getMonth(), 1);
        this.isMtd = true;
        this.isCustomRange = true;
        this.customStart = this._toIso(startDt);
        this.customEnd = this._toIso(endDt);
        this.calRange = { from: startDt, to: endDt };
        this.render();
        this._fetchData();
      } else {
        this.isMtd = false;
        this.render();
      }
    }

    _bindChrome() {
      if (this.tabsWrap) {
        this.tabsWrap.querySelectorAll('button[data-tab]').forEach((btn) => {
          btn.addEventListener('click', () => {
            const tab = btn.getAttribute('data-tab');
            if (!tab || tab === this.activeTab) return;
            this.activeTab = tab;
            if (tab === 'inverters' && !this.invDefaulted && !this.invMonth) {
              this.invDefaulted = true;
              this.selectedRange = 1;
              this._fetchData();
              return;
            }
            if (tab === 'compliance' && !this.compDefaulted) {
              this.compDefaulted = true;
              this.selectedRange = 7;
              this.isCustomRange = false;
              this._fetchData();
              return;
            }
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
      if (this.healthStart) params.set('health_start', this.healthStart);
      if (this.healthEnd) params.set('health_end', this.healthEnd);
      if (this.cmpStart) params.set('cmp_start', this.cmpStart);
      if (this.cmpEnd) params.set('cmp_end', this.cmpEnd);
      if (this.maxGenPeriod) params.set('max_gen_period', this.maxGenPeriod);
      if (this.maxGenSite) params.set('max_gen_site', this.maxGenSite);
      if (this.maxGenGranularity) params.set('max_gen_granularity', this.maxGenGranularity);
      if (this.maxIrrPeriod) params.set('max_irr_period', this.maxIrrPeriod);
      if (this.maxIrrSite) params.set('max_irr_site', this.maxIrrSite);
      if (this.maxIrrGranularity) params.set('max_irr_granularity', this.maxIrrGranularity);
      if (this.cleanWindow) params.set('clean_window', String(this.cleanWindow));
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
      const ranges = [1, 7, 14, 30, 90];
      const buttonsHtml = ranges
        .map((r) => {
          const btn = `<button type="button" data-range="${r}" aria-pressed="${!this.isCustomRange && !this.isMtd && this.selectedRange === r}">${r}d</button>`;
          if (r === 30) {
            return `${btn}<button type="button" data-range="mtd" aria-pressed="${Boolean(this.isMtd)}">MTD</button>`;
          }
          return btn;
        })
        .join('');
      return `
        <header class="ixd-toolbar">
          <div>
            <h1>${title}</h1>
            <p>${subtitle} • ${this.data.period_label}</p>
          </div>
          <div class="ixd-controls">
            <div class="ixd-cal-anchor">
              <div class="ixd-seg ixd-glass" role="group" aria-label="Date range" data-ixd-range-seg>
                ${buttonsHtml}
                <button type="button" data-cal-toggle aria-pressed="${(this.isCustomRange && !this.isMtd) || this.showCalendar}">📅 Calendar</button>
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
            const raw = btn.getAttribute('data-range');
            if (raw === 'mtd') {
              const endDt = this._parseIso(this.data.end_date) || new Date();
              const today = new Date();
              const refDt = today > endDt ? endDt : today;
              const startDt = new Date(refDt.getFullYear(), refDt.getMonth(), 1);
              this.isMtd = true;
              this.isCustomRange = true;
              this.showCalendar = false;
              this.customStart = this._toIso(startDt);
              this.customEnd = this._toIso(refDt);
              this.calRange = { from: startDt, to: refDt };
              if (this.activeTab === 'inverters') this.invMonth = '';
              this._fetchData();
              return;
            }
            const r = parseInt(raw, 10);
            if (!r || (!this.isCustomRange && !this.isMtd && r === this.selectedRange && !this.invMonth)) return;
            this.isMtd = false;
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
      const hasTarget = s.target_mwh !== null && s.target_mwh !== undefined && Number(s.target_mwh) > 0;
      const pct = hasTarget ? Math.min(100, Math.max(0, s.target_pct || 0)) : 100;
      const r = 50;
      const circ = 2 * Math.PI * r;
      const dash = ((pct / 100) * circ).toFixed(2);

      const metricLabels = {
        specific_yield: { label: 'Gen Yield (kWh/kWp)', unit: 'kWh/kWp' },
        export_yield: { label: 'Export Yield (kWh/kWp)', unit: 'kWh/kWp' },
        gen_mwh: { label: 'Inv Generation (MWh)', unit: 'MWh' },
        net_billed_mwh: { label: 'Inv Export (MWh)', unit: 'MWh' },
      };

      const maxSiteVal = Math.max(...sites.map((x) => x[this.barMetric] || 0), 1);
      const totalBarVal = sites.reduce((acc, x) => acc + (x[this.barMetric] || 0), 0);
      const activeSite = this.selectedSiteIdx !== null ? sites[this.selectedSiteIdx] : null;

      // Monthly / Multi-Year comparison
      const cmpData = this.data.comparison || {
        mode: 'year',
        title: 'Generation Comparison',
        subtitle: `Monthly (Full Year) · Jan – Dec ${this.data.year}`,
        bars: (this.data.monthly || []).map((m) => ({
          label: m.label || m.month,
          total_mwh: m.total_mwh || 0,
          net_billed_mwh: m.net_billed_mwh || 0,
          avg_irr: m.avg_irr || 0,
        })),
      };
      const cmpBars = cmpData.bars || [];
      const fmtInrExact = (v) =>
        `₹${Number(v || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
      const fmtInrCompact = (v) => {
        const n = Number(v || 0);
        if (Math.abs(n) >= 1e7) return `₹${(n / 1e7).toFixed(2)}Cr`;
        if (Math.abs(n) >= 1e5) return `₹${(n / 1e5).toFixed(2)}L`;
        if (Math.abs(n) >= 1e3) return `₹${(n / 1e3).toFixed(1)}k`;
        return `₹${Math.round(n)}`;
      };
      const cmpMetricConfigs = {
        gen: {
          key: 'gen',
          shortLabel: 'Inverter Gen',
          label: 'Inverter Generation (MWh)',
          unit: 'MWh',
          type: 'bar',
          dec: 0,
          tipDec: 2,
          projClass: 'is-gen-proj',
          actClass: 'is-gen-act',
          dotColor: '#10b981',
          actKey: 'actual_gen_mwh',
          projKey: 'projected_gen_mwh',
          actSitesKey: 'actual_gen_sites',
          projSitesKey: 'projected_gen_sites',
          fallbackAct: (b) => (Number(b.total_mwh || 0) > 0 ? Number(b.total_mwh) : null),
        },
        net_billed: {
          key: 'net_billed',
          shortLabel: 'Net Billed',
          label: 'Net Billed (MWh)',
          unit: 'MWh',
          type: 'bar',
          dec: 0,
          tipDec: 2,
          projClass: 'is-net-proj',
          actClass: 'is-net-act',
          dotColor: '#6366f1',
          actKey: 'actual_net_billed_mwh',
          projKey: 'projected_net_billed_mwh',
          actSitesKey: 'actual_net_sites',
          projSitesKey: 'projected_net_sites',
          fallbackAct: (b) => (Number(b.net_billed_mwh || 0) > 0 ? Number(b.net_billed_mwh) : null),
        },
        pr: {
          key: 'pr',
          shortLabel: 'PR (%)',
          label: 'PR (%)',
          unit: '%',
          type: 'bar',
          dec: 1,
          tipDec: 1,
          projClass: 'is-pr-proj',
          actClass: 'is-pr-act',
          dotColor: '#06b6d4',
          actKey: 'actual_pr_pct',
          projKey: 'projected_pr_pct',
          actSitesKey: 'actual_pr_sites',
          projSitesKey: 'projected_pr_sites',
          fallbackAct: () => null,
        },
        revenue: {
          key: 'revenue',
          shortLabel: 'Revenue (₹)',
          label: 'Revenue (₹)',
          unit: '',
          type: 'bar',
          dec: 0,
          tipDec: 2,
          projClass: 'is-rev-proj',
          actClass: 'is-rev-act',
          dotColor: '#a855f7',
          fmtBar: fmtInrCompact,
          fmtTip: fmtInrExact,
          actKey: 'actual_revenue_inr',
          projKey: 'projected_revenue_inr',
          actSitesKey: 'actual_revenue_sites',
          projSitesKey: 'projected_revenue_sites',
          fallbackAct: () => null,
        },
        irr: {
          key: 'irr',
          shortLabel: 'Irradiation',
          label: 'Irradiation (kWh/m²)',
          unit: 'kWh/m²',
          type: 'line',
          dec: 0,
          tipDec: 2,
          projClass: 'is-irr-proj',
          actClass: 'is-irr-act',
          dotColor: '#b45309',
          actKey: 'actual_cum_irr',
          projKey: 'projected_cum_irr',
          actSitesKey: 'actual_irr_sites',
          projSitesKey: 'projected_irr_sites',
          fallbackAct: () => null,
        },
      };
      const metricOrder = ['gen', 'net_billed', 'pr', 'revenue', 'irr'];
      const activeMetrics = (Array.isArray(this.cmp.metrics) ? this.cmp.metrics : ['gen', 'irr'])
        .filter((k) => cmpMetricConfigs[k])
        .slice(0, 3);
      this.cmp.metrics = activeMetrics;
      const activeBarMetrics = activeMetrics.filter((k) => cmpMetricConfigs[k].type === 'bar');
      const showIrrLine = activeMetrics.includes('irr');
      const maxSelectedReached = activeMetrics.length >= 3;

      const getCmpVal = (b, key, fallbackFn) => {
        if (Object.prototype.hasOwnProperty.call(b, key)) {
          return b[key] !== null && b[key] !== undefined && Number(b[key]) > 0 ? Number(b[key]) : null;
        }
        return fallbackFn ? fallbackFn(b) : null;
      };
      const cmpSeries = cmpBars.map((b) => {
        const values = {};
        metricOrder.forEach((mk) => {
          const cfg = cmpMetricConfigs[mk];
          values[mk] = {
            proj: getCmpVal(b, cfg.projKey, null),
            act: getCmpVal(b, cfg.actKey, cfg.fallbackAct),
            projSites: Number(b[cfg.projSitesKey] || 0),
            actSites: Number(b[cfg.actSitesKey] || 0),
          };
        });
        return {
          raw: b,
          label: b.label,
          values,
          irrProjected: getCmpVal(b, 'projected_cum_irr', null),
          irrActual: getCmpVal(b, 'actual_cum_irr', null),
          irrProjSites: Number(b.projected_irr_sites || 0),
          irrActSites: Number(b.actual_irr_sites || 0),
        };
      });

      // Axis-aligned zoomed scale helper returning { fn, lo, hi, ticks } mapped strictly to 0%..100%
      const makeAxisScale = (nums, tickCount = 4) => {
        const valid = nums.filter((v) => v !== null && v !== undefined && Number.isFinite(v) && v > 0);
        if (!valid.length) return { fn: () => 0, lo: 0, hi: 1, ticks: [] };
        const minV = Math.min(...valid);
        const maxV = Math.max(...valid);
        const rawLo = minV === maxV ? minV * 0.8 : Math.max(0, minV * 0.85);
        const rawHi = minV === maxV ? maxV * 1.15 : maxV * 1.06;
        const rawStep = Math.max((rawHi - rawLo) / tickCount, 1e-6);
        const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
        const frac = rawStep / mag;
        const niceFrac = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 5 ? 5 : 10;
        const step = niceFrac * mag;
        const lo = Math.max(0, Math.floor(rawLo / step) * step);
        const hi = Math.ceil(rawHi / step) * step;
        const span = Math.max(hi - lo, 1e-6);
        const ticks = [];
        for (let t = lo; t <= hi + step * 0.001; t += step) {
          const pct = ((t - lo) / span) * 100;
          if (pct >= -0.1 && pct <= 100.1) {
            ticks.push({ val: t, pct: Math.max(0, Math.min(100, pct)) });
          }
        }
        return {
          lo,
          hi,
          ticks,
          fn: (v) => Math.max(0, Math.min(100, ((v - lo) / span) * 100)),
        };
      };

      const barAxisScales = {};
      const barScales = {};
      activeBarMetrics.forEach((mk) => {
        const nums = [];
        cmpSeries.forEach((pt) => {
          if (pt.values[mk].proj !== null) nums.push(pt.values[mk].proj);
          if (pt.values[mk].act !== null) nums.push(pt.values[mk].act);
        });
        barAxisScales[mk] = makeAxisScale(nums, 4);
        barScales[mk] = barAxisScales[mk].fn;
      });

      const irrNums = [];
      if (showIrrLine) {
        cmpSeries.forEach((pt) => {
          if (pt.irrProjected !== null) irrNums.push(pt.irrProjected);
          if (pt.irrActual !== null) irrNums.push(pt.irrActual);
        });
      }
      const irrAxis = makeAxisScale(irrNums, 4);
      const irrScale = irrAxis.fn;

      const leftAxisMetricKey = activeBarMetrics[0] || null;
      const leftAxis = leftAxisMetricKey ? barAxisScales[leftAxisMetricKey] : null;
      const leftAxisCfg = leftAxisMetricKey ? cmpMetricConfigs[leftAxisMetricKey] : null;
      const formatAxisTick = (cfg, v) => {
        if (!cfg) return fmtNum(v, 0);
        if (cfg.key === 'revenue') return fmtInrCompact(v);
        if (cfg.key === 'pr') return `${fmtNum(v, v % 1 === 0 ? 0 : 1)}%`;
        return fmtNum(v, Math.abs(v) >= 100 || v % 1 === 0 ? 0 : 1);
      };
      const leftAxisTicksHtml = leftAxis && leftAxis.ticks.length
        ? leftAxis.ticks
            .map((tk) => `<span class="ixd-y-tick" style="bottom:${tk.pct.toFixed(2)}%;">${formatAxisTick(leftAxisCfg, tk.val)}</span>`)
            .join('')
        : '';
      const rightAxisTicksHtml = showIrrLine && irrAxis.ticks.length
        ? irrAxis.ticks
            .map((tk) => `<span class="ixd-y-tick" style="bottom:${tk.pct.toFixed(2)}%;">${fmtNum(tk.val, tk.val % 1 === 0 ? 0 : 1)}</span>`)
            .join('')
        : '';
      const gridTicksSource = leftAxis && leftAxis.ticks.length ? leftAxis.ticks : irrAxis.ticks;
      const gridLinesHtml = gridTicksSource
        .filter((tk) => tk.pct > 0.5)
        .map((tk) => `<span class="ixd-h-gridline" style="bottom:${tk.pct.toFixed(2)}%;"></span>`)
        .join('');

      const hasAnyCmpData = activeMetrics.some((mk) =>
        cmpSeries.some((pt) => pt.values[mk].proj !== null || pt.values[mk].act !== null)
      );

      const fmtCell = (v, dec, suffix = '') =>
        v !== null && v !== undefined && Number(v) > 0 ? `${fmtNum(v, dec)}${suffix}` : '—';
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

      const getColor = (k) => (this.cmpColors && this.cmpColors[k]) || this.defaultCmpColors[k];
      const barGrad = (hex) => `linear-gradient(180deg, ${hex}, color-mix(in srgb, ${hex} 72%, #000000))`;

      const activeSummary = activeMetrics.length
        ? activeMetrics.map((mk) => cmpMetricConfigs[mk].shortLabel).join(', ')
        : 'Select a metric switch below';

      const switchItemsHtml = metricOrder
        .map((mk) => {
          const cfg = cmpMetricConfigs[mk];
          const isOn = activeMetrics.includes(mk);
          const isDisabled = !isOn && maxSelectedReached;
          const dotCol = getColor(`${mk}_act`);
          return `<label class="ixd-switch-item ${isDisabled ? 'is-disabled' : ''}" title="${isDisabled ? 'Max 3 switches can be ON at a time' : cfg.label}">
            <input type="checkbox" class="ixd-switch-input" data-ixd-cmp-switch="${mk}" ${isOn ? 'checked' : ''} ${isDisabled ? 'disabled' : ''} role="switch" aria-checked="${isOn ? 'true' : 'false'}" />
            <span class="ixd-switch-track" aria-hidden="true"><span class="ixd-switch-thumb"></span></span>
            <span class="ixd-switch-label">${cfg.label}</span>
          </label>`;
        })
        .join('');

      const legendItems = [];
      activeBarMetrics.forEach((mk) => {
        const cfg = cmpMetricConfigs[mk];
        legendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-swatch" style="background:${barGrad(getColor(`${mk}_proj`))};"></i>Proj ${cfg.shortLabel}</span>`);
        legendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-swatch" style="background:${barGrad(getColor(`${mk}_act`))};"></i>Act ${cfg.shortLabel}</span>`);
      });
      if (showIrrLine) {
        legendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-line is-irr-proj" style="color:${getColor('irr_proj')};"></i>Proj Irr (kWh/m²)</span>`);
        legendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-line is-irr-act" style="color:${getColor('irr_act')};"></i>Act Irr (kWh/m²)</span>`);
      }

      const colorPickerRowsHtml = metricOrder
        .filter((mk) => activeMetrics.includes(mk))
        .map((mk) => {
          const cfg = cmpMetricConfigs[mk];
          const pKey = `${mk}_proj`;
          const aKey = `${mk}_act`;
          return `<div class="ixd-color-row">
            <span class="ixd-color-row-label">${cfg.shortLabel}</span>
            <div class="ixd-color-row-pickers">
              <label class="ixd-color-chip" title="Projected ${cfg.shortLabel} color">
                <input type="color" data-ixd-cmp-color="${pKey}" value="${getColor(pKey)}" aria-label="Projected ${cfg.shortLabel} color" />
                <span>Proj</span>
              </label>
              <label class="ixd-color-chip" title="Actual ${cfg.shortLabel} color">
                <input type="color" data-ixd-cmp-color="${aKey}" value="${getColor(aKey)}" aria-label="Actual ${cfg.shortLabel} color" />
                <span>Act</span>
              </label>
            </div>
          </div>`;
        })
        .join('');

      // Build SVG overlay polylines (0..1000 x, 0..100 y where 0=top, 100=bottom)
      const nPts = cmpSeries.length || 1;
      const svgW = 1000;
      const svgH = 100;
      const buildPolylineSegments = (getVal, scaleFn) => {
        const pts = [];
        cmpSeries.forEach((pt, idx) => {
          const val = getVal(pt);
          if (val !== null) {
            const x = ((idx + 0.5) / nPts) * svgW;
            const y = svgH - scaleFn(val);
            pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
          }
        });
        return pts.length >= 2 ? pts.join(' ') : '';
      };

      const irrProjPoly = showIrrLine ? buildPolylineSegments((pt) => pt.irrProjected, irrScale) : '';
      const irrActPoly = showIrrLine ? buildPolylineSegments((pt) => pt.irrActual, irrScale) : '';

      const lineDotsHtml = [];
      cmpSeries.forEach((pt, idx) => {
        const leftPct = ((idx + 0.5) / nPts) * 100;
        if (!showIrrLine) return;
        const pVal = pt.irrProjected;
        const aVal = pt.irrActual;
        const hasBoth = pVal !== null && aVal !== null;
        const pPct = pVal !== null ? irrScale(pVal) : null;
        const aPct = aVal !== null ? irrScale(aVal) : null;
        const diffPct = hasBoth ? Math.abs(pPct - aPct) : Infinity;

        // Higher point gets label ABOVE, lower point gets label BELOW;
        // when very close, push labels slightly further apart and nudge dots horizontally
        const projIsHigher = hasBoth ? pPct >= aPct : true;
        const isVeryClose = hasBoth && diffPct < 4.5;
        const isClose = hasBoth && diffPct < 9.5;
        const pXShift = isVeryClose ? (projIsHigher ? -9 : 9) : 0;
        const aXShift = isVeryClose ? (projIsHigher ? 9 : -9) : 0;
        const pPosCls = projIsHigher ? (isClose ? 'is-above-far' : 'is-above') : (isClose ? 'is-below-far' : 'is-below');
        const aPosCls = projIsHigher ? (isClose ? 'is-below-far' : 'is-below') : (isClose ? 'is-above-far' : 'is-above');

        // Soften marker opacity slightly if it sits near any bar top label in this month
        const isNearBarTop = (dotPct) =>
          activeBarMetrics.some((mk) => {
            const v = pt.values[mk];
            const sc = barScales[mk];
            return (v.proj !== null && Math.abs(sc(v.proj) - dotPct) < 10) ||
              (v.act !== null && Math.abs(sc(v.act) - dotPct) < 10);
          });

        const buildVarianceLine = (baseVal, otherVal, otherLabel) => {
          if (baseVal === null || otherVal === null || otherVal <= 0) return '';
          const vp = ((baseVal - otherVal) / otherVal) * 100;
          return `<div class="ixd-mini-tip-sub ${vp >= 0 ? 'is-up' : 'is-dn'}">vs ${otherLabel}: ${vp >= 0 ? '+' : ''}${fmtNum(vp, 1)}%</div>`;
        };
        const edgeCls = idx <= 1 ? 'is-left' : idx >= cmpSeries.length - 2 ? 'is-right' : '';

        if (pVal !== null) {
          const softCls = isNearBarTop(pPct) ? 'is-soft' : '';
          const sitesLine = pt.irrProjSites ? `<div class="ixd-mini-tip-meta">${pt.irrProjSites} site${pt.irrProjSites === 1 ? '' : 's'}</div>` : '';
          lineDotsHtml.push(
            `<span class="ixd-line-marker ${softCls}" style="left:${leftPct.toFixed(3)}%;bottom:${pPct.toFixed(2)}%;margin-left:${pXShift}px;">
              <i class="ixd-line-dot" style="background:${getColor('irr_proj')};"></i>
              <em class="ixd-line-val-pill ${pPosCls}" style="color:${getColor('irr_proj')};">${fmtNum(pVal, 0)}</em>
              <span class="ixd-mini-tip ${edgeCls}">
                <span class="ixd-mini-tip-head"><i style="background:${getColor('irr_proj')};"></i>${pt.label} · Proj Irr</span>
                <strong class="ixd-mini-tip-val">${fmtNum(pVal, 2)} kWh/m²</strong>
                ${aVal !== null ? `<div class="ixd-mini-tip-meta">Actual: ${fmtNum(aVal, 2)} kWh/m²</div>` : ''}
                ${sitesLine}
              </span>
            </span>`
          );
        }
        if (aVal !== null) {
          const softCls = isNearBarTop(aPct) ? 'is-soft' : '';
          const sitesLine = pt.irrActSites ? `<div class="ixd-mini-tip-meta">${pt.irrActSites} site${pt.irrActSites === 1 ? '' : 's'}</div>` : '';
          lineDotsHtml.push(
            `<span class="ixd-line-marker ${softCls}" style="left:${leftPct.toFixed(3)}%;bottom:${aPct.toFixed(2)}%;margin-left:${aXShift}px;">
              <i class="ixd-line-dot" style="background:${getColor('irr_act')};"></i>
              <em class="ixd-line-val-pill ${aPosCls}" style="color:${getColor('irr_act')};">${fmtNum(aVal, 0)}</em>
              <span class="ixd-mini-tip ${edgeCls}">
                <span class="ixd-mini-tip-head"><i style="background:${getColor('irr_act')};"></i>${pt.label} · Act Irr</span>
                <strong class="ixd-mini-tip-val">${fmtNum(aVal, 2)} kWh/m²</strong>
                ${buildVarianceLine(aVal, pVal, 'Proj')}
                ${sitesLine}
              </span>
            </span>`
          );
        }
      });

      const monthlyGenerationCardHtml = `
            <article class="ixd-card ixd-glass ixd-gen-cmp-card">
              <div class="ixd-card-head ixd-gen-cmp-head">
                <div>
                  <h2>Performance vs Irradiation</h2>
                  <p class="sub">${activeSummary} · ${cmpData.subtitle} · Hover any bar or point for details</p>
                </div>
                <div class="ixd-gen-cmp-head-right">
                  <div class="ixd-gen-cmp-legend" aria-label="Chart legend">
                    ${legendItems.join('')}
                  </div>
                  <div class="ixd-color-popover-wrap">
                    <button type="button" class="ixd-cmp-select ixd-color-btn" data-ixd-color-toggle aria-expanded="${this.cmpColorPopoverOpen ? 'true' : 'false'}" title="Customize bar and line colors">
                      <span>🎨 Colors</span>
                    </button>
                    <div class="ixd-color-popover" data-ixd-color-popover style="display:${this.cmpColorPopoverOpen ? 'block' : 'none'};">
                      <div class="ixd-color-popover-head">
                        <strong>Series Colors</strong>
                        <button type="button" class="ixd-color-reset-btn" data-ixd-color-reset>Reset</button>
                      </div>
                      ${colorPickerRowsHtml || '<div class="ixd-color-empty">Enable a metric switch to customize its colors.</div>'}
                    </div>
                  </div>
                </div>
              </div>

              <div class="ixd-switch-row" role="group" aria-label="Select up to 3 comparison metrics">
                ${switchItemsHtml}
                <span class="ixd-switch-counter">${activeMetrics.length}/3 ON</span>
              </div>

              <div class="ixd-cmp-tools ixd-gen-cmp-tools">
                <select class="ixd-cmp-select" data-ixd-cmp="mode" aria-label="Comparison mode">
                  <option value="year" ${this.cmp.mode === 'year' ? 'selected' : ''}>Monthly (Full Year)</option>
                  <option value="month_yoy" ${this.cmp.mode === 'month_yoy' ? 'selected' : ''}>Same Month Across Years</option>
                  <option value="quarter_yoy" ${this.cmp.mode === 'quarter_yoy' ? 'selected' : ''}>Quarter Across Years</option>
                  <option value="half_yoy" ${this.cmp.mode === 'half_yoy' ? 'selected' : ''}>Half-Year Across Years</option>
                  <option value="custom_yoy" ${this.cmp.mode === 'custom_yoy' ? 'selected' : ''}>Custom Range Across Years</option>
                </select>
                ${this.cmp.mode === 'year'
          ? `<select class="ixd-cmp-select" data-ixd-cmp="year" aria-label="Select year">${yearOpts}</select>`
          : ''
        }
                ${this.cmp.mode === 'month_yoy'
          ? `<select class="ixd-cmp-select" data-ixd-cmp="month" aria-label="Select month">${monthOpts(this.cmp.month)}</select>`
          : ''
        }
                ${this.cmp.mode === 'quarter_yoy'
          ? `<select class="ixd-cmp-select" data-ixd-cmp="quarter" aria-label="Select quarter">
                        <option value="1" ${this.cmp.quarter === 1 ? 'selected' : ''}>Q1 (Jan–Mar)</option>
                        <option value="2" ${this.cmp.quarter === 2 ? 'selected' : ''}>Q2 (Apr–Jun)</option>
                        <option value="3" ${this.cmp.quarter === 3 ? 'selected' : ''}>Q3 (Jul–Sep)</option>
                        <option value="4" ${this.cmp.quarter === 4 ? 'selected' : ''}>Q4 (Oct–Dec)</option>
                      </select>`
          : ''
        }
                ${this.cmp.mode === 'half_yoy'
          ? `<select class="ixd-cmp-select" data-ixd-cmp="half" aria-label="Select half year">
                        <option value="1" ${this.cmp.half === 1 ? 'selected' : ''}>H1 (Jan–Jun)</option>
                        <option value="2" ${this.cmp.half === 2 ? 'selected' : ''}>H2 (Jul–Dec)</option>
                      </select>`
          : ''
        }
                ${this.cmp.mode === 'custom_yoy'
          ? `<select class="ixd-cmp-select" data-ixd-cmp="from" aria-label="From month">${monthOpts(this.cmp.from)}</select>
                       <span style="font-size:11px;color:var(--muted);">to</span>
                       <select class="ixd-cmp-select" data-ixd-cmp="to" aria-label="To month">${monthOpts(this.cmp.to)}</select>`
          : ''
        }
                ${this.cmp.mode !== 'year'
          ? `<select class="ixd-cmp-select" data-ixd-cmp="years" aria-label="Years to compare">
                        <option value="2" ${this.cmp.years === 2 ? 'selected' : ''}>Last 2 Years</option>
                        <option value="3" ${this.cmp.years === 3 ? 'selected' : ''}>Last 3 Years</option>
                        <option value="5" ${this.cmp.years === 5 ? 'selected' : ''}>Last 5 Years</option>
                        <option value="10" ${this.cmp.years === 10 ? 'selected' : ''}>Last 10 Years</option>
                      </select>`
          : ''
        }
              </div>

              <div class="ixd-gen-cmp-full">
                ${hasAnyCmpData
          ? `<div class="ixd-chart-frame ${leftAxis ? 'has-left-axis' : ''} ${showIrrLine && irrAxis.ticks.length ? 'has-right-axis' : ''}">
                      ${leftAxis && leftAxis.ticks.length
            ? `<div class="ixd-y-axis is-left" aria-hidden="true">
                            <span class="ixd-axis-unit">${leftAxisCfg.unit || '₹'}</span>
                            <div class="ixd-y-axis-ticks">${leftAxisTicksHtml}</div>
                          </div>`
            : ''
          }
                      <div class="ixd-chart-plot-col">
                        <div class="ixd-hybrid-wrap ${activeBarMetrics.length >= 2 ? 'is-multi-bar' : ''}" role="img" aria-label="Performance vs Irradiation hybrid bar and line chart">
                          <div class="ixd-h-gridlines" aria-hidden="true">${gridLinesHtml}</div>
                          <div class="ixd-hybrid-bars">
                            ${cmpSeries
            .map((pt, idx) => {
              const lineYInMonth = [];
              if (showIrrLine) {
                if (pt.irrProjected !== null) lineYInMonth.push(irrScale(pt.irrProjected));
                if (pt.irrActual !== null) lineYInMonth.push(irrScale(pt.irrActual));
              }

              // Choose a clear vertical position inside (or just above) a bar away from crossing lines
              const pickBarLabelPos = (barH) => {
                if (!lineYInMonth.length) return { cls: '', style: '' };
                const topCenter = Math.max(4, barH - 5);
                const nearTop = lineYInMonth.some((ly) => Math.abs(ly - topCenter) < 11);
                if (!nearTop) return { cls: '', style: '' };
                if (barH < 20) {
                  // Very short bar overlapped by line -> float label cleanly above bar
                  const aboveY = barH + 5;
                  const clearAbove = !lineYInMonth.some((ly) => Math.abs(ly - aboveY) < 8);
                  if (clearAbove) {
                    return { cls: 'is-above-bar', style: '' };
                  }
                  return { cls: 'is-bottom-inside', style: '' };
                }
                // Pick the vertical slot inside the bar furthest from any Irradiation line point
                const candidates = [barH * 0.62, barH * 0.42, barH * 0.24, 10].filter((c) => c >= 6 && c <= barH - 8);
                let bestC = candidates[0] || Math.max(6, barH * 0.35);
                let bestDist = -1;
                candidates.forEach((c) => {
                  const minD = Math.min(...lineYInMonth.map((ly) => Math.abs(ly - c)));
                  if (minD > bestDist) {
                    bestDist = minD;
                    bestC = c;
                  }
                });
                const bottomPctOfBar = Math.max(8, Math.min(82, (bestC / barH) * 100));
                return { cls: 'is-shifted', style: `bottom:${bottomPctOfBar.toFixed(1)}%;` };
              };

              const fmtInnerVal = (cfg, x) => {
                if (activeBarMetrics.length < 2) {
                  return cfg.fmtBar ? cfg.fmtBar(x) : fmtNum(x, cfg.dec);
                }
                const n = Number(x || 0);
                if (cfg.key === 'revenue') {
                  if (Math.abs(n) >= 1e7) return `₹${(n / 1e7).toFixed(1)}C`;
                  if (Math.abs(n) >= 1e5) return `₹${Math.round(n / 1e5)}L`;
                  if (Math.abs(n) >= 1e3) return `₹${Math.round(n / 1e3)}k`;
                  return `₹${Math.round(n)}`;
                }
                if (cfg.key === 'pr') return `${fmtNum(n, 0)}%`;
                if (Math.abs(n) >= 1000) return `${(n / 1000).toFixed(1)}k`;
                return fmtNum(n, 0);
              };

              const edgeCls = idx <= 1 ? 'is-left' : idx >= cmpSeries.length - 2 ? 'is-right' : '';
              const barSlots = [];
              activeBarMetrics.forEach((mk, mIdx) => {
                const cfg = cmpMetricConfigs[mk];
                const v = pt.values[mk];
                const sc = barScales[mk];
                const fmtTipVal = (x) => (cfg.fmtTip ? cfg.fmtTip(x) : `${fmtNum(x, cfg.tipDec)} ${cfg.unit}`);
                if (mIdx > 0 && barSlots.length) {
                  barSlots.push('<span class="ixd-cmp-pair-gap" aria-hidden="true"></span>');
                }
                if (v.proj !== null) {
                  const h = sc(v.proj);
                  const col = getColor(`${mk}_proj`);
                  const lblPos = pickBarLabelPos(h);
                  const sitesMeta = v.projSites ? `<div class="ixd-mini-tip-meta">${v.projSites} site${v.projSites === 1 ? '' : 's'}</div>` : '';
                  const valCls = activeBarMetrics.length >= 2 ? 'is-compact' : '';
                  barSlots.push(
                    `<div class="ixd-cmp-bar-slot ixd-hybrid-slot">
                      <div class="ixd-cmp-bar ixd-bar-polished ixd-bar-interactive" style="height:${h.toFixed(2)}%;background:${barGrad(col)};">
                        <span class="ixd-bar-inner-val ${valCls} ${lblPos.cls}" style="${lblPos.style}">${fmtInnerVal(cfg, v.proj)}</span>
                        <span class="ixd-mini-tip ${edgeCls}">
                          <span class="ixd-mini-tip-head"><i style="background:${col};"></i>${pt.label} · Proj ${cfg.shortLabel}</span>
                          <strong class="ixd-mini-tip-val">${fmtTipVal(v.proj)}</strong>
                          ${v.act !== null ? `<div class="ixd-mini-tip-meta">Actual: ${fmtTipVal(v.act)}</div>` : ''}
                          ${sitesMeta}
                        </span>
                      </div>
                    </div>`
                  );
                }
                if (v.act !== null) {
                  const h = sc(v.act);
                  const col = getColor(`${mk}_act`);
                  const lblPos = pickBarLabelPos(h);
                  let varLine = '';
                  if (v.proj !== null && v.proj > 0) {
                    const vp = ((v.act - v.proj) / v.proj) * 100;
                    varLine = `<div class="ixd-mini-tip-sub ${vp >= 0 ? 'is-up' : 'is-dn'}">vs Proj: ${vp >= 0 ? '+' : ''}${fmtNum(vp, 1)}%</div>`;
                  }
                  const sitesMeta = v.actSites ? `<div class="ixd-mini-tip-meta">${v.actSites} site${v.actSites === 1 ? '' : 's'}</div>` : '';
                  const valCls = activeBarMetrics.length >= 2 ? 'is-compact' : '';
                  barSlots.push(
                    `<div class="ixd-cmp-bar-slot ixd-hybrid-slot">
                      <div class="ixd-cmp-bar ixd-bar-polished ixd-bar-interactive" style="height:${h.toFixed(2)}%;background:${barGrad(col)};">
                        <span class="ixd-bar-inner-val ${valCls} ${lblPos.cls}" style="${lblPos.style}">${fmtInnerVal(cfg, v.act)}</span>
                        <span class="ixd-mini-tip ${edgeCls}">
                          <span class="ixd-mini-tip-head"><i style="background:${col};"></i>${pt.label} · Act ${cfg.shortLabel}</span>
                          <strong class="ixd-mini-tip-val">${fmtTipVal(v.act)}</strong>
                          ${v.proj !== null ? `<div class="ixd-mini-tip-meta">Proj: ${fmtTipVal(v.proj)}</div>` : ''}
                          ${varLine}
                          ${sitesMeta}
                        </span>
                      </div>
                    </div>`
                  );
                }
              });

              return `<div class="ixd-gen-cmp-group ixd-hybrid-group">${barSlots.join('')}</div>`;
            })
            .join('')}
                          </div>

                          <svg class="ixd-hybrid-lines" viewBox="0 0 ${svgW} ${svgH}" preserveAspectRatio="none" aria-hidden="true">
                            ${irrProjPoly ? `<polyline class="ixd-line-path is-irr-proj" style="stroke:${getColor('irr_proj')};" points="${irrProjPoly}" vector-effect="non-scaling-stroke" />` : ''}
                            ${irrActPoly ? `<polyline class="ixd-line-path is-irr-act" style="stroke:${getColor('irr_act')};" points="${irrActPoly}" vector-effect="non-scaling-stroke" />` : ''}
                          </svg>

                          <div class="ixd-hybrid-markers" aria-hidden="true">
                            ${lineDotsHtml.join('')}
                          </div>
                        </div>
                        <div class="ixd-gen-cmp-axis ixd-hybrid-axis">
                          ${cmpSeries.map((pt) => `<span><i class="ixd-x-tick" aria-hidden="true"></i>${pt.label}</span>`).join('')}
                        </div>
                      </div>
                      ${showIrrLine && irrAxis.ticks.length
            ? `<div class="ixd-y-axis is-right" aria-hidden="true">
                            <span class="ixd-axis-unit">kWh/m²</span>
                            <div class="ixd-y-axis-ticks">${rightAxisTicksHtml}</div>
                          </div>`
            : ''
          }
                    </div>`
          : `<div class="ixd-gen-cmp-empty">${activeMetrics.length ? 'No uploaded actual or projected data available for this selection.' : 'Toggle a metric switch above to plot comparison data.'}</div>`
        }
              </div>

              <details class="twin">
                <summary>Show comparison table</summary>
                <table>
                  <thead>
                    <tr>
                      <th>Period</th>
                      <th>Inv Gen Act (MWh)</th>
                      <th>Inv Gen Proj (MWh)</th>
                      <th>Net Billed Act (MWh)</th>
                      <th>Net Billed Proj (MWh)</th>
                      <th>Cum Irr Act (kWh/m²)</th>
                      <th>Cum Irr Proj (kWh/m²)</th>
                      <th>PR Act (%)</th>
                      <th>PR Proj (%)</th>
                      <th>Rev Act (₹)</th>
                      <th>Rev Proj (₹)</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${cmpSeries
          .map(
            (pt) => {
              const revAct = getCmpVal(pt.raw, 'actual_revenue_inr', null);
              const revProj = getCmpVal(pt.raw, 'projected_revenue_inr', null);
              return `<tr>
                        <td>${pt.label}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'actual_gen_mwh', cmpMetricConfigs.gen.fallbackAct), 2)}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'projected_gen_mwh', null), 2)}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'actual_net_billed_mwh', cmpMetricConfigs.net_billed.fallbackAct), 2)}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'projected_net_billed_mwh', null), 2)}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'actual_cum_irr', null), 2)}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'projected_cum_irr', null), 2)}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'actual_pr_pct', null), 1, '%')}</td>
                        <td>${fmtCell(getCmpVal(pt.raw, 'projected_pr_pct', null), 1, '%')}</td>
                        <td>${revAct !== null ? fmtInrExact(revAct) : '—'}</td>
                        <td>${revProj !== null ? fmtInrExact(revProj) : '—'}</td>
                      </tr>`;
            }
          )
          .join('')}
                  </tbody>
                </table>
              </details>
            </article>
      `;

      const siteComparisonCardHtml = (() => {
        const cmpSource = this.data.cmp_sites || sites;
        const hasCmpFilter = this.cmpSiteIds && this.cmpSiteIds.size > 0;
        const cmpFiltered = hasCmpFilter ? cmpSource.filter((s) => this.cmpSiteIds.has(String(s.id))) : cmpSource;
        const cmpSites = [...cmpFiltered]
          .filter((s) => (Number(s[this.barMetric]) || 0) > 0)
          .sort((a, b) => (b[this.barMetric] || 0) - (a[this.barMetric] || 0));
        const cmpVals = cmpSites.map((s) => Number(s[this.barMetric]) || 0);
        const cmpMaxVal = Math.max(...cmpVals, 1);
        const cmpMinVal = cmpVals.length ? Math.min(...cmpVals) : 0;
        const cmpSpread = cmpMaxVal > 0 ? (cmpMaxVal - cmpMinVal) / cmpMaxVal : 0;
        const useRelativeZoom = cmpSites.length >= 2 && cmpMaxVal > cmpMinVal && cmpSpread < 0.35;
        const barHeightPct = (v) => {
          if (v <= 0) return 2;
          if (cmpSites.length <= 1 || cmpMaxVal === cmpMinVal) return 82;
          if (useRelativeZoom) {
            return Math.round(28 + ((v - cmpMinVal) / (cmpMaxVal - cmpMinVal)) * 56);
          }
          return Math.max(8, Math.round((v / cmpMaxVal) * 84));
        };
        const cmpTotalVal = cmpSites.reduce((acc, s) => acc + (s[this.barMetric] || 0), 0);
        const cmpActiveSite = this.selectedSiteIdx !== null && cmpSites[this.selectedSiteIdx] ? cmpSites[this.selectedSiteIdx] : null;
        return `
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head">
                <div>
                  <h2>Site Comparison</h2>
                </div>
                <div class="ixd-seg ixd-glass" role="group" data-ixd-bar-metric>
                  <button type="button" data-metric="specific_yield" aria-pressed="${this.barMetric === 'specific_yield'}">Gen Yield (kWh/kWp)</button>
                  <button type="button" data-metric="export_yield" aria-pressed="${this.barMetric === 'export_yield'}">Export Yield (kWh/kWp)</button>
                </div>
              </div>
              <div style="display:flex;align-items:center;justify-content:flex-end;gap:5px;flex-wrap:wrap;margin-top:8px;">
                <input type="date" class="ixd-select" data-ixd-cmp-start value="${this.cmpStart || ''}" aria-label="Comparison start date" title="From date" style="padding:4px 6px;font-size:11px;" />
                <input type="date" class="ixd-select" data-ixd-cmp-end value="${this.cmpEnd || ''}" aria-label="Comparison end date" title="To date" style="padding:4px 6px;font-size:11px;" />
                ${this.cmpStart || this.cmpEnd ? `<button type="button" class="ixd-select" data-ixd-cmp-clear style="padding:4px 8px;font-size:11px;cursor:pointer;">Reset</button>` : ''}
                <div class="ixd-dd" style="position:relative;">
                  <button type="button" class="ixd-select" data-ixd-cmp-dd-btn aria-expanded="${this.cmpDdOpen ? 'true' : 'false'}" style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;padding:4px 8px;font-size:11px;">
                    <span>${!this.cmpSiteIds || this.cmpSiteIds.size === 0 ? `All Sites (${sites.length})` : this.cmpSiteIds.size === 1 ? (sites.find((s) => this.cmpSiteIds.has(String(s.id)))?.name || '1 Site') : `${this.cmpSiteIds.size} Sites`}</span>
                    <span style="font-size:10px;opacity:0.7;">▾</span>
                  </button>
                  <div data-ixd-cmp-dd-menu style="display:${this.cmpDdOpen ? 'block' : 'none'};position:absolute;right:0;top:calc(100% + 6px);min-width:200px;max-width:calc(100vw - 48px);padding:8px;border-radius:14px;background:var(--glass-strong);border:1px solid var(--edge);backdrop-filter:blur(18px);box-shadow:var(--shadow);z-index:20;">
                    <label style="display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;font-size:12.5px;font-weight:600;color:var(--text);">
                      <input type="checkbox" data-ixd-cmp-all-cb ${!this.cmpSiteIds || this.cmpSiteIds.size === 0 ? 'checked' : ''} style="accent-color:var(--cat-1);" />
                      <span>All Sites</span>
                    </label>
                    <div style="height:1px;background:var(--grid);margin:4px 0;"></div>
                    ${sites
            .map((st) => {
              const checked = !this.cmpSiteIds || this.cmpSiteIds.size === 0 || this.cmpSiteIds.has(String(st.id));
              return `<label style="display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;font-size:12.5px;color:var(--text);">
                          <input type="checkbox" data-ixd-cmp-cb="${st.id}" ${checked ? 'checked' : ''} style="accent-color:var(--cat-1);" />
                          <span>${st.name}</span>
                        </label>`;
            })
            .join('')}
                  </div>
                </div>
              </div>
              <div class="ixd-b-cap">
                <span>${metricLabels[this.barMetric].label}${useRelativeZoom ? ' · Relative scale' : ''}</span>
              </div>
              <div class="ixd-b-chart" data-ixd-site-bars>
                ${cmpSites.length
            ? cmpSites
              .map((site, idx) => {
                const val = site[this.barMetric] || 0;
                const deltaKey = `${this.barMetric}_delta_pct`;
                const delta = site[deltaKey];
                const deltaHtml =
                  delta !== null && delta !== undefined
                    ? ` <span style="font:700 10px Manrope,sans-serif;color:${delta >= 0 ? 'var(--good-ink)' : 'var(--bad-ink)'};">(${delta >= 0 ? '+' : ''}${fmtNum(delta, 1)}%)</span>`
                    : '';
                const deltaTitle =
                  delta !== null && delta !== undefined ? ` (${delta >= 0 ? '+' : ''}${fmtNum(delta, 1)}% vs last month)` : '';
                const hPct = barHeightPct(val);
                const rawMeta = ` · Gen: ${fmtNum(site.gen_mwh, 2)} MWh · Export: ${fmtNum(site.net_billed_mwh, 2)} MWh${site.dc_kwp ? ` · DC: ${fmtNum(site.dc_kwp, 1)} kWp` : ''}`;
                return `<div class="ixd-b-col ${this.selectedSiteIdx === idx ? 'on' : ''}" data-site-idx="${idx}" title="${site.name}: ${fmtNum(val, 2)} ${metricLabels[this.barMetric].unit}${deltaTitle}${rawMeta}" style="display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;">
                            <span style="font:600 11px Manrope,sans-serif;color:var(--text);margin-bottom:4px;white-space:nowrap;">${fmtNum(val, 2)}${deltaHtml}</span>
                            <div class="ixd-b-bar" style="height:${hPct}%; background: linear-gradient(180deg, var(--cat-1), color-mix(in srgb, var(--cat-1) 40%, transparent));"></div>
                          </div>`;
              })
              .join('')
            : `<div style="margin:auto;color:var(--muted);font-size:13px;">No DPGR site data in this period.</div>`
          }
              </div>
              <div class="ixd-b-axis">
                ${cmpSites.map((site) => `<span>${site.name}</span>`).join('')}
              </div>
              <details class="twin">
                <summary>Show site comparison table</summary>
                <table>
                  <thead>
                    <tr><th>Site</th><th>Gen Yield (kWh/kWp)</th><th>Export Yield (kWh/kWp)</th><th>Gen (MWh)</th><th>Export (MWh)</th><th>PR %</th></tr>
                  </thead>
                  <tbody>
                    ${cmpSites
            .map(
              (st) =>
                `<tr><td>${st.name}</td><td>${fmtNum(st.specific_yield, 2)}</td><td>${fmtNum(st.export_yield, 2)}</td><td>${fmtNum(st.gen_mwh, 2)}</td><td>${fmtNum(st.net_billed_mwh, 2)}</td><td>${fmtNum(st.pr_pct, 1)}%</td></tr>`
            )
            .join('')}
                  </tbody>
                </table>
              </details>
            </article>
      `;
      })();

      const hasIrrTarget = s.target_irr_kwh_m2 !== null && s.target_irr_kwh_m2 !== undefined && Number(s.target_irr_kwh_m2) > 0;
      const targetActualMwh = hasTarget && s.target_actual_mwh !== undefined && s.target_actual_mwh !== null
        ? Number(s.target_actual_mwh)
        : Number(s.net_billed_mwh || 0);
      const targetActualIrr = s.target_irr_actual_kwh_m2 !== undefined && s.target_irr_actual_kwh_m2 !== null
        ? Number(s.target_irr_actual_kwh_m2)
        : 0;

      const taItemsAll = [
        {
          key: 'export',
          label: 'Export',
          menuLabel: 'Export (Net Billed)',
          short: 'EXP',
          unit: 'MWh',
          dec: 2,
          hasTarget,
          actual: targetActualMwh,
          target: hasTarget ? Number(s.target_mwh) : null,
          pct: hasTarget ? Number(s.target_pct || 0) : null,
          diff: hasTarget ? (s.target_diff_mwh !== null && s.target_diff_mwh !== undefined ? Number(s.target_diff_mwh) : targetActualMwh - Number(s.target_mwh)) : null,
          diffPct: hasTarget ? (s.target_diff_pct !== null && s.target_diff_pct !== undefined ? Number(s.target_diff_pct) : ((targetActualMwh - Number(s.target_mwh)) / Number(s.target_mwh)) * 100) : null,
          daysLabel: s.target_days_label || '',
          baseColor: '#059669',
          surplusColor: '#34d399',
          pillBg: '#059669',
          pillText: '#ffffff',
          surplusPillBg: '#34d399',
          surplusPillText: '#06281e',
        },
        {
          key: 'irr',
          label: 'Irradiation',
          menuLabel: 'Irradiation (Cumul. GII)',
          short: 'IRR',
          unit: 'kWh/m²',
          dec: 2,
          hasTarget: hasIrrTarget,
          actual: targetActualIrr,
          target: hasIrrTarget ? Number(s.target_irr_kwh_m2) : null,
          pct: hasIrrTarget ? Number(s.target_irr_pct || 0) : null,
          diff: hasIrrTarget ? (s.target_irr_diff !== null && s.target_irr_diff !== undefined ? Number(s.target_irr_diff) : targetActualIrr - Number(s.target_irr_kwh_m2)) : null,
          diffPct: hasIrrTarget ? (s.target_irr_diff_pct !== null && s.target_irr_diff_pct !== undefined ? Number(s.target_irr_diff_pct) : ((targetActualIrr - Number(s.target_irr_kwh_m2)) / Number(s.target_irr_kwh_m2)) * 100) : null,
          daysLabel: s.target_irr_days_label || s.target_days_label || '',
          baseColor: '#d97706',
          surplusColor: '#fbbf24',
          pillBg: '#d97706',
          pillText: '#ffffff',
          surplusPillBg: '#fbbf24',
          surplusPillText: '#3b1d02',
        },
      ];

      if (!this.taMetrics) this.taMetrics = new Set(['export', 'irr']);
      const taSelected = taItemsAll.filter((it) => this.taMetrics.has(it.key));
      const taCount = taSelected.length;
      const taBtnLabel = taCount === 2 ? 'Export & Irradiation' : taCount === 1 ? taSelected[0].label : 'Select Metrics';
      const taSubLabel = taCount === 2
        ? `Export & Cumulative GII vs target${s.target_days_label ? ` (${s.target_days_label})` : ''}`
        : taCount === 1
          ? (() => {
              const it = taSelected[0];
              return `${fmtNum(it.actual, it.dec)} ${it.unit} vs ${it.hasTarget ? `${fmtNum(it.target, it.dec)} ${it.unit} target` : 'N/A target'}${it.daysLabel ? ` (${it.daysLabel})` : ''}`;
            })()
          : 'Choose Export, Irradiation, or both';

      const taPolar = (cx, cy, rad, deg) => {
        const a = (deg * Math.PI) / 180;
        return { x: cx + rad * Math.cos(a), y: cy + rad * Math.sin(a) };
      };
      const taArcPath = (cx, cy, rad, startDeg, endDeg) => {
        const sweep = Math.max(0.15, endDeg - startDeg);
        const sPt = taPolar(cx, cy, rad, startDeg);
        const ePt = taPolar(cx, cy, rad, startDeg + Math.min(359.9, sweep));
        const large = sweep > 180 ? 1 : 0;
        return `M ${sPt.x.toFixed(2)} ${sPt.y.toFixed(2)} A ${rad} ${rad} 0 ${large} 1 ${ePt.x.toFixed(2)} ${ePt.y.toFixed(2)}`;
      };

      const taTargetedPcts = taSelected.filter((it) => it.hasTarget && it.pct !== null).map((it) => it.pct);
      const taMaxPct = taTargetedPcts.length ? Math.max(...taTargetedPcts) : 0;
      const taScaleMax = taMaxPct > 100 ? Math.max(125, Math.ceil((taMaxPct * 1.05) / 25) * 25) : 100;
      const taStartDeg = 135;
      const taTotalSweep = 270;
      const taEndDeg = taStartDeg + taTotalSweep;
      const taCx = 132;
      const taCy = 132;
      const taRadii = taCount === 2 ? [104, 78] : [96];
      const taStrokeW = taCount === 2 ? 17 : 19;
      const taTargetDeg = taStartDeg + taTotalSweep * (100 / taScaleMax);

      const taDefaultCenterHtml = (() => {
        if (taCount === 2) {
          return taSelected
            .map((it, idx) => {
              const color = it.hasTarget ? (it.pct > 100 ? it.surplusColor : it.baseColor) : 'var(--muted)';
              const valStr = it.hasTarget ? `${fmtNum(it.pct, 0)}%` : 'N/A';
              const itemHtml = `<div class="ixd-ta-dual-item"><strong style="color:${color};">${valStr}</strong><span style="color:${it.baseColor};">${it.short}</span></div>`;
              return idx === 0 ? itemHtml : `<div class="ixd-ta-dual-divider"></div>${itemHtml}`;
            })
            .join('');
        }
        if (taCount === 1) {
          const it = taSelected[0];
          if (it.hasTarget) {
            const color = it.pct > 100 ? it.surplusColor : it.baseColor;
            return `<strong style="color:${color};">${fmtNum(it.pct, 0)}%</strong><small style="color:${it.baseColor};letter-spacing:.05em;text-transform:uppercase;">${it.label}</small><small>${fmtNum(it.actual, it.dec)} ${it.unit}</small>`;
          }
          return `<strong>${fmtNum(it.actual, it.dec)}</strong><small>${it.unit}</small><small>Target: N/A</small>`;
        }
        return '';
      })();
      this._taDefaultCenterHtml = taDefaultCenterHtml;
      this._taItemsByKey = Object.fromEntries(taSelected.map((it) => [it.key, it]));

      const taSvgHtml = taCount
        ? `<div class="ixd-ta-gauge-wrap">
            <svg class="ixd-ta-rings-svg" viewBox="0 0 264 264" role="img" aria-label="Target achievement radial gauge">
              ${taSelected
                .map((it, idx) => {
                  const rad = taRadii[idx];
                  const trackD = taArcPath(taCx, taCy, rad, taStartDeg, taEndDeg);
                  const hasT = it.hasTarget && it.pct !== null;
                  const pctVal = hasT ? Math.max(0, it.pct) : 0;
                  const clampedBasePct = Math.min(pctVal, 100);
                  const baseEndDeg = taStartDeg + taTotalSweep * (Math.min(clampedBasePct, taScaleMax) / taScaleMax);
                  const isSurplus = hasT && pctVal > 100;
                  const actualClamped = Math.min(pctVal, taScaleMax);
                  const tipDeg = hasT ? taStartDeg + taTotalSweep * (actualClamped / taScaleMax) : taEndDeg;
                  const tipPt = taPolar(taCx, taCy, rad, tipDeg);
                  const pillTxt = hasT ? `${fmtNum(it.pct, 0)}%` : 'N/A';
                  const pillW = Math.max(36, pillTxt.length * 6.8 + 14);
                  const pillFill = hasT ? (isSurplus ? it.surplusPillBg : it.pillBg) : '#64748b';
                  const pillTextColor = hasT ? (isSurplus ? it.surplusPillText : it.pillText) : '#ffffff';
                  const baseArcHtml = hasT && clampedBasePct > 0
                    ? `<path class="ixd-ta-arc-base" d="${taArcPath(taCx, taCy, rad, taStartDeg, baseEndDeg)}" fill="none" stroke="${it.baseColor}" stroke-width="${taStrokeW}" stroke-linecap="round" style="color:${it.baseColor};" />`
                    : '';
                  const surplusArcHtml = isSurplus
                    ? `<path class="ixd-ta-arc-surplus" d="${taArcPath(taCx, taCy, rad, taTargetDeg, tipDeg)}" fill="none" stroke="${it.surplusColor}" stroke-width="${taStrokeW}" stroke-linecap="round" style="color:${it.surplusColor};" />`
                    : '';
                  const tickHtml = taScaleMax > 100
                    ? (() => {
                        const innerPt = taPolar(taCx, taCy, rad - taStrokeW / 2 - 2.5, taTargetDeg);
                        const outerPt = taPolar(taCx, taCy, rad + taStrokeW / 2 + 2.5, taTargetDeg);
                        return `<line class="ixd-ta-tick-halo" x1="${innerPt.x.toFixed(2)}" y1="${innerPt.y.toFixed(2)}" x2="${outerPt.x.toFixed(2)}" y2="${outerPt.y.toFixed(2)}" /><line class="ixd-ta-tick-line" x1="${innerPt.x.toFixed(2)}" y1="${innerPt.y.toFixed(2)}" x2="${outerPt.x.toFixed(2)}" y2="${outerPt.y.toFixed(2)}" />`;
                      })()
                    : '';
                  return `<g class="ixd-ta-ring-group" data-ixd-ta-ring="${it.key}">
                    <path class="ixd-ta-track" d="${trackD}" fill="none" stroke-width="${taStrokeW}" stroke-linecap="round" ${hasT ? '' : 'stroke-dasharray="5 6"'} />
                    ${baseArcHtml}
                    ${surplusArcHtml}
                    ${tickHtml}
                    <g class="ixd-ta-pill" transform="translate(${tipPt.x.toFixed(2)}, ${tipPt.y.toFixed(2)})">
                      <rect x="${(-pillW / 2).toFixed(1)}" y="-9.5" width="${pillW.toFixed(1)}" height="19" rx="9.5" fill="${pillFill}" />
                      <text text-anchor="middle" dominant-baseline="central" fill="${pillTextColor}">${pillTxt}</text>
                    </g>
                  </g>`;
                })
                .join('')}
              ${taScaleMax > 100
                ? (() => {
                    const lblPt = taPolar(taCx, taCy, taRadii[0] + taStrokeW / 2 + 16, taTargetDeg);
                    return `<text class="ixd-ta-tick-label" x="${lblPt.x.toFixed(2)}" y="${lblPt.y.toFixed(2)}" text-anchor="middle" dominant-baseline="central">100%</text>`;
                  })()
                : ''}
            </svg>
            <div class="ixd-ta-center ${taCount === 1 ? 'is-single' : ''}" data-ixd-ta-center>${taDefaultCenterHtml}</div>
          </div>`
        : `<div class="ixd-ta-empty">Select <strong>Export</strong>, <strong>Irradiation</strong>, or both from the dropdown above.</div>`;

      const taLegendHtml = taCount
        ? `<div class="ixd-ta-legend">
            ${taSelected
              .map((it) => {
                const badge = it.hasTarget
                  ? (() => {
                      const sign = it.diff > 0 ? '+' : '';
                      const cls = it.diff >= 0 ? 'good' : 'bad';
                      return `<span class="ixd-delta ${cls}" style="font-size:11px;">${sign}${fmtNum(it.diffPct, 1)}%</span>`;
                    })()
                  : `<span class="ixd-delta" style="font-size:10.5px;"><span class="vs">No target</span></span>`;
                return `<div class="ixd-ta-legend-row" data-ixd-ta-legend="${it.key}">
                  <span class="ixd-ta-legend-main">
                    <span class="ixd-ta-dd-dot" style="background:${it.baseColor};"></span>
                    <strong>${it.label}</strong>
                  </span>
                  <span class="ixd-ta-legend-vals">${fmtNum(it.actual, it.dec)}${it.hasTarget ? ` / ${fmtNum(it.target, it.dec)}` : ''} ${it.unit}</span>
                  ${badge}
                </div>`;
              })
              .join('')}
          </div>`
        : '';

      const taScaleNoteHtml = taCount && taScaleMax > 100
        ? `<div class="ixd-ta-scale-note">Scale: 0% – ${taScaleMax}% · Tick marks 100% target (bright tip = overachievement)</div>`
        : '';

      const targetAchievementCardHtml = `
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head" style="align-items:flex-start;gap:10px;">
                <div style="min-width:0;">
                  <h2>Target Achievement</h2>
                  <p class="sub">${taSubLabel}</p>
                </div>
                <div class="ixd-dd" style="position:relative;flex-shrink:0;">
                  <button type="button" class="ixd-select ixd-ta-dd-btn" data-ixd-ta-dd-btn aria-expanded="${this.taDdOpen ? 'true' : 'false'}">
                    <span>${taBtnLabel}</span>
                    <span class="ixd-ta-count-pill">${taCount}</span>
                    <span style="font-size:10px;opacity:0.7;">▾</span>
                  </button>
                  <div class="ixd-ta-dd-menu" data-ixd-ta-dd-menu style="display:${this.taDdOpen ? 'block' : 'none'};">
                    ${taItemsAll
                      .map((it) => {
                        const checked = this.taMetrics.has(it.key);
                        const pctPreview = it.hasTarget ? `${fmtNum(it.pct, 0)}%` : 'N/A';
                        return `<label class="ixd-ta-dd-option">
                          <span class="ixd-ta-dd-left">
                            <input type="checkbox" data-ixd-ta-cb="${it.key}" ${checked ? 'checked' : ''} style="accent-color:${it.baseColor};" />
                            <span class="ixd-ta-dd-dot" style="background:${it.baseColor};"></span>
                            <span>${it.menuLabel}</span>
                          </span>
                          <span class="ixd-ta-dd-pct">${pctPreview}</span>
                        </label>`;
                      })
                      .join('')}
                  </div>
                </div>
              </div>
              ${taSvgHtml}
              ${taScaleNoteHtml}
              ${taLegendHtml}
              <div class="ixd-v-note">
                <small>DC Capacity: ${fmtPowerKpi(s.total_dc_kwp, 'kWp', 1)} • ${s.active_inverters} Inverters</small>
              </div>
            </article>
      `;

      this.viewEl.innerHTML = `
        ${this._rangeToolbarHtml('Solar Assets Overview', 'Live DPGR generation, irradiation, and compliance across sites')}
        <div class="ixd-stack">
          <section class="ixd-grid-4">
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Inverter Export</div>
              <div class="value">${fmtNum(s.net_billed_mwh, 2)} MWh</div>
              ${deltaBadge(s.net_billed_mwh, s.prev_net_billed_mwh, 'MWh')}
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label" style="margin:0;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">Maximum Generation in a Single Day</div>
              <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;margin-top:5px;">
                <button type="button" class="ixd-select" data-ixd-mg-till-date aria-pressed="${this.maxGenPeriod === 'all' ? 'true' : 'false'}" style="padding:1px 6px;font-size:10px;line-height:1.4;white-space:nowrap;cursor:pointer;flex-shrink:0;${this.maxGenPeriod === 'all' ? 'border-color:var(--mint);color:var(--mint);font-weight:700;' : ''}">Max Till Date</button>
                <select class="ixd-select" data-ixd-mg-gran aria-label="Filter maximum single day generation by month, quarter, or year" style="padding:1px 4px;font-size:10px;line-height:1.4;min-width:0;flex:1;">
                  <option value="daily" ${!this.maxGenGranularity || this.maxGenGranularity === 'daily' ? 'selected' : ''}>All Periods</option>
                  <optgroup label="By Month (All Years)">
                    ${['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
                      .map((mName, idx) => `<option value="month:${idx + 1}" ${this.maxGenGranularity === `month:${idx + 1}` ? 'selected' : ''}>${mName}</option>`)
                      .join('')}
                  </optgroup>
                  <optgroup label="By Quarter (All Years)">
                    <option value="quarter:1" ${this.maxGenGranularity === 'quarter:1' ? 'selected' : ''}>Q1 (Jan–Mar)</option>
                    <option value="quarter:2" ${this.maxGenGranularity === 'quarter:2' ? 'selected' : ''}>Q2 (Apr–Jun)</option>
                    <option value="quarter:3" ${this.maxGenGranularity === 'quarter:3' ? 'selected' : ''}>Q3 (Jul–Sep)</option>
                    <option value="quarter:4" ${this.maxGenGranularity === 'quarter:4' ? 'selected' : ''}>Q4 (Oct–Dec)</option>
                  </optgroup>
                  <optgroup label="By Year">
                    ${(this.data.available_years || [])
                      .map((y) => `<option value="year:${y}" ${this.maxGenGranularity === `year:${y}` ? 'selected' : ''}>Year ${y}</option>`)
                      .join('')}
                  </optgroup>
                </select>
                <select class="ixd-select" data-ixd-mg-site aria-label="Maximum generation plant" style="padding:1px 4px;font-size:10px;line-height:1.4;min-width:0;flex:1;">
                  <option value="" ${!this.maxGenSite ? 'selected' : ''}>All Plants</option>
                  ${sites.map((st) => `<option value="${st.id}" ${String(this.maxGenSite) === String(st.id) ? 'selected' : ''}>${st.name}</option>`).join('')}
                </select>
              </div>
              <div class="value" style="margin-top:4px;">${fmtNum((this.data.max_gen && this.data.max_gen.mwh) || 0, 2)} MWh</div>
              ${this.data.max_gen && this.data.max_gen.diff_pct !== null && this.data.max_gen.diff_pct !== undefined
                ? `<div class="ixd-delta ${this.data.max_gen.diff_pct >= 0 ? 'good' : 'bad'}">
                    <span>${this.data.max_gen.diff_pct >= 0 ? '+' : ''}${fmtNum(this.data.max_gen.diff_pct, 1)}% (${this.data.max_gen.diff_mwh >= 0 ? '+' : ''}${fmtNum(this.data.max_gen.diff_mwh, 2)} MWh)</span>
                    <span class="vs">vs avg</span>
                  </div>`
                : ''}
              <div style="font-size:11.5px;color:var(--muted);margin-top:6px;">
                ${this.data.max_gen && this.data.max_gen.date ? `${this.data.max_gen.site_name} · ${this.data.max_gen.date}` : 'No generation data'}
              </div>
            </article>
            <article class="ixd-card ixd-glass ixd-tile" style="grid-column: span 2;">
              <div class="label" style="margin:0;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">Irradiation (Average &amp; Maximum in a Single Day)</div>
              <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;margin-top:5px;">
                <button type="button" class="ixd-select" data-ixd-mi-till-date aria-pressed="${this.maxIrrPeriod === 'all' ? 'true' : 'false'}" style="padding:1px 6px;font-size:10px;line-height:1.4;white-space:nowrap;cursor:pointer;flex-shrink:0;${this.maxIrrPeriod === 'all' ? 'border-color:var(--mint);color:var(--mint);font-weight:700;' : ''}">Max Till Date</button>
                <select class="ixd-select" data-ixd-mi-gran aria-label="Filter irradiation by month, quarter, or year" style="padding:1px 4px;font-size:10px;line-height:1.4;min-width:0;flex:1;">
                  <option value="daily" ${!this.maxIrrGranularity || this.maxIrrGranularity === 'daily' ? 'selected' : ''}>All Periods</option>
                  <optgroup label="By Month (All Years)">
                    ${['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
                      .map((mName, idx) => `<option value="month:${idx + 1}" ${this.maxIrrGranularity === `month:${idx + 1}` ? 'selected' : ''}>${mName}</option>`)
                      .join('')}
                  </optgroup>
                  <optgroup label="By Quarter (All Years)">
                    <option value="quarter:1" ${this.maxIrrGranularity === 'quarter:1' ? 'selected' : ''}>Q1 (Jan–Mar)</option>
                    <option value="quarter:2" ${this.maxIrrGranularity === 'quarter:2' ? 'selected' : ''}>Q2 (Apr–Jun)</option>
                    <option value="quarter:3" ${this.maxIrrGranularity === 'quarter:3' ? 'selected' : ''}>Q3 (Jul–Sep)</option>
                    <option value="quarter:4" ${this.maxIrrGranularity === 'quarter:4' ? 'selected' : ''}>Q4 (Oct–Dec)</option>
                  </optgroup>
                  <optgroup label="By Year">
                    ${(this.data.available_years || [])
                      .map((y) => `<option value="year:${y}" ${this.maxIrrGranularity === `year:${y}` ? 'selected' : ''}>Year ${y}</option>`)
                      .join('')}
                  </optgroup>
                </select>
                <select class="ixd-select" data-ixd-mi-site aria-label="Irradiation plant" style="padding:1px 4px;font-size:10px;line-height:1.4;min-width:0;flex:1;">
                  <option value="" ${!this.maxIrrSite ? 'selected' : ''}>All Plants</option>
                  ${sites.map((st) => `<option value="${st.id}" ${String(this.maxIrrSite) === String(st.id) ? 'selected' : ''}>${st.name}</option>`).join('')}
                </select>
              </div>
              <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:14px;margin-top:8px;align-items:start;">
                <div>
                  <div style="font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:0.03em;">Specific Yield</div>
                  <div class="value" style="margin-top:3px;">${fmtNum((this.data.max_irr && this.data.max_irr.specific_yield) || 0, 2)} kWh/kWp</div>
                  <div style="font-size:11px;color:var(--muted);margin-top:4px;">Selected period avg</div>
                </div>
                <div style="border-left:1px solid var(--line, rgba(255,255,255,0.12));padding-left:14px;">
                  <div style="font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:0.03em;">Average Irradiation</div>
                  <div class="value" style="margin-top:3px;">${fmtNum((this.data.max_irr && this.data.max_irr.avg_val) || 0, 2)} kWh/m²</div>
                  <div style="font-size:11px;color:var(--muted);margin-top:4px;">Selected period average</div>
                </div>
                <div style="border-left:1px solid var(--line, rgba(255,255,255,0.12));padding-left:14px;">
                  <div style="font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:0.03em;">Maximum Irradiation</div>
                  <div class="value" style="margin-top:3px;">${fmtNum((this.data.max_irr && this.data.max_irr.val) || 0, 2)} kWh/m²</div>
                  ${this.data.max_irr && this.data.max_irr.diff_pct !== null && this.data.max_irr.diff_pct !== undefined
                    ? `<div class="ixd-delta ${this.data.max_irr.diff_pct >= 0 ? 'good' : 'bad'}" style="display:inline-flex;flex-direction:column;align-items:flex-start;gap:1px;border-radius:8px;padding:4px 8px;line-height:1.25;white-space:nowrap;">
                        <span>${this.data.max_irr.diff_pct >= 0 ? '+' : ''}${fmtNum(this.data.max_irr.diff_pct, 1)}% <span class="vs">vs avg</span></span>
                        <span class="vs" style="font-size:10px;">(${this.data.max_irr.diff_val >= 0 ? '+' : ''}${fmtNum(this.data.max_irr.diff_val, 2)} kWh/m²)</span>
                      </div>`
                    : ''}
                  <div style="font-size:11px;color:var(--muted);margin-top:4px;">
                    ${this.data.max_irr && this.data.max_irr.date ? `${this.data.max_irr.site_name} · ${this.data.max_irr.date}` : 'No irradiation data'}
                  </div>
                </div>
              </div>
            </article>
          </section>

          <div class="ixd-row-a">
            ${targetAchievementCardHtml}

            ${siteComparisonCardHtml}
          </div>

          <div class="ixd-row-full">
            ${monthlyGenerationCardHtml}
          </div>

          <div class="ixd-row-full">
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head" style="align-items:flex-start;flex-wrap:wrap;gap:8px;">
                <div style="min-width:0;">
                  <h2>Plant PR(%)</h2>
                </div>
                <div style="display:flex;align-items:center;justify-content:flex-end;gap:4px;flex-wrap:wrap;max-width:100%;">
                  <select class="ixd-select" data-ixd-health-preset aria-label="PR period preset" style="padding:3px 6px;font-size:10.5px;">
                    <option value="" ${!this.healthPreset ? 'selected' : ''}>Period…</option>
                    <option value="month" ${this.healthPreset === 'month' ? 'selected' : ''}>Month</option>
                    <option value="q1" ${this.healthPreset === 'q1' ? 'selected' : ''}>Q1 (Jan–Mar)</option>
                    <option value="q2" ${this.healthPreset === 'q2' ? 'selected' : ''}>Q2 (Apr–Jun)</option>
                    <option value="q3" ${this.healthPreset === 'q3' ? 'selected' : ''}>Q3 (Jul–Sep)</option>
                    <option value="q4" ${this.healthPreset === 'q4' ? 'selected' : ''}>Q4 (Oct–Dec)</option>
                    <option value="h1" ${this.healthPreset === 'h1' ? 'selected' : ''}>H1 (Jan–Jun)</option>
                    <option value="h2" ${this.healthPreset === 'h2' ? 'selected' : ''}>H2 (Jul–Dec)</option>
                    <option value="year" ${this.healthPreset === 'year' ? 'selected' : ''}>Full Year</option>
                  </select>
                  <input type="date" class="ixd-select" data-ixd-health-start value="${this.healthStart || ''}" aria-label="Health start date" title="From date" style="width:106px;padding:3px 5px;font-size:10.5px;" />
                  <input type="date" class="ixd-select" data-ixd-health-end value="${this.healthEnd || ''}" aria-label="Health end date" title="To date" style="width:106px;padding:3px 5px;font-size:10.5px;" />
                  ${this.healthStart || this.healthEnd ? `<button type="button" class="ixd-select" data-ixd-health-clear style="padding:3px 6px;font-size:10.5px;cursor:pointer;">Reset</button>` : ''}
                  <div class="ixd-dd" style="position:relative;">
                    <button type="button" class="ixd-select" data-ixd-health-dd-btn aria-expanded="${this.healthDdOpen ? 'true' : 'false'}" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer;padding:3px 7px;font-size:10.5px;white-space:nowrap;">
                      <span>${!this.healthSiteIds || this.healthSiteIds.size === 0 ? `All Sites (${sites.length})` : this.healthSiteIds.size === 1 ? (sites.find((s) => this.healthSiteIds.has(String(s.id)))?.name || '1 Site') : `${this.healthSiteIds.size} Sites`}</span>
                      <span style="font-size:10px;opacity:0.7;">▾</span>
                    </button>
                    <div data-ixd-health-dd-menu style="display:${this.healthDdOpen ? 'block' : 'none'};position:absolute;right:0;top:calc(100% + 6px);min-width:200px;max-width:calc(100vw - 48px);padding:8px;border-radius:14px;background:var(--glass-strong);border:1px solid var(--edge);backdrop-filter:blur(18px);box-shadow:var(--shadow);z-index:20;">
                      <label style="display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;font-size:12.5px;font-weight:600;color:var(--text);">
                        <input type="checkbox" data-ixd-health-all-cb ${!this.healthSiteIds || this.healthSiteIds.size === 0 ? 'checked' : ''} style="accent-color:var(--cat-1);" />
                        <span>All Sites</span>
                      </label>
                      <div style="height:1px;background:var(--grid);margin:4px 0;"></div>
                      ${sites
          .map((st) => {
            const checked = !this.healthSiteIds || this.healthSiteIds.size === 0 || this.healthSiteIds.has(String(st.id));
            return `<label style="display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;font-size:12.5px;color:var(--text);">
                            <input type="checkbox" data-ixd-health-cb="${st.id}" ${checked ? 'checked' : ''} style="accent-color:var(--cat-1);" />
                            <span>${st.name}</span>
                          </label>`;
          })
          .join('')}
                    </div>
                  </div>
                </div>
              </div>
              ${(() => {
          const sourceSites = this.data.health_sites || sites;
          const hasFilter = this.healthSiteIds && this.healthSiteIds.size > 0;
          const healthSites = (hasFilter ? sourceSites.filter((s) => this.healthSiteIds.has(String(s.id))) : sourceSites)
            .filter((s) => (Number(s.pr_pct) || 0) > 0);
          if (!healthSites.length) {
            return '<p class="sub" style="margin-top:16px;">No site data available in this period.</p>';
          }
          const mtdVals = healthSites.map((s) => Number(s.mtd_pr_pct || 0));
          const mtdPrAvg = mtdVals.length ? mtdVals.reduce((a, b) => a + b, 0) / mtdVals.length : 0;
          const bW = 460;
          const bH = 210;
          const bPad = { l: 44, r: 16, t: 22, b: 36 };
          const plotW = bW - bPad.l - bPad.r;
          const plotH = bH - bPad.t - bPad.b;
          const grpW = plotW / healthSites.length;
          const barW = Math.min(28, Math.max(12, grpW * 0.28));
          const gap = Math.min(8, barW * 0.35);
          const sy = (v) => bPad.t + plotH * (1 - Math.min(100, Math.max(0, v)) / 100);
          return `
                  <div class="ixd-chart-wrap" style="margin-top:42px;">
                    <svg viewBox="0 0 ${bW} ${bH}" role="img" aria-label="Site Health and PR Breakdown Bar Chart">
                      <defs>
                        <linearGradient id="ixd-pr-bar-grad" x1="0" x2="0" y1="0" y2="1">
                          <stop offset="0%" stop-color="var(--cat-1)" stop-opacity="0.95" />
                          <stop offset="100%" stop-color="var(--cat-1)" stop-opacity="0.32" />
                        </linearGradient>
                      </defs>
                      ${[0, 25, 50, 75, 100]
              .map((tick) => {
                const y = sy(tick);
                const isBase = tick === 0;
                return `<line class="ixd-gridline" x1="${bPad.l}" y1="${y}" x2="${bW - bPad.r}" y2="${y}" ${isBase ? 'style="stroke:var(--edge-hi);stroke-width:1.2;"' : ''} />
                                  <text class="ixd-tick" fill="var(--muted)" x="${bPad.l - 6}" y="${y + 3}" text-anchor="end">${tick}%</text>`;
              })
              .join('')}
                      ${healthSites
              .map((st, idx) => {
                const cx = bPad.l + grpW * (idx + 0.5);
                const prVal = Math.min(100, Math.max(0, Number(st.pr_pct || 0)));
                const prY = sy(prVal);
                const baseY = bPad.t + plotH;
                const singleBarW = Math.min(36, Math.max(16, grpW * 0.42));
                const x1 = cx - singleBarW / 2;
                const shortName = st.name.length > 14 ? st.name.slice(0, 13) + '…' : st.name;
                return `
                            <g>
                              <rect x="${x1.toFixed(1)}" y="${prY.toFixed(1)}" width="${singleBarW.toFixed(1)}" height="${Math.max(2, baseY - prY).toFixed(1)}" rx="6" fill="url(#ixd-pr-bar-grad)" stroke="rgba(255,255,255,0.45)" stroke-width="0.75" />
                              <text class="ixd-tick" fill="var(--text)" x="${cx.toFixed(1)}" y="${(prY - 5).toFixed(1)}" text-anchor="middle">${fmtNum(prVal, 1)}%</text>
                              <text class="ixd-tick" fill="var(--muted)" x="${cx.toFixed(1)}" y="${bH - 12}" text-anchor="middle">${shortName}</text>
                            </g>
                          `;
              })
              .join('')}
                    </svg>
                  </div>
                `;
        })()}
            </article>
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

      this.viewEl.querySelectorAll('[data-ixd-cmp-switch]').forEach((chk) => {
        chk.addEventListener('change', () => {
          const mk = chk.getAttribute('data-ixd-cmp-switch');
          const cur = Array.isArray(this.cmp.metrics) ? [...this.cmp.metrics] : [];
          if (chk.checked) {
            if (!cur.includes(mk) && cur.length < 3) cur.push(mk);
          } else {
            const idx = cur.indexOf(mk);
            if (idx >= 0) cur.splice(idx, 1);
          }
          this.cmp.metrics = cur;
          this._renderOverview();
          this._bindRangeButtons();
        });
      });

      // Series Color Picker popover & persistence
      const colorBtn = this.viewEl.querySelector('[data-ixd-color-toggle]');
      const colorPop = this.viewEl.querySelector('[data-ixd-color-popover]');
      if (colorBtn && colorPop) {
        colorBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.cmpColorPopoverOpen = !this.cmpColorPopoverOpen;
          colorPop.style.display = this.cmpColorPopoverOpen ? 'block' : 'none';
          colorBtn.setAttribute('aria-expanded', this.cmpColorPopoverOpen ? 'true' : 'false');
        });
        colorPop.addEventListener('click', (e) => e.stopPropagation());
      }
      this.viewEl.querySelectorAll('[data-ixd-cmp-color]').forEach((inp) => {
        inp.addEventListener('input', () => {
          const key = inp.getAttribute('data-ixd-cmp-color');
          this.cmpColors[key] = inp.value;
          try {
            localStorage.setItem('ixd-cmp-colors-v1', JSON.stringify(this.cmpColors));
          } catch (err) {}
          this._renderOverview();
          this._bindRangeButtons();
        });
      });
      const colorResetBtn = this.viewEl.querySelector('[data-ixd-color-reset]');
      if (colorResetBtn) {
        colorResetBtn.addEventListener('click', () => {
          this.cmpColors = { ...this.defaultCmpColors };
          try {
            localStorage.removeItem('ixd-cmp-colors-v1');
          } catch (err) {}
          this._renderOverview();
          this._bindRangeButtons();
        });
      }

      this.viewEl.querySelectorAll('[data-ixd-cmp]').forEach((sel) => {
        sel.addEventListener('change', () => {
          const key = sel.getAttribute('data-ixd-cmp');
          this.cmp[key] = key === 'mode' ? sel.value : parseInt(sel.value, 10);
          this._fetchData();
        });
      });

      const healthDdBtn = this.viewEl.querySelector('[data-ixd-health-dd-btn]');
      const healthDdMenu = this.viewEl.querySelector('[data-ixd-health-dd-menu]');
      if (healthDdBtn && healthDdMenu) {
        healthDdBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.healthDdOpen = !this.healthDdOpen;
          healthDdMenu.style.display = this.healthDdOpen ? 'block' : 'none';
          healthDdBtn.setAttribute('aria-expanded', this.healthDdOpen ? 'true' : 'false');
        });
        healthDdMenu.addEventListener('click', (e) => e.stopPropagation());
        if (!this._healthDocBound) {
          this._healthDocBound = true;
          document.addEventListener('click', () => {
            if (this.healthDdOpen) {
              this.healthDdOpen = false;
              const menu = this.viewEl.querySelector('[data-ixd-health-dd-menu]');
              const btn = this.viewEl.querySelector('[data-ixd-health-dd-btn]');
              if (menu) menu.style.display = 'none';
              if (btn) btn.setAttribute('aria-expanded', 'false');
            }
          });
        }
      }
      const healthAllCb = this.viewEl.querySelector('[data-ixd-health-all-cb]');
      if (healthAllCb) {
        healthAllCb.addEventListener('change', () => {
          this.healthSiteIds = null;
          this.healthDdOpen = true;
          this._renderOverview();
          this._bindRangeButtons();
        });
      }
      this.viewEl.querySelectorAll('[data-ixd-health-cb]').forEach((cb) => {
        cb.addEventListener('change', () => {
          const sid = cb.getAttribute('data-ixd-health-cb');
          if (!this.healthSiteIds || this.healthSiteIds.size === 0) {
            this.healthSiteIds = new Set(sites.map((s) => String(s.id)));
          }
          if (cb.checked) {
            this.healthSiteIds.add(sid);
          } else {
            this.healthSiteIds.delete(sid);
          }
          if (this.healthSiteIds.size === 0 || this.healthSiteIds.size === sites.length) {
            this.healthSiteIds = null;
          }
          this.healthDdOpen = true;
          this._renderOverview();
          this._bindRangeButtons();
        });
      });
      const healthStartInput = this.viewEl.querySelector('[data-ixd-health-start]');
      const healthEndInput = this.viewEl.querySelector('[data-ixd-health-end]');
      const healthClearBtn = this.viewEl.querySelector('[data-ixd-health-clear]');
      const healthPresetSel = this.viewEl.querySelector('[data-ixd-health-preset]');
      if (healthPresetSel) {
        healthPresetSel.addEventListener('change', () => {
          const p = healthPresetSel.value;
          this.healthPreset = p;
          const now = new Date();
          const yr = (this.cmp && this.cmp.year) ? this.cmp.year : now.getFullYear();
          const lastDay = (y, m) => new Date(y, m, 0).getDate();
          const pad = (n) => String(n).padStart(2, '0');
          if (p === 'month') {
            const m = now.getMonth() + 1;
            this.healthStart = `${yr}-${pad(m)}-01`;
            this.healthEnd = `${yr}-${pad(m)}-${pad(lastDay(yr, m))}`;
          } else if (p === 'q1') {
            this.healthStart = `${yr}-01-01`;
            this.healthEnd = `${yr}-03-31`;
          } else if (p === 'q2') {
            this.healthStart = `${yr}-04-01`;
            this.healthEnd = `${yr}-06-30`;
          } else if (p === 'q3') {
            this.healthStart = `${yr}-07-01`;
            this.healthEnd = `${yr}-09-30`;
          } else if (p === 'q4') {
            this.healthStart = `${yr}-10-01`;
            this.healthEnd = `${yr}-12-31`;
          } else if (p === 'h1') {
            this.healthStart = `${yr}-01-01`;
            this.healthEnd = `${yr}-06-30`;
          } else if (p === 'h2') {
            this.healthStart = `${yr}-07-01`;
            this.healthEnd = `${yr}-12-31`;
          } else if (p === 'year') {
            this.healthStart = `${yr}-01-01`;
            this.healthEnd = `${yr}-12-31`;
          } else {
            this.healthStart = '';
            this.healthEnd = '';
          }
          this._fetchData();
        });
      }
      if (healthStartInput) {
        healthStartInput.addEventListener('change', () => {
          this.healthPreset = '';
          this.healthStart = healthStartInput.value;
          if (!this.healthEnd) this.healthEnd = healthStartInput.value;
          this._fetchData();
        });
      }
      if (healthEndInput) {
        healthEndInput.addEventListener('change', () => {
          this.healthPreset = '';
          this.healthEnd = healthEndInput.value;
          if (!this.healthStart) this.healthStart = healthEndInput.value;
          this._fetchData();
        });
      }
      if (healthClearBtn) {
        healthClearBtn.addEventListener('click', () => {
          this.healthPreset = '';
          this.healthStart = '';
          this.healthEnd = '';
          this._fetchData();
        });
      }

      const taDdBtn = this.viewEl.querySelector('[data-ixd-ta-dd-btn]');
      const taDdMenu = this.viewEl.querySelector('[data-ixd-ta-dd-menu]');
      if (taDdBtn && taDdMenu) {
        taDdBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.taDdOpen = !this.taDdOpen;
          taDdMenu.style.display = this.taDdOpen ? 'block' : 'none';
          taDdBtn.setAttribute('aria-expanded', this.taDdOpen ? 'true' : 'false');
        });
        taDdMenu.addEventListener('click', (e) => e.stopPropagation());
        if (!this._taDocBound) {
          this._taDocBound = true;
          document.addEventListener('click', () => {
            if (this.taDdOpen) {
              this.taDdOpen = false;
              const menu = this.viewEl.querySelector('[data-ixd-ta-dd-menu]');
              const btn = this.viewEl.querySelector('[data-ixd-ta-dd-btn]');
              if (menu) menu.style.display = 'none';
              if (btn) btn.setAttribute('aria-expanded', 'false');
            }
          });
        }
      }
      this.viewEl.querySelectorAll('[data-ixd-ta-cb]').forEach((cb) => {
        cb.addEventListener('change', () => {
          const k = cb.getAttribute('data-ixd-ta-cb');
          if (!this.taMetrics) this.taMetrics = new Set(['export', 'irr']);
          if (cb.checked) this.taMetrics.add(k);
          else this.taMetrics.delete(k);
          this.taDdOpen = true;
          this._renderOverview();
          this._bindRangeButtons();
        });
      });

      const taCenter = this.viewEl.querySelector('[data-ixd-ta-center]');
      const taRingEls = Array.from(this.viewEl.querySelectorAll('[data-ixd-ta-ring]'));
      const taLegendEls = Array.from(this.viewEl.querySelectorAll('[data-ixd-ta-legend]'));
      const setTaHover = (key) => {
        taRingEls.forEach((el) => {
          const k = el.getAttribute('data-ixd-ta-ring');
          el.classList.toggle('is-active', Boolean(key) && k === key);
          el.classList.toggle('is-dimmed', Boolean(key) && k !== key);
        });
        taLegendEls.forEach((el) => {
          const k = el.getAttribute('data-ixd-ta-legend');
          el.classList.toggle('is-active', Boolean(key) && k === key);
          el.classList.toggle('is-dimmed', Boolean(key) && k !== key);
        });
        if (!taCenter) return;
        const item = key && this._taItemsByKey ? this._taItemsByKey[key] : null;
        if (!item) {
          taCenter.innerHTML = this._taDefaultCenterHtml || '';
          return;
        }
        if (item.hasTarget) {
          const col = item.pct > 100 ? item.surplusColor : item.baseColor;
          taCenter.innerHTML = `<strong style="color:${col};">${fmtNum(item.pct, 0)}%</strong><small style="color:${item.baseColor};text-transform:uppercase;letter-spacing:.05em;">${item.label}</small><small>${fmtNum(item.actual, item.dec)} / ${fmtNum(item.target, item.dec)} ${item.unit}</small>`;
        } else {
          taCenter.innerHTML = `<strong>${fmtNum(item.actual, item.dec)}</strong><small style="color:${item.baseColor};text-transform:uppercase;letter-spacing:.05em;">${item.label}</small><small>Target: N/A</small>`;
        }
      };
      taRingEls.forEach((el) => {
        const k = el.getAttribute('data-ixd-ta-ring');
        el.addEventListener('mouseenter', () => setTaHover(k));
        el.addEventListener('mouseleave', () => setTaHover(null));
      });
      taLegendEls.forEach((el) => {
        const k = el.getAttribute('data-ixd-ta-legend');
        el.addEventListener('mouseenter', () => setTaHover(k));
        el.addEventListener('mouseleave', () => setTaHover(null));
      });

      const cmpDdBtn = this.viewEl.querySelector('[data-ixd-cmp-dd-btn]');
      const cmpDdMenu = this.viewEl.querySelector('[data-ixd-cmp-dd-menu]');
      if (cmpDdBtn && cmpDdMenu) {
        cmpDdBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.cmpDdOpen = !this.cmpDdOpen;
          cmpDdMenu.style.display = this.cmpDdOpen ? 'block' : 'none';
          cmpDdBtn.setAttribute('aria-expanded', this.cmpDdOpen ? 'true' : 'false');
        });
        cmpDdMenu.addEventListener('click', (e) => e.stopPropagation());
        if (!this._cmpDocBound) {
          this._cmpDocBound = true;
          document.addEventListener('click', () => {
            if (this.cmpDdOpen) {
              this.cmpDdOpen = false;
              const menu = this.viewEl.querySelector('[data-ixd-cmp-dd-menu]');
              const btn = this.viewEl.querySelector('[data-ixd-cmp-dd-btn]');
              if (menu) menu.style.display = 'none';
              if (btn) btn.setAttribute('aria-expanded', 'false');
            }
          });
        }
      }
      const cmpAllCb = this.viewEl.querySelector('[data-ixd-cmp-all-cb]');
      if (cmpAllCb) {
        cmpAllCb.addEventListener('change', () => {
          this.cmpSiteIds = null;
          this.cmpDdOpen = true;
          this.selectedSiteIdx = null;
          this._renderOverview();
          this._bindRangeButtons();
        });
      }
      this.viewEl.querySelectorAll('[data-ixd-cmp-cb]').forEach((cb) => {
        cb.addEventListener('change', () => {
          const sid = cb.getAttribute('data-ixd-cmp-cb');
          if (!this.cmpSiteIds || this.cmpSiteIds.size === 0) {
            this.cmpSiteIds = new Set(sites.map((s) => String(s.id)));
          }
          if (cb.checked) {
            this.cmpSiteIds.add(sid);
          } else {
            this.cmpSiteIds.delete(sid);
          }
          if (this.cmpSiteIds.size === 0 || this.cmpSiteIds.size === sites.length) {
            this.cmpSiteIds = null;
          }
          this.cmpDdOpen = true;
          this.selectedSiteIdx = null;
          this._renderOverview();
          this._bindRangeButtons();
        });
      });
      const cmpStartInput = this.viewEl.querySelector('[data-ixd-cmp-start]');
      const cmpEndInput = this.viewEl.querySelector('[data-ixd-cmp-end]');
      const cmpClearBtn = this.viewEl.querySelector('[data-ixd-cmp-clear]');
      if (cmpStartInput) {
        cmpStartInput.addEventListener('change', () => {
          this.cmpStart = cmpStartInput.value;
          if (!this.cmpEnd) this.cmpEnd = cmpStartInput.value;
          this._fetchData();
        });
      }
      if (cmpEndInput) {
        cmpEndInput.addEventListener('change', () => {
          this.cmpEnd = cmpEndInput.value;
          if (!this.cmpStart) this.cmpStart = cmpEndInput.value;
          this._fetchData();
        });
      }
      if (cmpClearBtn) {
        cmpClearBtn.addEventListener('click', () => {
          this.cmpStart = '';
          this.cmpEnd = '';
          this._fetchData();
        });
      }
      const mgTillDateBtn = this.viewEl.querySelector('[data-ixd-mg-till-date]');
      const mgGranSel = this.viewEl.querySelector('[data-ixd-mg-gran]');
      const mgPeriodSel = this.viewEl.querySelector('[data-ixd-mg-period]');
      const mgSiteSel = this.viewEl.querySelector('[data-ixd-mg-site]');
      if (mgGranSel) {
        mgGranSel.addEventListener('change', () => {
          this.maxGenGranularity = mgGranSel.value;
          this._fetchData();
        });
      }
      if (mgTillDateBtn) {
        mgTillDateBtn.addEventListener('click', () => {
          this.maxGenPeriod = this.maxGenPeriod === 'all' ? '' : 'all';
          this._fetchData();
        });
      }
      if (mgPeriodSel) {
        mgPeriodSel.addEventListener('change', () => {
          this.maxGenPeriod = mgPeriodSel.value;
          this._fetchData();
        });
      }
      if (mgSiteSel) {
        mgSiteSel.addEventListener('change', () => {
          this.maxGenSite = mgSiteSel.value;
          this._fetchData();
        });
      }
      const miTillDateBtn = this.viewEl.querySelector('[data-ixd-mi-till-date]');
      const miGranSel = this.viewEl.querySelector('[data-ixd-mi-gran]');
      const miSiteSel = this.viewEl.querySelector('[data-ixd-mi-site]');
      if (miTillDateBtn) {
        miTillDateBtn.addEventListener('click', () => {
          this.maxIrrPeriod = this.maxIrrPeriod === 'all' ? '' : 'all';
          this._fetchData();
        });
      }
      if (miGranSel) {
        miGranSel.addEventListener('change', () => {
          this.maxIrrGranularity = miGranSel.value;
          this._fetchData();
        });
      }
      if (miSiteSel) {
        miSiteSel.addEventListener('change', () => {
          this.maxIrrSite = miSiteSel.value;
          this._fetchData();
        });
      }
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
                ${(() => {
          const genSites = sites
            .filter((s) => (Number(s.gen_mwh) || 0) > 0)
            .sort((a, b) => b.gen_mwh - a.gen_mwh);
          if (!genSites.length) {
            return '<p class="sub">No site generation data in this period.</p>';
          }
          return genSites
            .map((st, idx) => {
              const share = (st.gen_mwh / totalSiteGen) * 100;
              return `<div class="ixd-rk">
                        <span>${st.name}</span>
                        <span class="ixd-rk-val">${fmtNum(st.gen_mwh, 2)} MWh (${fmtNum(share, 1)}%)</span>
                        <span class="ixd-rk-bar"><i style="width:${share.toFixed(1)}%; background:${CAT_COLORS[idx % CAT_COLORS.length]};"></i></span>
                      </div>`;
            })
            .join('');
        })()}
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
                ${(() => {
          const yieldSites = sites
            .filter((s) => (Number(s.specific_yield) || 0) > 0)
            .sort((a, b) => b.specific_yield - a.specific_yield);
          if (!yieldSites.length) {
            return '<p class="sub">No site yield data in this period.</p>';
          }
          return yieldSites
            .map((st, idx) => {
              const w = (st.specific_yield / maxYield) * 100;
              return `<div class="ixd-rk">
                        <span>${st.name} (${fmtPowerKpi(st.dc_kwp, 'kWp', 0)})</span>
                        <span class="ixd-rk-val">${fmtNum(st.specific_yield, 2)} kWh/kWp</span>
                        <span class="ixd-rk-bar"><i style="width:${w.toFixed(1)}%; background:${CAT_COLORS[(idx + 1) % CAT_COLORS.length]};"></i></span>
                      </div>`;
            })
            .join('');
        })()}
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

      const cleanData = this.data.cleaning_impact || { window_days: this.cleanWindow || 3, events: [], summary: {} };
      const allEvents = Array.isArray(cleanData.events) ? cleanData.events : [];
      const filteredEvents = this.cleanSiteId
        ? allEvents.filter((ev) => String(ev.site_id) === String(this.cleanSiteId))
        : allEvents;
      const showSitePrefix = !this.cleanSiteId && sites.length > 1;

      const fmtInrSigned = (v) => {
        if (v === null || v === undefined) return '—';
        const n = Number(v);
        const abs = Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: 0, maximumFractionDigits: 0 });
        return `${n >= 0 ? '+' : '-'}₹${abs}`;
      };
      const fmtInrCompact = (v) => {
        const n = Number(v || 0);
        const sign = n < 0 ? '-' : '';
        const abs = Math.abs(n);
        if (abs >= 1e5) return `${sign}₹${(abs / 1e5).toFixed(1)}L`;
        if (abs >= 1e3) return `${sign}₹${(abs / 1e3).toFixed(1)}k`;
        return `${sign}₹${Math.round(abs)}`;
      };
      const fmtSigned = (v, dec = 1, suffix = '') => {
        if (v === null || v === undefined) return '—';
        const n = Number(v);
        return `${n >= 0 ? '+' : ''}${fmtNum(n, dec)}${suffix}`;
      };
      const getCleanCol = (k) => (this.cleanColors && this.cleanColors[k]) || this.defaultCleanColors[k];
      const barGrad = (hex) => `linear-gradient(180deg, ${hex}, color-mix(in srgb, ${hex} 72%, #000000))`;

      // Filtered KPI summary strip
      const evCount = filteredEvents.length;
      const evModulesTotal = filteredEvents.reduce((acc, e) => acc + Number(e.total_cleaned || 0), 0);
      const prGainList = filteredEvents.map((e) => e.pr_gain_pts).filter((v) => v !== null && v !== undefined);
      const avgPrGain = prGainList.length ? prGainList.reduce((a, b) => a + b, 0) / prGainList.length : null;
      const kwhSavedList = filteredEvents.map((e) => e.est_kwh_saved).filter((v) => v !== null && v !== undefined);
      const totalKwhSaved = kwhSavedList.length ? kwhSavedList.reduce((a, b) => a + b, 0) : null;
      const moneyList = filteredEvents.map((e) => e.money_saved_inr).filter((v) => v !== null && v !== undefined);
      const totalMoneySaved = moneyList.length ? moneyList.reduce((a, b) => a + b, 0) : null;

      // Cleaning Impact Chart config (pill switches, default PR ON, max 3 ON)
      const cleanMetricConfigs = {
        pr: {
          key: 'pr',
          label: 'PR (%)',
          shortLabel: 'PR',
          unit: '%',
          isSignedDelta: false,
          preKey: 'pre_pr',
          postKey: 'post_pr',
          gainTxt: (ev) => (ev.pr_gain_pts !== null ? `${fmtSigned(ev.pr_gain_pts, 1, ' pts')}${ev.pr_gain_pct !== null ? ` (${fmtSigned(ev.pr_gain_pct, 1, '%')})` : ''}` : '—'),
          fmtBar: (v) => `${fmtNum(v, 1)}%`,
          fmtTip: (v) => `${fmtNum(v, 1)}%`,
        },
        gen: {
          key: 'gen',
          label: 'Inverter Gen (kWh/d)',
          shortLabel: 'Gen',
          unit: 'kWh/d',
          isSignedDelta: false,
          preKey: 'pre_gen_kwh',
          postKey: 'post_gen_kwh',
          gainTxt: (ev) => (ev.gen_gain_kwh !== null ? `${fmtSigned(ev.gen_gain_kwh, 0, ' kWh')}${ev.gen_gain_pct !== null ? ` (${fmtSigned(ev.gen_gain_pct, 1, '%')})` : ''}` : '—'),
          fmtBar: (v) => (Math.abs(v) >= 1000 ? `${(v / 1000).toFixed(1)}k` : fmtNum(v, 0)),
          fmtTip: (v) => `${fmtNum(v, 1)} kWh/d`,
        },
        export: {
          key: 'export',
          label: 'Net Billed (kWh/d)',
          shortLabel: 'Export',
          unit: 'kWh/d',
          isSignedDelta: false,
          preKey: 'pre_export_kwh',
          postKey: 'post_export_kwh',
          gainTxt: (ev) => (ev.export_gain_kwh !== null ? `${fmtSigned(ev.export_gain_kwh, 0, ' kWh')}${ev.export_gain_pct !== null ? ` (${fmtSigned(ev.export_gain_pct, 1, '%')})` : ''}` : '—'),
          fmtBar: (v) => (Math.abs(v) >= 1000 ? `${(v / 1000).toFixed(1)}k` : fmtNum(v, 0)),
          fmtTip: (v) => `${fmtNum(v, 1)} kWh/d`,
        },
        irr: {
          key: 'irr',
          label: 'Irradiation (kWh/m²/d)',
          shortLabel: 'Irr',
          unit: 'kWh/m²/d',
          isSignedDelta: false,
          preKey: 'pre_irr',
          postKey: 'post_irr',
          gainTxt: (ev) => (ev.irr_diff !== null ? `${fmtSigned(ev.irr_diff, 2)}${ev.irr_diff_pct !== null ? ` (${fmtSigned(ev.irr_diff_pct, 1, '%')})` : ''}` : '—'),
          fmtBar: (v) => fmtNum(v, 2),
          fmtTip: (v) => `${fmtNum(v, 2)} kWh/m²/d`,
        },
        money: {
          key: 'money',
          label: 'Money Saved (₹/d)',
          shortLabel: 'Money Saved',
          unit: '₹/d',
          isSignedDelta: true,
          valKey: 'money_saved_inr',
          fmtBar: (v) => fmtInrCompact(v),
          fmtTip: (v) => `${fmtInrSigned(v)}/d`,
        },
      };
      const cleanOrder = ['pr', 'gen', 'export', 'irr', 'money'];
      const activeCleanMetrics = (Array.isArray(this.cleanMetrics) ? this.cleanMetrics : ['pr'])
        .filter((k) => cleanMetricConfigs[k])
        .slice(0, 3);
      this.cleanMetrics = activeCleanMetrics;
      const cleanMaxReached = activeCleanMetrics.length >= 3;

      const cleanSwitchesHtml = cleanOrder
        .map((mk) => {
          const cfg = cleanMetricConfigs[mk];
          const isOn = activeCleanMetrics.includes(mk);
          const isDisabled = !isOn && cleanMaxReached;
          return `<label class="ixd-switch-item ${isDisabled ? 'is-disabled' : ''}" title="${isDisabled ? 'Max 3 switches can be ON at a time' : cfg.label}">
            <input type="checkbox" class="ixd-switch-input" data-ixd-clean-switch="${mk}" ${isOn ? 'checked' : ''} ${isDisabled ? 'disabled' : ''} role="switch" aria-checked="${isOn ? 'true' : 'false'}" />
            <span class="ixd-switch-track" aria-hidden="true"><span class="ixd-switch-thumb"></span></span>
            <span class="ixd-switch-label">${cfg.label}</span>
          </label>`;
        })
        .join('');

      const cleanLegendItems = [];
      activeCleanMetrics.forEach((mk) => {
        const cfg = cleanMetricConfigs[mk];
        if (cfg.isSignedDelta) {
          cleanLegendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-swatch" style="background:${barGrad(getCleanCol('money_pos'))};"></i>Saved (+₹)</span>`);
          cleanLegendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-swatch" style="background:${barGrad(getCleanCol('money_neg'))};"></i>Loss (-₹)</span>`);
        } else {
          cleanLegendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-swatch" style="background:${barGrad(getCleanCol(`${mk}_pre`))};"></i>Pre ${cfg.shortLabel}</span>`);
          cleanLegendItems.push(`<span class="ixd-legend-item"><i class="ixd-legend-swatch" style="background:${barGrad(getCleanCol(`${mk}_post`))};"></i>Post ${cfg.shortLabel}</span>`);
        }
      });

      const cleanColorRowsHtml = cleanOrder
        .filter((mk) => activeCleanMetrics.includes(mk))
        .map((mk) => {
          const cfg = cleanMetricConfigs[mk];
          const k1 = cfg.isSignedDelta ? 'money_pos' : `${mk}_pre`;
          const k2 = cfg.isSignedDelta ? 'money_neg' : `${mk}_post`;
          const l1 = cfg.isSignedDelta ? '+₹' : 'Pre';
          const l2 = cfg.isSignedDelta ? '-₹' : 'Post';
          return `<div class="ixd-color-row">
            <span class="ixd-color-row-label">${cfg.shortLabel}</span>
            <div class="ixd-color-row-pickers">
              <label class="ixd-color-chip"><input type="color" data-ixd-clean-color="${k1}" value="${getCleanCol(k1)}" /><span>${l1}</span></label>
              <label class="ixd-color-chip"><input type="color" data-ixd-clean-color="${k2}" value="${getCleanCol(k2)}" /><span>${l2}</span></label>
            </div>
          </div>`;
        })
        .join('');

      // Chart series (oldest -> newest left-to-right, up to 16 most recent cleaning dates)
      const chartEvents = filteredEvents.slice(0, 16).reverse();
      const makeCleanAxis = (nums, allowSigned = false) => {
        const valid = nums.filter((v) => v !== null && v !== undefined && Number.isFinite(v));
        if (!valid.length) return { fn: () => 0, ticks: [], unit: '', lo: 0, hi: 1 };
        const minV = Math.min(...valid);
        const maxV = Math.max(...valid);
        if (allowSigned) {
          const absMax = Math.max(Math.abs(minV), Math.abs(maxV), 1);
          const mag = Math.pow(10, Math.floor(Math.log10(absMax)));
          const niceMax = Math.ceil((absMax * 1.12) / mag) * mag;
          return {
            lo: 0,
            hi: niceMax,
            ticks: [
              { val: 0, pct: 0 },
              { val: niceMax * 0.5, pct: 50 },
              { val: niceMax, pct: 100 },
            ],
            fn: (v) => Math.max(6, Math.min(96, (Math.abs(v) / niceMax) * 100)),
          };
        }
        const rawLo = minV === maxV ? minV * 0.8 : Math.max(0, minV * 0.85);
        const rawHi = minV === maxV ? maxV * 1.12 : maxV * 1.06;
        const rawStep = Math.max((rawHi - rawLo) / 4, 1e-6);
        const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
        const frac = rawStep / mag;
        const niceFrac = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 5 ? 5 : 10;
        const step = niceFrac * mag;
        const lo = Math.max(0, Math.floor(rawLo / step) * step);
        const hi = Math.ceil(rawHi / step) * step;
        const span = Math.max(hi - lo, 1e-6);
        const ticks = [];
        for (let t = lo; t <= hi + step * 0.001; t += step) {
          const pct = ((t - lo) / span) * 100;
          if (pct >= -0.1 && pct <= 100.1) ticks.push({ val: t, pct: Math.max(0, Math.min(100, pct)) });
        }
        return { lo, hi, ticks, fn: (v) => Math.max(4, Math.min(100, ((v - lo) / span) * 100)) };
      };

      const cleanScales = {};
      activeCleanMetrics.forEach((mk) => {
        const cfg = cleanMetricConfigs[mk];
        const nums = [];
        chartEvents.forEach((ev) => {
          if (cfg.isSignedDelta) {
            if (ev[cfg.valKey] !== null) nums.push(ev[cfg.valKey]);
          } else {
            if (ev[cfg.preKey] !== null) nums.push(ev[cfg.preKey]);
            if (ev[cfg.postKey] !== null) nums.push(ev[cfg.postKey]);
          }
        });
        cleanScales[mk] = makeCleanAxis(nums, cfg.isSignedDelta);
      });

      const primaryCleanMk = activeCleanMetrics[0] || null;
      const primaryCleanCfg = primaryCleanMk ? cleanMetricConfigs[primaryCleanMk] : null;
      const primaryCleanAxis = primaryCleanMk ? cleanScales[primaryCleanMk] : null;
      const cleanAxisTicksHtml = primaryCleanAxis && primaryCleanAxis.ticks.length
        ? primaryCleanAxis.ticks
            .map((tk) => {
              const txt = primaryCleanCfg.key === 'money'
                ? fmtInrCompact(tk.val)
                : primaryCleanCfg.key === 'pr'
                  ? `${fmtNum(tk.val, tk.val % 1 === 0 ? 0 : 1)}%`
                  : primaryCleanCfg.key === 'irr'
                    ? fmtNum(tk.val, 1)
                    : fmtNum(tk.val, Math.abs(tk.val) >= 100 || tk.val % 1 === 0 ? 0 : 1);
              return `<span class="ixd-y-tick" style="bottom:${tk.pct.toFixed(2)}%;">${txt}</span>`;
            })
            .join('')
        : '';
      const cleanGridHtml = primaryCleanAxis && primaryCleanAxis.ticks.length
        ? primaryCleanAxis.ticks
            .filter((tk) => tk.pct > 0.5)
            .map((tk) => `<span class="ixd-h-gridline" style="bottom:${tk.pct.toFixed(2)}%;"></span>`)
            .join('')
        : '';

      const hasCleanChartData = chartEvents.length > 0 && activeCleanMetrics.length > 0;
      const totalBarCols = activeCleanMetrics.reduce((a, mk) => a + (cleanMetricConfigs[mk].isSignedDelta ? 1 : 2), 0);

      const siteFilterOptsHtml = [
        `<option value="">All Sites (${sites.length})</option>`,
        ...sites.map((st) => `<option value="${st.id}" ${String(this.cleanSiteId) === String(st.id) ? 'selected' : ''}>${st.name}</option>`),
      ].join('');

      const buildInvsBadgeText = (ev) =>
        (ev.cleaned_items || []).map((ci) => `${ci.name}: ${fmtInt(ci.modules)}`).join(', ');

      this.viewEl.innerHTML = `
        ${this._rangeToolbarHtml('O&M Compliance & Cleaning', 'On-time DPGR filings, daily checklists, and module cleaning impact')}
        <div class="ixd-stack">
          <section class="ixd-grid-3">
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">On-Time DPGR Rate</div>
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

          <!-- Pre vs Post Cleaning Impact Bar Graph -->
          <div class="ixd-row-full">
            <article class="ixd-card ixd-glass ixd-gen-cmp-card">
              <div class="ixd-card-head ixd-gen-cmp-head">
                <div>
                  <h2>Pre vs Post Cleaning Impact</h2>
                  <p class="sub">Weather-normalized comparison across ${this.cleanWindow}-day window before &amp; after each cleaning date · Hover any bar for inverter details</p>
                </div>
                <div class="ixd-gen-cmp-head-right">
                  <div class="ixd-gen-cmp-legend" aria-label="Cleaning chart legend">
                    ${cleanLegendItems.join('')}
                  </div>
                  <div class="ixd-color-popover-wrap">
                    <button type="button" class="ixd-cmp-select ixd-color-btn" data-ixd-clean-color-toggle aria-expanded="${this.cleanColorPopoverOpen ? 'true' : 'false'}" title="Customize bar colors">
                      <span>🎨 Colors</span>
                    </button>
                    <div class="ixd-color-popover" data-ixd-clean-color-popover style="display:${this.cleanColorPopoverOpen ? 'block' : 'none'};">
                      <div class="ixd-color-popover-head">
                        <strong>Series Colors</strong>
                        <button type="button" class="ixd-color-reset-btn" data-ixd-clean-color-reset>Reset</button>
                      </div>
                      ${cleanColorRowsHtml || '<div class="ixd-color-empty">Enable a KPI switch to customize its colors.</div>'}
                    </div>
                  </div>
                </div>
              </div>

              <div class="ixd-clean-kpi-strip">
                <div class="ixd-clean-kpi">
                  <span class="k">Cleaning Dates</span>
                  <strong class="v">${fmtInt(evCount)}</strong>
                  <small>${fmtInt(evModulesTotal)} modules total</small>
                </div>
                <div class="ixd-clean-kpi">
                  <span class="k">Avg PR Gain</span>
                  <strong class="v ${avgPrGain !== null ? (avgPrGain >= 0 ? 'is-pos' : 'is-neg') : ''}">${avgPrGain !== null ? fmtSigned(avgPrGain, 2, ' pts') : '—'}</strong>
                  <small>${this.cleanWindow}d pre vs ${this.cleanWindow}d post</small>
                </div>
                <div class="ixd-clean-kpi">
                  <span class="k">Est. Energy Uplift</span>
                  <strong class="v ${totalKwhSaved !== null ? (totalKwhSaved >= 0 ? 'is-pos' : 'is-neg') : ''}">${totalKwhSaved !== null ? fmtSigned(totalKwhSaved, 1, ' kWh/d') : '—'}</strong>
                  <small>Weather-normalized (ΔPR)</small>
                </div>
                <div class="ixd-clean-kpi">
                  <span class="k">Est. Money Saved</span>
                  <strong class="v ${totalMoneySaved !== null ? (totalMoneySaved >= 0 ? 'is-pos' : 'is-neg') : ''}">${totalMoneySaved !== null ? `${fmtInrSigned(totalMoneySaved)}/d` : 'N/A'}</strong>
                  <small>${totalMoneySaved !== null ? 'Sum across listed dates' : 'Configure tariff in DPGR'}</small>
                </div>
              </div>

              <div class="ixd-switch-row" role="group" aria-label="Select up to 3 cleaning impact KPIs">
                ${cleanSwitchesHtml}
                <span class="ixd-switch-counter">${activeCleanMetrics.length}/3 ON</span>
              </div>

              <div class="ixd-cmp-tools ixd-gen-cmp-tools">
                <select class="ixd-cmp-select" data-ixd-clean-window aria-label="Pre and post window days">
                  <option value="1" ${this.cleanWindow === 1 ? 'selected' : ''}>Window: ±1 valid day</option>
                  <option value="3" ${this.cleanWindow === 3 ? 'selected' : ''}>Window: ±3 valid days</option>
                  <option value="5" ${this.cleanWindow === 5 ? 'selected' : ''}>Window: ±5 valid days</option>
                </select>
              </div>

              <div class="ixd-gen-cmp-full">
                ${hasCleanChartData
          ? `<div class="ixd-chart-frame ${primaryCleanAxis && primaryCleanAxis.ticks.length ? 'has-left-axis' : ''}">
                      ${primaryCleanAxis && primaryCleanAxis.ticks.length
            ? `<div class="ixd-y-axis is-left" aria-hidden="true">
                            <span class="ixd-axis-unit">${primaryCleanCfg.unit}</span>
                            <div class="ixd-y-axis-ticks">${cleanAxisTicksHtml}</div>
                          </div>`
            : ''
          }
                      <div class="ixd-chart-plot-col">
                        <div class="ixd-hybrid-wrap ${totalBarCols >= 4 ? 'is-multi-bar' : ''}" role="img" aria-label="Pre vs Post cleaning impact bar chart">
                          <div class="ixd-h-gridlines" aria-hidden="true">${cleanGridHtml}</div>
                          <div class="ixd-hybrid-bars">
                            ${chartEvents
            .map((ev, idx) => {
              const edgeCls = idx <= 1 ? 'is-left' : idx >= chartEvents.length - 2 ? 'is-right' : '';
              const invTxt = buildInvsBadgeText(ev);
              const winMeta = `<div class="ixd-mini-tip-meta">Window: ${ev.pre_days}d pre / ${ev.post_days}d post${ev.confidence === 'low' ? ' (Low conf.)' : ''}</div>`;
              const modMeta = `<div class="ixd-mini-tip-meta">Cleaned: ${fmtInt(ev.total_cleaned)} mod · ${invTxt}</div>`;
              const barSlots = [];
              activeCleanMetrics.forEach((mk, mIdx) => {
                const cfg = cleanMetricConfigs[mk];
                const sc = cleanScales[mk].fn;
                if (mIdx > 0 && barSlots.length) barSlots.push('<span class="ixd-cmp-pair-gap" aria-hidden="true"></span>');
                if (cfg.isSignedDelta) {
                  const val = ev[cfg.valKey];
                  if (val !== null && val !== undefined) {
                    const col = getCleanCol(val >= 0 ? 'money_pos' : 'money_neg');
                    const h = sc(val);
                    barSlots.push(
                      `<div class="ixd-cmp-bar-slot ixd-hybrid-slot">
                        <div class="ixd-cmp-bar ixd-bar-polished ixd-bar-interactive" style="height:${h.toFixed(2)}%;background:${barGrad(col)};">
                          <span class="ixd-bar-inner-val ${totalBarCols >= 4 ? 'is-compact' : ''}">${cfg.fmtBar(val)}</span>
                          <span class="ixd-mini-tip ${edgeCls}">
                            <span class="ixd-mini-tip-head"><i style="background:${col};"></i>${ev.site_name} · ${ev.date_label}</span>
                            <strong class="ixd-mini-tip-val">${cfg.fmtTip(val)}</strong>
                            ${ev.est_kwh_saved !== null ? `<div class="ixd-mini-tip-meta">Energy Δ: ${fmtSigned(ev.est_kwh_saved, 1, ' kWh/d')}</div>` : ''}
                            ${modMeta}${winMeta}
                          </span>
                        </div>
                      </div>`
                    );
                  }
                } else {
                  const preV = ev[cfg.preKey];
                  const postV = ev[cfg.postKey];
                  if (preV !== null && preV !== undefined) {
                    const col = getCleanCol(`${mk}_pre`);
                    const h = sc(preV);
                    barSlots.push(
                      `<div class="ixd-cmp-bar-slot ixd-hybrid-slot">
                        <div class="ixd-cmp-bar ixd-bar-polished ixd-bar-interactive" style="height:${h.toFixed(2)}%;background:${barGrad(col)};">
                          <span class="ixd-bar-inner-val ${totalBarCols >= 4 ? 'is-compact' : ''}">${cfg.fmtBar(preV)}</span>
                          <span class="ixd-mini-tip ${edgeCls}">
                            <span class="ixd-mini-tip-head"><i style="background:${col};"></i>${ev.site_name} · Pre ${cfg.shortLabel}</span>
                            <strong class="ixd-mini-tip-val">${cfg.fmtTip(preV)}</strong>
                            <div class="ixd-mini-tip-meta">Date: ${ev.date_label}</div>
                            ${modMeta}${winMeta}
                          </span>
                        </div>
                      </div>`
                    );
                  }
                  if (postV !== null && postV !== undefined) {
                    const col = getCleanCol(`${mk}_post`);
                    const h = sc(postV);
                    const gainStr = cfg.gainTxt(ev);
                    const gainPos = preV !== null ? postV >= preV : true;
                    barSlots.push(
                      `<div class="ixd-cmp-bar-slot ixd-hybrid-slot">
                        <div class="ixd-cmp-bar ixd-bar-polished ixd-bar-interactive" style="height:${h.toFixed(2)}%;background:${barGrad(col)};">
                          <span class="ixd-bar-inner-val ${totalBarCols >= 4 ? 'is-compact' : ''}">${cfg.fmtBar(postV)}</span>
                          <span class="ixd-mini-tip ${edgeCls}">
                            <span class="ixd-mini-tip-head"><i style="background:${col};"></i>${ev.site_name} · Post ${cfg.shortLabel}</span>
                            <strong class="ixd-mini-tip-val">${cfg.fmtTip(postV)}</strong>
                            ${preV !== null ? `<div class="ixd-mini-tip-meta">Pre: ${cfg.fmtTip(preV)}</div>` : ''}
                            <div class="ixd-mini-tip-sub ${gainPos ? 'is-up' : 'is-dn'}">Gain: ${gainStr}</div>
                            ${modMeta}${winMeta}
                          </span>
                        </div>
                      </div>`
                    );
                  }
                }
              });
              return `<div class="ixd-gen-cmp-group ixd-hybrid-group">${barSlots.join('')}</div>`;
            })
            .join('')}
                          </div>
                        </div>
                        <div class="ixd-gen-cmp-axis ixd-hybrid-axis">
                          ${chartEvents.map((ev) => `<span><i class="ixd-x-tick" aria-hidden="true"></i>${showSitePrefix ? `${ev.site_name.split(' ')[0]} · ` : ''}${ev.short_label}</span>`).join('')}
                        </div>
                      </div>
                    </div>`
          : `<div class="ixd-gen-cmp-empty">${activeCleanMetrics.length ? 'No module cleaning dates found in this date range / site filter.' : 'Toggle a KPI switch above to plot Pre vs Post cleaning data.'}</div>`
        }
              </div>
            </article>
          </div>

          <!-- Pre vs Post Cleaning Detailed Table -->
          <div class="ixd-row-full">
            <article class="ixd-card ixd-glass">
              <div class="ixd-card-head ixd-gen-cmp-head">
                <div>
                  <h2>Cleaning Impact Log (Pre vs Post)</h2>
                  <p class="sub">Exact inverters &amp; modules cleaned on each date with weather-normalized recovery and ₹ impact</p>
                </div>
                <select class="ixd-cmp-select" data-ixd-clean-site aria-label="Filter cleaning table by site">
                  ${siteFilterOptsHtml}
                </select>
              </div>
              <div class="ixd-clean-table-wrap">
                ${filteredEvents.length
          ? `<table class="ixd-clean-table">
                      <thead>
                        <tr>
                          <th>Date</th>
                          <th>Site</th>
                          <th>Cleaned (Inverter: Modules)</th>
                          <th>Window</th>
                          <th>PR (%)<br /><small>Pre → Post (Δ)</small></th>
                          <th>Gen (kWh/d)<br /><small>Pre → Post (Δ%)</small></th>
                          <th>Export (kWh/d)<br /><small>Pre → Post (Δ%)</small></th>
                          <th>Irr (kWh/m²/d)<br /><small>Pre → Post</small></th>
                          <th>Money Saved<br /><small>(₹/day)</small></th>
                        </tr>
                      </thead>
                      <tbody>
                        ${filteredEvents
            .map((ev) => {
              const pills = (ev.cleaned_items || [])
                .map((ci) => `<span class="ixd-inv-clean-pill">${ci.name}: <strong>${fmtInt(ci.modules)}</strong></span>`)
                .join('');
              const prCls = ev.pr_gain_pts !== null ? (ev.pr_gain_pts >= 0 ? 'is-pos' : 'is-neg') : '';
              const genCls = ev.gen_gain_pct !== null ? (ev.gen_gain_pct >= 0 ? 'is-pos' : 'is-neg') : '';
              const expCls = ev.export_gain_pct !== null ? (ev.export_gain_pct >= 0 ? 'is-pos' : 'is-neg') : '';
              const mCls = ev.money_saved_inr !== null ? (ev.money_saved_inr >= 0 ? 'is-pos' : 'is-neg') : '';
              return `<tr>
                            <td style="white-space:nowrap;font-weight:700;">${ev.date_label}</td>
                            <td style="white-space:nowrap;">${ev.site_name}</td>
                            <td class="ixd-inv-pills-cell">
                              <div class="ixd-inv-pills">${pills}</div>
                              <div class="ixd-inv-pill-total">Total: <strong>${fmtInt(ev.total_cleaned)}</strong> modules</div>
                            </td>
                            <td style="white-space:nowrap;">
                              <span>${ev.pre_days}d / ${ev.post_days}d</span>
                              ${ev.confidence === 'low' ? '<span class="ixd-conf-badge is-low" title="Fewer than 2 valid days in Pre or Post window">Low</span>' : '<span class="ixd-conf-badge is-ok">OK</span>'}
                            </td>
                            <td style="white-space:nowrap;">
                              <div>${ev.pre_pr !== null ? `${fmtNum(ev.pre_pr, 1)}%` : '—'} → ${ev.post_pr !== null ? `${fmtNum(ev.post_pr, 1)}%` : '—'}</div>
                              <div class="ixd-gain-line ${prCls}">${ev.pr_gain_pts !== null ? `${fmtSigned(ev.pr_gain_pts, 1, ' pts')}${ev.pr_gain_pct !== null ? ` (${fmtSigned(ev.pr_gain_pct, 1, '%')})` : ''}` : '—'}</div>
                            </td>
                            <td style="white-space:nowrap;">
                              <div>${ev.pre_gen_kwh !== null ? fmtNum(ev.pre_gen_kwh, 0) : '—'} → ${ev.post_gen_kwh !== null ? fmtNum(ev.post_gen_kwh, 0) : '—'}</div>
                              <div class="ixd-gain-line ${genCls}">${ev.gen_gain_kwh !== null ? `${fmtSigned(ev.gen_gain_kwh, 0, ' kWh')}${ev.gen_gain_pct !== null ? ` (${fmtSigned(ev.gen_gain_pct, 1, '%')})` : ''}` : '—'}</div>
                            </td>
                            <td style="white-space:nowrap;">
                              <div>${ev.pre_export_kwh !== null ? fmtNum(ev.pre_export_kwh, 0) : '—'} → ${ev.post_export_kwh !== null ? fmtNum(ev.post_export_kwh, 0) : '—'}</div>
                              <div class="ixd-gain-line ${expCls}">${ev.export_gain_kwh !== null ? `${fmtSigned(ev.export_gain_kwh, 0, ' kWh')}${ev.export_gain_pct !== null ? ` (${fmtSigned(ev.export_gain_pct, 1, '%')})` : ''}` : '—'}</div>
                            </td>
                            <td style="white-space:nowrap;">
                              <div>${ev.pre_irr !== null ? fmtNum(ev.pre_irr, 2) : '—'} → ${ev.post_irr !== null ? fmtNum(ev.post_irr, 2) : '—'}</div>
                              <div class="ixd-gain-line">${ev.irr_diff !== null ? `${fmtSigned(ev.irr_diff, 2)}${ev.irr_diff_pct !== null ? ` (${fmtSigned(ev.irr_diff_pct, 1, '%')})` : ''}` : '—'}</div>
                            </td>
                            <td style="white-space:nowrap;">
                              <div class="ixd-money-val ${mCls}">${ev.money_saved_inr !== null ? fmtInrSigned(ev.money_saved_inr) : 'N/A'}</div>
                              <div class="ixd-gain-line">${ev.est_kwh_saved !== null ? `${fmtSigned(ev.est_kwh_saved, 1, ' kWh/d')}` : '—'}</div>
                            </td>
                          </tr>`;
            })
            .join('')}
                      </tbody>
                    </table>`
          : `<div class="ixd-gen-cmp-empty">No module cleaning records in this period for the selected site.</div>`
        }
              </div>
            </article>
          </div>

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
                  <p class="sub">On-time DPGR % and checklist completion by site</p>
                </div>
              </div>
              <div class="ixd-rank-list">
                ${(() => {
          const compSites = sites.filter(
            (s) =>
              (Number(s.on_time_dgpr_pct) || 0) > 0 ||
              (Number(s.checklist_pct) || 0) > 0 ||
              (Number(s.cleaning_pct) || 0) > 0
          );
          if (!compSites.length) {
            return '<p class="sub">No site filing or cleaning data in this period.</p>';
          }
          return compSites
            .map(
              (st, idx) => `<div class="ixd-rk">
                        <span>${st.name}</span>
                        <span class="ixd-rk-val">DPGR ${fmtNum(st.on_time_dgpr_pct, 0)}% · Checklist ${fmtNum(st.checklist_pct, 0)}%</span>
                        <span class="ixd-rk-bar"><i style="width:${st.on_time_dgpr_pct}%; background:${CAT_COLORS[idx % CAT_COLORS.length]};"></i></span>
                      </div>`
            )
            .join('');
        })()}
              </div>
            </article>
          </div>
        </div>
      `;

      // Bind Cleaning Impact controls (switches, site filters, window selector, colors popover)
      this.viewEl.querySelectorAll('[data-ixd-clean-switch]').forEach((chk) => {
        chk.addEventListener('change', () => {
          const mk = chk.getAttribute('data-ixd-clean-switch');
          const cur = Array.isArray(this.cleanMetrics) ? [...this.cleanMetrics] : [];
          if (chk.checked) {
            if (!cur.includes(mk) && cur.length < 3) cur.push(mk);
          } else {
            const idx = cur.indexOf(mk);
            if (idx >= 0) cur.splice(idx, 1);
          }
          this.cleanMetrics = cur;
          this._renderCompliance();
          this._bindRangeButtons();
        });
      });

      this.viewEl.querySelectorAll('[data-ixd-clean-site]').forEach((sel) => {
        sel.addEventListener('change', () => {
          this.cleanSiteId = sel.value;
          this._renderCompliance();
          this._bindRangeButtons();
        });
      });

      const winSel = this.viewEl.querySelector('[data-ixd-clean-window]');
      if (winSel) {
        winSel.addEventListener('change', () => {
          this.cleanWindow = parseInt(winSel.value, 10) || 3;
          this._fetchData();
        });
      }

      const cBtn = this.viewEl.querySelector('[data-ixd-clean-color-toggle]');
      const cPop = this.viewEl.querySelector('[data-ixd-clean-color-popover]');
      if (cBtn && cPop) {
        cBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          this.cleanColorPopoverOpen = !this.cleanColorPopoverOpen;
          cPop.style.display = this.cleanColorPopoverOpen ? 'block' : 'none';
          cBtn.setAttribute('aria-expanded', this.cleanColorPopoverOpen ? 'true' : 'false');
        });
        cPop.addEventListener('click', (e) => e.stopPropagation());
      }
      this.viewEl.querySelectorAll('[data-ixd-clean-color]').forEach((inp) => {
        inp.addEventListener('input', () => {
          const k = inp.getAttribute('data-ixd-clean-color');
          this.cleanColors[k] = inp.value;
          try {
            localStorage.setItem('ixd-clean-colors-v1', JSON.stringify(this.cleanColors));
          } catch (err) {}
          this._renderCompliance();
          this._bindRangeButtons();
        });
      });
      const cReset = this.viewEl.querySelector('[data-ixd-clean-color-reset]');
      if (cReset) {
        cReset.addEventListener('click', () => {
          this.cleanColors = { ...this.defaultCleanColors };
          try {
            localStorage.removeItem('ixd-clean-colors-v1');
          } catch (err) {}
          this._renderCompliance();
          this._bindRangeButtons();
        });
      }
    }

    _renderInverters() {
      const s = this.data.summary;
      const siteGroups = (this.data.inverters_by_site || []).filter((g) => (Number(g.total_kwh) || 0) > 0);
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

      const isAllSitesView = !this.selectedSiteId && siteGroups.length > 1;
      const buildDailyRemarksHtml = (group) => {
        const dailyList = group.daily_remarks || [];
        if (!dailyList.length) {
          return `<div style="margin-top:8px;padding-top:6px;border-top:1px solid var(--grid);font-size:11.5px;color:var(--muted);">No daily best/worst inverter remarks submitted yet.</div>`;
        }
        return `<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--grid);display:grid;gap:6px;max-height:140px;overflow-y:auto;">
            <div style="font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;">Daily Best / Worst Inverter Remarks</div>
            ${dailyList
              .map(
                (d) => `
              <div style="font-size:12px;line-height:1.45;padding:6px 8px;border-radius:8px;background:var(--chip);">
                <div style="font-weight:700;color:var(--text);margin-bottom:2px;">${d.date}</div>
                ${d.best_reason ? `<div style="margin-top:4px;padding:5px 8px;border-radius:6px;background:color-mix(in srgb, var(--good-ink) 12%, transparent);border-left:3px solid var(--good-ink);color:var(--good-ink);"><b>Best:</b> <span style="color:var(--text);">${d.best_reason}</span></div>` : ''}
                ${d.worst_reason ? `<div style="margin-top:4px;padding:5px 8px;border-radius:6px;background:color-mix(in srgb, var(--bad-ink) 12%, transparent);border-left:3px solid var(--bad-ink);color:var(--bad-ink);"><b>Worst:</b> <span style="color:var(--text);">${d.worst_reason}</span></div>` : ''}
              </div>`
              )
              .join('')}
          </div>`;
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
                <p class="sub">${invs.length} Inverter${invs.length === 1 ? '' : 's'} • ${fmtPowerKpi(group.total_dc_kwp, 'kWp', 1)} DC • ${this.data.inv_period_label}</p>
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
            ${isAllSitesView ? buildDailyRemarksHtml(group) : ''}
          </article>
        `;
      };

      const renderRemarksColumnCard = () => {
        if (!siteGroups.length || isAllSitesView) return '';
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
              const dailyList = group.daily_remarks || [];
              const dailyHtml = dailyList.length
                ? `<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--grid);display:grid;gap:6px;max-height:140px;overflow-y:auto;">
                    <div style="font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;">Daily Best / Worst Inverter Remarks</div>
                    ${dailyList
                      .map(
                        (d) => `
                      <div style="font-size:12px;line-height:1.45;padding:6px 8px;border-radius:8px;background:var(--chip);">
                        <div style="font-weight:700;color:var(--text);margin-bottom:2px;">${d.date}</div>
                        ${d.best_reason ? `<div style="margin-top:4px;padding:5px 8px;border-radius:6px;background:color-mix(in srgb, var(--good-ink) 12%, transparent);border-left:3px solid var(--good-ink);color:var(--good-ink);"><b>Best:</b> <span style="color:var(--text);">${d.best_reason}</span></div>` : ''}
                        ${d.worst_reason ? `<div style="margin-top:4px;padding:5px 8px;border-radius:6px;background:color-mix(in srgb, var(--bad-ink) 12%, transparent);border-left:3px solid var(--bad-ink);color:var(--bad-ink);"><b>Worst:</b> <span style="color:var(--text);">${d.worst_reason}</span></div>` : ''}
                      </div>`
                      )
                      .join('')}
                  </div>`
                : `<div style="margin-top:8px;padding-top:6px;border-top:1px solid var(--grid);font-size:11.5px;color:var(--muted);">No daily best/worst inverter remarks submitted yet.</div>`;
              return `
                    <div class="ixd-inv-remark-box">
                      <div class="ixd-inv-remark-head">
                        <span>${group.site_name}</span>
                        ${group.lowest_inverter_name ? `<span class="ixd-inv-lowest-tag">Lowest: ${group.lowest_inverter_name}</span>` : ''}
                      </div>
                      <div style="font-size:12.5px; line-height:1.55; color:${remarkText ? 'var(--text)' : 'var(--muted)'};">
                        ${remarkText || 'No monthly remark submitted by site user.'}
                      </div>
                      ${dailyHtml}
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
              ${[1, 7, 14, 30, 90]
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
              <div class="value">${fmtPowerKpi(s.total_dc_kwp, 'kWp', 1)}</div>
            </article>
            <article class="ixd-card ixd-glass ixd-tile">
              <div class="label">Total AC Capacity</div>
              <div class="value">${fmtPowerKpi(s.total_ac_kw, 'kW', 1)}</div>
            </article>
          </section>

          <div class="ixd-row-c">
            ${siteGroups.length
          ? siteGroups.map(renderSitePieCard).join('') + renderRemarksColumnCard()
          : `<article class="ixd-card ixd-glass"><p style="color:var(--muted);font-size:13px;">No inverter generation data found for the selected filter.</p></article>`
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
