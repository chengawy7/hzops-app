/* 1991 Laundry — Customer Service Management Controller */
const state = {
  cases: [],
  kpis: {},
  globalKpis: {},
  periodLabel: "All Dates",
  totalAll: 0,
  hasSamples: false,
  viewMode: "table", // 'table' | 'cards'
  entryMode: "auto", // 'auto' | 'manual'
  activePasteSlot: "before",
  uploadedBefore: "",
  uploadedAfter: "",
  currentDetailCase: null,
  currentCloseCaseId: null,
  dailyReports: [],
  dailyCustomFields: [],
  dailyDetails: { signal_details: [], campaign_breakdown: [] },
  pinnedDailyFields: [],
  weeklyData: null,
  weeklySelectedCaseIds: new Set(),
  syncStatus: null,
  workshopItems: [],
};

const $ = (id) => document.getElementById(id);

function showToast(msg, duration = 3200) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), duration);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatBhd(val) {
  const num = Number(val || 0);
  return `${num.toFixed(3)} BHD`;
}

function buildWaLink(phone) {
  const digits = String(phone || "").replace(/\D/g, "");
  if (!digits) return "";
  if (digits.length === 8) return `https://wa.me/973${digits}`;
  if (digits.startsWith("00")) return `https://wa.me/${digits.slice(2)}`;
  return `https://wa.me/${digits}`;
}

function getDashboardFilters() {
  return {
    search: $("fSearch").value.trim(),
    date_mode: $("fDateMode").value,
    month: $("fMonth").value,
    date_from: $("fDateFrom").value,
    date_to: $("fDateTo").value,
    statuses: $("fStatus").value,
    issue_type: $("fIssue").value,
    item_category: $("fCategory").value,
    alert_filter: $("fAlert").value,
    sort_by: $("fSort").value,
  };
}

function buildQueryString(params) {
  const sp = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && String(v).trim() !== "") {
      sp.set(k, String(v));
    }
  });
  return sp.toString();
}

async function fetchCases() {
  const qs = buildQueryString(getDashboardFilters());
  const res = await fetch(`/api/cases?${qs}`);
  const data = await res.json();
  state.cases = data.cases || [];
  state.kpis = data.kpis || {};
  state.globalKpis = data.global_kpis || {};
  state.periodLabel = data.period_label || "All Dates";
  state.totalAll = data.total_all || 0;
  state.hasSamples = Boolean(data.has_samples);

  renderAll();
}

function renderAll() {
  renderTopButtons();
  renderUrgentBanner();
  renderKpis();
  renderFilterCount();
  renderCases();
}

function renderTopButtons() {
  $("btnClearSamples").classList.toggle("hidden", !state.hasSamples);
}

function renderUrgentBanner() {
  const g = state.globalKpis;
  const overdueCount = g.sla_overdue_open || 0;
  const dueSoonCount = Math.max(0, (g.sla_warning_open || 0) - overdueCount);
  const angryCount = g.angry_open || 0;
  const followCount = g.followup_open || 0;

  const banner = $("urgentBanner");
  if (overdueCount === 0 && dueSoonCount === 0 && angryCount === 0 && followCount === 0) {
    banner.classList.add("hidden");
    return;
  }

  const msgs = [];
  if (overdueCount > 0) msgs.push(`${overdueCount} Overdue (> 21 days)`);
  if (dueSoonCount > 0) msgs.push(`${dueSoonCount} Due within 7 days`);
  if (angryCount > 0) msgs.push(`${angryCount} Angry Customer(s)`);
  if (followCount > 0) msgs.push(`${followCount} Need Follow-up Call`);

  $("urgentBannerText").textContent = `⚠️ Attention Needed: ${msgs.join("  ·  ")}`;
  banner.classList.remove("hidden");
}

function renderKpis() {
  const k = state.kpis;
  $("kpiOpen").textContent = k.open_total ?? 0;
  $("kpiOpenBreak").textContent = `Pending: ${k.pending ?? 0} · Repair: ${k.under_repair ?? 0} · Comp: ${k.awaiting_compensation ?? 0}`;

  const overdueCount = k.sla_overdue_open ?? 0;
  const dueSoon = Math.max(0, (k.sla_warning_open ?? 0) - overdueCount);
  $("kpiOverdue").textContent = overdueCount;
  $("kpiOverdueSub").textContent = `Due in ≤ 7 days: ${dueSoon} · Critical (≤3d): ${k.sla_critical_open ?? 0}`;
  $("kpiOverdueCard").classList.toggle("has-overdue", overdueCount > 0);

  $("kpiAngry").textContent = k.followup_open ?? 0;
  $("kpiAngrySub").textContent = `Angry Customers: ${k.angry_open ?? 0} · Need Call: ${k.followup_open ?? 0}`;

  $("kpiClosed").textContent = (k.closed ?? 0) + (k.rejected ?? 0);
  $("kpiClosedSub").textContent = `Resolved ≤ 21d: ${k.sla_compliance_pct ?? 100}% · Avg: ${k.avg_resolution_days ?? 0}d`;

  const repCnt = k.repair_paid_count ?? 0;
  $("kpiRepairCost").textContent = k.repair_cost_formatted || "0.000 BHD";
  $("kpiRepairSub").textContent = `${repCnt} repaired case${repCnt === 1 ? "" : "s"} · ${state.periodLabel}`;

  const compCnt = k.comp_paid_count ?? 0;
  $("kpiTotalCost").textContent = k.total_cost_formatted || "0.000 BHD";
  $("kpiCompCost").textContent = `Comp (${compCnt}): ${k.compensation_cost_formatted || "0.000 BHD"} · Repair: ${k.repair_cost_formatted || "0.000 BHD"}`;
}

function renderFilterCount() {
  $("filterCount").textContent = `Showing ${state.cases.length} of ${state.totalAll} cases (${state.periodLabel})`;
}

function renderCases() {
  const tbody = $("casesTableBody");
  const cardsWrap = $("cardsViewWrap");
  const emptyTable = $("emptyStateTable");

  if (state.viewMode === "table") {
    $("tableViewWrap").classList.remove("hidden");
    cardsWrap.classList.add("hidden");
  } else {
    $("tableViewWrap").classList.add("hidden");
    cardsWrap.classList.remove("hidden");
  }

  if (!state.cases.length) {
    tbody.innerHTML = "";
    emptyTable.classList.remove("hidden");
    cardsWrap.innerHTML = `<div class="card empty-state" style="grid-column:1/-1;">No cases match the selected filters.</div>`;
    return;
  }

  emptyTable.classList.add("hidden");

  tbody.innerHTML = state.cases
    .map((c) => {
      const wa = buildWaLink(c.customer_phone);
      const rowCls =
        c.sla_level === "overdue" ? "row-overdue" : c.sla_level === "critical" ? "row-critical" : "";
      const beforeThumb = c.before_image
        ? `<img src="/${escapeHtml(c.before_image)}" alt="Before" />`
        : `<span>Before</span>`;
      const afterThumb = c.after_image
        ? `<img src="/${escapeHtml(c.after_image)}" alt="After" />`
        : `<span>After</span>`;

      return `
        <tr class="${rowCls}">
          <td>
            <div class="case-num">${escapeHtml(c.case_number)}</div>
            <div class="order-num">${escapeHtml(c.order_number || "—")}</div>
          </td>
          <td>
            <div class="cust-name">${escapeHtml(c.customer_name)}</div>
            <div class="phone-row">
              <span class="mono">${escapeHtml(c.customer_phone || "—")}</span>
              ${wa ? `<a class="wa-link" href="${wa}" target="_blank" rel="noopener">WA</a>` : ""}
            </div>
            <div class="tag-row">
              ${c.is_angry ? `<span class="mini-tag tag-angry">Angry</span>` : ""}
              ${c.needs_followup ? `<span class="mini-tag tag-call">Need Call</span>` : ""}
            </div>
          </td>
          <td>
            <div dir="auto" style="font-weight:600;">${escapeHtml(c.item_description || c.category_label)}</div>
            <div class="tag-row">
              ${renderCategoryBadge(c)}
              ${renderIssueBadge(c)}
            </div>
          </td>
          <td>
            <div class="thumb-pair">
              <div class="thumb-box" title="Compare Before & After" onclick="openLightbox(${c.id})">${beforeThumb}</div>
              <div class="thumb-box" title="Compare Before & After" onclick="openLightbox(${c.id})">${afterThumb}</div>
            </div>
          </td>
          <td>
            <div class="sla-wrap">
              <div class="sla-label sla-${escapeHtml(c.sla_level)}">${escapeHtml(c.sla_label)}</div>
              <div class="sla-bar"><div class="sla-fill fill-${escapeHtml(c.sla_level)}" style="width:${c.sla_progress_pct}%"></div></div>
              <div class="sla-dates">${!c.is_active && c.closed_date ? `Start: ${escapeHtml(c.complaint_date)} → End: ${escapeHtml(c.closed_date)}` : `Start: ${escapeHtml(c.complaint_date)} → Due: ${escapeHtml(c.due_date)}`}</div>
            </div>
          </td>
          <td>
            <span class="status-badge st-${escapeHtml(c.status)}">${escapeHtml(c.status_label)}</span>
          </td>
          <td>
            <span class="mono" style="font-weight:700;">${escapeHtml(c.cost_bhd_formatted)}</span>
            ${c.resolution_label ? `<div class="order-num" dir="auto">${escapeHtml(c.resolution_label)}</div>` : ""}
          </td>
          <td>
            <div class="action-cell">
              <button class="btn btn-sm btn-ghost" onclick="openCaseDetail(${c.id})">View</button>
              ${c.is_active ? `<button class="btn btn-sm btn-primary" onclick="openQuickClose(${c.id})">Close</button>` : ""}
            </div>
          </td>
        </tr>
      `;
    })
    .join("");

  cardsWrap.innerHTML = state.cases
    .map((c) => {
      const wa = buildWaLink(c.customer_phone);
      return `
        <div class="case-card">
          <div class="case-card-head">
            <div>
              <div class="case-num">${escapeHtml(c.case_number)} <span class="order-num">(${escapeHtml(c.order_number || "No Order")})</span></div>
              <div class="cust-name">${escapeHtml(c.customer_name)}</div>
              <div class="phone-row">
                <span class="mono">${escapeHtml(c.customer_phone || "—")}</span>
                ${wa ? `<a class="wa-link" href="${wa}" target="_blank" rel="noopener">WhatsApp</a>` : ""}
              </div>
            </div>
            <span class="status-badge st-${escapeHtml(c.status)}">${escapeHtml(c.status_label)}</span>
          </div>

          <div class="tag-row">
            ${renderCategoryBadge(c)}
            ${renderIssueBadge(c)}
            ${c.is_angry ? `<span class="mini-tag tag-angry">Angry</span>` : ""}
            ${c.needs_followup ? `<span class="mini-tag tag-call">Need Call</span>` : ""}
          </div>

          <div dir="auto" style="font-size:14px;font-weight:600;">${escapeHtml(c.item_description || "—")}</div>

          <div class="case-card-photos">
            <div class="card-photo-box" onclick="openLightbox(${c.id})">
              ${c.before_image ? `<img src="/${escapeHtml(c.before_image)}" alt="Before" />` : `<span>No Before Photo</span>`}
            </div>
            <div class="card-photo-box" onclick="openLightbox(${c.id})">
              ${c.after_image ? `<img src="/${escapeHtml(c.after_image)}" alt="After" />` : `<span>No After Photo</span>`}
            </div>
          </div>

          <div class="sla-wrap">
            <div class="sla-label sla-${escapeHtml(c.sla_level)}">${escapeHtml(c.sla_label)}</div>
            <div class="sla-bar"><div class="sla-fill fill-${escapeHtml(c.sla_level)}" style="width:${c.sla_progress_pct}%"></div></div>
            <div class="sla-dates">${!c.is_active && c.closed_date ? `Start: ${escapeHtml(c.complaint_date)} → End: ${escapeHtml(c.closed_date)}` : `Start: ${escapeHtml(c.complaint_date)} → Due: ${escapeHtml(c.due_date)}`}</div>
          </div>

          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="mono" style="font-weight:800;">${escapeHtml(c.cost_bhd_formatted)}</span>
            <div class="action-cell">
              <button class="btn btn-sm btn-ghost" onclick="openCaseDetail(${c.id})">Details</button>
              ${c.is_active ? `<button class="btn btn-sm btn-primary" onclick="openQuickClose(${c.id})">Close</button>` : ""}
            </div>
          </div>
        </div>
      `;
    })
    .join("");
}

// ---------------------------------------------------------------------------
// Entry Mode Switching (Auto Extract vs Manual Entry)
// ---------------------------------------------------------------------------
function setEntryMode(mode) {
  state.entryMode = mode;
  $("modeBtnAuto").classList.toggle("active", mode === "auto");
  $("modeBtnManual").classList.toggle("active", mode === "manual");
  $("modeBtnAuto").setAttribute("aria-selected", String(mode === "auto"));
  $("modeBtnManual").setAttribute("aria-selected", String(mode === "manual"));
  $("panelAuto").classList.toggle("hidden", mode !== "auto");
  $("panelManual").classList.toggle("hidden", mode !== "manual");

  if (mode === "manual" && !$("manDate").value) {
    $("manDate").value = new Date().toISOString().slice(0, 10);
  }
}

// ---------------------------------------------------------------------------
// Image Upload (Browse, Drag-Drop, and Ctrl+V Clipboard Paste)
// ---------------------------------------------------------------------------
async function uploadImageFile(file) {
  const buf = await file.arrayBuffer();
  if (!buf || !buf.byteLength) {
    throw new Error("Empty image file");
  }
  const fname = file.name || "pasted.png";
  const res = await fetch(`/api/upload?filename=${encodeURIComponent(fname)}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/octet-stream",
      "X-Filename": encodeURIComponent(fname),
    },
    body: buf,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.error || `Failed to upload photo (HTTP ${res.status})`);
  }
  const data = await res.json();
  return data.path;
}

function setDropzonePhoto(side, relPath) {
  if (side === "before") {
    state.uploadedBefore = relPath;
    const prev = $("previewBefore");
    const clr = $("clearBefore");
    if (relPath) {
      prev.innerHTML = `<img src="/${escapeHtml(relPath)}" alt="Before" />`;
      clr.classList.remove("hidden");
    } else {
      prev.innerHTML = `<div class="slot-placeholder"><div class="slot-icon">📷</div><div>Drop, click, or <b>Ctrl+V</b></div></div>`;
      clr.classList.add("hidden");
    }
  } else {
    state.uploadedAfter = relPath;
    const prev = $("previewAfter");
    const clr = $("clearAfter");
    if (relPath) {
      prev.innerHTML = `<img src="/${escapeHtml(relPath)}" alt="After" />`;
      clr.classList.remove("hidden");
    } else {
      prev.innerHTML = `<div class="slot-placeholder"><div class="slot-icon">📸</div><div>Drop, click, or <b>Ctrl+V</b></div></div>`;
      clr.classList.add("hidden");
    }
  }
}

function bindPhotoSlot(slotId, fileInputId, clearBtnId, side) {
  const slot = $(slotId);
  const input = $(fileInputId);
  const clearBtn = $(clearBtnId);

  slot.addEventListener("click", (e) => {
    if (e.target === clearBtn) return;
    state.activePasteSlot = side;
    document.querySelectorAll(".photo-slot").forEach((el) => el.classList.remove("paste-active"));
    slot.classList.add("paste-active");
    input.click();
  });

  slot.addEventListener("focus", () => {
    state.activePasteSlot = side;
    document.querySelectorAll(".photo-slot").forEach((el) => el.classList.remove("paste-active"));
    slot.classList.add("paste-active");
  });

  slot.addEventListener("dragover", (e) => {
    e.preventDefault();
    slot.classList.add("drag-over");
  });
  slot.addEventListener("dragleave", () => slot.classList.remove("drag-over"));
  slot.addEventListener("drop", async (e) => {
    e.preventDefault();
    slot.classList.remove("drag-over");
    const file = e.dataTransfer.files[0];
    if (file && file.type.startsWith("image/")) {
      try {
        const path = await uploadImageFile(file);
        setDropzonePhoto(side, path);
        showToast(side === "before" ? "Before Wash photo uploaded ✓" : "After Wash photo uploaded ✓");
      } catch (err) {
        showToast(err.message);
      }
    }
  });

  input.addEventListener("change", async () => {
    const file = input.files[0];
    if (!file) return;
    try {
      const path = await uploadImageFile(file);
      setDropzonePhoto(side, path);
      showToast(side === "before" ? "Before Wash photo uploaded ✓" : "After Wash photo uploaded ✓");
    } catch (err) {
      showToast(err.message);
    }
    input.value = "";
  });

  clearBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    setDropzonePhoto(side, "");
  });
}

document.addEventListener("paste", async (e) => {
  const items = e.clipboardData?.items;
  if (!items) return;
  for (const item of items) {
    if (item.type && item.type.startsWith("image/")) {
      const file = item.getAsFile();
      if (!file) continue;
      e.preventDefault();
      let targetSide = state.activePasteSlot || "before";
      if (targetSide === "before" && state.uploadedBefore && !state.uploadedAfter) {
        targetSide = "after";
      }
      try {
        const path = await uploadImageFile(file);
        setDropzonePhoto(targetSide, path);
        showToast(targetSide === "before" ? "Before Wash photo pasted ✓" : "After Wash photo pasted ✓");
      } catch (err) {
        showToast(err.message);
      }
      break;
    }
  }
});

// ---------------------------------------------------------------------------
// New Case Actions (Auto & Manual)
// ---------------------------------------------------------------------------
function clearAllEntryForms() {
  $("rawComplaintInput").value = "";
  $("manName").value = "";
  $("manPhone").value = "";
  $("manOrder").value = "";
  $("manDate").value = new Date().toISOString().slice(0, 10);
  $("manCategory").value = "shoes";
  $("manItem").value = "";
  $("manIssue").value = "damage";
  $("manStatus").value = "pending";
  $("manCost").value = "0.000";
  $("manComments").value = "";
  $("manAngry").checked = false;
  $("manFollowup").checked = false;
  setDropzonePhoto("before", "");
  setDropzonePhoto("after", "");
}

async function handleAutoAdd() {
  const raw = $("rawComplaintInput").value.trim();
  if (!raw && !state.uploadedBefore && !state.uploadedAfter) {
    showToast("Please paste complaint details or attach a photo first.");
    return;
  }
  const res = await fetch("/api/cases", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      raw_text: raw || "New case with attached photos",
      before_image: state.uploadedBefore,
      after_image: state.uploadedAfter,
    }),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.error || "Error saving case");
    return;
  }
  clearAllEntryForms();
  showToast(`Case ${data.case.case_number} added automatically ✓`);
  await fetchCases();
}

async function handleFillManualForm() {
  const raw = $("rawComplaintInput").value.trim();
  if (!raw) {
    setEntryMode("manual");
    return;
  }
  const res = await fetch("/api/parse", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ raw_text: raw }),
  });
  const { parsed } = await res.json();
  $("manName").value = parsed.customer_name || "";
  $("manPhone").value = parsed.customer_phone || "";
  $("manOrder").value = parsed.order_number || "";
  $("manDate").value = parsed.complaint_date || new Date().toISOString().slice(0, 10);
  setSelectOrCustom("manCategory", "manCategoryCustom", STANDARD_CATEGORIES, parsed.item_category || "shoes");
  $("manItem").value = parsed.item_description || "";
  setSelectOrCustom("manIssue", "manIssueCustom", STANDARD_ISSUES, parsed.issue_type || "damage");
  $("manStatus").value = parsed.status || "pending";
  $("manCost").value = Number(parsed.cost_bhd || 0).toFixed(3);
  $("manAngry").checked = Boolean(parsed.is_angry);
  $("manFollowup").checked = Boolean(parsed.needs_followup);
  $("manComments").value = raw;
  setEntryMode("manual");
  showToast("Extracted details into Manual Entry form — review & save.");
}

async function handleSaveManual() {
  const name = $("manName").value.trim();
  if (!name && !$("manComments").value.trim()) {
    showToast("Please enter at least a Customer Name or Comment.");
    return;
  }
  const payload = {
    skip_auto_parse: true,
    raw_text: $("rawComplaintInput").value.trim(),
    customer_name: name || "Customer",
    customer_phone: $("manPhone").value.trim(),
    order_number: $("manOrder").value.trim(),
    complaint_date: $("manDate").value || new Date().toISOString().slice(0, 10),
    item_category: readSelectOrCustom("manCategory", "manCategoryCustom", "shoes"),
    item_description: $("manItem").value.trim(),
    issue_type: readSelectOrCustom("manIssue", "manIssueCustom", "damage"),
    status: $("manStatus").value,
    cost_bhd: parseFloat($("manCost").value || "0") || 0,
    is_angry: $("manAngry").checked ? 1 : 0,
    needs_followup: $("manFollowup").checked ? 1 : 0,
    before_image: state.uploadedBefore,
    after_image: state.uploadedAfter,
    comments: $("manComments").value.trim(),
  };
  const res = await fetch("/api/cases", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.error || "Error saving case");
    return;
  }
  clearAllEntryForms();
  showToast(`Case ${data.case.case_number} saved ✓`);
  await fetchCases();
}

// ---------------------------------------------------------------------------
// Case Detail Modal & Before/After Lightbox
// ---------------------------------------------------------------------------
function openLightbox(caseId) {
  const c = state.cases.find((x) => x.id === caseId) || state.currentDetailCase;
  if (!c) return;
  $("lbTitle").textContent = `Before vs After — ${c.case_number} (${c.customer_name})`;
  $("lbBefore").innerHTML = c.before_image
    ? `<img src="/${escapeHtml(c.before_image)}" alt="Before" />`
    : `<div class="empty-state">No Before Wash photo uploaded</div>`;
  $("lbAfter").innerHTML = c.after_image
    ? `<img src="/${escapeHtml(c.after_image)}" alt="After" />`
    : `<div class="empty-state">No After Wash photo uploaded</div>`;
  $("lightboxModal").classList.remove("hidden");
}

async function openCaseDetail(caseId) {
  const res = await fetch(`/api/cases/${caseId}`);
  if (!res.ok) {
    showToast("Failed to load case details");
    return;
  }
  const { case: c, comments_history } = await res.json();
  state.currentDetailCase = c;
  populateDetailModal(c, comments_history || []);
  $("detailModal").classList.remove("hidden");
}

const STANDARD_RESOLUTIONS = new Set(["none", "repaired", "compensated", "found", "rejected_preexisting"]);
const STANDARD_CATEGORIES = new Set(["shoes", "bags", "clothes", "blankets", "carpets", "caps", "baby_items", "accessories", "curtains", "others"]);
const STANDARD_ISSUES = new Set(["damage", "loss", "stain", "shrinkage", "mixup", "delay", "refix", "other"]);

const CATEGORY_ICONS = {
  shoes: "👟",
  bags: "👜",
  clothes: "👕",
  blankets: "🛏️",
  carpets: "🧶",
  caps: "🧢",
  baby_items: "🍼",
  accessories: "🧣",
  curtains: "🪟",
  others: "📦",
};

function renderCategoryBadge(c) {
  const icon = CATEGORY_ICONS[c.item_category] || "📦";
  const lbl = c.category_label || c.item_category || "Others";
  const cls = c.item_category === "shoes" ? "tag-shoes" : "tag-clothes";
  return `<span class="mini-tag ${cls}" dir="auto">${icon} ${escapeHtml(lbl)}</span>`;
}

function renderIssueBadge(c) {
  const lbl = c.issue_label || c.issue_type || "Damage";
  const cls = c.issue_type === "loss" ? "tag-loss" : "tag-damage";
  return `<span class="mini-tag ${cls}" dir="auto">${escapeHtml(lbl)}</span>`;
}

function setSelectOrCustom(selectId, customInputId, standardSet, rawValue, fallback = "none") {
  const val = String(rawValue || fallback).trim() || fallback;
  const sel = $(selectId);
  const inp = $(customInputId);
  if (!sel || !inp) return;
  if (standardSet.has(val)) {
    sel.value = val;
    inp.value = "";
    inp.classList.add("hidden");
  } else {
    sel.value = "custom";
    inp.value = val;
    inp.classList.remove("hidden");
  }
}

function readSelectOrCustom(selectId, customInputId, fallback = "none") {
  const sel = $(selectId);
  const inp = $(customInputId);
  if (!sel) return fallback;
  if (sel.value === "custom") {
    const txt = (inp ? inp.value : "").trim();
    return txt || fallback;
  }
  return sel.value || fallback;
}

function setResolutionFields(selectId, customInputId, rawValue) {
  setSelectOrCustom(selectId, customInputId, STANDARD_RESOLUTIONS, rawValue, "none");
}

function readResolutionFields(selectId, customInputId) {
  return readSelectOrCustom(selectId, customInputId, "none");
}

function populateDetailModal(c, history) {
  $("detTitle").textContent = `${c.case_number} — ${c.customer_name}`;
  const dateSummary = !c.is_active && c.closed_date
    ? `Start: ${c.complaint_date}  →  End: ${c.closed_date}`
    : `Start: ${c.complaint_date}  →  Due: ${c.due_date}`;
  $("detSub").textContent = `${dateSummary}  |  ${c.sla_label}  |  Cost: ${c.cost_bhd_formatted}`;

  $("detBeforeWrap").innerHTML = c.before_image
    ? `<img src="/${escapeHtml(c.before_image)}" alt="Before" onclick="openLightbox(${c.id})" />`
    : `<div class="muted-hint" style="cursor:pointer;" onclick="$('detUploadBefore').click()">+ Drop image, click to upload, or Ctrl+V</div>`;
  $("detAfterWrap").innerHTML = c.after_image
    ? `<img src="/${escapeHtml(c.after_image)}" alt="After" onclick="openLightbox(${c.id})" />`
    : `<div class="muted-hint" style="cursor:pointer;" onclick="$('detUploadAfter').click()">+ Drop image, click to upload, or Ctrl+V</div>`;

  $("detName").value = c.customer_name || "";
  $("detPhone").value = c.customer_phone || "";
  $("detOrder").value = c.order_number || "";
  $("detDate").value = c.complaint_date || "";
  $("detClosedDate").value = c.closed_date || "";
  setSelectOrCustom("detCategory", "detCategoryCustom", STANDARD_CATEGORIES, c.item_category || "shoes", "shoes");
  $("detItem").value = c.item_description || "";
  setSelectOrCustom("detIssue", "detIssueCustom", STANDARD_ISSUES, c.issue_type || "damage", "damage");
  $("detStatus").value = c.status || "pending";
  setResolutionFields("detResolution", "detResolutionCustom", c.resolution_type || "none");
  $("detCost").value = Number(c.cost_bhd || 0).toFixed(3);
  $("detAngry").checked = Boolean(c.is_angry);
  $("detFollowup").checked = Boolean(c.needs_followup);
  $("detFollowupNote").value = c.followup_note || "";
  $("detComments").value = c.comments || "";

  renderCommentsList(history);
}

function renderCommentsList(history) {
  const box = $("commentsList");
  if (!history.length) {
    box.innerHTML = `<div class="muted-hint">No updates recorded yet.</div>`;
    return;
  }
  box.innerHTML = history
    .map(
      (h) => `
      <div class="comment-item">
        <div class="comment-meta">${escapeHtml(h.author)} · ${escapeHtml(h.created_at)}</div>
        <div dir="auto">${escapeHtml(h.note)}</div>
      </div>
    `
    )
    .join("");
}

async function saveDetailChanges() {
  const c = state.currentDetailCase;
  if (!c) return;
  const payload = {
    customer_name: $("detName").value.trim(),
    customer_phone: $("detPhone").value.trim(),
    order_number: $("detOrder").value.trim(),
    complaint_date: $("detDate").value,
    closed_date: $("detClosedDate").value || null,
    item_category: readSelectOrCustom("detCategory", "detCategoryCustom", "shoes"),
    item_description: $("detItem").value.trim(),
    issue_type: readSelectOrCustom("detIssue", "detIssueCustom", "damage"),
    status: $("detStatus").value,
    resolution_type: readResolutionFields("detResolution", "detResolutionCustom"),
    cost_bhd: parseFloat($("detCost").value || "0") || 0,
    is_angry: $("detAngry").checked ? 1 : 0,
    needs_followup: $("detFollowup").checked ? 1 : 0,
    followup_note: $("detFollowupNote").value.trim(),
    comments: $("detComments").value.trim(),
  };
  const res = await fetch(`/api/cases/${c.id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.error || "Failed to save changes");
    return;
  }
  state.currentDetailCase = data.case;
  populateDetailModal(data.case, data.comments_history || []);
  showToast("Changes saved ✓");
  await fetchCases();
}

// ---------------------------------------------------------------------------
// Quick Close Modal
// ---------------------------------------------------------------------------
function openQuickClose(caseId) {
  const c = state.cases.find((x) => x.id === caseId) || state.currentDetailCase;
  if (!c) return;
  state.currentCloseCaseId = c.id;
  $("closeModalTitle").textContent = `Close ${c.case_number} (${c.customer_name})`;
  $("closeStartDate").value = c.complaint_date || new Date().toISOString().slice(0, 10);
  $("closeDate").value = c.closed_date || new Date().toISOString().slice(0, 10);
  setResolutionFields("closeResolution", "closeResolutionCustom", "none");
  $("closeCost").value = Number(c.cost_bhd || 0).toFixed(3);
  $("closeNote").value = "";
  $("closeModal").classList.remove("hidden");
}

async function confirmQuickClose() {
  const cid = state.currentCloseCaseId;
  if (!cid) return;
  const startDate = $("closeStartDate").value;
  const closedDate = $("closeDate").value || new Date().toISOString().slice(0, 10);
  const resolution = readResolutionFields("closeResolution", "closeResolutionCustom");
  const cost = parseFloat($("closeCost").value || "0") || 0;
  const note = $("closeNote").value.trim();
  const status = resolution === "rejected_preexisting" ? "rejected" : "closed";

  const defaultCommentParts = [`Closed (${closedDate})`];
  if (resolution && resolution !== "none") defaultCommentParts.push(resolution);
  if (cost > 0) defaultCommentParts.push(`Cost: ${formatBhd(cost)}`);

  const res = await fetch(`/api/cases/${cid}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      complaint_date: startDate || undefined,
      closed_date: closedDate,
      status,
      resolution_type: resolution,
      cost_bhd: cost,
      needs_followup: 0,
      comment_note: note || defaultCommentParts.join(" — "),
    }),
  });
  if (!res.ok) {
    showToast("Failed to close case");
    return;
  }
  $("closeModal").classList.add("hidden");
  $("detailModal").classList.add("hidden");
  showToast("Case closed ✓");
  await fetchCases();
}

// ---------------------------------------------------------------------------
// Export Modal (Custom Date / Month / Status / Flags + Live Preview)
// ---------------------------------------------------------------------------
function syncExportDateInputs() {
  const mode = $("expDateMode").value;
  $("expMonthRow").classList.toggle("hidden", mode !== "month");
  $("expCustomRow").classList.toggle("hidden", mode !== "custom");
}

function getExportParams() {
  const checkedStatuses = Array.from(document.querySelectorAll(".exp-status:checked")).map((el) => el.value);
  return {
    title: $("expTitle").value.trim() || "1991 Laundry — Damage & Loss Report",
    date_mode: $("expDateMode").value,
    date_field: $("expDateField").value,
    month: $("expMonth").value,
    date_from: $("expFrom").value,
    date_to: $("expTo").value,
    statuses: checkedStatuses.length ? checkedStatuses.join(",") : "none",
    issue_type: $("expIssue").value,
    item_category: $("expCategory").value,
    angry_only: $("expAngryOnly").checked ? "1" : "0",
    sla_urgent_only: $("expSlaOnly").checked ? "1" : "0",
    include_kpis: $("expIncludeKpis").checked ? "1" : "0",
    include_comments: $("expIncludeComments").checked ? "1" : "0",
    include_photos: $("expIncludePhotos").checked ? "1" : "0",
  };
}

async function updateExportLivePreview() {
  const params = getExportParams();
  const qs = buildQueryString(params);
  const res = await fetch(`/api/cases?${qs}`);
  const data = await res.json();
  const count = (data.cases || []).length;
  const totalBhd = data.kpis?.total_cost_formatted || "0.000 BHD";
  $("expPreviewSummary").textContent = `Matching Cases: ${count}  |  Total Cost: ${totalBhd}`;
}

function openExportModal() {
  const df = getDashboardFilters();
  $("expDateMode").value = df.date_mode || "all";
  $("expMonth").value = df.month || new Date().toISOString().slice(0, 7);
  $("expFrom").value = df.date_from || "";
  $("expTo").value = df.date_to || "";
  $("expIssue").value = df.issue_type || "all";
  $("expCategory").value = df.item_category || "all";
  $("expAngryOnly").checked = df.alert_filter === "angry";
  $("expSlaOnly").checked = df.alert_filter === "sla_urgent" || df.alert_filter === "overdue";

  document.querySelectorAll(".exp-status").forEach((chk) => {
    if (df.statuses === "all") chk.checked = true;
    else if (df.statuses === "open") chk.checked = ["pending", "under_repair", "awaiting_compensation"].includes(chk.value);
    else chk.checked = df.statuses.split(",").includes(chk.value);
  });

  syncExportDateInputs();
  $("exportModal").classList.remove("hidden");
  updateExportLivePreview();
}

// ---------------------------------------------------------------------------
// Wire Up Events
// ---------------------------------------------------------------------------
function initEvents() {
  // Module tabs
  document.querySelectorAll(".mod-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".mod-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const mod = btn.dataset.module;
      $("moduleDamage").classList.toggle("hidden", mod !== "damage");
      $("moduleDaily").classList.toggle("hidden", mod !== "daily");
      $("moduleWeekly").classList.toggle("hidden", mod !== "weekly");
      $("moduleModaMall").classList.toggle("hidden", mod !== "modamall");
      if (mod === "daily") fetchDailyReports();
      if (mod === "weekly") fetchWeeklyReport();
      if (mod === "modamall") fetchWorkshopRepairs();
    });
  });

  // Daily & Weekly Report Events
  initDailyWeeklyEvents();
  initModaMallEvents();

  // Entry mode switcher
  $("modeBtnAuto").addEventListener("click", () => setEntryMode("auto"));
  $("modeBtnManual").addEventListener("click", () => setEntryMode("manual"));

  $("btnToggleNewCase").addEventListener("click", () => {
    $("newCaseBody").classList.toggle("hidden");
  });

  bindPhotoSlot("slotBefore", "fileBefore", "clearBefore", "before");
  bindPhotoSlot("slotAfter", "fileAfter", "clearAfter", "after");

  $("btnAutoAdd").addEventListener("click", handleAutoAdd);
  $("btnFillManual").addEventListener("click", handleFillManualForm);
  $("btnClearAuto").addEventListener("click", clearAllEntryForms);
  $("btnSaveManual").addEventListener("click", handleSaveManual);
  $("btnClearManual").addEventListener("click", clearAllEntryForms);

  // Topbar actions
  $("btnClearSamples").addEventListener("click", async () => {
    if (!confirm("Clear demo sample cases and keep only your real cases?")) return;
    const res = await fetch("/api/samples/clear", { method: "POST" });
    const data = await res.json();
    showToast(`Cleared ${data.deleted} demo cases ✓`);
    await fetchCases();
  });

  $("btnImportInbox").addEventListener("click", async () => {
    const res = await fetch("/api/inbox/import", { method: "POST" });
    const data = await res.json();
    if (data.imported_count > 0) {
      showToast(`Imported ${data.imported_count} case(s) from inbox ✓`);
      await fetchCases();
    } else {
      showToast("Inbox folder is currently empty.");
    }
  });

  $("btnOpenExport").addEventListener("click", openExportModal);

  // Urgent quick filter buttons
  $("btnQuickOverdue").addEventListener("click", () => {
    $("fAlert").value = "overdue";
    $("fStatus").value = "open";
    fetchCases();
  });
  $("btnQuickDueSoon").addEventListener("click", () => {
    $("fAlert").value = "sla_urgent";
    $("fStatus").value = "open";
    fetchCases();
  });
  $("btnQuickAngry").addEventListener("click", () => {
    $("fAlert").value = "angry";
    $("fStatus").value = "open";
    fetchCases();
  });
  $("btnQuickFollowup").addEventListener("click", () => {
    $("fAlert").value = "followup";
    $("fStatus").value = "open";
    fetchCases();
  });

  // Filters
  const syncFilterDateUI = () => {
    const mode = $("fDateMode").value;
    $("wrapMonth").classList.toggle("hidden", mode !== "month");
    $("wrapFrom").classList.toggle("hidden", mode !== "custom");
    $("wrapTo").classList.toggle("hidden", mode !== "custom");
    if (mode === "month" && !$("fMonth").value) {
      $("fMonth").value = new Date().toISOString().slice(0, 7);
    }
  };

  $("fDateMode").addEventListener("change", () => {
    syncFilterDateUI();
    fetchCases();
  });
  ["fMonth", "fDateFrom", "fDateTo", "fStatus", "fIssue", "fCategory", "fAlert", "fSort"].forEach((id) => {
    $(id).addEventListener("change", fetchCases);
  });

  let searchTimer = null;
  $("fSearch").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(fetchCases, 220);
  });

  $("btnResetFilters").addEventListener("click", () => {
    $("fSearch").value = "";
    $("fDateMode").value = "all";
    $("fMonth").value = "";
    $("fDateFrom").value = "";
    $("fDateTo").value = "";
    $("fStatus").value = "all";
    $("fIssue").value = "all";
    $("fCategory").value = "all";
    $("fAlert").value = "all";
    $("fSort").value = "sla_urgency";
    syncFilterDateUI();
    fetchCases();
  });

  $("btnViewTable").addEventListener("click", () => {
    state.viewMode = "table";
    $("btnViewTable").classList.add("active");
    $("btnViewCards").classList.remove("active");
    renderCases();
  });
  $("btnViewCards").addEventListener("click", () => {
    state.viewMode = "cards";
    $("btnViewCards").classList.add("active");
    $("btnViewTable").classList.remove("active");
    renderCases();
  });

  // Detail modal buttons
  $("btnSaveDetail").addEventListener("click", saveDetailChanges);
  [
    ["manCategory", "manCategoryCustom"],
    ["manIssue", "manIssueCustom"],
    ["detCategory", "detCategoryCustom"],
    ["detIssue", "detIssueCustom"],
    ["detResolution", "detResolutionCustom"],
    ["closeResolution", "closeResolutionCustom"],
  ].forEach(([selId, inpId]) => {
    const sel = $(selId);
    const inp = $(inpId);
    if (!sel || !inp) return;
    sel.addEventListener("change", () => {
      const isCustom = sel.value === "custom";
      inp.classList.toggle("hidden", !isCustom);
      if (isCustom) inp.focus();
    });
  });
  $("detClosedDate").addEventListener("change", () => {
    if ($("detClosedDate").value && ["pending", "under_repair", "returned_from_modamall", "awaiting_compensation"].includes($("detStatus").value)) {
      $("detStatus").value = "closed";
    }
  });
  $("detStatus").addEventListener("change", () => {
    const st = $("detStatus").value;
    if ((st === "closed" || st === "rejected") && !$("detClosedDate").value) {
      $("detClosedDate").value = new Date().toISOString().slice(0, 10);
    } else if (["pending", "under_repair", "returned_from_modamall", "awaiting_compensation"].includes(st)) {
      $("detClosedDate").value = "";
    }
  });
  $("btnDeleteDetail").addEventListener("click", async () => {
    const c = state.currentDetailCase;
    if (!c || !confirm(`Delete ${c.case_number} permanently?`)) return;
    await fetch(`/api/cases/${c.id}`, { method: "DELETE" });
    $("detailModal").classList.add("hidden");
    showToast(`Deleted ${c.case_number}`);
    await fetchCases();
  });

  $("btnDetSinglePdf").addEventListener("click", () => {
    if (!state.currentDetailCase) return;
    window.location.href = `/api/cases/${state.currentDetailCase.id}/pdf`;
  });

  $("btnDetQuickClose").addEventListener("click", () => {
    if (state.currentDetailCase) openQuickClose(state.currentDetailCase.id);
  });

  document.querySelectorAll("[data-quick-status]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const c = state.currentDetailCase;
      if (!c) return;
      const st = btn.dataset.quickStatus;
      const res = await fetch(`/api/cases/${c.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          status: st,
          fault_source: st === "rejected" ? "pre_existing" : "our_fault",
        }),
      });
      const data = await res.json();
      state.currentDetailCase = data.case;
      populateDetailModal(data.case, data.comments_history || []);
      showToast("Status updated ✓");
      await fetchCases();
    });
  });

  async function uploadDetailPhotoFile(field, file) {
    if (!file || !state.currentDetailCase) return;
    try {
      showToast("Uploading photo...");
      const path = await uploadImageFile(file);
      const res = await fetch(`/api/cases/${state.currentDetailCase.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [field]: path }),
      });
      const data = await res.json();
      state.currentDetailCase = data.case;
      populateDetailModal(data.case, data.comments_history || []);
      showToast("Photo updated ✓");
      await fetchCases();
    } catch (err) {
      showToast(err.message || "Failed to upload photo");
    }
  }

  ["detUploadBefore", "detUploadAfter"].forEach((id) => {
    $(id).addEventListener("change", async (e) => {
      const file = e.target.files[0];
      const field = id === "detUploadBefore" ? "before_image" : "after_image";
      await uploadDetailPhotoFile(field, file);
      e.target.value = "";
    });
  });

  async function pasteImageFromClipboard(field) {
    if (!state.currentDetailCase) return;
    if (navigator.clipboard && navigator.clipboard.read) {
      try {
        const items = await navigator.clipboard.read();
        for (const item of items) {
          const imgType = item.types.find((t) => t.startsWith("image/"));
          if (imgType) {
            const blob = await item.getType(imgType);
            const ext = imgType.includes("png") ? "png" : "jpg";
            const file = new File([blob], `pasted_${field}.${ext}`, { type: imgType });
            await uploadDetailPhotoFile(field, file);
            return;
          }
        }
        showToast("No image found in clipboard — copy a photo first.");
        return;
      } catch (err) {
        // Fallback to Ctrl+V instruction
      }
    }
    const targetWrap = field === "before_image" ? $("detBeforeWrap") : $("detAfterWrap");
    if (targetWrap) targetWrap.focus();
    showToast("Click the photo box and press Ctrl+V to paste.");
  }

  [
    ["btnPasteBefore", "before_image"],
    ["btnPasteAfter", "after_image"],
  ].forEach(([btnId, field]) => {
    const btn = $(btnId);
    if (btn) btn.addEventListener("click", () => pasteImageFromClipboard(field));
  });

  [
    ["detBeforeWrap", "before_image"],
    ["detAfterWrap", "after_image"],
  ].forEach(([wrapId, field]) => {
    const el = $(wrapId);
    if (!el) return;
    el.addEventListener("paste", async (e) => {
      const items = (e.clipboardData || window.clipboardData)?.items || [];
      for (const it of items) {
        if (it.type && it.type.startsWith("image/")) {
          e.preventDefault();
          const file = it.getAsFile();
          if (file) await uploadDetailPhotoFile(field, file);
          return;
        }
      }
    });
    el.addEventListener("dragover", (e) => {
      e.preventDefault();
      el.style.outline = "2px dashed #42B7E9";
      el.style.background = "#F0F9FF";
    });
    el.addEventListener("dragleave", () => {
      el.style.outline = "";
      el.style.background = "";
    });
    el.addEventListener("drop", async (e) => {
      e.preventDefault();
      el.style.outline = "";
      el.style.background = "";
      const file = e.dataTransfer?.files?.[0];
      if (file && file.type && file.type.startsWith("image/")) {
        await uploadDetailPhotoFile(field, file);
      } else if (file) {
        await uploadDetailPhotoFile(field, file);
      }
    });
  });

  document.addEventListener("paste", async (e) => {
    if ($("detailModal").classList.contains("hidden") || !state.currentDetailCase) return;
    const active = document.activeElement;
    if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA")) return;
    if (active === $("detBeforeWrap") || active === $("detAfterWrap")) return;
    const items = (e.clipboardData || window.clipboardData)?.items || [];
    for (const it of items) {
      if (it.type && it.type.startsWith("image/")) {
        e.preventDefault();
        const file = it.getAsFile();
        const c = state.currentDetailCase;
        const field = !c.after_image ? "after_image" : !c.before_image ? "before_image" : "after_image";
        if (file) await uploadDetailPhotoFile(field, file);
        return;
      }
    }
  });

  [
    ["btnRemoveBefore", "before_image"],
    ["btnRemoveAfter", "after_image"],
  ].forEach(([btnId, field]) => {
    const btn = $(btnId);
    if (!btn) return;
    btn.addEventListener("click", async () => {
      const c = state.currentDetailCase;
      if (!c || !c[field]) return;
      if (!confirm("Remove this photo from the case?")) return;
      const res = await fetch(`/api/cases/${c.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [field]: "" }),
      });
      if (!res.ok) return showToast("Failed to remove photo");
      const data = await res.json();
      state.currentDetailCase = data.case;
      populateDetailModal(data.case, data.comments_history || []);
      showToast("Photo removed ✓");
      await fetchCases();
    });
  });

  if ($("btnSwapPhotos")) {
    $("btnSwapPhotos").addEventListener("click", async () => {
      const c = state.currentDetailCase;
      if (!c || (!c.before_image && !c.after_image)) return;
      const res = await fetch(`/api/cases/${c.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          before_image: c.after_image || "",
          after_image: c.before_image || "",
        }),
      });
      if (!res.ok) return showToast("Failed to swap photos");
      const data = await res.json();
      state.currentDetailCase = data.case;
      populateDetailModal(data.case, data.comments_history || []);
      showToast("Photos swapped ✓");
      await fetchCases();
    });
  }

  // -------------------------------------------------------------------------
  // In-Browser Photo Editor (Crop + Freehand Pen Draw + Undo + Save)
  // -------------------------------------------------------------------------
  const pe = {
    field: null,
    tool: "draw",
    drawing: false,
    startX: 0,
    startY: 0,
    cropRect: null,
    history: [],
    origDataUrl: null,
  };

  function peCanvasCoords(e) {
    const cv = $("photoEditorCanvas");
    const rect = cv.getBoundingClientRect();
    const scaleX = cv.width / rect.width;
    const scaleY = cv.height / rect.height;
    return {
      x: (e.clientX - rect.left) * scaleX,
      y: (e.clientY - rect.top) * scaleY,
    };
  }

  function pePushHistory() {
    const cv = $("photoEditorCanvas");
    pe.history.push(cv.toDataURL("image/png"));
    if (pe.history.length > 15) pe.history.shift();
  }

  function peRestoreDataUrl(dataUrl, cb) {
    const cv = $("photoEditorCanvas");
    const ctx = cv.getContext("2d");
    const img = new Image();
    img.onload = () => {
      cv.width = img.width;
      cv.height = img.height;
      ctx.clearRect(0, 0, cv.width, cv.height);
      ctx.drawImage(img, 0, 0);
      if (cb) cb();
    };
    img.src = dataUrl;
  }

  function peSetTool(tool) {
    pe.tool = tool;
    pe.cropRect = null;
    $("peToolDraw").className = tool === "draw" ? "btn btn-sm btn-primary" : "btn btn-sm btn-secondary-outline";
    $("peToolCrop").className = tool === "crop" ? "btn btn-sm btn-primary" : "btn btn-sm btn-secondary-outline";
    $("peApplyCrop").classList.add("hidden");
    if (pe.history.length) peRestoreDataUrl(pe.history[pe.history.length - 1]);
  }

  function openPhotoEditor(field) {
    const c = state.currentDetailCase;
    if (!c || !c[field]) {
      showToast("No photo in this slot to edit.");
      return;
    }
    pe.field = field;
    pe.history = [];
    pe.cropRect = null;
    $("peTitle").textContent = field === "before_image" ? "✏️ Edit Before Photo" : "✏️ Edit After Photo";
    const cv = $("photoEditorCanvas");
    const ctx = cv.getContext("2d");
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      const maxDim = 1400;
      let w = img.naturalWidth;
      let h = img.naturalHeight;
      if (Math.max(w, h) > maxDim) {
        const sc = maxDim / Math.max(w, h);
        w = Math.round(w * sc);
        h = Math.round(h * sc);
      }
      cv.width = w;
      cv.height = h;
      ctx.drawImage(img, 0, 0, w, h);
      pe.origDataUrl = cv.toDataURL("image/png");
      pe.history = [pe.origDataUrl];
      peSetTool("draw");
      $("photoEditorModal").classList.remove("hidden");
    };
    img.onerror = () => showToast("Could not load photo for editing.");
    img.src = `/${c[field]}?t=${Date.now()}`;
  }

  [
    ["btnEditBefore", "before_image"],
    ["btnEditAfter", "after_image"],
  ].forEach(([btnId, field]) => {
    const btn = $(btnId);
    if (btn) btn.addEventListener("click", () => openPhotoEditor(field));
  });

  if ($("peToolDraw")) $("peToolDraw").addEventListener("click", () => peSetTool("draw"));
  if ($("peToolCrop")) $("peToolCrop").addEventListener("click", () => peSetTool("crop"));
  document.querySelectorAll(".pe-swatch").forEach((b) => {
    b.addEventListener("click", () => {
      $("peColor").value = b.dataset.color;
      peSetTool("draw");
    });
  });

  if ($("peUndo")) {
    $("peUndo").addEventListener("click", () => {
      if (pe.history.length > 1) {
        pe.history.pop();
        pe.cropRect = null;
        $("peApplyCrop").classList.add("hidden");
        peRestoreDataUrl(pe.history[pe.history.length - 1]);
      }
    });
  }
  if ($("peReset")) {
    $("peReset").addEventListener("click", () => {
      if (!pe.origDataUrl) return;
      pe.history = [pe.origDataUrl];
      pe.cropRect = null;
      $("peApplyCrop").classList.add("hidden");
      peRestoreDataUrl(pe.origDataUrl);
    });
  }

  if ($("peApplyCrop")) {
    $("peApplyCrop").addEventListener("click", () => {
      if (!pe.cropRect || pe.cropRect.w < 10 || pe.cropRect.h < 10) return;
      const { x, y, w, h } = pe.cropRect;
      peRestoreDataUrl(pe.history[pe.history.length - 1], () => {
        const cv = $("photoEditorCanvas");
        const tmp = document.createElement("canvas");
        tmp.width = Math.round(w);
        tmp.height = Math.round(h);
        tmp.getContext("2d").drawImage(cv, x, y, w, h, 0, 0, tmp.width, tmp.height);
        cv.width = tmp.width;
        cv.height = tmp.height;
        cv.getContext("2d").drawImage(tmp, 0, 0);
        pe.cropRect = null;
        $("peApplyCrop").classList.add("hidden");
        pePushHistory();
        peSetTool("draw");
      });
    });
  }

  const peCanvas = $("photoEditorCanvas");
  if (peCanvas) {
    let cropBaseImg = null;
    peCanvas.addEventListener("pointerdown", (e) => {
      peCanvas.setPointerCapture(e.pointerId);
      const pt = peCanvasCoords(e);
      pe.drawing = true;
      pe.startX = pt.x;
      pe.startY = pt.y;
      if (pe.tool === "draw") {
        const ctx = peCanvas.getContext("2d");
        ctx.strokeStyle = $("peColor").value || "#EF4444";
        ctx.lineWidth = Math.max(2, Number($("peSize").value || 5) * (peCanvas.width / 600));
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        ctx.moveTo(pt.x, pt.y);
      } else if (pe.tool === "crop") {
        cropBaseImg = new Image();
        cropBaseImg.src = pe.history[pe.history.length - 1];
      }
    });

    peCanvas.addEventListener("pointermove", (e) => {
      if (!pe.drawing) return;
      const pt = peCanvasCoords(e);
      const ctx = peCanvas.getContext("2d");
      if (pe.tool === "draw") {
        ctx.lineTo(pt.x, pt.y);
        ctx.stroke();
      } else if (pe.tool === "crop" && cropBaseImg && cropBaseImg.complete) {
        const x = Math.min(pe.startX, pt.x);
        const y = Math.min(pe.startY, pt.y);
        const w = Math.abs(pt.x - pe.startX);
        const h = Math.abs(pt.y - pe.startY);
        pe.cropRect = { x, y, w, h };
        ctx.clearRect(0, 0, peCanvas.width, peCanvas.height);
        ctx.drawImage(cropBaseImg, 0, 0);
        ctx.fillStyle = "rgba(0,0,0,0.45)";
        ctx.fillRect(0, 0, peCanvas.width, peCanvas.height);
        if (w > 4 && h > 4) {
          ctx.drawImage(cropBaseImg, x, y, w, h, x, y, w, h);
          ctx.strokeStyle = "#42B7E9";
          ctx.lineWidth = Math.max(2, peCanvas.width / 300);
          ctx.strokeRect(x, y, w, h);
        }
      }
    });

    const finishPointer = () => {
      if (!pe.drawing) return;
      pe.drawing = false;
      if (pe.tool === "draw") {
        pePushHistory();
      } else if (pe.tool === "crop" && pe.cropRect && pe.cropRect.w >= 10 && pe.cropRect.h >= 10) {
        $("peApplyCrop").classList.remove("hidden");
      }
    };
    peCanvas.addEventListener("pointerup", finishPointer);
    peCanvas.addEventListener("pointercancel", finishPointer);
  }

  if ($("peSave")) {
    $("peSave").addEventListener("click", async () => {
      if (!pe.field || !state.currentDetailCase) return;
      const cv = $("photoEditorCanvas");
      if (pe.tool === "crop" && pe.cropRect && pe.cropRect.w >= 10 && pe.cropRect.h >= 10) {
        $("peApplyCrop").click();
        await new Promise((r) => setTimeout(r, 150));
      }
      cv.toBlob(
        async (blob) => {
          if (!blob) return showToast("Failed to export edited photo");
          const file = new File([blob], `edited_${pe.field}.jpg`, { type: "image/jpeg" });
          await uploadDetailPhotoFile(pe.field, file);
          $("photoEditorModal").classList.add("hidden");
        },
        "image/jpeg",
        0.92
      );
    });
  }

  $("btnAddComment").addEventListener("click", async () => {
    const c = state.currentDetailCase;
    const note = $("newCommentInput").value.trim();
    if (!c || !note) return;
    const res = await fetch(`/api/cases/${c.id}/comments`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ note }),
    });
    const data = await res.json();
    $("newCommentInput").value = "";
    renderCommentsList(data.comments_history || []);
    showToast("Comment added ✓");
  });

  // Quick Close confirm
  $("btnConfirmClose").addEventListener("click", confirmQuickClose);

  // Export modal events
  $("expDateMode").addEventListener("change", () => {
    syncExportDateInputs();
    updateExportLivePreview();
  });
  ["expDateField", "expMonth", "expFrom", "expTo", "expIssue", "expCategory", "expAngryOnly", "expSlaOnly"].forEach((id) => {
    $(id).addEventListener("change", updateExportLivePreview);
  });
  document.querySelectorAll(".exp-status").forEach((chk) => chk.addEventListener("change", updateExportLivePreview));

  $("expStAll").addEventListener("click", () => {
    document.querySelectorAll(".exp-status").forEach((c) => (c.checked = true));
    updateExportLivePreview();
  });
  $("expStOpen").addEventListener("click", () => {
    document.querySelectorAll(".exp-status").forEach((c) => {
      c.checked = ["pending", "under_repair", "awaiting_compensation"].includes(c.value);
    });
    updateExportLivePreview();
  });
  $("expStClosed").addEventListener("click", () => {
    document.querySelectorAll(".exp-status").forEach((c) => {
      c.checked = ["closed", "rejected"].includes(c.value);
    });
    updateExportLivePreview();
  });

  $("btnDownloadExcel").addEventListener("click", () => {
    const qs = buildQueryString(getExportParams());
    window.location.href = `/api/export/excel?${qs}`;
    showToast("Downloading Excel (.xlsx)...");
  });

  $("btnDownloadPdf").addEventListener("click", () => {
    const qs = buildQueryString(getExportParams());
    window.location.href = `/api/export/pdf?${qs}`;
    showToast("Downloading PDF (.pdf)...");
  });

  // Modal close buttons & backdrop clicks
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => $(btn.dataset.close).classList.add("hidden"));
  });
  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) backdrop.classList.add("hidden");
    });
  });
}

window.openCaseDetail = openCaseDetail;
window.openQuickClose = openQuickClose;
window.openLightbox = openLightbox;

// ---------------------------------------------------------------------------
// Daily Report Module (WhatsApp Formatter + Logger)
// ---------------------------------------------------------------------------
function formatCustomWaLine(cf) {
  const label = String(cf.label || "").trim();
  const value = String(cf.value || "").trim();
  if (!label) return null;
  if (cf.pinned && value === "") return null;
  const section = cf.section === "bottom" ? "bottom" : "top";
  const labelClean = label.replace(/[\s:]+$/, "").trim();
  if (!labelClean) return null;
  if (section === "top") {
    if (label.includes(":")) return value ? `${labelClean} : ${value}` : labelClean;
    return value ? `${labelClean} ${value}` : labelClean;
  }
  return value !== "" ? `${labelClean} : ${value}`.replace(/[\s:]+$/, "") : labelClean;
}

function buildLiveDailyWhatsapp() {
  const orders = parseInt($("dOrders").value || "0", 10) || 0;
  const reservice = parseInt($("dReservice").value || "0", 10) || 0;
  const refix = parseInt($("dRefix").value || "0", 10) || 0;
  const refixOld = $("dRefixOld").checked;
  const other = parseInt($("dOther").value || "0", 10) || 0;
  const totalComplaints = reservice + refix + other;
  const complaintSummary = ($("dComplaintSummary") ? $("dComplaintSummary").value : "").trim();
  const conv = parseInt($("dConversations").value || "0", 10) || 0;
  const wipes = parseInt($("dWipes").value || "0", 10) || 0;
  const offers = parseInt($("dOffers").value || "0", 10) || 0;
  const numbers = $("dNumbers").value.trim() || "-";

  const topLines = [];
  const bottomLines = [];
  for (const cf of state.dailyCustomFields) {
    const line = formatCustomWaLine(cf);
    if (!line) continue;
    if (cf.section === "bottom") bottomLines.push(line);
    else topLines.push(line);
  }

  const parts = [];
  if (reservice > 0) parts.push(`${reservice} re-service`);
  if (refix > 0) parts.push(`${refix} ${refixOld ? "old refix" : "refix"}`);
  if (other > 0) parts.push(complaintSummary || `${other} other`);
  const breakdown = totalComplaints > 0 && parts.length ? ` (${parts.join(", ")})` : "";

  const lines = [`orders ${orders}`, `re-service ${reservice}`];
  if (refix > 0 && !refixOld) lines.push(`refix ${refix}`);
  lines.push(
    `complaints ${totalComplaints}${breakdown}`,
    ...topLines,
    "",
    `conversations ${conv}`,
    `wipes inquires : ${wipes}`,
    `offers : ${offers}`,
    `numbers ${numbers}`,
    ...bottomLines
  );
  return lines.join("\n");
}

function buildLiveDetailedDailyReport() {
  const reportDate = $("dDate").value || new Date().toISOString().slice(0, 10);
  const orders = parseInt($("dOrders").value || "0", 10) || 0;
  const reservice = parseInt($("dReservice").value || "0", 10) || 0;
  const refix = parseInt($("dRefix").value || "0", 10) || 0;
  const refixOld = $("dRefixOld").checked;
  const other = parseInt($("dOther").value || "0", 10) || 0;
  const totalComplaints = reservice + refix + other;
  const complaintSummary = ($("dComplaintSummary") ? $("dComplaintSummary").value : "").trim();
  const conv = parseInt($("dConversations").value || "0", 10) || 0;
  const wipes = parseInt($("dWipes").value || "0", 10) || 0;
  const offers = parseInt($("dOffers").value || "0", 10) || 0;
  const numbers = $("dNumbers").value.trim() || "-";

  const parts = [];
  if (reservice > 0) parts.push(`${reservice} re-service`);
  if (refix > 0) parts.push(`${refix} ${refixOld ? "old refix" : "refix"}`);
  if (other > 0) parts.push(complaintSummary || `${other} other`);
  const breakdown = totalComplaints > 0 && parts.length ? ` (${parts.join(", ")})` : "";

  const det = state.dailyDetails || { signal_details: [], campaign_breakdown: [] };
  const sigs = Array.isArray(det.signal_details) ? det.signal_details : [];
  const campBreak = Array.isArray(det.campaign_breakdown) ? det.campaign_breakdown : [];

  const lines = [
    `📋 التقرير اليومي التفصيلي (نسخة حازم) — ${reportDate}`,
    "━━━━━━━━━━━━━━━━━━━━",
    `orders ${orders}`,
    `re-service ${reservice}`,
    `refix ${refix}${refix > 0 && refixOld ? " (old refix)" : ""}`,
    `complaints ${totalComplaints}${breakdown}`,
    "",
    `conversations ${conv}`,
    `wipes inquires : ${wipes}`,
    `offers : ${offers}`,
    `numbers ${numbers}`,
    "",
    "🎯 تفاصيل أرقام العروض (Offers Breakdown):",
  ];
  if (campBreak.length) {
    campBreak.forEach((cb) => lines.push(`• ${cb}`));
  } else if (offers > 0 && numbers !== "-") {
    lines.push(`• الأرقام: ${numbers}`);
  } else {
    lines.push("• لا يوجد");
  }

  const compItems = sigs.filter((it) => String(it.category || "").toLowerCase() !== "wipes");
  const wipesItems = sigs.filter((it) => String(it.category || "").toLowerCase() === "wipes");
  const catLabels = {
    "re-service": "Re-service",
    reservice: "Re-service",
    refix: "Refix - تلف",
    other: "Complaint",
    complaint: "Complaint",
  };
  lines.push("", "⚠️ تفاصيل الشكاوى والـ Re-service والـ Refix (أرقام العملاء ونص الشكوى):");
  if (compItems.length) {
    compItems.forEach((it) => {
      const catLbl = catLabels[String(it.category || "other").toLowerCase()] || it.category || "Complaint";
      const cname = it.name || "عميل";
      const cphone = it.phone || it.full_phone || "—";
      const reasonPart = it.brief_reason ? ` — ${it.brief_reason}` : "";
      const quote = it.quote || it.snippet || "";
      lines.push(`• [${catLbl}] ${cname} (${cphone})${reasonPart}`);
      if (quote) lines.push(`  💬 نص رسالة العميل: "${quote}"`);
    });
  } else if (totalComplaints === 0) {
    lines.push("• لا توجد شكاوى مسجلة في هذا اليوم");
  } else {
    lines.push("• (اضغط Auto-Extract Day لسحب أرقام ونصوص الشكاوى)");
  }

  if (wipesItems.length) {
    lines.push("", "🧻 استفسارات الـ Wipes:");
    wipesItems.forEach((it) => {
      lines.push(`• ${it.name || "عميل"} (${it.phone || it.full_phone || "—"})`);
      if (it.quote || it.snippet) lines.push(`  💬 "${it.quote || it.snippet}"`);
    });
  }
  return lines.join("\n");
}

function renderDailyDetailsPanel() {
  const panel = $("dailyDetailsPanel");
  if (!panel) return;
  const det = state.dailyDetails || { signal_details: [], campaign_breakdown: [] };
  const sigs = Array.isArray(det.signal_details) ? det.signal_details : [];
  const campBreak = Array.isArray(det.campaign_breakdown) ? det.campaign_breakdown : [];
  if (!sigs.length && !campBreak.length) {
    panel.classList.add("hidden");
    panel.innerHTML = "";
    return;
  }
  panel.classList.remove("hidden");
  let html = "";
  if (campBreak.length) {
    html += `<div class="dd-section-title">🎯 Offers Campaign Breakdown</div><div class="dd-chips">${campBreak
      .map((cb) => `<span class="cf-tag">${escapeHtml(cb)}</span>`)
      .join("")}</div>`;
  }
  if (sigs.length) {
    html += `<div class="dd-section-title" style="margin-top:8px;">⚠️ Detected Customer Chats (${sigs.length})</div>`;
    html += sigs
      .map((it) => {
        const cat = String(it.category || "other").toLowerCase();
        const badgeCls =
          cat === "refix" ? "tag-angry" : cat === "re-service" ? "tag-call" : cat === "wipes" ? "tag-clothes" : "tag-damage";
        const phone = it.phone || it.full_phone || "—";
        const waHref = buildWaLink(phone);
        const phoneHtml = waHref
          ? `<a href="${waHref}" target="_blank" class="wa-link mono">${escapeHtml(phone)}</a>`
          : `<span class="mono">${escapeHtml(phone)}</span>`;
        return `
          <div class="dd-item" dir="auto">
            <div class="dd-item-head">
              <span class="mini-tag ${badgeCls}">${escapeHtml(it.category || "complaint")}</span>
              <strong>${escapeHtml(it.name || "عميل")}</strong>
              ${phoneHtml}
              ${it.brief_reason ? `<span class="muted-inline">— ${escapeHtml(it.brief_reason)}</span>` : ""}
            </div>
            <div class="dd-item-quote">${escapeHtml(it.quote || it.snippet || "")}</div>
          </div>
        `;
      })
      .join("");
  }
  panel.innerHTML = html;
}

function updateLiveWaPreview() {
  $("waPreviewBox").textContent = buildLiveDailyWhatsapp();
  if ($("waDetailedPreviewBox")) {
    $("waDetailedPreviewBox").textContent = buildLiveDetailedDailyReport();
  }
  renderDailyDetailsPanel();
}

function mergePinnedIntoCustomFields(existingFields) {
  const out = (existingFields || []).map((f) => ({
    label: String(f.label || ""),
    value: String(f.value || ""),
    section: f.section === "bottom" ? "bottom" : "top",
    pinned: Boolean(
      state.pinnedDailyFields.some(
        (p) =>
          p.label.toLowerCase() === String(f.label || "").trim().toLowerCase() &&
          p.section === (f.section === "bottom" ? "bottom" : "top")
      )
    ),
  }));
  for (const p of state.pinnedDailyFields) {
    const exists = out.some(
      (f) => f.label.trim().toLowerCase() === p.label.toLowerCase() && f.section === p.section
    );
    if (!exists) {
      out.push({ label: p.label, value: "", section: p.section, pinned: true });
    }
  }
  return out;
}

async function syncPinnedDailyFields() {
  const pinnedList = state.dailyCustomFields
    .filter((f) => f.pinned && String(f.label || "").trim())
    .map((f) => ({ label: f.label.trim(), section: f.section === "bottom" ? "bottom" : "top" }));
  state.pinnedDailyFields = pinnedList;
  try {
    const res = await fetch("/api/daily/pinned-fields", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pinned_fields: pinnedList }),
    });
    if (res.ok) {
      const data = await res.json();
      state.pinnedDailyFields = data.pinned_fields || pinnedList;
    }
  } catch (err) {
    showToast("Failed to save pinned fields");
  }
}

function renderCustomFieldRows() {
  const container = $("dailyCustomFieldsList");
  if (!container) return;
  container.innerHTML = "";
  state.dailyCustomFields.forEach((cf, idx) => {
    const row = document.createElement("div");
    row.className = "cf-row";

    const lblInput = document.createElement("input");
    lblInput.type = "text";
    lblInput.dir = "auto";
    lblInput.placeholder = "Field Name (e.g. pickup, VIP)";
    lblInput.value = cf.label || "";
    lblInput.addEventListener("input", () => {
      state.dailyCustomFields[idx].label = lblInput.value;
      updateLiveWaPreview();
    });
    lblInput.addEventListener("change", () => {
      if (state.dailyCustomFields[idx].pinned) syncPinnedDailyFields();
    });

    const valInput = document.createElement("input");
    valInput.type = "text";
    valInput.dir = "auto";
    valInput.placeholder = "Value (number or text)";
    valInput.value = cf.value || "";
    valInput.addEventListener("input", () => {
      state.dailyCustomFields[idx].value = valInput.value;
      updateLiveWaPreview();
    });

    const secSelect = document.createElement("select");
    secSelect.innerHTML = `
      <option value="top">With Orders (Top)</option>
      <option value="bottom">With Conversations (Bottom)</option>
    `;
    secSelect.value = cf.section === "bottom" ? "bottom" : "top";
    secSelect.addEventListener("change", () => {
      state.dailyCustomFields[idx].section = secSelect.value;
      updateLiveWaPreview();
      if (state.dailyCustomFields[idx].pinned) syncPinnedDailyFields();
    });

    const pinBtn = document.createElement("button");
    pinBtn.type = "button";
    pinBtn.className = `cf-pin${cf.pinned ? " pinned" : ""}`;
    pinBtn.title = cf.pinned ? "Unpin recurring field" : "Pin to keep every day";
    pinBtn.textContent = "📌";
    pinBtn.addEventListener("click", async () => {
      if (!state.dailyCustomFields[idx].label.trim()) {
        showToast("Enter a field name first before pinning.");
        return;
      }
      state.dailyCustomFields[idx].pinned = !state.dailyCustomFields[idx].pinned;
      pinBtn.classList.toggle("pinned", state.dailyCustomFields[idx].pinned);
      await syncPinnedDailyFields();
      updateLiveWaPreview();
      showToast(
        state.dailyCustomFields[idx].pinned
          ? "Pinned for future days 📌"
          : "Unpinned field"
      );
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-sm btn-danger-outline";
    delBtn.title = "Remove field";
    delBtn.textContent = "✕";
    delBtn.addEventListener("click", async () => {
      const wasPinned = state.dailyCustomFields[idx].pinned;
      state.dailyCustomFields.splice(idx, 1);
      renderCustomFieldRows();
      updateLiveWaPreview();
      if (wasPinned) await syncPinnedDailyFields();
    });

    row.appendChild(lblInput);
    row.appendChild(valInput);
    row.appendChild(secSelect);
    row.appendChild(pinBtn);
    row.appendChild(delBtn);
    container.appendChild(row);
  });
}

function addCustomFieldRow(initial = { label: "", value: "", section: "top", pinned: false }) {
  state.dailyCustomFields.push({
    label: initial.label || "",
    value: initial.value || "",
    section: initial.section === "bottom" ? "bottom" : "top",
    pinned: Boolean(initial.pinned),
  });
  renderCustomFieldRows();
  updateLiveWaPreview();
}

async function fetchDailyReports() {
  const res = await fetch("/api/daily");
  const data = await res.json();
  state.dailyReports = data.reports || [];
  state.pinnedDailyFields = data.pinned_fields || [];
  if (!state.dailyCustomFields.length && state.pinnedDailyFields.length) {
    state.dailyCustomFields = mergePinnedIntoCustomFields([]);
    renderCustomFieldRows();
    updateLiveWaPreview();
  }
  renderDailyLogTable();
}

function renderDailyLogTable() {
  const body = $("dailyLogBody");
  $("dailyLogCount").textContent = `${state.dailyReports.length} days`;
  if (!state.dailyReports.length) {
    body.innerHTML = `<tr><td colspan="10" class="empty-state">No daily reports saved yet.</td></tr>`;
    return;
  }
  body.innerHTML = state.dailyReports
    .map((r) => {
      const refixDisp = r.refix_count > 0 && r.refix_is_old ? `${r.refix_count} (Old Refix)` : r.refix_count;
      const cfTags = (r.custom_fields || [])
        .map((cf) => `<span class="cf-tag">${escapeHtml(cf.label)}: ${escapeHtml(cf.value || "—")}</span>`)
        .join("");
      return `
        <tr>
          <td class="mono">${escapeHtml(r.date_dmy)}</td>
          <td>${escapeHtml(r.weekday_ar)}</td>
          <td class="mono" style="font-weight:700;">${r.orders_count}</td>
          <td class="mono">${r.conversations_count.toLocaleString()}</td>
          <td class="mono">${r.reservice_count}</td>
          <td>${escapeHtml(String(refixDisp))}</td>
          <td class="mono" style="font-weight:700;">${r.total_complaints}</td>
          <td class="mono">${r.wipes_inquiries} / ${r.offers_inquiries}</td>
          <td class="mono">
            ${escapeHtml(r.contact_numbers || "—")}
            ${cfTags ? `<div class="cf-tags">${cfTags}</div>` : ""}
          </td>
          <td>
            <div class="action-cell">
              <button class="btn btn-sm btn-ghost" onclick="copyDailyWa(${r.id})" title="Copy Manager Version">📋 Manager</button>
              <button class="btn btn-sm btn-ghost" onclick="copyDailyDetailed(${r.id})" title="Copy Detailed Version">🔍 Detail</button>
              <button class="btn btn-sm btn-secondary-outline" onclick="loadDailyIntoForm(${r.id})">Edit</button>
              <button class="btn btn-sm btn-danger-outline" onclick="deleteDailyRow(${r.id})">✕</button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

window.copyDailyWa = async (id) => {
  const r = state.dailyReports.find((x) => x.id === id);
  if (!r) return;
  await navigator.clipboard.writeText(r.whatsapp_text);
  showToast(`Copied Manager WhatsApp Report (${r.date_dmy}) ✓`);
};

window.copyDailyDetailed = async (id) => {
  const r = state.dailyReports.find((x) => x.id === id);
  if (!r) return;
  await navigator.clipboard.writeText(r.detailed_text || r.whatsapp_text);
  showToast(`Copied My Detailed Copy (${r.date_dmy}) ✓`);
};

window.loadDailyIntoForm = (id) => {
  const r = state.dailyReports.find((x) => x.id === id);
  if (!r) return;
  $("dDate").value = r.report_date;
  $("dOrders").value = r.orders_count;
  $("dConversations").value = r.conversations_count;
  $("dReservice").value = r.reservice_count;
  $("dRefix").value = r.refix_count;
  $("dRefixOld").checked = Boolean(r.refix_is_old);
  $("dOther").value = r.other_complaints;
  $("dWipes").value = r.wipes_inquiries;
  $("dOffers").value = r.offers_inquiries;
  $("dNumbers").value = r.contact_numbers || "";
  if ($("dComplaintSummary")) $("dComplaintSummary").value = r.complaint_summary || "";
  state.dailyDetails = r.details || { signal_details: [], campaign_breakdown: [] };
  state.dailyCustomFields = mergePinnedIntoCustomFields(r.custom_fields || []);
  renderCustomFieldRows();
  updateLiveWaPreview();
  showToast(`Loaded ${r.date_dmy} into editor.`);
};

window.deleteDailyRow = async (id) => {
  if (!confirm("Delete this daily report row?")) return;
  await fetch(`/api/daily/${id}`, { method: "DELETE" });
  showToast("Deleted daily report");
  await fetchDailyReports();
};

// ---------------------------------------------------------------------------
// Weekly Report Module (Sections 1, 2, 3 + Official PDF & Excel Export)
// ---------------------------------------------------------------------------
function getWeeklyDates() {
  if (!$("wFrom").value || !$("wTo").value) {
    // Default to sample week if sample data exists, else last 7 days
    if (state.hasSamples) {
      $("wFrom").value = "2026-12-07";
      $("wTo").value = "2026-12-14";
    } else {
      const today = new Date();
      const weekAgo = new Date(today);
      weekAgo.setDate(today.getDate() - 7);
      $("wFrom").value = weekAgo.toISOString().slice(0, 10);
      $("wTo").value = today.toISOString().slice(0, 10);
    }
  }
  return { date_from: $("wFrom").value, date_to: $("wTo").value };
}

async function fetchWeeklyReport(preserveCaseSelection = false) {
  const { date_from, date_to } = getWeeklyDates();
  const qs = buildQueryString({ date_from, date_to });
  const res = await fetch(`/api/weekly?${qs}`);
  const data = await res.json();
  state.weeklyData = data;
  if (!preserveCaseSelection) {
    state.weeklySelectedCaseIds = new Set((data.doc_cases || []).map((c) => c.id));
  }
  renderWeeklyReport();
}

function renderWeeklyReport() {
  const w = state.weeklyData;
  if (!w) return;
  const s = w.summary;

  $("wkOrders").textContent = (s.total_orders || 0).toLocaleString();
  $("wkDaysSub").textContent = `${s.days_count || 0} days logged`;
  $("wkConv").textContent = (s.total_conversations || 0).toLocaleString();
  $("wkPeriodSub").textContent = `${w.date_from_dmy} – ${w.date_to_dmy}`;
  $("wkComplaints").textContent = s.total_complaints || 0;
  $("wkComplaintRate").textContent = `Reservice: ${s.reservice_pct}% · Refix: ${s.refix_pct}%`;
  $("wkReservice").textContent = s.total_reservice || 0;
  $("wkReservicePct").textContent = `${s.reservice_pct}% of complaints`;
  $("wkRefix").textContent = s.total_refix || 0;
  $("wkLostSub").textContent = `Lost cases: ${s.lost_count || 0}`;
  $("wkCallsCount").textContent = (w.followups || []).length;

  $("wLostLine").value = w.default_lost_line || "";
  $("wRefixLine").value = w.default_refix_line || "";

  // Case photo picker
  const picker = $("weeklyCasePicker");
  const allCases = w.all_cases || [];
  if (!allCases.length) {
    picker.innerHTML = `<div class="muted-hint">No Damage & Loss cases available yet.</div>`;
  } else {
    picker.innerHTML = allCases
      .map((c) => {
        const checked = state.weeklySelectedCaseIds.has(c.id) ? "checked" : "";
        const img = c.after_image || c.before_image;
        return `
          <label class="wk-case-chip">
            <input type="checkbox" class="wk-case-chk" value="${c.id}" ${checked} />
            ${img ? `<img src="/${escapeHtml(img)}" class="wk-case-thumb" alt="Case" />` : `<div class="wk-case-thumb" style="display:grid;place-items:center;font-size:10px;color:#94a3b8;">No Img</div>`}
            <div>
              <div style="font-weight:700;font-size:13px;">${escapeHtml(c.case_number)} — ${escapeHtml(c.customer_name)}</div>
              <div class="order-num">${escapeHtml(c.item_description || c.issue_label)} · ${escapeHtml(c.complaint_date)}</div>
            </div>
          </label>
        `;
      })
      .join("");
    picker.querySelectorAll(".wk-case-chk").forEach((chk) => {
      chk.addEventListener("change", () => {
        const id = parseInt(chk.value, 10);
        if (chk.checked) state.weeklySelectedCaseIds.add(id);
        else state.weeklySelectedCaseIds.delete(id);
      });
    });
  }

  // Daily breakdown table
  const dBody = $("weeklyDailyBody");
  const dFoot = $("weeklyDailyFoot");
  const rows = w.daily_rows || [];
  if (!rows.length) {
    dBody.innerHTML = `<tr><td colspan="8" class="empty-state">No daily reports logged in this period yet. Use the Daily Report tab to add days.</td></tr>`;
    dFoot.innerHTML = "";
  } else {
    dBody.innerHTML = rows
      .map((r) => {
        const refixDisp = r.refix_count > 0 && r.refix_is_old ? `${r.refix_count} (Old Refix)` : r.refix_count;
        return `
          <tr>
            <td class="mono">${escapeHtml(r.date_dmy)}</td>
            <td>${escapeHtml(r.weekday_ar)}</td>
            <td class="mono">${r.orders_count}</td>
            <td class="mono">${r.conversations_count.toLocaleString()}</td>
            <td class="mono">${r.reservice_count}</td>
            <td>${escapeHtml(String(refixDisp))}</td>
            <td>${r.other_complaints > 0 ? r.other_complaints : "—"}</td>
            <td class="mono" style="font-weight:700;">${r.total_complaints}</td>
          </tr>
        `;
      })
      .join("");
    dFoot.innerHTML = `
      <tr class="weekly-total-row">
        <td>الإجمالي</td>
        <td>${s.days_count} أيام</td>
        <td class="mono">${s.total_orders.toLocaleString()}</td>
        <td class="mono">${s.total_conversations.toLocaleString()}</td>
        <td class="mono">${s.total_reservice}</td>
        <td class="mono">${s.total_refix}</td>
        <td>${s.total_other > 0 ? s.total_other : "—"}</td>
        <td class="mono">${s.total_complaints}</td>
      </tr>
    `;
  }

  // Customer Follow-ups table
  const fBody = $("weeklyFupBody");
  const fups = w.followups || [];
  if (!fups.length) {
    fBody.innerHTML = `<tr><td colspan="5" class="empty-state">No customer follow-up calls logged in this date range.</td></tr>`;
  } else {
    fBody.innerHTML = fups
      .map(
        (f, i) => `
        <tr>
          <td class="mono">${i + 1}</td>
          <td class="mono">${escapeHtml(f.call_date)}</td>
          <td class="mono" style="font-weight:700;">${escapeHtml(f.customer_phone)}</td>
          <td dir="auto">${escapeHtml(f.feedback_text)}</td>
          <td><button class="btn btn-sm btn-danger-outline" onclick="deleteFupRow(${f.id})">✕</button></td>
        </tr>
      `
      )
      .join("");
  }
}

window.deleteFupRow = async (id) => {
  await fetch(`/api/followups/${id}`, { method: "DELETE" });
  showToast("Deleted call entry");
  await fetchWeeklyReport(true);
};

function initDailyWeeklyEvents() {
  const todayIso = new Date().toISOString().slice(0, 10);
  $("dDate").value = todayIso;
  $("fupDate").value = todayIso;

  ["dDate", "dOrders", "dConversations", "dReservice", "dRefix", "dRefixOld", "dOther", "dWipes", "dOffers", "dNumbers", "dComplaintSummary"].forEach((id) => {
    if (!$(id)) return;
    $(id).addEventListener("input", updateLiveWaPreview);
    $(id).addEventListener("change", updateLiveWaPreview);
  });
  updateLiveWaPreview();

  if ($("tabWaManager") && $("tabWaDetailed")) {
    $("tabWaManager").addEventListener("click", () => {
      $("tabWaManager").classList.add("active");
      $("tabWaDetailed").classList.remove("active");
      $("wrapWaManager").classList.remove("hidden");
      $("wrapWaDetailed").classList.add("hidden");
    });
    $("tabWaDetailed").addEventListener("click", () => {
      $("tabWaDetailed").classList.add("active");
      $("tabWaManager").classList.remove("active");
      $("wrapWaDetailed").classList.remove("hidden");
      $("wrapWaManager").classList.add("hidden");
    });
  }

  $("btnDailyExtract").addEventListener("click", async () => {
    const raw = $("dailyRawInput").value.trim();
    if (!raw) return;
    const res = await fetch("/api/daily/parse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ raw_text: raw }),
    });
    const { parsed } = await res.json();
    $("dDate").value = parsed.report_date || todayIso;
    $("dOrders").value = parsed.orders_count ?? 0;
    $("dConversations").value = parsed.conversations_count ?? 0;
    $("dReservice").value = parsed.reservice_count ?? 0;
    $("dRefix").value = parsed.refix_count ?? 0;
    $("dRefixOld").checked = Boolean(parsed.refix_is_old);
    $("dOther").value = parsed.other_complaints ?? 0;
    $("dWipes").value = parsed.wipes_inquiries ?? 0;
    $("dOffers").value = parsed.offers_inquiries ?? 0;
    $("dNumbers").value = parsed.contact_numbers || "";
    state.dailyCustomFields = mergePinnedIntoCustomFields(parsed.custom_fields || []);
    renderCustomFieldRows();
    updateLiveWaPreview();
    showToast("Daily report extracted — review & save ✓");
  });

  $("btnAddCustomField").addEventListener("click", () => {
    addCustomFieldRow({ label: "", value: "", section: "top", pinned: false });
  });

  $("btnDailyReset").addEventListener("click", () => {
    $("dailyRawInput").value = "";
    $("dDate").value = todayIso;
    $("dOrders").value = 0;
    $("dConversations").value = 0;
    $("dReservice").value = 0;
    $("dRefix").value = 0;
    $("dRefixOld").checked = false;
    $("dOther").value = 0;
    $("dWipes").value = 0;
    $("dOffers").value = 0;
    $("dNumbers").value = "";
    if ($("dComplaintSummary")) $("dComplaintSummary").value = "";
    state.dailyDetails = { signal_details: [], campaign_breakdown: [] };
    state.dailyCustomFields = mergePinnedIntoCustomFields([]);
    renderCustomFieldRows();
    updateLiveWaPreview();
  });

  $("btnDailySave").addEventListener("click", async () => {
    const customFieldsToSave = state.dailyCustomFields
      .filter((cf) => String(cf.label || "").trim() && !(cf.pinned && !String(cf.value || "").trim()))
      .map((cf) => ({
        label: String(cf.label || "").trim(),
        value: String(cf.value || "").trim(),
        section: cf.section === "bottom" ? "bottom" : "top",
      }));
    const payload = {
      skip_auto_parse: true,
      report_date: $("dDate").value || todayIso,
      orders_count: parseInt($("dOrders").value || "0", 10) || 0,
      conversations_count: parseInt($("dConversations").value || "0", 10) || 0,
      reservice_count: parseInt($("dReservice").value || "0", 10) || 0,
      refix_count: parseInt($("dRefix").value || "0", 10) || 0,
      refix_is_old: $("dRefixOld").checked ? 1 : 0,
      other_complaints: parseInt($("dOther").value || "0", 10) || 0,
      complaint_summary: ($("dComplaintSummary") ? $("dComplaintSummary").value : "").trim(),
      wipes_inquiries: parseInt($("dWipes").value || "0", 10) || 0,
      offers_inquiries: parseInt($("dOffers").value || "0", 10) || 0,
      contact_numbers: $("dNumbers").value.trim(),
      custom_fields: customFieldsToSave,
      details: state.dailyDetails || { signal_details: [], campaign_breakdown: [] },
    };
    const res = await fetch("/api/daily", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.error || "Failed to save daily report");
      return;
    }
    $("waPreviewBox").textContent = data.report.whatsapp_text;
    if ($("waDetailedPreviewBox")) {
      $("waDetailedPreviewBox").textContent = data.report.detailed_text || buildLiveDetailedDailyReport();
    }
    showToast(`Saved Daily Report (${data.report.date_dmy}) ✓`);
    await fetchDailyReports();
  });

  $("btnCopyWa").addEventListener("click", async () => {
    await navigator.clipboard.writeText($("waPreviewBox").textContent);
    showToast("Copied Manager WhatsApp report to clipboard ✓");
  });

  if ($("btnCopyDetailedWa")) {
    $("btnCopyDetailedWa").addEventListener("click", async () => {
      await navigator.clipboard.writeText($("waDetailedPreviewBox").textContent);
      showToast("Copied My Detailed Copy to clipboard ✓");
    });
  }

  // Weekly buttons
  $("btnWeeklyRefresh").addEventListener("click", () => fetchWeeklyReport(false));
  $("btnGoDailyTab").addEventListener("click", () => $("tabDaily").click());

  $("btnFupBulkAdd").addEventListener("click", async () => {
    const raw = $("fupBulkText").value.trim();
    if (!raw) {
      showToast("Paste customer phones and feedback lines first.");
      return;
    }
    const callDate = $("fupDate").value || $("wTo").value || todayIso;
    const res = await fetch("/api/followups/bulk", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ call_date: callDate, raw_text: raw }),
    });
    const data = await res.json();
    $("fupBulkText").value = "";
    showToast(`Added ${data.added_count} customer calls ✓`);
    await fetchWeeklyReport(true);
  });

  $("btnFupSingleAdd").addEventListener("click", async () => {
    const phone = $("fupSinglePhone").value.trim();
    const feedback = $("fupSingleFeedback").value.trim();
    if (!phone && !feedback) return;
    const callDate = $("fupDate").value || $("wTo").value || todayIso;
    await fetch("/api/followups", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ call_date: callDate, customer_phone: phone, feedback_text: feedback }),
    });
    $("fupSinglePhone").value = "";
    $("fupSingleFeedback").value = "";
    showToast("Customer call added ✓");
    await fetchWeeklyReport(true);
  });

  const buildWeeklyExportQs = () => {
    const { date_from, date_to } = getWeeklyDates();
    return buildQueryString({
      date_from,
      date_to,
      prepared_by: $("wAuthor").value.trim() || "حازم",
      case_ids: Array.from(state.weeklySelectedCaseIds).join(","),
      lost_line: $("wLostLine").value.trim(),
      refix_line: $("wRefixLine").value.trim(),
    });
  };

  $("btnWeeklyPdf").addEventListener("click", () => {
    window.location.href = `/api/weekly/export/pdf?${buildWeeklyExportQs()}`;
    showToast("Downloading 1991 Weekly Report PDF...");
  });

  $("btnOpenSync").addEventListener("click", () => openSyncModal());
  $("btnDailySyncPull").addEventListener("click", () => openSyncModal($("dDate").value));
  $("btnSyncDateToday").addEventListener("click", () => {
    $("syncTargetDate").value = new Date().toISOString().slice(0, 10);
  });
  $("btnSyncDateYesterday").addEventListener("click", () => {
    const d = new Date();
    d.setDate(d.getDate() - 1);
    $("syncTargetDate").value = d.toISOString().slice(0, 10);
  });
  $("btnSyncRunNow").addEventListener("click", runSyncNow);
  $("btnSyncApplyDaily").addEventListener("click", applySyncedToDailyReport);
  if ($("btnWaBridgeRefresh")) {
    $("btnWaBridgeRefresh").addEventListener("click", () => {
      loadWaBridgeStatus();
      showToast("Refreshed WhatsApp Web bridge status");
    });
  }
  if ($("btnWaBridgePair")) {
    $("btnWaBridgePair").addEventListener("click", async () => {
      const phone = ($("waBridgePairPhone").value || "").trim();
      if (!phone) {
        showToast("Enter the CS WhatsApp phone number (e.g. 9733xxxxxxx).");
        return;
      }
      const box = $("waBridgePairResult");
      box.textContent = "Requesting 8-digit pairing code...";
      const res = await fetch("/api/wa-bridge/pair-code", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phone }),
      });
      const d = await res.json();
      if (d.ok && d.code) {
        box.innerHTML = `Pairing Code for <b>${escapeHtml(d.phone)}</b>: <strong class="mono" style="font-size:15px;">${escapeHtml(d.code)}</strong> — enter in WhatsApp → Linked Devices → Link with phone number instead.`;
      } else {
        box.textContent = `⚠️ ${d.error || "Could not get pairing code."}`;
      }
    });
  }
  if ($("btnWaBridgeLogout")) {
    $("btnWaBridgeLogout").addEventListener("click", async () => {
      if (!confirm("Unlink the WhatsApp Web device from this bridge?")) return;
      await fetch("/api/wa-bridge/logout", { method: "POST" });
      showToast("Device unlinked — click Refresh QR in a few seconds.");
      setTimeout(loadWaBridgeStatus, 2500);
    });
  }
  $("btnSyncOpenLogin").addEventListener("click", async () => {
    const res = await fetch("/api/sync/open-login", { method: "POST" });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.error || "Could not open login browser");
      return;
    }
    showToast("Opening login browser window — sign in to both portals & close it when done.");
  });
  $("btnCopySyncPrompt").addEventListener("click", async () => {
    const promptText =
      "ادخل على whatsapp.dilmun-erp.com و deliverymanagement.dilmun-erp.com واسحب أرقام اليوم (conversations, orders, untagged, latest tag, latest campaign) وسجلهم عبر cli.py sync-record وحدث لي التقرير اليومي.";
    await navigator.clipboard.writeText(promptText);
    showToast("Copied Agent Sync Prompt ✓");
  });

  $("btnWeeklyExcel").addEventListener("click", () => {
    window.location.href = `/api/weekly/export/excel?${buildWeeklyExportQs()}`;
    showToast("Downloading 1991 Weekly Report Excel...");
  });

  $("btnAutoExtractDay").addEventListener("click", async () => {
    const btn = $("btnAutoExtractDay");
    const target_date = $("dDate").value || new Date().toISOString().slice(0, 10);
    const campaign_tag = $("dCampaignTag").value.trim();
    btn.disabled = true;
    btn.textContent = "Extracting...";
    showToast(`Auto-extracting ${target_date} from WhatsApp & DMS (read-only)...`, 5000);
    try {
      const res = await fetch("/api/daily/auto-extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target_date, campaign_tag }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        showToast(data.error || "Session expired — click Synchronize → Login Browser.", 6000);
        return;
      }
      const r = data.report;
      const sig = data.signals || {};
      $("dDate").value = r.report_date;
      $("dOrders").value = r.orders_count;
      $("dConversations").value = r.conversations_count;
      $("dReservice").value = r.reservice_count;
      $("dRefix").value = r.refix_count;
      $("dOther").value = r.other_complaints;
      $("dWipes").value = r.wipes_inquiries;
      $("dOffers").value = r.offers_inquiries;
      $("dNumbers").value = r.contact_numbers || "";
      if ($("dComplaintSummary")) $("dComplaintSummary").value = r.complaint_summary || "";
      state.dailyDetails = r.details || {
        signal_details: sig.signal_details || [],
        campaign_breakdown: (sig.match && sig.match.campaign_breakdown) || [],
      };
      updateLiveWaPreview();
      await fetchDailyReports();
      const extra = (sig.notes || []).length ? ` (${sig.notes.join(", ")})` : "";
      showToast(`Auto-extracted & saved ${r.date_dmy} ✓${extra}`, 6000);
    } catch (err) {
      showToast("Auto-extract failed — check dashboard connection.");
    } finally {
      btn.disabled = false;
      btn.textContent = "⚡ Auto-Extract Day";
    }
  });

  $("btnRunOffersMatch").addEventListener("click", async () => {
    const campaign_text = $("matchCampaignPhones").value.trim();
    const orders_text = $("matchOrderPhones").value.trim();
    if (!campaign_text || !orders_text) {
      showToast("Paste both Campaign numbers and Order numbers first.");
      return;
    }
    const res = await fetch("/api/daily/match-offers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ campaign_text, orders_text }),
    });
    const data = await res.json();
    const box = $("offersMatchResult");
    box.classList.remove("hidden");
    box.textContent =
      `Matched Offers: ${data.offers_count} / ${data.campaign_total} campaign recipients (${data.conversion_rate_pct}%)` +
      (data.numbers_text ? `  |  Numbers: ${data.numbers_text}` : "  |  No matching numbers found");
    $("dOffers").value = data.offers_count || 0;
    $("dNumbers").value = data.numbers_text || "";
    updateLiveWaPreview();
    showToast(`Matched ${data.offers_count} offer order(s) and updated preview ✓`);
  });
}

// ---------------------------------------------------------------------------
// Sync Center (Local Hub + Inbox + Dilmun ERP Snapshot + Connectors Status)
// ---------------------------------------------------------------------------
function renderSyncModal(data) {
  state.syncStatus = data;
  const s = data.snapshot || {};
  const c = data.connectors || {};
  const k = data.damage_kpis || {};

  const waBadge = $("syncWaBadge");
  const hasWaData = s.whatsapp_conversations_1d !== null && s.whatsapp_conversations_1d !== undefined;
  if (s.whatsapp_connected) {
    waBadge.textContent = "Live ✓";
    waBadge.className = "sync-badge sync-ok";
  } else if (hasWaData) {
    waBadge.textContent = "Re-login Needed";
    waBadge.className = "sync-badge sync-wait";
  } else {
    waBadge.textContent = "Not Synced";
    waBadge.className = "sync-badge sync-wait";
  }
  if (hasWaData) {
    $("syncWaStats").innerHTML = [
      `Conversations (1d): <b>${s.whatsapp_conversations_1d}</b>`,
      `Conversations (7d): <b>${s.whatsapp_conversations_7d ?? "—"}</b>`,
      `Untagged: <b>${s.whatsapp_untagged_count ?? "—"}</b> · Next Tag: <b>${s.next_tag || "—"}</b>`,
      `Latest Campaign: <b>${s.latest_campaign || "—"}</b> → Next: <b>${s.next_campaign || "—"}</b>`,
    ].join("<br>");
  } else {
    $("syncWaStats").textContent = "No WhatsApp snapshot recorded yet.";
  }

  const dmsBadge = $("syncDmsBadge");
  const hasDmsData = s.dms_orders_1d !== null && s.dms_orders_1d !== undefined;
  if (s.dms_connected && hasDmsData) {
    dmsBadge.textContent = "Live ✓";
    dmsBadge.className = "sync-badge sync-ok";
    $("syncDmsStats").innerHTML = `Orders Today: <b>${s.dms_orders_1d}</b>`;
  } else if (hasDmsData) {
    dmsBadge.textContent = "Re-login Needed";
    dmsBadge.className = "sync-badge sync-wait";
    $("syncDmsStats").innerHTML = `Last saved Orders: <b>${s.dms_orders_1d}</b><br><small style="color:#b45309;">Session expired — click Login Browser</small>`;
  } else {
    dmsBadge.textContent = "Login Needed";
    dmsBadge.className = "sync-badge sync-wait";
    $("syncDmsStats").textContent = "Sign in to deliverymanagement.dilmun-erp.com to pull daily orders.";
  }

  $("syncLocalMeta").textContent = `Last local sync: ${s.last_local_sync_at || "Never"}`;
  $("syncLocalStats").innerHTML = [
    `Pending Inbox Files: <b>${data.inbox_pending_count ?? 0}</b>`,
    `Open Damage/Loss: <b>${k.open_total ?? 0}</b> (Overdue: <b>${k.sla_overdue_open ?? 0}</b>)`,
    `Today Daily Report: <b>${data.today_daily_report ? "Saved ✓" : "Not logged yet"}</b>`,
  ].join("<br>");

  $("syncConnStats").innerHTML = [
    `Playwright Auto-Browser: <b>${c.playwright_installed ? "Installed ✓" : "Not Installed"}</b>`,
    `Saved ERP Login Session: <b>${c.playwright_profile_ready ? "Ready ✓" : "Click Login Browser"}</b>`,
    `Telegram Approval Bot: <b>${c.telegram_configured ? "Paired ✓" : "Send /start to @laundry1991_bot"}</b>`,
  ].join("<br>");

  const erpTs = s.last_erp_sync_at ? `Last Dilmun ERP pull: ${s.last_erp_sync_at}` : "Last Dilmun ERP pull: None yet";
  const srcNote = s.notes ? ` · ${s.notes}` : "";
  $("syncTimestamps").textContent = `${erpTs}${srcNote}`;
}

async function loadWaBridgeStatus() {
  const badge = $("waBridgeBadge");
  const stats = $("waBridgeStats");
  const qrWrap = $("waBridgeQrWrap");
  const qrImg = $("waBridgeQrImg");
  if (!badge || !stats) return;
  try {
    const res = await fetch("/api/wa-bridge/status");
    const d = await res.json();
    if (d.connected) {
      badge.textContent = "Connected ✓";
      badge.className = "sync-badge sync-ok";
      stats.innerHTML = [
        `Linked: <b>${escapeHtml(d.me?.phone || "—")}</b>`,
        `Groups: <b>${d.groups_count ?? 0}</b> · Cached Msgs: <b>${d.messages_count ?? 0}</b>`,
      ].join(" · ");
      if (qrWrap) qrWrap.classList.add("hidden");
    } else if (d.qr_available) {
      badge.textContent = "Scan QR";
      badge.className = "sync-badge sync-info";
      stats.textContent = "Ready to link! Scan QR below or request an 8-digit Pairing Code.";
      if (qrImg) qrImg.src = `/api/wa-bridge/qr.png?t=${Date.now()}`;
      if (qrWrap) qrWrap.classList.remove("hidden");
    } else if (d.status === "offline") {
      badge.textContent = "Offline";
      badge.className = "sync-badge sync-wait";
      stats.textContent = "Bridge runs on Cloud (Render 24/7). Deploy once to link your CS WhatsApp.";
      if (qrWrap) qrWrap.classList.add("hidden");
    } else {
      badge.textContent = d.status || "Connecting...";
      badge.className = "sync-badge sync-wait";
      stats.textContent = `Bridge status: ${d.status || "starting"} — click Refresh in a few seconds.`;
      if (qrWrap) qrWrap.classList.add("hidden");
    }
  } catch {
    badge.textContent = "Offline";
    badge.className = "sync-badge sync-wait";
    stats.textContent = "Could not reach WhatsApp Web bridge.";
    if (qrWrap) qrWrap.classList.add("hidden");
  }
}

async function openSyncModal(preferredDate = "") {
  $("syncModal").classList.remove("hidden");
  $("syncTargetDate").value = preferredDate || $("dDate").value || new Date().toISOString().slice(0, 10);
  const res = await fetch("/api/sync/status");
  if (!res.ok) {
    showToast("Failed to load sync status");
    return;
  }
  const data = await res.json();
  renderSyncModal(data);
  loadWaBridgeStatus();
}

async function runSyncNow() {
  const btn = $("btnSyncRunNow");
  const targetDate = $("syncTargetDate").value || new Date().toISOString().slice(0, 10);
  btn.disabled = true;
  btn.textContent = "Syncing...";
  try {
    const res = await fetch("/api/sync/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_date: targetDate }),
    });
    const data = await res.json();
    renderSyncModal(data);
    await fetchCases();
    await fetchDailyReports();
    if (!$("moduleWeekly").classList.contains("hidden")) await fetchWeeklyReport(true);
    const syncedRow = data.synced_daily_report || data.today_daily_report;
    if (syncedRow) {
      $("dDate").value = syncedRow.report_date;
      $("dOrders").value = syncedRow.orders_count;
      $("dConversations").value = syncedRow.conversations_count;
      updateLiveWaPreview();
    }
    const imp = data.imported_inbox_count || 0;
    const note = data.erp_pull_note ? ` · ${data.erp_pull_note}` : "";
    const dailyTag = data.daily_auto_updated ? ` · Daily Report (${targetDate}) updated ✓` : "";
    showToast(imp > 0 ? `Synced! Imported ${imp} case(s)${dailyTag}${note}` : `Synced!${dailyTag}${note}`, 5000);
  } catch (err) {
    showToast("Sync failed");
  } finally {
    btn.disabled = false;
    btn.textContent = "🔄 Sync Now";
  }
}

function applySyncedToDailyReport() {
  const snap = state.syncStatus?.snapshot || {};
  $("syncModal").classList.add("hidden");
  $("tabDaily").click();
  const todayIso = new Date().toISOString().slice(0, 10);
  if (snap.snapshot_date) $("dDate").value = snap.snapshot_date;
  else $("dDate").value = todayIso;
  if (snap.whatsapp_conversations_1d !== null && snap.whatsapp_conversations_1d !== undefined) {
    $("dConversations").value = snap.whatsapp_conversations_1d;
  }
  if (snap.dms_orders_1d !== null && snap.dms_orders_1d !== undefined) {
    $("dOrders").value = snap.dms_orders_1d;
  }
  updateLiveWaPreview();
  showToast("Loaded synced counters into Daily Report ✓");
}

// ---------------------------------------------------------------------------
// Moda Mall (Love My Bag) Workshop Tracker
// ---------------------------------------------------------------------------
function resetModaMallForm() {
  if (!$("mmEditId")) return;
  $("mmEditId").value = "";
  $("mmCustomerName").value = "";
  $("mmCustomerPhone").value = "";
  $("mmOrderNo").value = "";
  $("mmCaseNo").value = "";
  $("mmItemDesc").value = "";
  $("mmIssue").value = "";
  $("mmArrivedDate").value = new Date().toISOString().slice(0, 10);
  $("mmQuoteBhd").value = "";
  $("mmApproval").value = "pending_quote";
  $("mmStatus").value = "at_workshop";
  $("mmExitedDate").value = "";
  $("mmNotes").value = "";
  $("btnMmSave").textContent = "Save Item";
}

function _mmApprovalTagClass(st) {
  if (st === "approved") return "tag-clothes";
  if (st === "rejected") return "tag-angry";
  if (st === "pending_approval") return "tag-call";
  return "tag-damage";
}

function _mmStatusTagClass(st) {
  if (st === "exited") return "tag-clothes";
  if (st === "cancelled") return "tag-angry";
  if (st === "ready_pickup") return "tag-call";
  return "tag-damage";
}

async function fetchWorkshopRepairs() {
  const qs = buildQueryString({
    search: ($("mmSearch") ? $("mmSearch").value : "").trim(),
    status: $("mmFilterStatus") ? $("mmFilterStatus").value : "all",
    approval_status: $("mmFilterApproval") ? $("mmFilterApproval").value : "all",
  });
  const res = await fetch(`/api/workshop?${qs}`);
  if (!res.ok) {
    showToast("Failed to load Moda Mall repairs");
    return;
  }
  const data = await res.json();
  renderWorkshopRepairs(data);
}

function renderWorkshopRepairs(data) {
  const items = data.items || [];
  const k = data.kpis || {};
  state.workshopItems = items;

  $("mmKpiActive").textContent = k.at_workshop_count ?? 0;
  $("mmKpiPending").textContent = k.awaiting_quote_or_approval ?? 0;
  $("mmKpiApproved").textContent = k.approved_count ?? 0;
  $("mmKpiExited").textContent = k.exited_count ?? 0;
  $("mmKpiTotalBhd").textContent = k.approved_total_formatted || "0.000 BHD";

  const tbody = $("mmTableBody");
  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-state">No Moda Mall workshop items match the current filter.</td></tr>`;
    return;
  }

  tbody.innerHTML = items
    .map((it) => {
      const refs = [it.order_number, it.case_number].filter(Boolean).join(" · ");
      const waHref = buildWaLink(it.customer_phone);
      const phoneHtml = it.customer_phone
        ? waHref
          ? `<a href="${waHref}" target="_blank" class="wa-link mono">${escapeHtml(it.customer_phone)}</a>`
          : `<span class="mono">${escapeHtml(it.customer_phone)}</span>`
        : `<span class="muted-inline">—</span>`;
      const daysLbl = `${it.days_at_workshop ?? 0}d`;
      const quoteText = it.quote_bhd_formatted || "—";
      const exitLine = it.exited_date ? `<div class="mono" style="font-size:12px;">${escapeHtml(it.exited_date)}</div>` : "";
      const notesLine = it.notes ? `<div class="muted-inline" dir="auto" style="font-size:11px; margin-top:2px;">${escapeHtml(it.notes)}</div>` : "";
      return `
        <tr>
          <td class="mono">
            <strong>${escapeHtml(it.repair_code)}</strong>
            ${refs ? `<div class="muted-inline" style="font-size:11px;">${escapeHtml(refs)}</div>` : ""}
          </td>
          <td>
            <div dir="auto" style="font-weight:600;">${escapeHtml(it.customer_name)}</div>
            ${phoneHtml}
          </td>
          <td dir="auto">
            <div>${escapeHtml(it.item_description || "—")}</div>
            ${it.issue_summary ? `<div class="muted-inline" style="font-size:12px;">${escapeHtml(it.issue_summary)}</div>` : ""}
            ${notesLine}
          </td>
          <td class="mono">
            <div>${escapeHtml(it.arrived_date)}</div>
            <div class="muted-inline" style="font-size:11px;">${daysLbl} at workshop</div>
          </td>
          <td class="mono" style="font-weight:700;">${escapeHtml(quoteText)}</td>
          <td><span class="mini-tag ${_mmApprovalTagClass(it.approval_status)}">${escapeHtml(it.approval_label || it.approval_status)}</span></td>
          <td>
            <span class="mini-tag ${_mmStatusTagClass(it.status)}">${escapeHtml(it.status_label || it.status)}</span>
            ${exitLine}
          </td>
          <td>
            <div style="display:flex; flex-wrap:wrap; gap:4px;">
              ${it.approval_status !== "approved" ? `<button class="btn btn-sm btn-secondary-outline" title="Approve quote" onclick="quickModaMallAction('${escapeHtml(it.repair_code)}', {approval_status: 'approved'})">✅ Approve</button>` : ""}
              ${it.approval_status !== "rejected" && it.is_active ? `<button class="btn btn-sm btn-danger-outline" title="Reject quote" onclick="quickModaMallAction('${escapeHtml(it.repair_code)}', {approval_status: 'rejected'})">❌ Reject</button>` : ""}
              ${it.status !== "exited" ? `<button class="btn btn-sm btn-secondary-outline" title="Mark exited from Moda Mall" onclick="quickModaMallAction('${escapeHtml(it.repair_code)}', {status: 'exited'})">📦 Exited</button>` : ""}
              <button class="btn btn-sm btn-secondary-outline" onclick="editModaMallRow('${escapeHtml(it.repair_code)}')">Edit</button>
              <button class="btn btn-sm btn-danger-outline" onclick="deleteModaMallRow('${escapeHtml(it.repair_code)}')">✕</button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

window.editModaMallRow = (code) => {
  const it = state.workshopItems.find((x) => x.repair_code === code);
  if (!it) return;
  $("mmEditId").value = it.repair_code;
  $("mmCustomerName").value = it.customer_name || "";
  $("mmCustomerPhone").value = it.customer_phone || "";
  $("mmOrderNo").value = it.order_number || "";
  $("mmCaseNo").value = it.case_number || "";
  $("mmItemDesc").value = it.item_description || "";
  $("mmIssue").value = it.issue_summary || "";
  $("mmArrivedDate").value = it.arrived_date || new Date().toISOString().slice(0, 10);
  $("mmQuoteBhd").value = it.quote_bhd !== null && it.quote_bhd !== undefined ? it.quote_bhd : "";
  $("mmApproval").value = it.approval_status || "pending_quote";
  $("mmStatus").value = it.status || "at_workshop";
  $("mmExitedDate").value = it.exited_date || "";
  $("mmNotes").value = it.notes || "";
  $("btnMmSave").textContent = `Update ${it.repair_code}`;
  $("mmCustomerName").focus();
};

window.quickModaMallAction = async (code, patch) => {
  const res = await fetch(`/api/workshop/${encodeURIComponent(code)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.error || "Update failed");
    return;
  }
  showToast(`Updated ${code} ✓`);
  await fetchWorkshopRepairs();
};

window.deleteModaMallRow = async (code) => {
  if (!confirm(`Delete Moda Mall item ${code}?`)) return;
  const res = await fetch(`/api/workshop/${encodeURIComponent(code)}`, { method: "DELETE" });
  if (!res.ok) {
    showToast("Delete failed");
    return;
  }
  showToast(`Deleted ${code}`);
  await fetchWorkshopRepairs();
};

async function saveWorkshopRepair() {
  const editCode = $("mmEditId").value.trim();
  const customer_name = $("mmCustomerName").value.trim();
  if (!customer_name) {
    showToast("Customer name is required.");
    return;
  }
  const quoteRaw = $("mmQuoteBhd").value.trim();
  const payload = {
    customer_name,
    customer_phone: $("mmCustomerPhone").value.trim(),
    order_number: $("mmOrderNo").value.trim(),
    case_number: $("mmCaseNo").value.trim(),
    item_description: $("mmItemDesc").value.trim(),
    issue_summary: $("mmIssue").value.trim(),
    arrived_date: $("mmArrivedDate").value || new Date().toISOString().slice(0, 10),
    quote_bhd: quoteRaw === "" ? null : parseFloat(quoteRaw),
    approval_status: $("mmApproval").value,
    status: $("mmStatus").value,
    exited_date: $("mmExitedDate").value.trim(),
    notes: $("mmNotes").value.trim(),
  };

  const url = editCode ? `/api/workshop/${encodeURIComponent(editCode)}` : "/api/workshop";
  const method = editCode ? "PATCH" : "POST";
  const res = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.error || "Failed to save Moda Mall item");
    return;
  }
  showToast(`${editCode ? "Updated" : "Added"} ${data.item.repair_code} ✓`);
  resetModaMallForm();
  await fetchWorkshopRepairs();
}

function initModaMallEvents() {
  if (!$("btnMmSave")) return;
  resetModaMallForm();
  $("btnMmSave").addEventListener("click", saveWorkshopRepair);
  $("btnMmReset").addEventListener("click", resetModaMallForm);
  $("mmSearch").addEventListener("input", fetchWorkshopRepairs);
  $("mmFilterStatus").addEventListener("change", fetchWorkshopRepairs);
  $("mmFilterApproval").addEventListener("change", fetchWorkshopRepairs);
}

document.addEventListener("DOMContentLoaded", () => {
  initEvents();
  fetchCases();
});
