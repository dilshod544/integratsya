(() => {
  const base = location.origin;
  const nf = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 });
  const nf1 = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
  const params = new URLSearchParams(location.search);

  let selectedImport = params.get('import') || sessionStorage.getItem('sqb_import') || '';
  let selectedRole = params.get('role') || '';
  let selectedBranch = params.get('branch') || '';
  let searchQ = '';
  let onlyTop10 = false;
  let statusFilter = '';
  let allStats = [];
  let detailCats = [];
  let detailCashiers = [];
  let catsView = 'chart';
  let chartOps = null;
  let chartCash = null;
  let chartMix = null;

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

  function classifyOp(name) {
    const n = String(name || '').toLowerCase();
    if (/фронт|front|ващ|ваш |коммунал|нақд|накд|налич|обмен|валют|пластик/.test(n)) return 'ФРОНТ';
    return 'БЭК';
  }

  function syncUrl() {
    const p = new URLSearchParams();
    if (selectedImport) p.set('import', selectedImport);
    if (selectedRole) p.set('role', selectedRole);
    if (selectedBranch) p.set('branch', selectedBranch);
    const q = p.toString();
    history.replaceState({}, '', location.pathname + (q ? `?${q}` : ''));
    const link = $('link-cashiers');
    if (link) link.href = '/dashboard/cashiers.html' + (selectedImport ? `?import=${encodeURIComponent(selectedImport)}` : '');
  }

  function showView(which) {
    $('view-list').classList.toggle('active', which === 'list');
    $('view-detail').classList.toggle('active', which === 'detail');
    window.scrollTo({ top: 0, behavior: 'smooth' });
    if (window.lucide) lucide.createIcons();
  }

  function roleMode() {
    const r = String(selectedRole || '').toLowerCase();
    if (r === 'back' || r === 'front') return r;
    return 'all';
  }

  function applyRoleUI() {
    const mode = roleMode();
    document.body.classList.remove('role-all', 'role-back', 'role-front');
    document.body.classList.add('role-' + mode);
    const metrics = $('d-metrics');
    if (metrics) metrics.classList.toggle('role-single', mode !== 'all');

    const th = $('th-channel');
    if (th) {
      th.textContent = mode === 'back' ? 'БЭК' : mode === 'front' ? 'ФРОНТ' : 'БЭК / ФРОНТ';
    }
    const title = $('k-channel-title');
    if (title) {
      title.textContent = mode === 'back'
        ? 'БЭК'
        : mode === 'front'
          ? 'ФРОНТ'
          : 'БЭК / ФРОНТ';
    }
    const opsTitle = $('k-ops-title');
    if (opsTitle) {
      opsTitle.textContent = mode === 'back'
        ? 'Всего БЭК операций'
        : mode === 'front'
          ? 'Всего ФРОНТ операций'
          : 'Всего операций';
    }
    const heroLbl = document.querySelector('.bxm-hero-ops .lbl');
    if (heroLbl) {
      heroLbl.textContent = mode === 'back'
        ? 'БЭК операций'
        : mode === 'front'
          ? 'ФРОНТ операций'
          : 'Всего операций';
    }
  }

  function filteredList() {
    let rows = allStats;
    const q = searchQ.trim().toLowerCase();
    if (q) rows = rows.filter((b) => String(b.branch_name || '').toLowerCase().includes(q));
    if (onlyTop10) rows = rows.slice(0, 10);
    if (statusFilter) rows = rows.filter((b) => b.load_status === statusFilter);
    return rows;
  }

  function loadText(b) {
    if (!b || !b.load_measured) return '—';
    return `${nf1.format(b.avg_load_percent)}%`;
  }

  function statusPill(b) {
    const st = b.load_status || 'unknown';
    return `<span class="status-pill ${esc(st)}">${esc(b.load_status_label || 'Нет данных')}</span>`;
  }

  function shortAdvice(b) {
    if (Number(b.staff_cut) > 0) return `Ориентир: проверить сокращение на ${nf.format(b.staff_cut)}`;
    if ((b.load_status || 'unknown') === 'unknown') return 'Нагрузка не рассчитана. Сокращение не предлагается.';
    if (b.load_status === 'low') return 'Нагрузка ниже 60%. Сокращение не рассчитано.';
    return '';
  }

  function staffCell(b) {
    const cashiers = nf.format(b.cashiers || 0);
    if (Number(b.staff_count) > 0) {
      return `${cashiers} <span style="color:#64748b;font-weight:600">/ ${nf.format(b.staff_count)}</span>`;
    }
    return cashiers;
  }

  function renderBands() {
    const counts = { good: 0, normal: 0, low: 0, unknown: 0 };
    allStats.forEach((b) => { counts[b.load_status] = (counts[b.load_status] || 0) + 1; });
    ['good', 'normal', 'low', 'unknown'].forEach((k) => {
      if ($(`band-${k}`)) $(`band-${k}`).textContent = nf.format(counts[k] || 0);
    });
    document.querySelectorAll('.load-band').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.status === statusFilter);
    });
  }

  function renderList() {
    const rows = filteredList();
    $('table-title').textContent = onlyTop10
      ? 'Топ 10 филиалов по операциям'
      : 'Филиалы по операциям (убывание)';
    const body = $('rows');
    if (!rows.length) {
      body.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:40px;color:#64748b">Филиаллар топилмади</td></tr>`;
      return;
    }
    const mode = roleMode();
    body.innerHTML = rows.map((b, i) => {
      let channelCell;
      if (mode === 'back') {
        channelCell = `<span class="bek-pill">БЭК ${nf.format(b.bek_operations || b.operations || 0)}</span>`;
      } else if (mode === 'front') {
        channelCell = `<span class="front-pill">ФРОНТ ${nf.format(b.front_operations || b.operations || 0)}</span>`;
      } else {
        const tot = Math.max(1, (b.bek_operations || 0) + (b.front_operations || 0));
        const bekPct = Math.round(100 * (b.bek_operations || 0) / tot);
        channelCell = `
            <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px">
              <span class="bek-pill">БЭК ${nf.format(b.bek_operations || 0)}</span>
              <span class="front-pill">ФРОНТ ${nf.format(b.front_operations || 0)}</span>
            </div>
            <div class="split-bar"><div class="bek" style="width:${bekPct}%"></div><div class="front" style="width:${100 - bekPct}%"></div></div>`;
      }
      return `
        <tr class="bxm-row" data-branch="${esc(b.branch_name)}">
          <td style="color:#64748b;font-weight:700">${i + 1}</td>
          <td class="branch-cell">
            <div style="font-weight:800;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span>${esc(b.branch_name)}</span>
              ${b.is_24_7 ? '<span style="display:inline-block;padding:2px 7px;border-radius:999px;font-size:11px;font-weight:800;background:#e0f2fe;color:#0369a1;border:1px solid #7dd3fc">24/7</span>' : ''}
            </div>
            <small style="color:#64748b">ср. ${nf.format(b.avg_per_cashier || 0)} опер./кассир · работают ${nf.format(b.working_cashiers || 0)}</small>
            ${shortAdvice(b) ? `<span class="branch-advice">${esc(shortAdvice(b))}</span>` : ''}
          </td>
          <td style="min-width:170px">${channelCell}</td>
          <td style="font-weight:750">${staffCell(b)}</td>
          <td style="font-weight:850;font-size:15px">${nf.format(b.operations || 0)}</td>
          <td style="font-weight:850">${loadText(b)}</td>
          <td>${statusPill(b)}</td>
          <td style="font-weight:750;color:#0f766e">${(b.pct || 0).toLocaleString('ru-RU')}%</td>
          <td style="color:#2563eb;font-weight:800;white-space:nowrap">Открыть →</td>
        </tr>`;
    }).join('');
  }

  function setMix(bek, front) {
    const mode = roleMode();
    const tot = Math.max(1, bek + front);
    const bekPct = mode === 'front' ? 0 : (mode === 'back' ? 100 : Math.round(100 * bek / tot));
    const frontPct = mode === 'back' ? 0 : (mode === 'front' ? 100 : 100 - Math.round(100 * bek / tot));

    if ($('d-bek')) {
      $('d-bek').textContent = nf.format(bek);
      $('d-bek-pct').textContent = mode === 'back'
        ? 'только БЭК (фильтр)'
        : `${bekPct}% операций филиала`;
    }
    if ($('d-front')) {
      $('d-front').textContent = nf.format(front);
      $('d-front-pct').textContent = mode === 'front'
        ? 'только ФРОНТ (фильтр)'
        : `${frontPct}% операций филиала`;
    }
    if ($('d-bek-pct2')) $('d-bek-pct2').textContent = `${bekPct}%`;
    if ($('d-front-pct2')) $('d-front-pct2').textContent = `${frontPct}%`;
    if ($('d-bek-bar')) $('d-bek-bar').style.width = bekPct + '%';
    if ($('d-front-bar')) $('d-front-bar').style.width = frontPct + '%';
    if ($('d-bek-lbl')) $('d-bek-lbl').textContent = `БЭК · ${nf.format(bek)}`;
    if ($('d-front-lbl')) $('d-front-lbl').textContent = `ФРОНТ · ${nf.format(front)}`;

    if (chartMix) { try { chartMix.destroy(); } catch (e) {} chartMix = null; }
    if (mode !== 'all') return;

    const ctx = $('d-mix');
    if (ctx) {
      chartMix = new Chart(ctx, {
        type: 'doughnut',
        data: {
          labels: ['БЭК', 'ФРОНТ'],
          datasets: [{
            data: [bek, front],
            backgroundColor: ['#7c3aed', '#2563eb'],
            borderWidth: 0,
            hoverOffset: 4,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          cutout: '68%',
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label: (c) => ` ${c.label}: ${nf.format(c.parsed)} (${c.label === 'БЭК' ? bekPct : frontPct}%)`,
              },
            },
          },
        },
      });
    }
  }

  function renderDetailShell(meta) {
    const idx = allStats.findIndex((b) => b.branch_name === selectedBranch);
    $('d-name').textContent = selectedBranch;
    $('d-rank').textContent = idx >= 0 ? `Место №${idx + 1}` : '—';
    if ($('d-24-7')) $('d-24-7').style.display = meta?.is_24_7 ? '' : 'none';
    $('d-ops').textContent = meta ? nf.format(meta.operations) : '—';
    $('d-share').textContent = meta ? `${(meta.pct || 0).toLocaleString('ru-RU')}% от всей сети` : '—';
    if (meta) {
      const staff = meta.staff_count != null ? Number(meta.staff_count) : null;
      if (staff != null && staff > 0) {
        $('d-cash').textContent = nf.format(staff);
        $('d-avg').textContent = `кассиров: ${nf.format(meta.cashiers || 0)} · ср. ${nf.format(meta.avg_per_cashier || 0)} опер./кассир`;
      } else {
        $('d-cash').textContent = nf.format(meta.cashiers || 0);
        $('d-avg').textContent = 'штат в файле не указан';
      }
    } else {
      $('d-cash').textContent = '—';
      $('d-avg').textContent = '—';
    }
    $('d-prod').textContent = meta ? nf.format(meta.avg_per_cashier || 0) : '—';
    $('d-insight-rank').innerHTML = idx >= 0
      ? `№${idx + 1}<small>из ${nf.format(allStats.length)} БХМ</small>`
      : '—';
    setMix(meta?.bek_operations || 0, meta?.front_operations || 0);
  }

  function fillInsights(summary) {
    const s = summary || {};
    const working = s.working_cashiers ?? '—';
    const total = s.cashiers ?? detailCashiers.length;
    const staff = s.staff_slots != null ? s.staff_slots : (s.staff_count != null ? s.staff_count : null);
    if (staff != null && Number(staff) > 0) {
      $('d-cash').textContent = nf.format(staff);
      $('d-avg').textContent = `кассиров: ${nf.format(total)} · работают: ${nf.format(working)}`;
    } else {
      $('d-cash').textContent = nf.format(total);
      $('d-avg').textContent = `штат в файле не указан · работают: ${nf.format(working)}`;
    }

    const meta = allStats.find((b) => b.branch_name === selectedBranch) || {};
    const measured = Boolean(meta.load_measured);
    $('d-load').textContent = measured ? `${nf1.format(meta.avg_load_percent)}%` : '—';
    $('d-load-hint').textContent = meta.load_status_label || 'нет данных';
    if ($('d-advice-status')) $('d-advice-status').textContent = meta.load_status_label || '—';
    if ($('d-advice-text')) $('d-advice-text').textContent = meta.staff_advice || '—';

    $('d-hours').textContent = s.hours != null ? nf1.format(s.hours) : '—';
    $('d-sec').textContent = s.avg_seconds_per_operation
      ? `ср. ${nf1.format(s.avg_seconds_per_operation)} сек / опер.`
      : 'ср. сек / операция';

    const cashiers = Math.max(1, Number(s.cashiers || detailCashiers.length || 1));
    const ops = Number(s.operations || 0);
    $('d-prod').textContent = ops ? nf.format(Math.round(ops / cashiers)) : '—';

    const top = detailCats[0];
    if (top) {
      $('d-insight-topop').innerHTML =
        `${esc(top.name)}<small>${nf.format(top.count)} · ${(top.pct || 0).toLocaleString('ru-RU')}%</small>`;
    } else {
      $('d-insight-topop').textContent = '—';
    }
    const top3 = detailCats.slice(0, 3).reduce((a, c) => a + (c.pct || 0), 0);
    $('d-insight-conc').innerHTML = detailCats.length
      ? `${nf1.format(top3)}%<small>топ-3 операции</small>`
      : '—';

    const vac = s.vacation_cashiers || 0;
    const mat = s.maternity_cashiers || 0;
    const unc = s.no_replacement_cashiers || 0;
    const active = s.active_cashiers || working;
    $('d-insight-hr').innerHTML =
      `${nf.format(active)} активных<small>` +
      `отп. ${vac} · декр. ${mat}` +
      (unc ? ` · без замены ${unc}` : '') +
      `</small>`;

    const topOpsEl = $('d-top-ops');
    const tops = detailCats.slice(0, 5);
    topOpsEl.innerHTML = tops.length
      ? tops.map((c) => `
          <div class="top-op" title="${esc(c.name)}">
            <div class="name">${esc(c.name)}</div>
            <div class="pct">${(c.pct || 0).toLocaleString('ru-RU')}%</div>
            <div class="bar"><span style="width:${Math.min(100, c.pct || 0)}%"></span></div>
          </div>`).join('')
      : '<div style="color:#94a3b8;font-size:13px;padding:12px 0">Нет данных</div>';
  }

  function setCatsView(mode) {
    catsView = mode;
    $('d-cats-chart').style.display = mode === 'chart' ? 'block' : 'none';
    $('d-cats-table').style.display = mode === 'table' ? 'block' : 'none';
    document.querySelectorAll('#cats-tabs .pill-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.cats === mode);
    });
  }

  function paintDetailCharts() {
    const topCats = detailCats.slice(0, 12);
    if (chartOps) { try { chartOps.destroy(); } catch (e) {} }
    chartOps = new Chart($('d-chart'), {
      type: 'bar',
      data: {
        labels: topCats.map((c) => c.name.length > 42 ? c.name.slice(0, 40) + '…' : c.name),
        datasets: [{
          data: topCats.map((c) => c.count),
          backgroundColor: topCats.map((c) => classifyOp(c.name) === 'ФРОНТ' ? '#3b82f6' : '#7c3aed'),
          borderRadius: 6,
        }],
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => topCats[items[0]?.dataIndex]?.name || '',
              label: (ctx) => ` ${nf.format(ctx.parsed.x)} (${topCats[ctx.dataIndex]?.pct || 0}%)`,
            },
          },
        },
        scales: {
          x: { ticks: { callback: (v) => nf.format(v) }, grid: { color: '#f1f5f9' } },
          y: { grid: { display: false }, ticks: { font: { size: 11, weight: '600' } } },
        },
      },
    });

    $('d-ops-body').innerHTML = detailCats.length
      ? detailCats.map((c, i) => `
          <tr>
            <td>${i + 1}</td>
            <td style="font-weight:650;white-space:normal;max-width:320px">${esc(c.name)}</td>
            <td><span class="${classifyOp(c.name) === 'ФРОНТ' ? 'front-pill' : 'bek-pill'}">${classifyOp(c.name)}</span></td>
            <td style="text-align:right;font-weight:800">${nf.format(c.count || 0)}</td>
            <td style="text-align:right">${nf.format(c.minutes || 0)}</td>
            <td style="text-align:right;font-weight:750">${(c.pct || 0).toLocaleString('ru-RU')}%</td>
          </tr>`).join('')
      : '<tr><td colspan="6" style="text-align:center;padding:24px;color:#94a3b8">Нет операций</td></tr>';

    const modeCash = roleMode();
    const cashMetric = (x) => {
      if (modeCash === 'back') return Number(x.bek_count || 0);
      if (modeCash === 'front') return Number(x.front_count || 0);
      return Number(x.operations_count || 0);
    };
    const topCash = detailCashiers.slice(0, 10);
    if (chartCash) { try { chartCash.destroy(); } catch (e) {} }
    chartCash = new Chart($('d-top-cash'), {
      type: 'bar',
      data: {
        labels: topCash.map((x) => {
          const n = x.full_name || '—';
          return n.length > 28 ? n.slice(0, 26) + '…' : n;
        }),
        datasets: [{
          label: modeCash === 'back' ? 'БЭК' : modeCash === 'front' ? 'ФРОНТ' : 'Операций',
          data: topCash.map((x) => cashMetric(x)),
          backgroundColor: modeCash === 'front' ? '#2563eb' : modeCash === 'back' ? '#7c3aed' : '#0f766e',
          borderRadius: 8,
        }],
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => topCash[items[0]?.dataIndex]?.full_name || '',
            },
          },
        },
        scales: {
          x: { ticks: { callback: (v) => nf.format(v) }, grid: { color: '#f1f5f9' } },
          y: { grid: { display: false }, ticks: { font: { size: 11, weight: '600' } } },
        },
      },
    });

    $('d-cash-count').textContent = `${nf.format(detailCashiers.length)} чел.`;
    const mode = roleMode();
    const thead = document.querySelector('#view-detail .table-card thead tr');
    if (thead) {
      if (mode === 'back') {
        thead.innerHTML = `<th>№</th><th>Кассир</th><th>Должность / статус</th><th>БЭК</th><th>Нагрузка %</th>`;
      } else if (mode === 'front') {
        thead.innerHTML = `<th>№</th><th>Кассир</th><th>Должность / статус</th><th>ФРОНТ</th><th>Нагрузка %</th>`;
      } else {
        thead.innerHTML = `<th>№</th><th>Кассир</th><th>Должность / статус</th><th>Операций</th><th>БЭК</th><th>ФРОНТ</th><th>Нагрузка %</th>`;
      }
    }
    $('d-cash-body').innerHTML = detailCashiers.length
      ? detailCashiers.map((x, i) => {
          const rowAttr = x.id != null
            ? ` data-cashier-id="${encodeURIComponent(x.id)}" style="cursor:pointer" title="Открыть карточку кассира"`
            : '';
          if (mode === 'back') {
            return `<tr${rowAttr}>
              <td style="color:#64748b">${i + 1}</td>
              <td style="font-weight:800">${esc(x.full_name || '—')}${x.branch_reassigned ? `<div style="font-weight:600;color:#64748b;font-size:11px">Штат: ${esc(x.home_branch_name || '')}</div>` : ''}</td>
              <td><div>${esc(x.position || '—')}</div><small style="color:#64748b">${esc(x.hr_status_label || '')}</small></td>
              <td style="color:#7c3aed;font-weight:850">${nf.format(x.bek_count || 0)}</td>
              <td style="font-weight:750">${(x.load_percent || 0).toLocaleString('ru-RU')}%</td>
            </tr>`;
          }
          if (mode === 'front') {
            return `<tr${rowAttr}>
              <td style="color:#64748b">${i + 1}</td>
              <td style="font-weight:800">${esc(x.full_name || '—')}${x.branch_reassigned ? `<div style="font-weight:600;color:#64748b;font-size:11px">Штат: ${esc(x.home_branch_name || '')}</div>` : ''}</td>
              <td><div>${esc(x.position || '—')}</div><small style="color:#64748b">${esc(x.hr_status_label || '')}</small></td>
              <td style="color:#2563eb;font-weight:850">${nf.format(x.front_count || 0)}</td>
              <td style="font-weight:750">${(x.load_percent || 0).toLocaleString('ru-RU')}%</td>
            </tr>`;
          }
          return `<tr${rowAttr}>
            <td style="color:#64748b">${i + 1}</td>
            <td style="font-weight:800">${esc(x.full_name || '—')}${x.branch_reassigned ? `<div style="font-weight:600;color:#64748b;font-size:11px">Штат: ${esc(x.home_branch_name || '')}</div>` : ''}</td>
            <td><div>${esc(x.position || '—')}</div><small style="color:#64748b">${esc(x.hr_status_label || '')}</small></td>
            <td style="font-weight:850">${nf.format(x.operations_count || 0)}</td>
            <td style="color:#7c3aed;font-weight:750">${nf.format(x.bek_count || 0)}</td>
            <td style="color:#2563eb;font-weight:750">${nf.format(x.front_count || 0)}</td>
            <td style="font-weight:750">${(x.load_percent || 0).toLocaleString('ru-RU')}%</td>
          </tr>`;
        }).join('')
      : `<tr><td colspan="${mode === 'all' ? 7 : 5}" style="text-align:center;padding:28px;color:#94a3b8">Нет кассиров</td></tr>`;
  }

  $('d-cash-body').addEventListener('click', (e) => {
    const tr = e.target.closest('tr[data-cashier-id]');
    if (!tr) return;
    const p = new URLSearchParams({ id: tr.dataset.cashierId });
    if (selectedImport) p.set('import', selectedImport);
    if (selectedBranch) p.set('branch', selectedBranch);
    window.location.href = `/dashboard/cashier-detail.html?${p.toString()}`;
  });

  async function openBranch(branchName) {
    selectedBranch = branchName;
    syncUrl();
    applyRoleUI();
    const meta = allStats.find((b) => b.branch_name === branchName);
    renderDetailShell(meta);
    $('d-sub').textContent = 'Загрузка полной аналитики филиала…';
    showView('detail');

    let url = `${base}/api/cashiers/analytics?page=1&page_size=200&branch=${encodeURIComponent(branchName)}`;
    if (selectedImport) url += `&import_id=${encodeURIComponent(selectedImport)}`;
    if (selectedRole) url += `&role=${encodeURIComponent(selectedRole)}&by_channel=1`;

    try {
      const r = await fetch(url, { credentials: 'same-origin' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      detailCats = d.categories || [];
      const metricOf = (x) => {
        const m = roleMode();
        if (m === 'back') return Number(x.bek_count || 0);
        if (m === 'front') return Number(x.front_count || 0);
        return Number(x.operations_count || 0);
      };
      detailCashiers = (d.cashiers || []).slice().sort((a, b) => metricOf(b) - metricOf(a));
      const roleHint = roleMode() === 'back' ? ' · только БЭК' : roleMode() === 'front' ? ' · только ФРОНТ' : '';
      $('d-sub').textContent =
        `${d.import?.period_label || ''} · ${d.import?.filename || ''} · ${nf.format(detailCashiers.length)} кассиров${roleHint}`;

      const s = d.summary || {};
      if ($('d-24-7') && s.is_24_7) $('d-24-7').style.display = '';
      if (s.operations != null) {
        $('d-ops').textContent = nf.format(s.operations);
        const networkOps = allStats.reduce((acc, x) => acc + (x.operations || 0), 0) || 1;
        const share = (100 * s.operations / networkOps);
        $('d-share').textContent = `${share.toLocaleString('ru-RU', { maximumFractionDigits: 1 })}% от всей сети`;
        setMix(s.bek_operations || 0, s.front_operations || 0);
      }
      fillInsights(s);
      paintDetailCharts();
      setCatsView(catsView);
      if (window.lucide) lucide.createIcons();
    } catch (e) {
      $('d-sub').textContent = 'Ошибка загрузки: ' + (e.message || e);
    }
  }

  function backToList() {
    selectedBranch = '';
    syncUrl();
    showView('list');
  }

  async function downloadExcel(kind, branch) {
    let url = `${base}/api/cashiers/analytics/export?kind=${encodeURIComponent(kind || 'bxm')}`;
    if (selectedImport) url += `&import_id=${encodeURIComponent(selectedImport)}`;
    if (selectedRole) url += `&role=${encodeURIComponent(selectedRole)}`;
    if (branch) url += `&branch=${encodeURIComponent(branch)}`;
    try {
      const r = await fetch(url, { credentials: 'same-origin' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const blob = await r.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = branch ? `bxm_detail.xlsx` : `bxm_rating.xlsx`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1500);
    } catch (e) {
      alert('Excel: ' + (e.message || e));
    }
  }

  async function loadList() {
    syncUrl();
    applyRoleUI();
    $('role-select').value = selectedRole || '';
    let url = `${base}/api/cashiers/analytics?page=1&page_size=1`;
    if (selectedImport) url += `&import_id=${encodeURIComponent(selectedImport)}`;
    if (selectedRole) url += `&role=${encodeURIComponent(selectedRole)}`;

    const r = await fetch(url, { credentials: 'same-origin' });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = await r.json();
    const imports = d.imports || [];
    const picker = $('period-picker');
    const sel = $('period-select');
    if (picker && sel) {
      picker.style.display = imports.length ? 'inline-flex' : 'none';
      sel.innerHTML = '';
      const byYear = new Map();
      imports.forEach((i) => {
        const y = String(i.period || '').slice(0, 4) || '—';
        if (!byYear.has(y)) byYear.set(y, []);
        byYear.get(y).push(i);
      });
      for (const [year, items] of byYear) {
        const group = document.createElement('optgroup');
        group.label = `Год ${year}`;
        items.forEach((i) => {
          const opt = document.createElement('option');
          opt.value = String(i.id);
          opt.textContent = i.period_label || i.period || '—';
          group.appendChild(opt);
        });
        sel.appendChild(group);
      }
      if (d.import) {
        selectedImport = String(d.import.id);
        sel.value = selectedImport;
        sessionStorage.setItem('sqb_import', selectedImport);
      }
    }
    if (!d.import) {
      $('notice-text').textContent = 'Нет отчётов. Импортируйте KPI Excel.';
      return;
    }

    allStats = d.bxm_stats || [];
    const mode = roleMode();
    const total = allStats.reduce((s, x) => s + (x.operations || 0), 0);
    const bek = allStats.reduce((s, x) => s + (x.bek_operations || 0), 0);
    const front = allStats.reduce((s, x) => s + (x.front_operations || 0), 0);
    const top1 = allStats[0];
    const sum = d.summary || {};

    const opsTotal = sum.operations != null ? sum.operations : total;
    const bekTot = sum.bek_operations != null ? sum.bek_operations : bek;
    const frontTot = sum.front_operations != null ? sum.front_operations : front;

    $('k-ops').textContent = nf.format(opsTotal);
    if ($('k-ops-total')) $('k-ops-total').textContent = nf.format(opsTotal);
    $('k-bxm').textContent = nf.format(allStats.length);
    $('k-top1-name').textContent = top1 ? top1.branch_name : '—';
    $('k-top1-ops').textContent = top1 ? `${nf.format(top1.operations)} опер. · ${top1.pct}%` : '—';

    if (mode === 'back') {
      $('k-ops-sub').textContent = 'только БЭК (фильтр)';
      $('k-bek-front').textContent = nf.format(bekTot);
      $('k-bek-front-sub').textContent = `${nf.format(sum.cashiers || allStats.reduce((a, x) => a + (x.cashiers || 0), 0))} кассиров БЭК`;
      $('k-bek-front').style.color = '#7c3aed';
    } else if (mode === 'front') {
      $('k-ops-sub').textContent = 'только ФРОНТ (фильтр)';
      $('k-bek-front').textContent = nf.format(frontTot);
      $('k-bek-front-sub').textContent = `${nf.format(sum.cashiers || allStats.reduce((a, x) => a + (x.cashiers || 0), 0))} кассиров ФРОНТ`;
      $('k-bek-front').style.color = '#2563eb';
    } else {
      $('k-ops-sub').textContent = 'сеть · БЭК + ФРОНТ';
      const bfTot = Math.max(1, bekTot + frontTot);
      const bekPct = Math.round(100 * bekTot / bfTot);
      const frontPct = 100 - bekPct;
      $('k-bek-front').textContent = `${bekPct}% / ${frontPct}%`;
      $('k-bek-front-sub').textContent = `${nf.format(bekTot)} БЭК · ${nf.format(frontTot)} ФРОНТ`;
      $('k-bek-front').style.color = '#2563eb';
    }
    const roleHint = mode === 'back' ? ' · фильтр: БЭК' : mode === 'front' ? ' · фильтр: ФРОНТ' : '';
    $('notice-text').textContent =
      `${d.import.period_label} · ${d.import.filename} · ${nf.format(allStats.length)} БХМ · ${nf.format(opsTotal)} опер.${roleHint}`;

    renderBands();
    renderList();
    if (selectedBranch) await openBranch(selectedBranch);
    else showView('list');
    if (window.lucide) lucide.createIcons();
  }

  $('rows').addEventListener('click', (e) => {
    const tr = e.target.closest('tr.bxm-row');
    if (tr) openBranch(tr.getAttribute('data-branch'));
  });
  $('btn-back-list').addEventListener('click', (e) => { e.preventDefault(); backToList(); });
  $('search-input').addEventListener('input', (e) => { searchQ = e.target.value || ''; renderList(); });
  $('role-select').addEventListener('change', () => { selectedRole = $('role-select').value; loadList().catch(alert); });
  $('period-select').addEventListener('change', () => {
    selectedImport = $('period-select').value;
    sessionStorage.setItem('sqb_import', selectedImport);
    loadList().catch(alert);
  });
  $('chip-top10').addEventListener('click', () => {
    onlyTop10 = true;
    $('chip-top10').classList.add('active');
    $('chip-all').classList.remove('active');
    renderList();
  });
  $('chip-all').addEventListener('click', () => {
    onlyTop10 = false;
    statusFilter = '';
    $('chip-all').classList.add('active');
    $('chip-top10').classList.remove('active');
    renderBands();
    renderList();
  });
  document.querySelectorAll('.load-band').forEach((btn) => {
    btn.addEventListener('click', () => {
      statusFilter = statusFilter === btn.dataset.status ? '' : btn.dataset.status;
      onlyTop10 = false;
      $('chip-all').classList.add('active');
      $('chip-top10').classList.remove('active');
      renderBands();
      renderList();
    });
  });
  $('btn-excel-list').addEventListener('click', () => downloadExcel('bxm'));
  $('btn-excel-header').addEventListener('click', () => downloadExcel('all', selectedBranch || null));
  $('btn-excel-branch').addEventListener('click', () => downloadExcel('all', selectedBranch));
  document.querySelectorAll('#cats-tabs .pill-btn').forEach((b) => {
    b.addEventListener('click', () => setCatsView(b.dataset.cats));
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && selectedBranch) backToList();
  });

  loadList().catch((e) => { $('notice-text').textContent = 'Ошибка: ' + (e.message || e); });
})();
