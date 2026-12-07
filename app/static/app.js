/* =====================================================================
   DocuForge — 3-Step Wizard Front-End (UX v3)
   ZERO browser file uploads: all files/folders are chosen via backend
   native Windows dialogs (/pick/{slot} & /pick-folder).
   ===================================================================== */
"use strict";

const SLOTS = ["source_data", "exemplar", "target_draft", "reference"];

const state = {
  jobId: null,
  currentStep: 1,
  settings: {},
  presets: [],
  presetEnabled: false,
  selectedPreset: "",
  slots: { source_data: [], exemplar: [], target_draft: [], reference: [] },
  routing: null,
  userTouchedFormat: false,
  selectedFormat: "docx",
  detailLevel: "balanced",
  includeFigures: true,
  userTouchedFilename: false,
  model: "",
  apiModels: null,
  modelsLoading: false,
  initLoaded: false,
  pollTimer: null,
  pollInFlight: false,
  elapsedTimer: null,
  jobStartedAt: 0,
  stage: 0,
  lastStatus: null,
  lastModeLabel: null,
  hasResult: false,
  picking: false,
};

const $ = (id) => document.getElementById(id);

/* ----------------------------- Toasts ----------------------------- */
const TOAST_ICONS = { success: "✓", error: "!", warn: "!", info: "i" };
function showToast(msg, type = "info", ms = 3200) {
  const stack = $("toastStack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.innerHTML = `<span class="toast-ico">${TOAST_ICONS[type] || "i"}</span><span class="toast-msg"></span><button type="button" class="toast-x" title="닫기">×</button>`;
  el.querySelector(".toast-msg").textContent = msg;
  const dismiss = () => {
    if (el.classList.contains("out")) return;
    el.classList.add("out");
    setTimeout(() => el.remove(), 240);
  };
  el.querySelector(".toast-x").addEventListener("click", dismiss);
  stack.appendChild(el);
  while (stack.children.length > 4) stack.firstElementChild.remove();
  setTimeout(dismiss, type === "error" ? Math.max(ms, 5000) : ms);
}

/* ----------------------------- API ----------------------------- */
async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  if (!res.ok) {
    let errMsg = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data && data.detail) {
        errMsg = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
      }
    } catch (_) {}
    throw new Error(errMsg);
  }
  return res.json();
}

function postJson(url, body = {}) {
  return api(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/* ----------------------------- Connected API & Models ----------------------------- */
function hasConnectedApi() {
  return Boolean(state.settings && state.settings.has_api_key);
}

function apiProviderLabel() {
  if (state.apiModels && state.apiModels.provider_label) return state.apiModels.provider_label;
  const s = state.settings || {};
  return s.api_provider_label || "API 키";
}

function detectKeyLabelPreview(rawKey, customOn, customUrl) {
  const url = String(customUrl || "").trim();
  if (customOn && url) return "사내 / 커스텀 API";
  const k = String(rawKey || "").trim();
  if (!k) return "";
  if (k.startsWith("••••")) return (state.settings && state.settings.api_provider_label) || "API 키 등록됨";
  if (k.startsWith("AIza") || k.startsWith("AQ.")) return "Google Gemini API";
  if (k.startsWith("sk-ant-")) return "Anthropic Claude API";
  if (k.startsWith("sk-or-")) return "OpenRouter API";
  if (k.startsWith("gsk_")) return "Groq API";
  if (k.startsWith("xai-")) return "xAI (Grok) API";
  if (k.startsWith("pplx-")) return "Perplexity API";
  if (k.startsWith("sk-")) return "OpenAI API";
  return "OpenAI 호환 API";
}

function updateApiDetectBadge() {
  const badge = $("apiDetectedBadge");
  if (!badge) return;
  const rawKey = $("setApiKey").value;
  const customOn = $("toggleCustomServer").checked;
  const customUrl = $("setCustomBaseUrl").value;
  const lbl = detectKeyLabelPreview(rawKey, customOn, customUrl);
  if (lbl) {
    badge.hidden = false;
    badge.textContent = `${lbl} 인식됨`;
    badge.classList.add("is-ready");
  } else {
    badge.hidden = true;
    badge.textContent = "";
    badge.classList.remove("is-ready");
  }
}

function renderApiModelSection() {
  const modelRow = $("modelSelectRow");
  const modelHint = $("modelHint");
  const notice = $("noEngineNotice");
  const dot = $("engineDot");
  const lbl = $("engineStatusLabel");
  const btnSet = $("btnSettings");

  if (!hasConnectedApi()) {
    modelRow.style.display = "none";
    notice.hidden = false;
    $("noEngineNoticeText").textContent =
      "등록된 API 키가 없습니다. 설정에서 API 키를 등록해 주세요.";

    dot.className = "status-dot dot-amber";
    lbl.textContent = "API 키 미등록";
    lbl.classList.remove("is-ready");
    lbl.classList.add("is-warn");
    if (btnSet) btnSet.title = "API 키 설정 (등록 필요)";
    return;
  }

  notice.hidden = true;
  modelRow.style.display = "flex";

  const label = apiProviderLabel();
  dot.className = "status-dot dot-green";
  lbl.textContent = `${label} 연결됨`;
  lbl.classList.add("is-ready");
  lbl.classList.remove("is-warn");
  if (btnSet) btnSet.title = `API 키 설정 (${lbl.textContent})`;

  renderModelDropdown();
}

async function fetchApiModels(forceRefresh = false) {
  if (!hasConnectedApi()) {
    state.apiModels = null;
    renderApiModelSection();
    return null;
  }
  state.modelsLoading = true;
  renderModelDropdown();
  try {
    const q = forceRefresh ? "&refresh=1" : "";
    const data = await api(`/api/models?provider=api${q}`);
    state.apiModels = data;
    return data;
  } catch (e) {
    state.apiModels = {
      provider: "api",
      ready: false,
      models: [],
      message: `모델 목록 조회 오류: ${e.message}`,
    };
    return state.apiModels;
  } finally {
    state.modelsLoading = false;
    renderApiModelSection();
  }
}

function renderModelDropdown() {
  const sel = $("modelSelect");
  const hint = $("modelHint");
  const refreshBtn = $("btnRefreshModels");
  const cached = state.apiModels;

  if (refreshBtn) refreshBtn.disabled = state.modelsLoading;

  if (!cached && state.modelsLoading) {
    sel.innerHTML = `<option value="">사용 가능한 모델 목록 불러오는 중...</option>`;
    sel.disabled = true;
    hint.textContent = `${apiProviderLabel()}에서 사용 가능한 모델 목록을 조회하고 있습니다...`;
    return;
  }

  const models = (cached && Array.isArray(cached.models)) ? cached.models : [];
  sel.innerHTML = "";

  if (models.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = (cached && cached.message) || "사용 가능한 모델을 찾을 수 없습니다";
    sel.appendChild(opt);
    sel.disabled = true;
    state.model = "";
    hint.textContent = (cached && cached.message) || "오른쪽 [새로고침]을 누르거나 설정에서 API 키를 확인해 주세요.";
    return;
  }

  sel.disabled = false;
  for (const m of models) {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.name && m.name !== m.id ? `${m.name} (${m.id})` : m.id;
    sel.appendChild(opt);
  }

  const lastModels = (state.settings && state.settings.last_models) || {};
  const savedApiModel = lastModels.api || "";
  const preferredId = state.model && models.some((m) => m.id === state.model)
    ? state.model
    : (savedApiModel && models.some((m) => m.id === savedApiModel) ? savedApiModel : models[0].id);

  sel.value = preferredId;
  state.model = sel.value;

  const countText = `${apiProviderLabel()} 사용 가능 모델 ${models.length}개`;
  hint.textContent = cached && cached.message ? `${countText} · ${cached.message}` : countText;
}

/* ----------------------------- Wizard Navigation ----------------------------- */
function goToStep(stepNum, animate = true) {
  const target = Number(stepNum);
  if (![1, 2, 3].includes(target)) return;
  const prev = state.currentStep;
  const goingBack = target < prev;
  const changed = target !== prev;
  state.currentStep = target;

  [1, 2, 3].forEach((n) => {
    const view = $(`stepView${n}`);
    if (!view) return;
    if (n === target) {
      view.hidden = false;
      view.classList.remove("is-active", "animate-in", "dir-back");
      if (animate && changed) {
        void view.offsetWidth;
        if (goingBack) view.classList.add("dir-back");
        view.classList.add("animate-in");
      }
      view.classList.add("is-active");
    } else {
      view.hidden = true;
      view.classList.remove("is-active", "animate-in", "dir-back");
    }
  });

  updateStepper();
  if (changed) window.scrollTo({ top: 0, behavior: "smooth" });
}

function updateStepper() {
  const cur = state.currentStep;
  const totalFiles = getTotalFileCount();

  document.querySelectorAll("[data-step-indicator]").forEach((li) => {
    const n = Number(li.dataset.stepIndicator);
    const btn = li.querySelector("[data-step-btn]");
    const isActive = n === cur;
    const isDone = n < cur || (n === 1 && totalFiles > 0 && cur > 1) || (n === 3 && state.hasResult && cur !== 3);
    li.classList.toggle("is-active", isActive);
    li.classList.toggle("is-done", !isActive && isDone);
    if (btn) {
      if (isActive) btn.setAttribute("aria-current", "step");
      else btn.removeAttribute("aria-current");
    }
  });

  const line1 = document.querySelector('[data-step-line="1"]');
  const line2 = document.querySelector('[data-step-line="2"]');
  if (line1) line1.classList.toggle("is-done", cur >= 2);
  if (line2) line2.classList.toggle("is-done", cur >= 3 || state.hasResult);
}

/* ----------------------------- Init ----------------------------- */
async function initApp() {
  bindEvents();
  try {
    const initData = await api("/api/init");
    state.settings = initData.settings || {};
    state.presets = Array.isArray(initData.presets) ? initData.presets : [];
    state.selectedPreset = state.presets[0] || "";
    state.initLoaded = true;
    applySettingsToInputs(true);
    renderApiModelSection();
    renderPresetBar();
    await startNewSession(true);
    fetchApiModels(false);
  } catch (e) {
    showToast(`초기화 오류: ${e.message}`, "error");
  }
}

function applySettingsToInputs(initial = false) {
  // Keep author, output directory, and filename empty by default unless explicitly entered/selected
  if (initial) {
    $("authorInput").value = "";
    $("outputDirInput").value = "";
    $("outputFilenameInput").value = "";
  }
}

/* ----------------------------- Step 1 Preset Controls ----------------------------- */
function hasExemplarOrTarget() {
  return (state.slots.exemplar || []).length > 0 || (state.slots.target_draft || []).length > 0;
}

function renderPresetBar() {
  const toggle = $("presetToggle");
  const sel = $("presetSelect");
  const bar = $("presetBar");
  const hint = $("presetToggleHint");
  if (!toggle || !sel || !bar) return;

  const files = state.presets || [];
  if (state.selectedPreset && !files.includes(state.selectedPreset)) {
    state.selectedPreset = files[0] || "";
  } else if (!state.selectedPreset && files.length > 0) {
    state.selectedPreset = files[0];
  }

  toggle.checked = Boolean(state.presetEnabled);

  sel.innerHTML = "";
  if (files.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "프리셋 없음 (presets 폴더에 .docx 추가)";
    sel.appendChild(opt);
    sel.disabled = true;
  } else {
    files.forEach((fname) => {
      const opt = document.createElement("option");
      opt.value = fname;
      opt.textContent = fname;
      sel.appendChild(opt);
    });
    sel.value = state.selectedPreset || files[0];
    sel.disabled = !state.presetEnabled;
  }

  const missing = !hasExemplarOrTarget() && (!state.presetEnabled || files.length === 0);
  bar.classList.toggle("is-active", Boolean(state.presetEnabled && files.length > 0));
  bar.classList.toggle("is-missing", missing);

  if (hint) {
    if (files.length === 0 && !hasExemplarOrTarget()) {
      hint.textContent = "presets 폴더에 .docx 파일이 없습니다. 양식을 추가하고 새로고침(↻)해 주세요.";
    } else if (state.presetEnabled) {
      hint.textContent = hasExemplarOrTarget()
        ? "선택한 프리셋 양식을 우선 적용합니다. (원본·선례 서식을 쓰려면 토글을 끄세요)"
        : "모범 선례(②)·개정 원본(③)이 비어 있어 프리셋이 자동 활성화되었습니다.";
    } else {
      hint.textContent = hasExemplarOrTarget()
        ? "모범 선례(②)·개정 원본(③) 서식을 사용 중입니다. (프리셋을 쓰려면 토글을 켜세요)"
        : "프리셋이 꺼져 있습니다. 선례·원본이 없으면 프리셋을 켜야 다음 단계로 이동할 수 있습니다.";
    }
  }
}

async function syncPresetToBackend() {
  if (!state.jobId) return;
  try {
    const data = await postJson(`/api/session/${state.jobId}/analyze`, {
      instructions: $("instructionsInput").value,
      preset_enabled: Boolean(state.presetEnabled),
      preset_filename: state.presetEnabled ? (state.selectedPreset || "") : "",
    });
    if (data && data.routing) {
      state.routing = data.routing;
      renderRoutingBanner();
    }
  } catch (e) {
    showToast(`프리셋 상태 반영 오류: ${e.message}`, "error");
  }
}

function syncPresetAutoState() {
  state.presetEnabled = !hasExemplarOrTarget();
  renderPresetBar();
  syncPresetToBackend();
}

async function refreshPresetFiles(showNotice = true) {
  try {
    const data = await api("/api/presets");
    state.presets = Array.isArray(data.presets) ? data.presets : [];
    if (!state.presets.includes(state.selectedPreset)) {
      state.selectedPreset = state.presets[0] || "";
    }
    renderPresetBar();
    await syncPresetToBackend();
    if (showNotice) {
      showToast(
        state.presets.length > 0
          ? `프리셋 ${state.presets.length}개를 불러왔습니다.`
          : "presets 폴더에 .docx 파일이 없습니다.",
        state.presets.length > 0 ? "info" : "warn",
        2400
      );
    }
  } catch (e) {
    showToast(`프리셋 목록 불러오기 오류: ${e.message}`, "error");
  }
}

function canProceedToStep2() {
  if (hasExemplarOrTarget()) return true;
  const hasValidPreset = Boolean(
    state.presetEnabled && state.selectedPreset && (state.presets || []).includes(state.selectedPreset)
  );
  if (hasValidPreset) return true;

  const msg = (state.presets || []).length === 0
    ? "프리셋 설정이 필요합니다.\n모범 선례(②)·개정 원본(③)을 첨부하거나, presets 폴더에 양식(.docx)을 넣은 뒤 새로고침해 주세요."
    : "프리셋 설정이 필요합니다.\n모범 선례(②)·개정 원본(③)이 없을 때는 프리셋 토글을 켜고 양식을 선택해 주세요.";
  openGuardModal(msg, {
    title: "프리셋 설정이 필요합니다",
    showSettingsBtn: false,
    closeLabel: "확인",
  });
  return false;
}

/* ----------------------------- Session ----------------------------- */
function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  state.pollInFlight = false;
}

async function startNewSession(silent = false) {
  stopPolling();
  stopElapsed();
  try {
    const sess = await api("/api/session/new", { method: "POST" });
    $("prevEffDate").value = "";
    state.userTouchedFilename = false;
    $("outputFilenameInput").value = "";
    selectDetailLevel("balanced");
    state.includeFigures = true;
    const figChk = $("toggleIncludeFigures");
    if (figChk) figChk.checked = true;
    applySessionData(sess, true);
    syncIncludeFiguresToggle();
    setGenerateRunning(false);
    goToStep(1);
    if (silent !== true) showToast("임시 작업 공간을 비우고 새 작업을 시작했습니다.", "success", 2200);
  } catch (e) {
    showToast(`새 작업 생성 오류: ${e.message}`, "error");
  }
}

function resetOutputStage() {
  $("emptyState").style.display = "block";
  $("logBoxWrap").style.display = "none";
  $("resultSection").style.display = "none";
  $("logConsole").textContent = "";
  $("logCount").textContent = "0";
  state.lastStatus = null;
  state.hasResult = false;
}

function applySessionData(sess, resetOutput = false) {
  state.jobId = sess.job_id;
  state.slots = sess.slots || { source_data: [], exemplar: [], target_draft: [], reference: [] };
  state.routing = sess.routing;
  state.userTouchedFormat = false;

  $("instructionsInput").value = sess.instructions || "";
  updateInstructionMeta();
  $("authorInput").value = sess.author || "";

  renderSlotFiles();
  syncPresetAutoState();
  renderRoutingBanner();

  resetOutputStage();
  if (resetOutput) {
    updateStepper();
    return;
  }

  if (sess.result) {
    renderResultView(sess.result);
    goToStep(3);
  } else if (sess.status === "running") {
    showProgressCard("문서 분석 및 초안 생성 진행 중...");
    goToStep(3);
    startPollingStatus();
  } else {
    goToStep(1);
  }
}

function applySessionUpdate(sess) {
  if (!sess) return;
  const prevEx = (state.slots.exemplar || []).length;
  const prevTg = (state.slots.target_draft || []).length;
  if (sess.slots) state.slots = sess.slots;
  if (sess.routing) state.routing = sess.routing;
  renderSlotFiles();
  const nextEx = (state.slots.exemplar || []).length;
  const nextTg = (state.slots.target_draft || []).length;
  if (prevEx !== nextEx || prevTg !== nextTg) {
    syncPresetAutoState();
  } else {
    renderPresetBar();
  }
  renderRoutingBanner();
  updateStepper();
}

function getTotalFileCount() {
  return SLOTS.reduce((acc, s) => acc + (state.slots[s] || []).length, 0);
}

/* ----------------------------- Slot File Chips ----------------------------- */
function fileExt(f) {
  const e = (f.ext || "").replace(".", "") || (String(f.filename || "").split(".").pop() || "");
  return e.toLowerCase();
}

function extClass(ext) {
  if (ext === "pdf") return "pdf";
  if (ext === "docx" || ext === "doc") return "docx";
  if (ext === "xlsx" || ext === "xlsm" || ext === "xls" || ext === "csv") return "xlsx";
  if (ext === "pptx" || ext === "ppt") return "pptx";
  if (ext === "msg") return "msg";
  if (ext === "eml") return "eml";
  if (ext === "html" || ext === "htm") return "html";
  if (ext === "txt" || ext === "md" || ext === "json" || ext === "xml") return "text";
  return "other";
}

function pageUnit(ext) {
  if (ext === "xlsx" || ext === "xlsm" || ext === "xls") return "시트";
  if (ext === "pptx" || ext === "ppt") return "장";
  return "p";
}

function renderSlotFiles() {
  for (const slot of SLOTS) {
    const wrap = $(`files_${slot}`);
    const card = document.querySelector(`.slot-card[data-slot="${slot}"]`);
    const files = state.slots[slot] || [];
    wrap.innerHTML = "";

    if (card) card.classList.toggle("has-files", files.length > 0);

    const countEl = $(`count_${slot}`);
    const prevCount = Number(countEl.dataset.count || 0);
    countEl.textContent = `${files.length}개`;
    countEl.dataset.count = String(files.length);
    countEl.hidden = files.length === 0;
    if (files.length !== prevCount && files.length > 0) {
      countEl.classList.remove("bump");
      void countEl.offsetWidth;
      countEl.classList.add("bump");
    }

    if (files.length === 0) {
      wrap.classList.add("is-empty");
      wrap.innerHTML = `<span class="chip-empty-text">+ 파일 추가</span>`;
      continue;
    }

    wrap.classList.remove("is-empty");
    files.forEach((f, i) => {
      const ext = fileExt(f);
      const cls = f.inspect_error ? "err" : extClass(ext);
      const shownName = f.display_name || f.filename;
      const tip = [f.original_path || f.path || shownName, f.inspect_error ? `읽기 오류: ${f.inspect_error}` : ""]
        .filter(Boolean)
        .join("\n");
      const pages = f.page_count != null ? `<span class="chip-meta">${f.page_count}${pageUnit(ext)}</span>` : "";
      const rev = f.revision_meta && f.revision_meta.latest_rev
        ? `<span class="chip-rev">Rev ${escapeHtml(f.revision_meta.latest_rev)}</span>` : "";
      const scanWarn = f.scan_warning
        ? `<span class="chip-warn" title="${escapeAttr(f.scan_warning)}">스캔 의심</span>` : "";
      const attCount = Number(f.email_attachment_count || 0);
      const attBadge = attCount > 0
        ? `<span class="chip-attach" title="${escapeAttr((f.email_attachments || []).join(", "))} (자동 분석되지 않음)">첨부 ${attCount}</span>` : "";

      const chip = document.createElement("div");
      chip.className = "file-chip";
      chip.title = tip;
      chip.style.animationDelay = `${Math.min(i, 6) * 35}ms`;
      chip.innerHTML = `
        <span class="ext-pill ext-${cls}">${escapeHtml((ext || "FILE").slice(0, 4).toUpperCase())}</span>
        <span class="chip-name">${escapeHtml(shownName)}</span>
        ${pages}${rev}${scanWarn}${attBadge}
        <button type="button" class="chip-del" title="목록에서 제거">&times;</button>
      `;
      chip.querySelector(".chip-del").addEventListener("click", (e) => {
        e.stopPropagation();
        removeFile(slot, f.filename, chip);
      });
      wrap.appendChild(chip);
    });
  }

  const total = getTotalFileCount();
  $("step2FileCount").textContent = `선택된 파일 ${total}개`;
}

/* ----------------------------- Auto-Router Display ----------------------------- */
function cleanStyleLabel(raw) {
  let s = String(raw || "").trim();
  if (!s) return "기본 내장 양식(.docx) 사용";
  s = s.replace(/^[123]순위\s*적용\s*:\s*/g, "");
  return s;
}

function cleanModeDesc(raw) {
  let s = String(raw || "").trim();
  s = s.replace(/슬롯에\s*파일을\s*드래그\s*앤\s*드롭하면/g, "카드의 [파일 선택]으로 파일을 추가하면");
  s = s.replace(/드래그\s*앤\s*드롭하면/g, "파일을 선택하면");
  return s;
}

function renderRoutingBanner() {
  const r = state.routing;
  if (!r) return;

  $("modeTitle").textContent = r.mode_title || "파일 대기 중";
  $("modeDesc").textContent = cleanModeDesc(r.mode_description);

  const rev = r.revision_info || {};
  let mode = "idle";
  let label = "대기";
  if (r.mode_code && r.mode_code !== "idle") {
    if (rev.is_revision) {
      mode = "rev";
      label = `개정 ${rev.target_rev || "02+"}`;
    } else {
      mode = "new";
      label = `신규 제정 ${rev.target_rev || "01"}`;
    }
  }

  const pill = $("modePill");
  pill.textContent = label;
  pill.className = `mode-pill mode-${mode}`;
  $("routerBanner").dataset.mode = mode;

  const pill2 = $("step2ModePill");
  pill2.textContent = label;
  pill2.className = `mode-pill mode-${mode} sm`;

  if (state.lastModeLabel !== null && state.lastModeLabel !== label) {
    void pill.offsetWidth;
    pill.classList.add("pop");
  }
  state.lastModeLabel = label;

  const prevWrap = $("prevDateWrap");
  if (rev.is_revision) {
    prevWrap.style.display = "flex";
    const prevInp = $("prevEffDate");
    if (!prevInp.value && rev.prev_eff_date) prevInp.value = rev.prev_eff_date;
  } else {
    prevWrap.style.display = "none";
    $("prevEffDate").value = "";
  }

  const st = r.style_source || {};
  const styleText = cleanStyleLabel(st.description);
  const cascade = $("styleCascade");
  cascade.textContent = styleText;
  cascade.title = styleText;

  const rec = r.format_recommendation || { recommended: "docx", reason: "" };
  $("recReason").textContent = rec.reason || "";
  for (const fmt of ["docx", "xlsx", "pptx"]) {
    $(`rec_${fmt}`).style.display = rec.recommended === fmt ? "inline-block" : "none";
  }
  if (!state.userTouchedFormat && rec.recommended) selectFormat(rec.recommended, false);
  updateDetailReason();
}

/* ----------------------------- Format, Detail Level & Output Destination ----------------------------- */
function selectFormat(fmt, userInitiated = true) {
  if (!["docx", "xlsx", "pptx"].includes(fmt)) return;
  if (userInitiated) state.userTouchedFormat = true;
  state.selectedFormat = fmt;
  document.querySelectorAll("[data-fmt]").forEach((b) => {
    const on = b.dataset.fmt === fmt;
    b.classList.toggle("active", on);
    b.setAttribute("aria-checked", on ? "true" : "false");
  });
  const extBadge = $("outputExtBadge");
  if (extBadge) {
    extBadge.textContent = `.${fmt}`;
    extBadge.className = `ext-pill fmt-${fmt}`;
  }
  syncIncludeFiguresToggle();
}

function syncIncludeFiguresToggle() {
  const isDocx = getSelectedFormat() === "docx";
  const chk = $("toggleIncludeFigures");
  const hint = $("includeFiguresHint");
  const row = $("includeFiguresRow");
  if (chk) {
    chk.disabled = !isDocx;
    chk.checked = isDocx ? Boolean(state.includeFigures) : false;
  }
  if (row) row.style.opacity = isDocx ? "1" : "0.55";
  if (hint) {
    hint.textContent = isDocx
      ? "Word(.docx) 출력 시 원천 PDF의 주요 그림을 자동 선별·삽입합니다."
      : "현재 선택된 포맷(Excel/PowerPoint)에서는 도해 자동 삽입이 비활성화됩니다.";
  }
}

function getSelectedFormat() {
  return state.selectedFormat || "docx";
}

function selectDetailLevel(level) {
  const norm = ["concise", "balanced", "detailed"].includes(level) ? level : "balanced";
  state.detailLevel = norm;
  document.querySelectorAll("[data-detail]").forEach((b) => {
    const on = b.dataset.detail === norm;
    b.classList.toggle("active", on);
    b.setAttribute("aria-checked", on ? "true" : "false");
  });
  updateDetailReason();
}

function updateDetailReason() {
  const el = $("detailReason");
  if (!el) return;
  const hasExemplar = (state.slots.exemplar || []).length > 0;
  const hasTarget = (state.slots.target_draft || []).length > 0;
  const lvl = state.detailLevel || "balanced";

  const anchor = hasExemplar ? "exemplar" : (hasTarget ? "target" : "none");
  const messages = {
    exemplar: {
      concise: "모범 선례 문서(②)보다 한 단계 더 압축해 핵심 조건·결과·판정 중심으로 작성합니다.",
      balanced: "모범 선례 문서(②)의 서술 깊이와 요약 밀도를 기준으로 맞춰 작성합니다.",
      detailed: "모범 선례 문서(②)의 구조를 유지하되 원천 자료의 주요 조건·절차·근거를 충실히 포함합니다.",
    },
    target: {
      concise: "개정 대상 원본(③)보다 한 단계 더 압축해 핵심 조건·결과·판정 중심으로 작성합니다.",
      balanced: "개정 대상 원본(③)의 서술 깊이와 요약 밀도를 기준으로 맞춰 작성합니다.",
      detailed: "개정 대상 원본(③)의 구조를 유지하되 원천 자료의 주요 조건·절차·근거를 충실히 포함합니다.",
    },
    none: {
      concise: "참고 문서가 없어 핵심 조건·결과·판정 위주로 간결하게 작성합니다.",
      balanced: "참고 문서가 없어 표준 기술 보고서 수준으로 균형 있게 작성합니다.",
      detailed: "참고 문서가 없어 원천 자료의 주요 조건·절차·세부 근거를 충실히 포함해 작성합니다.",
    },
  };
  el.textContent = (messages[anchor] && messages[anchor][lvl]) || messages.none.balanced;
}

async function pickOutputFolder() {
  if (state.picking) return;
  setPicking(true, null, "윈도우 탐색기에서 결과물을 저장할 폴더를 선택해 주세요...");
  try {
    const curDir = $("outputDirInput").value.trim();
    const data = await postJson("/api/pick-folder", { initial_dir: curDir });
    if (data.cancelled) {
      showToast("폴더 선택이 취소되었습니다.", "info", 2000);
    } else if (data.path) {
      $("outputDirInput").value = data.path;
      showToast("결과물 저장 폴더가 설정되었습니다.", "success", 2200);
    }
  } catch (e) {
    showToast(`폴더 선택 오류: ${e.message}`, "error");
  } finally {
    setPicking(false);
  }
}

/* ----------------------------- Native Windows File Picker ----------------------------- */
function setPicking(on, slot = null, title = "윈도우 탐색기에서 파일을 선택해 주세요...") {
  state.picking = on;
  $("pickerTitle").textContent = title;
  $("pickerBanner").classList.toggle("open", on);
  $("pickerBanner").setAttribute("aria-hidden", on ? "false" : "true");

  document.querySelectorAll(".slot-card").forEach((card) => {
    card.classList.toggle("is-picking", on && card.dataset.slot === slot);
  });
  document.querySelectorAll("[data-pick]").forEach((btn) => {
    btn.disabled = on;
  });
  const pickDirBtn = $("btnPickOutputDir");
  if (pickDirBtn) pickDirBtn.disabled = on;
}

async function pickFiles(slot) {
  if (state.picking || !state.jobId || !SLOTS.includes(slot)) return;
  const title = slot === "target_draft"
    ? "윈도우 탐색기에서 개정 대상 원본 파일 1개를 선택해 주세요..."
    : "윈도우 탐색기에서 파일을 선택해 주세요... (여러 개 선택 가능)";
  setPicking(true, slot, title);
  try {
    const data = await postJson(`/api/session/${state.jobId}/pick/${slot}`, {});
    if (data.cancelled) {
      showToast("파일 선택이 취소되었습니다.", "info", 2000);
    } else {
      applySessionUpdate(data.session);
      const n = Number(data.added_count) || 0;
      showToast(n > 0 ? `${n}개 파일이 등록되었습니다` : "선택한 파일이 반영되었습니다", "success");
      notifyNewFileWarnings(slot, data.added_filenames || []);
    }
  } catch (e) {
    showToast(`파일 선택 오류: ${e.message}`, "error");
  } finally {
    setPicking(false);
  }
}

async function removeFile(slot, filename, chipEl) {
  if (chipEl) chipEl.classList.add("removing");
  try {
    const sess = await api(`/api/session/${state.jobId}/file/${slot}/${encodeURIComponent(filename)}`, {
      method: "DELETE",
    });
    await new Promise((r) => setTimeout(r, 150));
    applySessionUpdate(sess);
    showToast(`'${filename}' 파일을 제거했습니다.`, "info", 2000);
  } catch (e) {
    if (chipEl) chipEl.classList.remove("removing");
    showToast(`파일 제거 오류: ${e.message}`, "error");
  }
}

/* ----------------------------- Instructions & Analyze ----------------------------- */
let analyzeDebounce = null;
function triggerReanalyze() {
  clearTimeout(analyzeDebounce);
  analyzeDebounce = setTimeout(async () => {
    if (!state.jobId) return;
    try {
      const data = await postJson(`/api/session/${state.jobId}/analyze`, {
        instructions: $("instructionsInput").value,
        preset_enabled: Boolean(state.presetEnabled),
        preset_filename: state.presetEnabled ? (state.selectedPreset || "") : "",
      });
      state.routing = data.routing;
      renderRoutingBanner();
    } catch (e) {
      showToast(`작업 모드 분석 오류: ${e.message}`, "error");
    }
  }, 350);
}

function updateInstructionMeta() {
  const val = $("instructionsInput").value;
  $("instrCount").textContent = `${val.length.toLocaleString()}자`;
}

/* ----------------------------- Generation & Pre-flight Guard ----------------------------- */
function openGuardModal(msg, opts = {}) {
  const titleEl = $("guardTitle");
  const closeBtn = $("btnGuardClose");
  const settingsBtn = $("btnGuardOpenSettings");
  if (titleEl) titleEl.textContent = opts.title || "⚠ API 키 설정이 필요합니다";
  $("guardMessage").textContent = msg;
  if (closeBtn) closeBtn.textContent = opts.closeLabel || "닫기";
  if (settingsBtn) settingsBtn.style.display = opts.showSettingsBtn === false ? "none" : "";
  openLayer("guardModal");
}

const STAGE_PATTERNS = [
  /파싱|정밀 추출|분석|추출|읽기|인식|parse/i,
  /대용량 원천 감지|1단계 팩트 추출|문서 설계도 작성 중|Direct .* (?:API|호출 중)|추가 수정 요청 사항을/i,
  /OOXML|통합문서|슬라이드 생성/i,
  /교차검증/i,
];

function computeStage(logs) {
  let cur = 0;
  for (const line of logs) {
    for (let s = cur + 1; s < STAGE_PATTERNS.length; s += 1) {
      if (STAGE_PATTERNS[s].test(line)) {
        cur = s;
      }
    }
  }
  return cur;
}

function renderTimeline(stage, status) {
  document.querySelectorAll("#timeline li").forEach((li) => {
    const i = Number(li.dataset.step);
    li.classList.remove("done", "active", "failed");
    if (status === "completed" || i < stage) li.classList.add("done");
    else if (i === stage) li.classList.add(status === "failed" ? "failed" : "active");
  });
  const card = $("logBoxWrap");
  card.classList.toggle("done", status === "completed");
  card.classList.toggle("failed", status === "failed");
  let pct = 10 + stage * 22;
  if (status === "completed") pct = 100;
  $("pulseFill").style.width = `${Math.min(pct, 100)}%`;
}

function startElapsed() {
  stopElapsed();
  state.jobStartedAt = Date.now();
  $("jobElapsed").textContent = "0:00";
  state.elapsedTimer = setInterval(() => {
    const s = Math.floor((Date.now() - state.jobStartedAt) / 1000);
    $("jobElapsed").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }, 1000);
}

function stopElapsed() {
  if (state.elapsedTimer) {
    clearInterval(state.elapsedTimer);
    state.elapsedTimer = null;
  }
}

function showProgressCard(text) {
  $("emptyState").style.display = "none";
  $("logBoxWrap").style.display = "block";
  $("jobSpinner").style.display = "inline-block";
  $("jobStatusText").textContent = text;
  state.stage = 0;
  renderTimeline(0, "running");
  startElapsed();
}

function setGenerateRunning(on) {
  const btn = $("btnGenerate");
  btn.disabled = on;
  btn.classList.toggle("is-running", on);
  $("btnGenerateLabel").textContent = on ? "문서 생성 중..." : "원클릭 초안 생성하기";
}

async function startGeneration() {
  if ($("btnGenerate").disabled || !state.jobId) return;

  if (state.routing && state.routing.mode_code === "idle") {
    showToast("먼저 1단계에서 최소 1개 이상의 원천 자료 또는 선례/개정 원본을 선택해 주세요.", "warn", 3800);
    goToStep(1);
    return;
  }

  // Strict Pre-flight Guard: NEVER enter Step 3 if no API key / model
  if (!hasConnectedApi()) {
    openGuardModal(
      "등록된 API 키가 없습니다. 설정에서 Gemini·Claude·OpenAI 또는 사내 API 키를 등록한 뒤 다시 시도해 주세요."
    );
    return;
  }
  const chosenModel = ($("modelSelect").value || "").trim();
  if (!chosenModel) {
    openGuardModal(
      `${apiProviderLabel()}에서 사용 가능한 모델이 선택되지 않았습니다. [새로고침]을 누르거나 설정에서 API 키를 확인해 주세요.`
    );
    return;
  }

  const outDir = $("outputDirInput").value.trim();
  const outFilename = $("outputFilenameInput").value.trim();

  setGenerateRunning(true);
  try {
    await postJson(`/api/session/${state.jobId}/generate`, {
      instructions: $("instructionsInput").value,
      output_format: getSelectedFormat(),
      detail_level: state.detailLevel || "balanced",
      prev_eff_date: $("prevEffDate").value,
      author: $("authorInput").value,
      provider: "api",
      model: chosenModel,
      output_dir: outDir,
      output_filename: outFilename,
      preset_enabled: Boolean(state.presetEnabled),
      preset_filename: state.presetEnabled ? (state.selectedPreset || "") : "",
      include_figures: getSelectedFormat() === "docx" && Boolean(state.includeFigures),
    });
    // Persist chosen model locally in state.settings cache
    state.settings.last_provider = "api";
    state.settings.last_models = { ...(state.settings.last_models || {}), api: chosenModel };
    if (outDir) state.settings.default_output_dir = outDir;

    $("resultSection").style.display = "none";
    $("logConsole").textContent = "";
    $("logCount").textContent = "0";
    state.lastStatus = null;
    state.hasResult = false;
    const engineDesc = chosenModel
      ? `${apiProviderLabel()} (${chosenModel})`
      : apiProviderLabel();
    showProgressCard(`${engineDesc}로 문서 분석 및 초안 생성 진행 중...`);
    goToStep(3);
    startPollingStatus();
  } catch (e) {
    setGenerateRunning(false);
    // Keep user on Step 2 and show alert modal for pre-flight guard errors
    openGuardModal(e.message || "AI 실행 준비가 완료되지 않았습니다. 설정을 확인해 주세요.");
  }
}

function startPollingStatus() {
  stopPolling();
  state.pollTimer = setInterval(pollOnce, 1000);
  pollOnce();
}

async function pollOnce() {
  if (state.pollInFlight || !state.jobId) return;
  state.pollInFlight = true;
  const jobAtStart = state.jobId;
  try {
    const st = await api(`/api/session/${jobAtStart}/status`);
    if (jobAtStart !== state.jobId || !state.pollTimer) return;

    const logs = st.logs || [];
    const logEl = $("logConsole");
    const atBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 30;
    logEl.textContent = logs.join("\n");
    if (atBottom) logEl.scrollTop = logEl.scrollHeight;
    $("logCount").textContent = String(logs.length);

    state.stage = Math.max(state.stage, computeStage(logs));
    state.lastStatus = st.status;

    if (st.status === "completed" && st.result) {
      stopPolling();
      stopElapsed();
      setGenerateRunning(false);
      $("jobSpinner").style.display = "none";
      $("jobStatusText").textContent = "초안 생성 및 수치 교차검증 완료!";
      renderTimeline(3, "completed");
      $("logDetails").open = false;
      renderResultView(st.result);
      showToast("문서 생성이 완료되었습니다!", "success");
    } else if (st.status === "failed") {
      stopPolling();
      stopElapsed();
      setGenerateRunning(false);
      $("jobSpinner").style.display = "none";
      $("jobStatusText").textContent = `오류 중단: ${st.error || "상세 로그 확인"}`;
      renderTimeline(state.stage, "failed");
      $("logDetails").open = true;
      showToast(`생성 실패: ${st.error || "실행 로그를 확인해 주세요."}`, "error");
    } else {
      renderTimeline(state.stage, "running");
    }
  } catch (_) {
    // transient network hiccup — keep polling
  } finally {
    state.pollInFlight = false;
  }
}

/* ----------------------------- Step 3: Result & Audit ----------------------------- */
function renderResultView(res) {
  state.hasResult = true;
  $("emptyState").style.display = "none";
  $("resultSection").style.display = "flex";
  updateStepper();

  $("outFilename").textContent = res.output_filename || "결과물";
  const wordCom = res.word_com || {};
  const comUpdated = Boolean(wordCom.word_com_updated);
  const comError = String(wordCom.word_com_error || "").trim();
  const subParts = [];
  if (comUpdated) subParts.push("MS Word 목차·페이지 번호 자동 갱신 완료");
  else if (comError) subParts.push("⚠ MS Word 목차 자동 갱신 실패 (Word에서 열 때 복구/오류 여부 확인 필요)");
  else subParts.push(`출력 포맷: ${(res.output_format || "").toUpperCase()}`);
  if (res.executed_provider_label) {
    const modelSuffix = res.executed_model ? ` (${res.executed_model})` : "";
    subParts.push(`엔진: ${res.executed_provider_label}${modelSuffix}`);
  }
  if (res.detail_level_label) {
    subParts.push(`상세도: ${res.detail_level_label}`);
  }
  const figSum = res.figures_summary || {};
  if (figSum.inserted_count > 0) {
    subParts.push(`도해 자동 삽입: ${figSum.inserted_count}건`);
  }
  if (res.output_path) subParts.push(`저장 위치: ${res.output_path}`);
  if (res.locked_fallback_note) subParts.push(res.locked_fallback_note);
  $("outSubInfo").textContent = subParts.join(" · ");
  $("outSubInfo").title = comError ? `${res.output_path || ""}\n[Word COM 오류] ${comError}` : (res.output_path || "");
  if (comError) {
    showToast("문서는 저장되었으나 MS Word 목차 자동 갱신 중 오류가 발생했습니다. 로그를 확인해 주세요.", "warn", 6000);
  }
  if (res.locked_fallback_note) {
    showToast(res.locked_fallback_note, "warn", 5500);
  }
  $("metricFormat").textContent = (res.output_format || getSelectedFormat() || "docx").toUpperCase();
  renderParseWarnings(res);

  $("btnDownload").href = `/api/session/${state.jobId}/download`;

  const audit = res.audit || {};
  const checks = audit.needs_check_items || [];
  $("metricCheck").textContent = audit.needs_check_count != null ? audit.needs_check_count : checks.length;

  $("verifiedCount").textContent = audit.verified_count || 0;
  $("warnCount").textContent = audit.warning_count || 0;

  const leaks = audit.exemplar_leakage_warnings || [];
  const leakWrap = $("leakTableWrap");
  const leakBody = $("leakTableBody");
  if (leakWrap && leakBody) {
    leakBody.innerHTML = "";
    if (leaks.length > 0) {
      leakWrap.style.display = "block";
      for (const lk of leaks) {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td><strong>${escapeHtml(lk.token)}</strong></td><td>${escapeHtml(lk.section)} (${escapeHtml(lk.location)})</td><td>${escapeHtml(lk.note)}</td>`;
        leakBody.appendChild(tr);
      }
      showToast(`모범 선례 교차오염 의심 항목 ${leaks.length}건이 감지되었습니다. 대조표를 확인해 주세요.`, "warn", 6000);
    } else {
      leakWrap.style.display = "none";
    }
  }

  const warns = audit.unverified_warnings || [];
  const warnBody = $("warnTableBody");
  warnBody.innerHTML = "";
  if (warns.length > 0) {
    $("warnTableWrap").style.display = "block";
    for (const w of warns) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td><strong>${escapeHtml(w.token)}</strong></td><td>${escapeHtml(w.section)} (${escapeHtml(w.location)})</td><td>${escapeHtml(w.note)}</td>`;
      warnBody.appendChild(tr);
    }
  } else {
    $("warnTableWrap").style.display = "none";
  }

  const traces = audit.verified_traces || [];
  const traceBody = $("traceTableBody");
  traceBody.innerHTML = "";
  if (traces.length === 0) {
    traceBody.innerHTML = `<tr><td colspan="3" style="color:#9699A6; text-align:center;">대조 데이터가 없습니다.</td></tr>`;
  }
  for (const t of traces) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td><strong>${escapeHtml(t.token)}</strong></td><td>${escapeHtml(t.section)} (${escapeHtml(t.location)})</td><td>${escapeHtml(t.matched_source)}</td>`;
    traceBody.appendChild(tr);
  }

  const figDetails = $("figuresTraceDetails");
  const figSummaryEl = $("figuresTraceSummary");
  const figBody = $("figuresTraceBody");
  if (figDetails && figBody) {
    const figItems = (res.figures_summary && res.figures_summary.items) || [];
    figBody.innerHTML = "";
    if (figItems.length > 0) {
      figDetails.style.display = "block";
      if (figSummaryEl) {
        figSummaryEl.textContent = `자동 삽입된 원천 도해 출처 목록 보기 (${figItems.length}건)`;
      }
      for (const fi of figItems) {
        const modeLabel = fi.mode === "embedded" ? "원본 무손실" : "영역 크롭";
        const srcLoc = fi.page ? `${fi.source_filename} (p.${fi.page})` : (fi.source_filename || "");
        const tr = document.createElement("tr");
        tr.innerHTML =
          `<td><strong>[그림 ${escapeHtml(String(fi.seq || ""))}]</strong> <span style="color:var(--muted-foreground);font-size:11px;">(${escapeHtml(fi.figure_id || "")})</span></td>` +
          `<td>${escapeHtml(fi.caption || "")}</td>` +
          `<td>${escapeHtml(srcLoc)}</td>` +
          `<td>${escapeHtml(modeLabel)}</td>`;
        figBody.appendChild(tr);
      }
    } else {
      figDetails.style.display = "none";
    }
  }
}

async function applyQuickRefine() {
  if (!state.jobId) return;
  const refineTxt = $("refineInput").value.trim();
  if (!refineTxt) {
    showToast("수정 요청 문구를 입력해 주세요.", "warn");
    return;
  }

  $("logConsole").textContent = "";
  state.lastStatus = null;
  showProgressCard("AI 추가 수정 반영 및 문서 재빌드 중...");
  state.stage = 1;
  renderTimeline(1, "running");
  setGenerateRunning(true);

  try {
    await postJson(`/api/session/${state.jobId}/refine`, {
      refine_instruction: refineTxt,
    });
    $("refineInput").value = "";
    showToast("수정 요청을 반영하는 중입니다.", "info", 2400);
    startPollingStatus();
  } catch (e) {
    setGenerateRunning(false);
    stopElapsed();
    $("jobSpinner").style.display = "none";
    $("jobStatusText").textContent = `재빌드 시작 실패: ${e.message}`;
    renderTimeline(2, "failed");
    showToast(`수정 반영 오류: ${e.message}`, "error");
  }
}

/* ----------------------------- Modals & Overlays ----------------------------- */
function openLayer(id) {
  const el = $(id);
  if (!el) return;
  el.classList.add("open");
  el.setAttribute("aria-hidden", "false");
  const first = el.querySelector("input:not([type=checkbox]), select, textarea");
  if (first && id !== "guardModal") setTimeout(() => first.focus(), 120);
}

function closeLayer(id) {
  const el = $(id);
  if (!el) return;
  el.classList.remove("open");
  el.setAttribute("aria-hidden", "true");
}

function openSettings() {
  const s = state.settings || {};
  $("setApiKey").value = s.api_key_masked || "";
  const customOn = Boolean(s.custom_server_enabled);
  $("toggleCustomServer").checked = customOn;
  $("setCustomBaseUrl").value = s.custom_base_url || "";
  $("customServerFields").hidden = !customOn;
  $("setDefaultAuthor").value = s.default_author || "";
  updateApiDetectBadge();
  openLayer("settingsModal");
}

async function saveSettings() {
  const btn = $("btnSaveSettings");
  btn.disabled = true;
  try {
    const res = await postJson("/api/settings", {
      api_key: $("setApiKey").value,
      custom_server_enabled: $("toggleCustomServer").checked,
      custom_base_url: $("setCustomBaseUrl").value.trim(),
      default_author: $("setDefaultAuthor").value,
    });
    state.settings = res.settings || state.settings;
    state.apiModels = null;
    state.model = "";
    applySettingsToInputs(false);
    closeLayer("settingsModal");
    showToast("설정이 저장되었습니다. 사용 가능한 모델 목록을 갱신합니다.", "success");
    await fetchApiModels(true);
  } catch (e) {
    showToast(`설정 저장 오류: ${e.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

/* ----------------------------- Shutdown ----------------------------- */
async function shutdownServer() {
  if (!confirm("DocuForge 로컬 서버를 종료할까요? (임시 작업 파일이 정리되며 저장된 결과물은 유지됩니다)")) return;
  stopPolling();
  stopElapsed();
  try {
    await api("/api/shutdown", { method: "POST" });
  } catch (_) {}
  document.body.innerHTML = `
    <div class="goodbye">
      <div class="brand-mark"><span class="bm b1"></span><span class="bm b2"></span><span class="bm b3"></span></div>
      <h2>DocuForge 서버가 안전하게 종료되었습니다.</h2>
      <p>이 브라우저 탭을 닫으셔도 됩니다.</p>
    </div>
  `;
}

/* ----------------------------- Event Bindings ----------------------------- */
function bindEvents() {
  // Stepper navigation
  document.querySelectorAll("[data-step-btn]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = Number(btn.dataset.stepBtn);
      if (target === 2 && !canProceedToStep2()) return;
      goToStep(target);
    });
  });
  $("btnNextToStep2").addEventListener("click", () => {
    if (!canProceedToStep2()) return;
    goToStep(2);
  });
  $("btnBackToStep1").addEventListener("click", () => goToStep(1));
  $("btnBackToStep2").addEventListener("click", () => goToStep(2));
  $("btnBackToStep2Empty").addEventListener("click", () => goToStep(2));
  $("btnStartAnother").addEventListener("click", () => startNewSession(false));

  // Step 1 preset toggle & dropdown
  $("presetToggle").addEventListener("change", () => {
    state.presetEnabled = $("presetToggle").checked;
    renderPresetBar();
    syncPresetToBackend();
  });
  $("presetSelect").addEventListener("change", () => {
    state.selectedPreset = $("presetSelect").value;
    renderPresetBar();
    syncPresetToBackend();
  });
  $("btnRefreshPresets").addEventListener("click", () => refreshPresetFiles(true));

  // Native Windows file picker (ZERO browser file inputs or drop uploads)
  document.querySelectorAll("[data-pick]").forEach((btn) => {
    btn.addEventListener("click", () => pickFiles(btn.dataset.pick));
  });
  document.querySelectorAll("[data-empty-pick]").forEach((tray) => {
    tray.addEventListener("click", () => {
      if (tray.classList.contains("is-empty")) pickFiles(tray.dataset.emptyPick);
    });
  });

  // Prevent accidental browser file drops
  ["dragover", "drop"].forEach((evt) => {
    window.addEventListener(evt, (e) => {
      e.preventDefault();
      if (evt === "drop") {
        showToast("사내 보안 정책상 드래그 업로드는 지원하지 않습니다. [파일 선택] 버튼을 이용해 주세요.", "warn", 3800);
      }
    });
  });

  // Step 2 controls
  document.querySelectorAll("[data-fmt]").forEach((btn) => {
    btn.addEventListener("click", () => selectFormat(btn.dataset.fmt, true));
  });
  document.querySelectorAll("[data-detail]").forEach((btn) => {
    btn.addEventListener("click", () => selectDetailLevel(btn.dataset.detail));
  });
  const figToggle = $("toggleIncludeFigures");
  if (figToggle) {
    figToggle.addEventListener("change", () => {
      state.includeFigures = Boolean(figToggle.checked);
    });
  }
  syncIncludeFiguresToggle();
  $("btnPickOutputDir").addEventListener("click", pickOutputFolder);
  $("outputFilenameInput").addEventListener("input", () => {
    state.userTouchedFilename = true;
  });

  $("modelSelect").addEventListener("change", () => {
    state.model = $("modelSelect").value;
  });
  $("btnRefreshModels").addEventListener("click", async () => {
    if (!hasConnectedApi()) return;
    await fetchApiModels(true);
    showToast(`${apiProviderLabel()} 모델 목록을 새로고침했습니다.`, "info", 2000);
  });

  $("btnOpenSettingsFromStep2").addEventListener("click", openSettings);
  $("btnOpenSettingsInline").addEventListener("click", openSettings);
  $("btnGuardOpenSettings").addEventListener("click", () => {
    closeLayer("guardModal");
    openSettings();
  });

  $("instructionsInput").addEventListener("input", () => {
    updateInstructionMeta();
    triggerReanalyze();
  });

  // Primary actions
  $("btnGenerate").addEventListener("click", startGeneration);
  $("btnNewSession").addEventListener("click", () => startNewSession(false));
  $("btnShutdown").addEventListener("click", shutdownServer);

  // Step 3 result actions
  $("btnOpenOffice").addEventListener("click", async () => {
    try {
      await api(`/api/session/${state.jobId}/open-file`, { method: "POST" });
      showToast("Office에서 문서를 여는 중입니다...", "info", 2200);
    } catch (e) {
      showToast(`파일 열기 오류: ${e.message}`, "error");
    }
  });
  $("btnOpenFolder").addEventListener("click", async () => {
    try {
      await api(`/api/session/${state.jobId}/open-folder`, { method: "POST" });
      showToast("결과 폴더를 열었습니다.", "info", 2000);
    } catch (e) {
      showToast(`폴더 열기 오류: ${e.message}`, "error");
    }
  });
  $("btnRefine").addEventListener("click", applyQuickRefine);
  $("refineInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      applyQuickRefine();
    }
  });

  // Modals
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeLayer(btn.dataset.close));
  });
  document.querySelectorAll(".overlay").forEach((ov) => {
    ov.addEventListener("mousedown", (e) => {
      if (e.target === ov) closeLayer(ov.id);
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".overlay.open").forEach((ov) => closeLayer(ov.id));
    }
  });

  $("btnSettings").addEventListener("click", openSettings);
  $("btnSaveSettings").addEventListener("click", saveSettings);
  $("setApiKey").addEventListener("input", updateApiDetectBadge);
  $("toggleCustomServer").addEventListener("change", () => {
    const on = $("toggleCustomServer").checked;
    $("customServerFields").hidden = !on;
    updateApiDetectBadge();
    if (on) setTimeout(() => $("setCustomBaseUrl").focus(), 60);
  });
  $("setCustomBaseUrl").addEventListener("input", updateApiDetectBadge);

  // Theme Toggle (Light Default + Dark Mode)
  initThemeToggle();
}

function applyTheme(theme) {
  const isDark = theme === "dark";
  if (isDark) {
    document.documentElement.setAttribute("data-theme", "dark");
  } else {
    document.documentElement.removeAttribute("data-theme");
  }
  const btn = $("btnThemeToggle");
  if (btn) {
    btn.setAttribute("aria-pressed", String(isDark));
    btn.title = isDark ? "라이트 모드로 전환" : "다크 모드로 전환";
  }
}

function initThemeToggle() {
  let saved = "light";
  try {
    if (localStorage.getItem("docuforge_theme") === "dark") saved = "dark";
  } catch (_) {}
  applyTheme(saved);
  const btn = $("btnThemeToggle");
  if (!btn) return;
  btn.addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    applyTheme(next);
    try {
      localStorage.setItem("docuforge_theme", next);
    } catch (_) {}
  });
}

/* ----------------------------- Utils ----------------------------- */
function notifyNewFileWarnings(slot, addedNames) {
  if (!Array.isArray(addedNames) || addedNames.length === 0) return;
  const files = (state.slots[slot] || []).filter((f) => addedNames.includes(f.filename));
  const scanned = files.filter((f) => f.scan_warning).map((f) => f.display_name || f.filename);
  const withAtt = files.filter((f) => Number(f.email_attachment_count || 0) > 0);
  const errored = files.filter((f) => f.inspect_error).map((f) => f.display_name || f.filename);
  if (scanned.length > 0) {
    showToast(
      `스캔(이미지) PDF로 보이는 파일이 있습니다: ${scanned.join(", ")} — 글자가 없는 페이지는 분석에서 누락될 수 있습니다.`,
      "warn",
      7000
    );
  }
  if (withAtt.length > 0) {
    const total = withAtt.reduce((acc, f) => acc + Number(f.email_attachment_count || 0), 0);
    showToast(
      `메일 내 첨부파일 ${total}건은 자동 분석되지 않습니다. 필요한 문서는 원천 카드에 직접 추가해 주세요.`,
      "warn",
      7000
    );
  }
  if (errored.length > 0) {
    showToast(`읽지 못한 파일이 있습니다: ${errored.join(", ")} (파일 칩에 마우스를 올려 사유 확인)`, "error", 7000);
  }
}

function renderParseWarnings(res) {
  const card = $("parseWarnCard");
  if (!card) return;
  const warns = Array.isArray(res.parse_warnings) ? res.parse_warnings : [];
  const note = String(res.processing_note || "").trim();
  const list = $("parseWarnList");
  const noteEl = $("processingNote");
  list.innerHTML = "";
  for (const w of warns) {
    const li = document.createElement("li");
    li.textContent = w;
    list.appendChild(li);
  }
  list.style.display = warns.length > 0 ? "block" : "none";
  noteEl.textContent = note ? `ℹ ${note}` : "";
  noteEl.style.display = note ? "block" : "none";
  $("parseWarnTitle").textContent = warns.length > 0 ? "⚠ 원천 자료 확인 필요" : "ℹ 처리 안내";
  card.style.display = warns.length > 0 || note ? "block" : "none";
}

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function escapeAttr(str) {
  return escapeHtml(str).replace(/'/g, "&#39;");
}

window.addEventListener("DOMContentLoaded", initApp);
window.addEventListener("pagehide", () => {
  try {
    navigator.sendBeacon("/api/client-closed");
  } catch (_) {}
});
