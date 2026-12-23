"use strict";
const $ = s => document.querySelector(s);
let AUTHED = false;
let loginPromise = null, loginResolve = null;

function showLogin() {
  if (!loginPromise) {
    $("#login").hidden = false;
    loginPromise = new Promise(res => { loginResolve = res; });
  }
  return loginPromise;
}
$("#login-form").onsubmit = async e => {
  e.preventDefault();
  $("#login-error").textContent = "";
  const r = await fetch("/api/auth/login", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: $("#login-token").value })
  });
  if (r.ok) {
    $("#login").hidden = true;
    $("#login-token").value = "";
    AUTHED = true;
    const res = loginResolve; loginPromise = null; loginResolve = null;
    if (res) res();
    initAfterAuth().catch(() => {});
  } else {
    $("#login-error").textContent = "Неверный токен";
  }
};
$("#logout").onclick = async () => {
  await fetch("/api/auth/logout", { method: "POST" });
  AUTHED = false;
  initStarted = false;
  await showLogin();
};

async function api(path, opts = {}) {
  const headers = opts.headers || {};
  if (opts.json) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  let r = await fetch(path, { ...opts, headers });
  if (r.status === 401) {
    AUTHED = false;
    await showLogin();
    r = await fetch(path, { ...opts, headers });
  }
  if (!r.ok) {
    let msg = r.statusText;
    let code = "";
    try {
      const payload = await r.json();
      msg = payload.message || msg;
      code = payload.error || "";
    } catch {}
    // Минимальное расширение контракта: код бизнес-ошибки добавляется к
    // исключению, message остаётся прежним для всех существующих обработчиков.
    const err = new Error(msg);
    err.code = code;
    throw err;
  }
  return r.json();
}

const MANAGER_URL = "http://127.0.0.1:8764";
async function managerApi(path, opts = {}) {
  const headers = { Accept: "application/json", ...(opts.headers || {}) };
  if (opts.json) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.json);
  }
  const response = await fetch(MANAGER_URL + path, { ...opts, headers, mode: "cors" });
  let payload = {};
  try { payload = await response.json(); } catch {}
  if (!response.ok) throw new Error(payload.error || response.statusText || "Ошибка менеджера");
  return payload;
}

// ===== Состояние менеджера библиотек и навигатора =====

const managerState = { ok: false, running: false, libraries: [], activeId: "", homeDir: "" };
const volumeCache = { current: [] };
const volumeRootsCache = {};   // volumeId -> roots[] (undefined — ещё не загружены)
const activeScans = new Map(); // rootId -> jobId идущего сканирования

// ===== Отображение носителей (только представление; id/guid/якорь не трогаем) =====
// API /api/volumes возвращает label (метка тома или null), media_type
// (fixed/removable/network/cdrom/ramdisk/unknown — GetDriveTypeW на Windows)
// и anchor (буква диска с слэшем, UNC-путь или путь каталога). Букву и метку
// показываем вместе как «METKA (H:)»; без метки — родовой тип по media_type.
// Тип носителя показывается отдельной подписью. При переподключении съёмного
// диска буква может измениться — внутренняя идентификация (id/guid/match_identity)
// на букву не опирается, поэтому отображение её не учитывает.

const VOLUME_TYPE_LABELS = {
  fixed: "Локальный диск",
  removable: "Съёмный диск",
  network: "Сетевой диск",
  cdrom: "CD/DVD-дисковод",
  ramdisk: "RAM-диск",
};

function volumeTypeLabel(v) {
  if (!v) return "";
  return VOLUME_TYPE_LABELS[v.media_type] || "Носитель";
}

// Буква диска из якоря: «H:\\» или «H:/» → «H:»; UNC и пути каталогов — null.
function volumeDriveLetter(anchor) {
  const m = /^([A-Za-z]):[\\/]/.exec(String(anchor || ""));
  return m ? m[1].toUpperCase() + ":" : null;
}

// Человекочитаемое имя носителя для списков: «METKA (H:)» при метке и букве,
// иначе родовой тип с буквой («Съёмный диск (D:)»), иначе якорь/имя.
function volumeDisplayName(v) {
  if (!v) return "—";
  const letter = volumeDriveLetter(v.anchor);
  const label = String(v.label || "").trim();
  if (label && letter) return label + " (" + letter + ")";
  if (letter) return volumeTypeLabel(v) + " (" + letter + ")";
  if (label) return label;
  return v.anchor || v.id || "—";
}

function searchLibraryLabel() {
  if (!managerState.ok || !managerState.activeId) return "";
  const lib = managerState.libraries.find(l => l.id === managerState.activeId);
  return lib ? lib.name : "";
}

async function refreshLibraryControl() {
  try {
    const [statusInfo, list] = await Promise.all([
      managerApi("/status"), managerApi("/libraries")
    ]);
    managerState.ok = true;
    managerState.running = !!statusInfo.running;
    managerState.libraries = Array.isArray(list.libraries) ? list.libraries : [];
    managerState.activeId = statusInfo.library && statusInfo.library.id ? statusInfo.library.id : "";
    // №59: домашний каталог библиотек — значение по умолчанию при создании.
    managerState.homeDir = typeof list.home_dir === "string" ? list.home_dir : "";
  } catch (error) {
    managerState.ok = false;
    managerState.running = false;
    managerState.libraries = [];
    managerState.activeId = "";
    managerState.homeDir = "";
  }
  renderCaps();
  renderLibs();
  renderNavLibs();
  renderLibraryChip();
  const stopBtn = $("#libsStop");
  if (stopBtn) {
    const canStop = managerState.ok && managerState.running;
    stopBtn.disabled = !canStop;
    stopBtn.title = canStop
      ? "Остановить worker активной библиотеки"
      : "Worker сейчас не запущен";
  }
}

function renderCaps() {
  const chips = [];
  chips.push('<span class="capchip ok"><span class="dot"></span>Каталог</span>');
  if (managerState.ok) chips.push('<span class="capchip ok"><span class="dot"></span>Менеджер</span>');
  else chips.push('<span class="capchip warn"><span class="dot"></span>Без менеджера</span>');
  $("#capChips").innerHTML = chips.join("");
}

function renderLibraryChip() {
  const name = searchLibraryLabel();
  $("#libName").textContent = name || "—";
  $("#libChip").title = managerState.ok
    ? (managerState.activeId
        ? ((managerState.libraries.find(l => l.id === managerState.activeId) || {}).data_dir || "Сменить библиотеку")
        : "Сменить библиотеку")
    : "Менеджер недоступен: работает одна библиотека";
  const dot = $("#libDot");
  dot.className = "dot " + (managerState.ok ? "online" : "blocked");
}

function renderLibs() {
  const box = $("#libsBody");
  if (!box) return;
  if (!managerState.ok) {
    box.innerHTML = '<p class="hint">Менеджер недоступен — запущена одна библиотека.</p>';
    return;
  }
  box.innerHTML = managerState.libraries.map(l => {
    const active = l.id === managerState.activeId;
    return '<label class="opt' + (active ? " on" : "") + '">' +
      '<input type="radio" name="libradio" value="' + esc(l.id) + '"' + (active ? " checked" : "") + ">" +
      "<span><span class=\"tt\">" + esc(l.name) + (active ? " · активна" : "") + "</span>" +
      '<span class="dd">' + esc(l.data_dir || "") + "</span></span></label>";
  }).join("");
  box.querySelectorAll('input[name="libradio"]').forEach(r => {
    r.onchange = () => switchLibrary(r.value);
  });
}

function renderNavLibs() {
  const box = $("#navLibs");
  if (!box) return;
  if (!managerState.ok || managerState.libraries.length < 2) {
    box.innerHTML = '<div class="hint" style="padding:4px 8px">Работает одна библиотека.</div>';
    return;
  }
  box.innerHTML = managerState.libraries.map(l => {
    const active = l.id === managerState.activeId;
    return '<div class="ti' + (active ? " on" : "") + '" data-swlib="' + esc(l.id) + '" title="' + esc(l.data_dir || "") + '">' +
      '<span class="car"></span>' +
      '<span class="dot ' + (active ? "online" : "") + '"></span>' +
      '<span class="nm">' + esc(l.name) + "</span>" +
      (active ? '<span class="tag ok">активна</span>'
              : '<span class="mic"><button class="nbtn" data-swlib="' + esc(l.id) + '">перейти</button></span>') +
      "</div>";
  }).join("");
}
$("#navLibs").onclick = e => {
  const t = e.target.closest("[data-swlib]");
  if (t) switchLibrary(t.dataset.swlib);
};

// Кнопки навигатора открывают существующий мастер подключения: шаг 0
// позволяет выбрать уже подключённый носитель или указать путь к новому,
// поэтому «Добавить диск…» и «Открыть» ведут в один и тот же мастер.
$("#navAddDisk").onclick = () => openWizard();
$("#navWizard").onclick = () => openWizard();

function renderNavTree() {
  const box = $("#navTree");
  const vols = volumeCache.current;
  if (!vols.length) {
    box.innerHTML = '<div class="hint" style="padding:6px 8px">Носителей нет. Зарегистрируйте диск или каталог.</div>';
    return;
  }
  box.innerHTML = vols.map(v => {
    const selected = v.id === G.volumeId;
    const roots = volumeRootsCache[v.id];
    const showKids = selected && roots;
    let html = '<div class="ti' + (selected ? " on" : "") + '" data-vol="' + esc(v.id) + '" title="' + esc(v.anchor || "") + '">' +
      '<span class="car">' + (roots && roots.length ? "▸" : "") + "</span>" +
      '<span class="dot ' + (v.status === "online" ? "online" : "offline") + '"></span>' +
      '<span class="nm">' + esc(volumeDisplayName(v)) + "</span>" +
      '<span class="tag" title="' + esc(volumeTypeLabel(v)) + '">' + esc(volumeTypeLabel(v)) + "</span>" +
      '<span class="mic">' +
      '<button class="nbtn" data-nact="addroot" data-vid="' + esc(v.id) + '" title="Выбрать папки и подключить">папки…</button>' +
      '<button class="nbtn" data-nact="addroot-full" data-vid="' + esc(v.id) + '" title="Подключить весь носитель">диск</button>' +
      '<button class="nbtn" data-nact="rebind" data-vid="' + esc(v.id) + '" title="Указать новый путь к носителю">путь</button>' +
      "</span></div>";
    if (showKids) {
      html += '<div class="kids">' + roots.map(r => {
        const rsel = r.id === G.rootId;
        const scanning = activeScans.has(r.id);
        const rdot = r.enabled === false ? "blocked" :
          (r.availability === "available" ? "online" : "offline");
        const rstate = r.enabled === false ? " · выключена" :
          (r.availability === "missing" ? " · не найдена" :
           r.availability === "offline" ? " · оффлайн" : "");
        return '<div class="ti' + (rsel ? " on" : "") + '" data-root="' + esc(r.id) + '" data-vol="' + esc(v.id) + '" title="' + esc(r.relative_path || "(весь носитель)") + '">' +
          '<span class="car"></span>' +
          '<span class="dot ' + rdot + '"></span>' +
          '<span class="nm">/' + esc(r.relative_path || "(весь носитель)") + "</span>" +
          (scanning ? '<span class="tag info">скан…</span>' : "") +
          '<span class="mic">' +
          '<button class="nbtn" data-nact="scan" data-rid="' + esc(r.id) + '" data-vid="' + esc(v.id) +
            '" data-anchor="' + esc(v.anchor || "") + '" data-full="' + ((r.relative_path || "").trim() ? "0" : "1") +
            '" title="Сканировать папку" ' + (scanning || r.enabled === false || r.availability !== "available" ? "disabled" : "") + ">скан</button>" +
          '<button class="nbtn" data-nact="ocr" data-rid="' + esc(r.id) + '" data-vid="' + esc(v.id) + '" title="Распознать текст на изображениях папки">OCR</button>' +
          '<button class="nbtn" data-nact="toggle-root" data-rid="' + esc(r.id) + '" data-enabled="' + (r.enabled === false ? "0" : "1") + '" title="Включить или выключить папку">' + (r.enabled === false ? "вкл" : "выкл") + "</button>" +
          '<button class="nbtn" data-nact="remove-root" data-rid="' + esc(r.id) + '" data-vid="' + esc(v.id) + '" title="Убрать папку из каталога">✕</button>' +
          "</span></div>";
      }).join("") + "</div>";
    }
    return html;
  }).join("");
}

function renderNavSteps() {
  const box = $("#navSteps");
  const vols = volumeCache.current;
  if (!vols.length) {
    // Новая библиотека: шаг 1 тоже открывает мастер — иначе навигатор
    // выглядит мёртвым до первого зарегистрированного носителя.
    box.innerHTML = '<div class="stepline" data-wiz><span class="st now">1</span> Зарегистрируйте носитель</div>';
    box.querySelectorAll(".stepline[data-wiz]").forEach(s => { s.onclick = () => openWizard(); });
    return;
  }
  let html = '<div class="stepline"><span class="st done">1</span> Носитель зарегистрирован</div>';
  const needRoots = vols.some(v => {
    const r = volumeRootsCache[v.id];
    return r !== undefined && r.length === 0;
  });
  const needScan = vols.some(v => {
    const r = volumeRootsCache[v.id];
    return r && r.some(x => x.enabled !== false && !x.last_scan_at && x.last_scan_status !== "failed");
  });
  if (needRoots) html += '<div class="stepline" data-wiz><span class="st now">2</span> Подключите папки</div>';
  else html += '<div class="stepline"><span class="st done">2</span> Папки подключены</div>';
  if (needScan) html += '<div class="stepline" data-wiz><span class="st now">3</span> Выполните сканирование</div>';
  else html += '<div class="stepline"><span class="st done">3</span> Каталог построен</div>';
  box.innerHTML = html;
  box.querySelectorAll(".stepline[data-wiz]").forEach(s => { s.onclick = () => openWizard(); });
}

// Хлебные крошки: носитель → корень → вложенные папки.
function renderCrumb() {
  const box = $("#crumb");
  const vol = volumeCache.current.find(v => v.id === G.volumeId);
  if (!vol) {
    box.innerHTML = '<span class="c cur">Носитель не выбран</span>';
    return;
  }
  // Хлебные крошки всегда показывают путь от носителя через корень к текущей
  // папке: корень виден даже на своём уровне, а сегменты сопоставляются
  // без учёта регистра и ведущих слешей (пути в каталоге регистронезависимы).
  const norm = s => String(s || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  const base = norm(G.rootPath);
  const crumbs = [{ label: volumeDisplayName(vol), prefix: "" }];
  if (base) {
    let acc = "";
    for (const part of base.split("/").filter(Boolean)) {
      acc = acc ? acc + "/" + part : part;
      crumbs.push({ label: part, prefix: acc });
    }
  }
  const prefix = norm(G.prefix);
  if (prefix && prefix.toLowerCase().startsWith(base.toLowerCase() + "/")) {
    let acc = base;
    for (const part of prefix.slice(base.length + 1).split("/").filter(Boolean)) {
      acc = acc + "/" + part;
      crumbs.push({ label: part, prefix: acc });
    }
  }
  // На уровне всего носителя (префикс пуст) текущим считается носитель.
  const curIdx = prefix ? crumbs.length - 1 : 0;
  box.innerHTML = crumbs.map((c, i) =>
    '<span class="c' + (i === curIdx ? " cur" : "") + '" data-prefix="' + esc(c.prefix) + '">' + esc(c.label) + "</span>" +
    (i < crumbs.length - 1 ? '<span class="s">/</span>' : "")
  ).join("");
}

// ===== Уведомления (nfx + тосты + строка статуса) =====

let notices = [];
function pushNotice(m) {
  notices.unshift({ m: String(m), t: Date.now() });
  if (notices.length > 50) notices.length = 50;
  renderNotices();
}
function renderNotices() {
  const box = $("#nfxBody");
  $("#nfxCount").textContent = notices.length ? String(notices.length) : "";
  $("#nfxCount").hidden = !notices.length;
  $("#nfxLast").textContent = notices.length ? notices[0].m : "";
  box.innerHTML = notices.length
    ? notices.map(n => '<div class="nrow"><span class="ic">•</span><span class="tx">' + esc(n.m) + "</span></div>").join("")
    : '<div class="nempty">Пока нет уведомлений.</div>';
}
$("#nfxHead").onclick = () => $("#nfx").classList.toggle("exp");
$("#nfxClear").onclick = e => { e.stopPropagation(); notices = []; renderNotices(); };

function toast(m, kind = "") {
  const t = document.createElement("div");
  t.className = "toast" + (kind ? " " + kind : "");
  t.textContent = m;
  $("#toasts").appendChild(t);
  requestAnimationFrame(() => t.classList.add("vis"));
  setTimeout(() => {
    t.classList.remove("vis");
    setTimeout(() => t.remove(), 250);
  }, 4200);
}

const status = m => {
  $("#status-line").textContent = m;
  pushNotice(m);
  toast(m);
};

// ===== Подтверждения и оверлеи =====

const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fmtDate = value => {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? String(value) :
    new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" }).format(d);
};
const jobKind = kind => ({ scan_root: "Сканирование папки", thumbnail: "Создание миниатюры" }[kind] || kind || "Задание");
const jobStatus = value => ({ pending: "в очереди", running: "выполняется", completed: "готово", failed: "ошибка", cancelled: "отменено" }[value] || value || "—");
const jobDetails = job => {
  let payload = {}, result = {};
  try { payload = JSON.parse(job.payload_json || "{}"); } catch {}
  try { result = JSON.parse(job.result_json || "{}"); } catch {}
  const parts = [];
  if (payload.root_id) parts.push("папка " + String(payload.root_id).slice(0, 8));
  if (payload.image_id) parts.push("изображение " + String(payload.image_id).slice(0, 8));
  if (result && typeof result === "object" && Object.keys(result).length)
    parts.push(Object.entries(result).map(([k, v]) => k + ": " + (typeof v === "object" ? JSON.stringify(v) : v)).join(" · "));
  return parts.join(" · ") || job.progress_msg || "";
};

let confirmResolve = null;
function askAction({ title, message, confirmText = "Продолжить", danger = false,
                     inputLabel = "", inputValue = "", placeholder = "" }) {
  $("#cfTitle").textContent = title;
  $("#cfBody").innerHTML = "<p>" + esc(message).replace(/\n/g, "<br>") + "</p>";
  const ok = $("#cfOk");
  ok.textContent = confirmText;
  ok.style.background = danger ? "#5a2a2a" : "";
  ok.style.borderColor = danger ? "#7a3a3a" : "";
  const wrap = $("#cfInputWrap");
  const input = $("#cfInput");
  wrap.hidden = !inputLabel;
  $("#cfInputLabel").textContent = inputLabel;
  input.value = inputValue;
  input.placeholder = placeholder;
  openOv("ovConfirm");
  return new Promise(resolve => {
    confirmResolve = resolve;
    if (inputLabel) input.focus();
    else ok.focus();
  });
}
function settleConfirm(value) {
  const resolve = confirmResolve;
  confirmResolve = null;
  closeOv("ovConfirm");
  if (resolve) resolve(value);
}
$("#cfOk").onclick = () => {
  if (!$("#cfInputWrap").hidden) settleConfirm($("#cfInput").value.trim());
  else settleConfirm(true);
};
$("#cfInput").addEventListener("keydown", e => {
  if (e.key === "Enter") { e.preventDefault(); $("#cfOk").click(); }
});

function openOv(id) {
  const ov = $("#" + id);
  if (ov) ov.classList.add("vis");
  const input = ov && ov.querySelector("input[type=text]");
  if (input) input.focus();
}
function closeOv(id) {
  const ov = $("#" + id);
  if (ov) ov.classList.remove("vis");
}
document.querySelectorAll(".ov").forEach(ov => {
  ov.addEventListener("mousedown", e => {
    if (e.target !== ov) return;
    if (ov.id === "ovConfirm") settleConfirm(null);
    else ov.classList.remove("vis");
  });
  ov.querySelectorAll("[data-close]").forEach(b => {
    b.addEventListener("click", () => {
      if (ov.id === "ovConfirm") settleConfirm(null);
      else ov.classList.remove("vis");
    });
  });
});

// ===== Библиотеки: переключение, создание, остановка =====

let libraryOperationInProgress = false;
function workerUrl(result) {
  if (typeof result.url !== "string") return null;
  try {
    const url = new URL(result.url);
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port) return null;
    return url.href;
  } catch { return null; }
}

async function switchLibrary(libraryId) {
  if (libraryOperationInProgress || !libraryId) return;
  if (managerState.ok && libraryId === managerState.activeId) return;
  libraryOperationInProgress = true;
  setGalleryControlsBusy(true);
  // Блокировка галереи выставляется ДО первого await: пользовательские
  // изменения заблокированы на всю операцию переключения (включая диалог
  // подтверждения), поэтому гарантированный PUT не снимет промежуточное
  // состояние. Блокировка снимается в finally — при отмене, ошибке или
  // неудачном переключении; при успешном переходе страница выгружается
  // под блокировкой.
  gallerySwitching = true;
  setGalleryControlsBusy(true);
  try {
    const confirmed = await askAction({
      title: "Переключить библиотеку?",
      message: "Текущий worker будет корректно остановлен. После этого запустится выбранная библиотека. Незавершённые задания могут задержать переключение.",
      confirmText: "Переключить"
    });
    if (!confirmed) return;
    const label = $("#library-status");
    if (label) label.textContent = "Переключение…";
    // Сначала гарантированное сохранение состояния в БД СТАРОЙ библиотеки
    // (её worker ещё жив), и только потом остановка worker и переключение.
    // При ошибке сохранения переключение не выполняется: старая библиотека
    // остаётся активной.
    try {
      await flushGalleryState();
    } catch (e) {
      throw new Error("не удалось сохранить состояние галереи: " + e.message);
    }
    const result = await managerApi("/switch", { method: "POST", json: { library_id: libraryId } });
    const url = workerUrl(result);
    if (!url) throw new Error("Менеджер не вернул корректный адрес worker");
    // Переход подготовлен: pagehide больше не должен слать PUT — порт 8765
    // уже слушает worker НОВОЙ библиотеки, чужому тому он его не примет.
    galleryTransitionDone = true;
    window.location.href = url;
  } catch (error) {
    galleryTransitionDone = false;
    status("Не удалось переключить библиотеку: " + error.message);
  } finally {
    libraryOperationInProgress = false;
    if (!galleryTransitionDone) {
      gallerySwitching = false;
      setGalleryControlsBusy(false);
    }
    await refreshLibraryControl();
  }
}

$("#libChip").onclick = () => { renderLibs(); openOv("ovLibs"); };
$("#libChip").addEventListener("keydown", e => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#libChip").click(); }
});

// №59: автоподстановка домашнего каталога при вводе названия новой библиотеки.
// Ручное редактирование поля пути останавливает автоподстановку до очистки поля.
let newLibAutoDir = "";
function sanitizeLibNamePart(name) {
  return String(name || "").replace(/[<>:"/\\|?*\u0000-\u001f]/g, "_").replace(/[ .]+$/, "").slice(0, 80);
}
function suggestNewLibDir() {
  const home = managerState.homeDir || "";
  const dirInput = $("#newLibDir");
  const nameInput = $("#newLibName");
  if (!home || !dirInput || !nameInput) return;
  const current = dirInput.value.trim();
  if (current && current !== newLibAutoDir) return;
  const part = sanitizeLibNamePart(nameInput.value);
  if (!part) return;
  const sep = home.indexOf("\\") >= 0 ? "\\" : "/";
  newLibAutoDir = home + sep + part;
  dirInput.value = newLibAutoDir;
}
$("#newLibName").addEventListener("input", suggestNewLibDir);

$("#createLib").onclick = async () => {
  if (libraryOperationInProgress) return;
  const name = $("#newLibName").value.trim();
  const dataDir = $("#newLibDir").value.trim();
  $("#library-error").textContent = "";
  if (!name || !dataDir) {
    $("#library-error").textContent = "Укажите имя и каталог данных.";
    return;
  }
  const confirm = $("#createLib");
  libraryOperationInProgress = true;
  confirm.disabled = true;
  confirm.textContent = "Создание…";
  setLibraryControlsBusy(true);
  // Блокировка галереи до первого await — как при простом переключении.
  gallerySwitching = true;
  setGalleryControlsBusy(true);
  try {
    // Сначала сохраняется состояние ТЕКУЩЕЙ галереи: если сохранение
    // не удалось, новая библиотека не создаётся — лишней зарегистрированной
    // записи не остаётся, и старая библиотека продолжает работать.
    try {
      await flushGalleryState();
    } catch (e) {
      throw new Error("не удалось сохранить состояние галереи: " + e.message);
    }
    const library = await managerApi("/libraries", {
      method: "POST", json: { name, data_dir: dataDir }
    });
    const result = await managerApi("/switch", {
      method: "POST", json: { library_id: library.id }
    });
    const url = workerUrl(result);
    if (!url) throw new Error("Библиотека создана, но менеджер не вернул корректный адрес worker");
    galleryTransitionDone = true;
    window.location.href = url;
  } catch (error) {
    galleryTransitionDone = false;
    $("#library-error").textContent = error.message;
    await refreshLibraryControl();
  } finally {
    libraryOperationInProgress = false;
    if (!galleryTransitionDone) {
      gallerySwitching = false;
      setGalleryControlsBusy(false);
    }
    confirm.disabled = false;
    confirm.textContent = "Создать";
  }
};

$("#libsManage").onclick = () => {
  if (managerState.ok) {
    // Менеджер — постоянный адрес http://127.0.0.1:8764; его корневой
    // маршрут всегда показывает интерфейс менеджера, даже при работающем
    // worker, поэтому переход корректен в любом состоянии.
    window.open(MANAGER_URL + "/", "_blank");
  } else {
    const label = $("#library-status");
    if (label) label.textContent = "Менеджер библиотек недоступен: библиотека запущена без менеджера. Закройте ImageVault и запустите его через «python -m launcher.manager».";
  }
};
$("#libsStop").onclick = async () => {
  if (libraryOperationInProgress) return;
  const confirmed = await askAction({
    title: "Остановить worker?",
    message: "Текущий worker будет остановлен. Страница перестанет отвечать, пока менеджер не запустит библиотеку снова.",
    confirmText: "Остановить",
    danger: true
  });
  if (!confirmed) return;
  try {
    await managerApi("/stop", { method: "POST" });
    status("Worker остановлен");
  } catch (error) {
    status("Не удалось остановить worker: " + error.message);
  }
  await refreshLibraryControl();
};

$("#btnAbout").onclick = () => { openAbout(); };
function openAbout() {
  const volCount = volumeCache.current.length;
  $("#aboutBody").innerHTML =
    "<h3>ImageVault V2</h3>" +
    "<p>Локальная библиотека изображений: каталог, полнотекстовый поиск по имени и OCR, " +
    "семантический поиск по описанию и визуальный поиск по образцу.</p>" +
    "<p class=\"hint\">Библиотека: " + esc(searchLibraryLabel() || "—") +
    " · носителей: " + volCount +
    " · менеджер: " + (managerState.ok ? "подключён" : "недоступен") + "</p>" +
    "<p class=\"hint\">Все данные хранятся на этой машине. Интерфейс не отправляет изображения во внешние сервисы.</p>";
  openOv("ovAbout");
}

// ===== Блокировка контролов на время переключения =====

const GALLERY_CONTROL_IDS = ["fSort", "fStatus", "fDir", "pgPrev", "pgNext",
  "semantic-limit", "qInput", "qClear", "qGo",
  "image-query-btn", "selPage", "selClear", "selOcr", "selVec"];
function setGalleryControlsBusy(busy) {
  for (const id of GALLERY_CONTROL_IDS) {
    const el = $("#" + id);
    if (el) el.disabled = busy;
  }
  if (!busy) {
    $("#fDir").textContent = G.direction === "asc" ? "↑" : "↓";
    const pages = Math.max(1, Math.ceil(G.total / G.pageSize));
    $("#pgPrev").disabled = G.page <= 1;
    $("#pgNext").disabled = G.page >= pages;
    updateSelBar();
  }
}
function setLibraryControlsBusy(busy) {
  for (const id of ["navAddDisk", "navWizard", "createLib", "newLibName", "newLibDir"]) {
    const el = $("#" + id);
    if (el) el.disabled = busy;
  }
}

// ===== Состояние галереи =====

const G = { page: 1, pageSize: 60, total: 0, items: [], selection: new Set(),
            prefix: "", rootId: "", rootPath: "", volumeId: "",
            viewMode: "images", direction: "asc", expVolumes: new Set() };

// Единый токен навигационной операции (navSeq). Каждая смена состояния
// навигации (том, корень, папка, режим просмотра, фильтры, восстановление
// при старте) начинает новую операцию и получает новый токен. Токен
// передаётся через всю цепочку загрузки; устаревший ответ отбрасывается
// полностью: он не меняет ни DOM, ни G.*, ни текущий список изображений.
let navSeq = 0;
function beginNav() { return ++navSeq; }
function navStale(token) { return token !== navSeq; }

// Блокировка переключения: gallerySwitching выставляется вызывающим ДО
// первого await; galleryTransitionDone означает, что переход подготовлен.
// Все пути пользовательского изменения состояния галереи обёрнуты в
// onGalleryChange: под блокировкой новые изменения не запускаются, а идущие
// цепочки регистрируются в galleryNavInFlight — flushGalleryState дожидается
// их завершения перед формированием payload.
const galleryNavInFlight = new Set();
function galleryLocked() { return gallerySwitching || galleryTransitionDone; }
function onGalleryChange(handler) {
  return async (...args) => {
    if (galleryLocked()) return;
    const running = handler(...args);
    galleryNavInFlight.add(running);
    try { return await running; }
    finally { galleryNavInFlight.delete(running); }
  };
}

// Сброс выделения при смене контекста просмотра (том, корень, папка, режим
// просмотра): массовые операции не должны случайно применяться к
// изображениям, выбранным в прежнем контексте.
function clearGallerySelection() {
  G.selection.clear();
  syncSelectionMarks();
  updateSelBar();
}

function syncSelectionMarks() {
  document.querySelectorAll("#grid .card[data-id]").forEach(c => {
    const sel = G.selection.has(c.dataset.id);
    c.classList.toggle("sel", sel);
    const chk = c.querySelector(".chk");
    if (chk) chk.textContent = sel ? "✓" : "";
  });
}

function updateSelBar() {
  const count = G.selection.size;
  $("#selBar").hidden = count === 0;
  $("#selBar").classList.toggle("hidden", count === 0);
  $("#selCount").textContent = count + " выбрано";
  $("#selElig").textContent = count > 500 ? "· превышен лимит 500 за задание" : "";
  $("#selOcr").disabled = count === 0 || count > 500;
  $("#selVec").disabled = count === 0 || count > 500;
  $("#selClear").disabled = count === 0;
  const pageHasUnselected = G.items.some(it =>
    it.volume_status === "online" && it.scan_status === "ok" && !G.selection.has(it.id));
  const pageFullySelected = G.items.length &&
    G.items.every(it => G.selection.has(it.id) || it.volume_status !== "online" || it.scan_status !== "ok");
  $("#selPage").disabled = count >= 500 || !pageHasUnselected;
  $("#selPage").textContent = pageFullySelected
    ? "Страница выбрана" : (count >= 500 ? "Лимит 500 выбран" : "Выбрать страницу");
}

function eligibleForSelection(it) {
  return it.volume_status === "online" && it.scan_status === "ok";
}

async function runBulkImageJob(kind) {
  const imageIds = Array.from(G.selection);
  if (!imageIds.length) return;
  if (imageIds.length > 500) {
    status("За одно пакетное задание можно отправить не более 500 изображений.");
    return;
  }
  const isOCR = kind === "ocr";
  const button = isOCR ? $("#selOcr") : $("#selVec");
  const label = isOCR ? "OCR" : "Embeddings";
  button.disabled = true;
  try {
    const result = await api(isOCR ? "/api/ocr/images" : "/api/embeddings/images", {
      method: "POST", json: { image_ids: imageIds }
    });
    G.selection.clear();
    syncSelectionMarks();
    updateSelBar();
    status(label + " поставлен в очередь для " + imageIds.length +
      " изображений · задание " + String(result.job_id || "").slice(0, 8));
    loadJobs().catch(() => {});
  } catch (e) {
    status("Не удалось поставить задание в очередь: " + e.message);
  } finally {
    button.disabled = false;
    updateSelBar();
  }
}

$("#selOcr").onclick = () => runBulkImageJob("ocr");
$("#selVec").onclick = () => runBulkImageJob("vec");
$("#selClear").onclick = () => clearGallerySelection();
$("#selPage").onclick = () => {
  let added = 0;
  for (const it of G.items) {
    if (G.selection.size >= 500) break;
    if (eligibleForSelection(it) && !G.selection.has(it.id)) { G.selection.add(it.id); added++; }
  }
  if (added) { syncSelectionMarks(); updateSelBar(); }
};

// ===== Носители: загрузка, выбор, действия =====

async function loadVolumes(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const { items } = await api("/api/volumes");
  if (navStale(token)) return;
  volumeCache.current = items;
  const previousVolume = G.volumeId;
  // Автоматически выбираем первый носитель, если текущего нет в списке
  // (поведение «выберите носитель» заменено на автоматический выбор в
  // новом интерфейсе; сохранённый носитель восстанавливает runGalleryRestore).
  if (items.length && !items.some(v => v.id === G.volumeId)) G.volumeId = items[0].id;
  if (G.volumeId !== previousVolume) clearGallerySelection();
  for (const v of items) {
    try {
      const { items: roots } = await api(`/api/volumes/${v.id}/roots`);
      if (navStale(token)) return;
      volumeRootsCache[v.id] = roots;
    } catch { volumeRootsCache[v.id] = volumeRootsCache[v.id] || []; }
  }
  renderNavTree();
  renderNavSteps();
  renderCrumb();
  return items;
}

async function loadRoots(token, preferredRootId) {
  if (token === undefined) token = navSeq;
  if (!G.volumeId) { G.rootId = ""; G.rootPath = ""; return []; }
  let roots = volumeRootsCache[G.volumeId];
  if (roots === undefined) {
    const { items } = await api("/api/volumes/" + G.volumeId + "/roots");
    if (token !== undefined && navStale(token)) return items;
    volumeRootsCache[volumeKeySafe(G.volumeId)] = items;
    renderNavTree();
  }
  roots = volumeRootsCache[G.volumeId];
  const preferred = preferredRootId !== undefined ? preferredRootId : G.rootId;
  const previousRoot = G.rootId;
  const root = roots.find(r => r.id === preferred) || (roots.length === 1 ? roots[0] : null);
  if (root) {
    G.rootId = selectedRootId(root);
    G.rootPath = root.relative_path || "";
    if (!G.prefix || (G.rootPath && !(G.prefix === G.rootPath || G.prefix.startsWith(G.rootPath + "/")))) G.prefix = G.rootPath;
  } else {
    G.rootId = ""; G.rootPath = ""; G.prefix = "";
  }
  if (G.rootId !== previousRoot) clearGallerySelection();
  renderNavTree();
  return roots;
}
function volumeKeySafe(id) { return id; }
function selectedRootId(root) { return root.id; }

async function navSelectVolume(vid) {
  if (galleryLocked()) return;
  if (G.volumeId === vid) return;
  const token = beginNav();
  clearGallerySelection();
  G.volumeId = vid;
  G.rootId = ""; G.rootPath = ""; G.prefix = "";
  G.expVolumes.add(vid);
  G.page = 1;
  renderNavTree();
  try {
    await loadRoots(token);
    if (navStale(token)) return;
    renderCrumb();
    await loadGalleryContent(token);
  } catch (e) { status(e.message); }
}

async function navSelectRoot(rid) {
  if (galleryLocked()) return;
  const roots = volumeRootsCache[G.volumeId] || [];
  const root = roots.find(r => r.id === rid);
  if (!root || G.rootId === rid) return;
  const token = beginNav();
  clearGallerySelection();
  G.rootId = root.id;
  G.rootPath = root.relative_path || "";
  G.prefix = G.rootPath;
  G.page = 1;
  renderNavTree();
  try {
    renderCrumb();
    await loadGalleryContent(token);
  }
  catch (e) { status(e.message); }
}

$("#navTree").onclick = async e => {
  if (galleryLocked()) return;
  const btn = e.target.closest("[data-nact]");
  if (btn) {
    e.stopPropagation();
    if (btn.disabled) return;
    try { await handleNavAction(btn.dataset.nact, btn); }
    catch (err) { status(err.message); }
    return;
  }
  const rootRow = e.target.closest(".ti[data-root]");
  if (rootRow) { navSelectRoot(rootRow.dataset.root); return; }
  const volRow = e.target.closest(".ti[data-vol]");
  if (volRow) navSelectVolume(volRow.dataset.vol);
};

async function handleNavAction(act, el) {
  const vid = el.dataset.vid || "";
  const rid = el.dataset.rid || "";
  if (act === "addroot") {
    const result = await api(`/api/volumes/${vid}/roots/pick`, { method: "POST" });
    if (result.cancelled) return;
    const count = (result.added || []).length;
    const skipped = (result.skipped || []).length;
    status("Добавлено папок: " + count + (skipped ? "; уже были подключены: " + skipped : ""));
    await loadVolumes();
    return;
  }
  if (act === "addroot-full") {
    await api(`/api/volumes/${vid}/roots`, { method: "POST", json: { relative_path: "" } });
    status("Весь носитель добавлен в каталог");
    await loadVolumes();
    return;
  }
  if (act === "rebind") {
    const vol = volumeCache.current.find(v => v.id === vid);
    const p = await askAction({
      title: "Перепривязать носитель",
      message: "Укажите новый путь к тому же физическому носителю. Не выбирайте другой диск с похожим содержимым.",
      confirmText: "Перепривязать",
      inputLabel: "Новый путь к носителю",
      inputValue: (vol && vol.anchor) || "",
      placeholder: "Например, E:\\"
    });
    if (p) {
      await api(`/api/volumes/${vid}/rebind`, { method: "POST", json: { path: p } });
      await loadVolumes();
      status("Носитель перепривязан");
    }
    return;
  }
  if (act === "scan") {
    if (el.dataset.full === "1") {
      const anchor = el.dataset.anchor || "корень носителя";
      const isLikelySystemDrive = /^[A-Za-z]:\\?$/.test(anchor) && anchor[0].toUpperCase() === "C";
      const warning = isLikelySystemDrive
        ? "\n\n⚠ ВНИМАНИЕ: это корень диска C:. Если это системный диск, сканирование может затронуть огромное количество системных и служебных файлов."
        : "";
      const confirmed = await askAction({
        title: "Сканирование всего носителя",
        message: `Будет выполнен обход всего корня ${anchor}. Это может занять значительное время и поставить в очередь большое количество миниатюр. Оригинальные файлы не изменяются. Исключения и ограничения доступа применяются по настройкам ImageVault.${warning}\n\nПродолжить?`,
        confirmText: "Запустить сканирование",
        danger: isLikelySystemDrive
      });
      if (!confirmed) return;
    }
    const { job_id } = await api(`/api/roots/${rid}/scan`, { method: "POST" });
    activeScans.set(rid, job_id);
    status("Сканирование запущено…");
    await loadVolumes();
    watchScan(rid, job_id).catch(err => status("Не удалось отследить сканирование: " + err.message));
    return;
  }
  if (act === "toggle-root") {
    const enabled = el.dataset.enabled !== "1";
    await api(`/api/volumes/roots/${rid}`, { method: "PATCH", json: { enabled } });
    await loadVolumes();
    status(enabled ? "Папка включена для сканирования" : "Папка исключена из сканирования");
    return;
  }
  if (act === "remove-root") {
    const preview = await api(`/api/volumes/roots/${rid}/cleanup-preview`);
    const label = preview.relative_path ? "/" + preview.relative_path : "весь носитель";
    const message = `Убрать папку ${label} из каталога?\nИз каталога будут удалены записи для ${preview.image_count} изображений и их миниатюры. Оригинальные файлы и сама папка на диске останутся нетронутыми.`;
    if (!await askAction({ title: "Убрать папку из каталога", message, confirmText: "Убрать из каталога", danger: true })) return;
    const result = await api(`/api/volumes/roots/${rid}`, { method: "DELETE" });
    if (G.rootId === rid) { G.rootId = ""; G.rootPath = ""; G.prefix = ""; }
    status(`Убрано из каталога: ${result.deleted_images} изображений; миниатюр удалено: ${result.deleted_thumbnails}.`);
    await loadVolumes();
    const token = beginNav();
    try {
      await loadRoots(token);
      renderCrumb();
      await loadGalleryContent(token);
    } catch (e) { status(e.message); }
    return;
  }
  if (act === "ocr") {
    const { job_id } = await api(`/api/roots/${rid}/ocr`, { method: "POST" });
    status("OCR поставлен в очередь · задание " + String(job_id).slice(0, 8));
    loadJobs().catch(() => {});
    return;
  }
}

// ===== Режим просмотра, сортировка, фильтры, пагинация =====

function applyGalleryViewMode(mode) {
  G.viewMode = mode;
  document.querySelectorAll("#modeSeg button").forEach(b =>
    b.classList.toggle("on", b.dataset.m === mode));
  // Единое представление содержимого: рабочая область — сетка #grid в обоих
  // режимах. В режиме «Папки» она содержит плитки папок и изображения
  // текущей папки одновременно; отдельная область #folders не используется.
  $("#folders").classList.add("hidden");
  $("#grid").classList.remove("hidden");
  document.querySelector(".pager").hidden = false;
  // C3d: фильтр состояния и сортировка принадлежат списку изображений;
  // список видео всегда упорядочен по имени, фильтров не имеет.
  const imgMode = mode !== "videos";
  $("#fStatus").hidden = !imgMode;
  $("#fSort").hidden = !imgMode;
  $("#fDir").hidden = !imgMode;
}

document.querySelectorAll("#modeSeg button").forEach(b => {
  b.onclick = onGalleryChange(async () => {
    const m = b.dataset.m === "folders" ? "folders"
      : b.dataset.m === "videos" ? "videos" : "images";
    if (m === G.viewMode) return;
    const token = beginNav();
    clearGallerySelection();
    G.page = 1;
    applyGalleryViewMode(m);
    try {
      if (m === "folders") await loadRoots(token);
      await loadGalleryContent(token);
    } catch (e) { status(e.message); }
  });
});

$("#fSort").onchange = onGalleryChange(async () => {
  const token = beginNav(); G.page = 1;
  try { await loadImages(token); } catch (e) { status(e.message); }
});
$("#fStatus").onchange = onGalleryChange(async () => {
  const token = beginNav(); G.page = 1;
  try { await loadImages(token); } catch (e) { status(e.message); }
});
$("#fDir").onclick = onGalleryChange(async () => {
  G.direction = G.direction === "asc" ? "desc" : "asc";
  $("#fDir").textContent = G.direction === "asc" ? "↑" : "↓";
  const token = beginNav(); G.page = 1;
  try { await loadImages(token); } catch (e) { status(e.message); }
});

$("#pgPrev").onclick = onGalleryChange(async () => { if (G.page > 1) { G.page--; await loadGalleryContent(); } });
$("#pgNext").onclick = onGalleryChange(async () => { if (G.page * G.pageSize < G.total) { G.page++; await loadGalleryContent(); } });
$("#pgExport").onclick = () => {
  if (SEARCH.snapshot) downloadSearchJSON();
  else status("Экспорт доступен после выполнения поиска.");
};

$("#crumb").onclick = onGalleryChange(async e => {
  const c = e.target.closest(".c[data-prefix]");
  if (!c || c.classList.contains("cur")) return;
  const token = beginNav();
  clearGallerySelection();
  G.prefix = c.dataset.prefix;
  G.page = 1;
  try {
    await loadGalleryContent(token);
  } catch (e) { status(e.message); }
});

// Плитки папок рисуются в едином содержимом рабочей области: переход в
// папку обновляет путь и содержимое центральной области (loadImages
// рисует папки и изображения текущей папки вместе).
$("#grid").onclick = onGalleryChange(async e => {
  const tile = e.target.closest(".ftile[data-prefix]");
  if (!tile) return;
  const token = beginNav();
  clearGallerySelection();
  G.prefix = tile.dataset.prefix;
  G.page = 1;
  try { await loadImages(token); } catch (err) { status(err.message); }
});

// ===== Папки: единое содержимое папки =====

// Список непосредственных вложенных папок текущей папки. Ошибка не
// фатальна: изображения всё равно рисуются, сообщения нет — плитки
// просто отсутствуют.
async function loadFoldersData(token) {
  const p = new URLSearchParams({ volume_id: G.volumeId, root_id: G.rootId });
  if (G.prefix) p.set("prefix", G.prefix);
  try {
    const r = await api("/api/images/folders?" + p);
    return (r && r.items) || [];
  } catch (e) {
    if (!navStale(token)) status("Не удалось загрузить список папок: " + e.message);
    return null;
  }
}

// Плитка папки для единого содержимого: те же классы, что и в прежней
// области #folders, поэтому стили не меняются.
function folderTile(f) {
  const name = (f.name || (f.path || "").split("/").filter(Boolean).pop() || f.path);
  const labels = { missing: "не найдена", offline: "оффлайн", empty: "все прежние изображения отсутствуют" };
  const el = document.createElement("div");
  el.className = "ftile";
  el.dataset.prefix = f.path;
  const st = labels[f.availability]
    ? ' <span class="tag warn">' + esc(labels[f.availability]) + "</span>" : "";
  el.innerHTML = '<div class="t">📁 ' + esc(name) + st + "</div>" +
    '<div class="m">/' + esc(f.path) + "</div>";
  return el;
}

async function loadFolders(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  // Плитки папок рисуются вместе с изображениями в loadImages (единое
  // содержимое папки); отдельная область #folders больше не заполняется,
  // здесь остаются только хлебные крошки.
  renderCrumb();
}

// ===== Изображения: загрузка и отрисовка =====

function galleryQueryParams() {
  // Текущая выборка для /api/images и /api/gallery/rank: те же условия,
  // что и у list_images, включая направление (когда оно отлично от asc).
  const p = new URLSearchParams({ page: G.page, page_size: G.pageSize, order: $("#fSort").value });
  p.set("volume_id", G.volumeId);
  if (G.direction && G.direction !== "asc") p.set("direction", G.direction);
  if (G.prefix) p.set("prefix", G.prefix);
  if ($("#fStatus").value) p.set("status", $("#fStatus").value);
  return p;
}

function selectHasOption(sel, value) {
  const opts = sel.options || [];
  for (let i = 0; i < (opts.length || 0); i++) {
    if (opts[i] && opts[i].value === value) return true;
  }
  return false;
}

function galleryPayload() {
  const payload = {
    version: GALLERY_STATE_VERSION,
    volume_id: G.volumeId || null,
    root_id: G.rootId || null,
    prefix: G.prefix || "",
    // Бэкенд хранит режим просмотра как "all" | "folders"; во фронте —
    // "images" | "folders". Соответствие устанавливается здесь.
    view_mode: G.viewMode === "folders" ? "folders" : "all",
    order: $("#fSort").value || "name",
    direction: G.direction,
    status: $("#fStatus").value || "",
    q: "",
    anchor_image_id: galleryAnchor.imageId,
    anchor_offset_px: galleryAnchor.offsetPx,
    // Состояние поиска «модель C» (режим, запрос, участие образца, образец).
    // Снимок результатов поиска сюда не входит: он пересобирается запуском.
    search_mode: SEARCH.mode,
    search_q: (SEARCH.q || "").trim().slice(0, 200),
    search_with_sample: !!(SEARCH.withSample && SEARCH.sample),
    sample: SEARCH.sample ? { image_id: SEARCH.sample.image_id, name: SEARCH.sample.name } : null,
  };
  // Активная вкладка: интерфейс V2 одноэкранный, значение всегда «gallery».
  if (galleryRestored) payload.active_tab = "gallery";
  return payload;
}

function galleryStateWorthSaving() {
  // Сохранённое состояние восстановлено либо у галереи есть реальный
  // контекст просмотра (выбранный носитель). Иначе снимок дефолтный/пустой
  // и только затрёт сохранённое состояние.
  return galleryRestored || !!G.volumeId;
}

function scheduleGallerySave() {
  if (!AUTHED || !gallerySaveReady || galleryRestoreRunning) return;
  if (!galleryStateWorthSaving()) return;
  if (gallerySaveTimer) clearTimeout(gallerySaveTimer);
  gallerySaveTimer = setTimeout(() => {
    gallerySaveTimer = null;
    gallerySaveQueue = gallerySaveQueue.then(() => putGalleryState())
      .catch(() => {});
  }, GALLERY_SAVE_DEBOUNCE_MS);
}

async function putGalleryState() {
  await api("/api/gallery/state", { method: "PUT", json: galleryPayload() });
}

async function flushGalleryState() {
  // Ждём идущие пользовательские цепочки, затем выполняем гарантированный PUT
  // с последним полностью согласованным состоянием.
  await galleryRestorePromise;
  for (;;) {
    const pending = Array.from(galleryNavInFlight);
    if (!pending.length) break;
    await Promise.allSettled(pending);
  }
  if (gallerySaveTimer) { clearTimeout(gallerySaveTimer); gallerySaveTimer = null; }
  await queuePut();
}
async function queuePut() {
  if (!galleryStateWorthSaving()) return;
  await api("/api/gallery/state", { method: "PUT", json: galleryPayload() });
}

window.addEventListener("pagehide", () => {
  if (!AUTHED || !gallerySaveReady || galleryTransitionDone) return;
  if (!galleryStateWorthSaving()) return;
  const blob = JSON.stringify(galleryPayload());
  try {
    fetch("/api/gallery/state", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: blob,
      keepalive: true,
    });
  } catch {}
});

let galleryRestored = false;        // начальное восстановление завершено хотя бы раз
let galleryRestoreRunning = false;  // начальное восстановление сейчас выполняется
let galleryRestorePromise = null;   // промис текущего восстановления (его ждёт переключение)
let gallerySaveReady = false;       // сохранение разрешено
let galleryTransitionDone = false;  // переход к другой библиотеке подготовлен
let gallerySwitching = false;       // переключение выполняется: блокирует все пользовательские изменения галереи
let galleryAnchorHold = false;      // во время восстановления якорем владеет restoreGalleryState
let galleryAnchor = { imageId: null, offsetPx: 0 };
let gallerySaveTimer = null;
let gallerySaveQueue = Promise.resolve();
let galleryScrollBound = false;

const GALLERY_SAVE_DEBOUNCE_MS = 400;
const GALLERY_STATE_VERSION = 1;
const GALLERY_MAX_Q = 200;

function updateGalleryAnchorFromViewport() {
  const wrap = $("#gwrap");
  if (!wrap) return;
  const cards = document.querySelectorAll("#grid .card[data-id]");
  const wrapTop = wrap.getBoundingClientRect().top;
  for (let i = 0; i < cards.length; i++) {
    const rect = cards[i].getBoundingClientRect();
    if (rect.bottom > wrapTop) {
      galleryAnchor = { imageId: cards[i].dataset.id || "", offsetPx: Math.round(rect.top - wrapTop) };
      return;
    }
  }
}

function scrollToGalleryAnchor() {
  const wrap = $("#gwrap");
  const cards = document.querySelectorAll("#grid .card[data-id]");
  for (let i = 0; i < cards.length; i++) {
    if (cards[i].dataset.id === galleryAnchor.imageId) {
      const wrapTop = wrap.getBoundingClientRect().top;
      const target = wrap.scrollTop + cards[i].getBoundingClientRect().top - wrapTop - (galleryAnchor.offsetPx || 0);
      wrap.scrollTop = Math.max(0, Math.round(target));
      return;
    }
  }
}

function bindGalleryScrollSave() {
  if (galleryScrollBound) return;
  galleryScrollBound = true;
  $("#gwrap").addEventListener("scroll", () => {
    if (!AUTHED || !gallerySaveReady || galleryRestoreRunning) return;
    updateGalleryAnchorFromViewport();
    scheduleGallerySave();
  }, { passive: true });
}

function enableGallerySaving() {
  // Открывает разрешение на сохранение и привязывает сохранение по прокрутке.
  // Вызывается и после успешного восстановления, и после прерванного
  // навигацией — сохранение не должно оставаться заблокированным до конца
  // сессии.
  gallerySaveReady = true;
  bindGalleryScrollSave();
}

function abandonGalleryRestore() {
  galleryRestoreRunning = false;
  gallerySaveReady = true; // прерванное восстановление не блокирует сохранение
  bindGalleryScrollSave();
}

async function restoreGalleryState() {
  // Начальное восстановление состояния галереи: сохранённые носитель, корень,
  // папка, сортировка, статус, условия поиска и якорь прокрутки. Токен делает
  // всю цепочку отменяемой: новый beginNav() (например, клик по навигатору
  // во время восстановления) отменяет восстановление без гонки с действием
  // пользователя.
  galleryRestoreRunning = true;
  galleryRestorePromise = (async () => {
    const token = beginNav();
    try { await runGalleryRestore(token); }
    catch { /* восстановление не критично: остаётся дефолтный вид */ }
    finally { galleryRestoreRunning = false; }
  })();
  return galleryRestorePromise;
}

async function runGalleryRestore(token) {
  let saved = null;
  try { saved = await api("/api/gallery/state"); } catch { saved = null; }
  if (navStale(token)) return abandonGalleryRestore();
  if (!saved || typeof saved !== "object" || Array.isArray(saved)) saved = {};

  // 1. Носитель: сохранённый, если он ещё есть в списке; иначе первый.
  const volumes = (await loadVolumes(token)) || [];
  if (navStale(token)) return abandonGalleryRestore();
  if (volumes.length) {
    const volume = volumes.find(v => v.id === saved.volume_id) || volumes[0];
    G.volumeId = volume.id;
  }

  // 2. Корень и префикс. Сохранённый корень восстанавливается, только если он
  // существует; префикс остаётся, только если принадлежит корню.
  G.rootId = typeof saved.root_id === "string" ? saved.root_id : "";
  G.rootPath = ""; G.prefix = "";
  await loadRoots(token, G.rootId || undefined);
  if (navStale(token)) return abandonGalleryRestore();
  if (typeof saved.prefix === "string" && G.rootId && G.rootPath &&
      (saved.prefix === G.rootPath || saved.prefix.startsWith(G.rootPath + "/"))) {
    G.prefix = saved.prefix;
  }
  renderCrumb();

  // 3. Режим просмотра: «папки» сохраняются, только если корень реально
  // остался; иначе — «изображения».
  let viewMode = saved.view_mode === "folders" ? "folders" : "images";
  if (viewMode === "folders" && !G.rootId) viewMode = "images";
  applyGalleryViewMode(viewMode);

  // 4. Сортировка, направление, фильтр состояния.
  const orderSel = $("#fSort");
  if (typeof saved.order === "string" && selectHasOption(orderSel, saved.order)) orderSel.value = saved.order;
  const statusSel = $("#fStatus");
  if (typeof saved.status === "string" && selectHasOption(statusSel, saved.status)) statusSel.value = saved.status;
  G.direction = saved.direction === "desc" ? "desc" : "asc";
  $("#fDir").textContent = G.direction === "asc" ? "↑" : "↓";

  // 4b. Условия поиска «модель C» (режим, запрос, участие образца, образец)
  // и глобальный образец. Восстанавливаются живые условия; снимок результатов
  // не восстанавливается — он пересобирается первым runSearch.
  applySearchCriteria(saved);
  loadGlobalSample();

  // 5. Якорь прокрутки: ранг → страница. Сам якорь применяется после отрисовки.
  galleryAnchor = { imageId: null, offsetPx: 0 };
  let page = 1;
  const anchorId = typeof saved.anchor_image_id === "string" ? saved.anchor_image_id : null;
  let anchorCleared = false;
  if (anchorId && G.volumeId) {
    const rp = galleryQueryParams();
    rp.set("image_id", anchorId);
    let rank = null;
    try { rank = (await api("/api/gallery/rank?" + rp)).rank; } catch { rank = null; }
    if (navStale(token)) return abandonGalleryRestore();
    if (typeof rank === "number" && rank >= 0) {
      page = Math.floor(rank / G.pageSize) + 1;
      galleryAnchor = { imageId: anchorId, offsetPx: Number(saved.anchor_offset_px) || 0 };
    } else {
      anchorCleared = true;
    }
  }
  G.page = page;

  // 6. Загрузка и прокрутка. Во время этого окна якорем владеет восстановление.
  galleryAnchorHold = true;
  try {
    if (viewMode === "folders") await loadFolders(token);
    await loadImages(token);
    if (navStale(token)) return abandonGalleryRestore();
    scrollToGalleryAnchor();
  } finally {
    galleryAnchorHold = false;
  }

  // 7. Завершение: сохранение разрешено; неактуальный якорь очищается
  // на сервере следующим сохранением.
  galleryRestored = true;
  enableGallerySaving();
  if (anchorCleared) scheduleGallerySave();
}

// ===== Изображения: загрузка и отрисовка =====

function renderPager() {
  const pages = Math.max(1, Math.ceil(G.total / G.pageSize));
  $("#pgInfo").textContent = G.total ? G.page + " / " + pages + " · всего " + G.total : "—";
  $("#pgPrev").disabled = G.page <= 1;
  $("#pgNext").disabled = G.page >= pages;
}

// Задержка одинарного клика по карточке галереи: должна превышать интервал
// между двумя click-событиями двойного клика (обычно < 250 мс).
const CARD_CLICK_DELAY_MS = 250;

// Отложенные таймеры одинарного клика по карточкам текущей отрисовки.
// При обновлении сетки (innerHTML = "") карточки заменяются, но уже
// запущенный setTimeout продолжает жить: без отмены он открыл бы Inspector
// с изображением из прежнего набора. takeCardClickTimers возвращает
// накопленные таймеры и очищает список; вызывающий обязан их отменить.
// dropCardClickTimer удаляет идентификатор сработавшего или отменённого
// таймера, чтобы реестр не накапливал устаревшие записи.
let cardClickTimers = [];
function takeCardClickTimers() {
  const timers = cardClickTimers;
  cardClickTimers = [];
  return timers;
}
function dropCardClickTimer(id) {
  const i = cardClickTimers.indexOf(id);
  if (i >= 0) cardClickTimers.splice(i, 1);
}

// Общая обвязка кликов карточки: одинаковый клик открывает инспектор с
// задержкой CARD_CLICK_DELAY_MS, двойной — просмотрщик, Ctrl/Meta+клик —
// просмотрщик сразу. Браузер при двойном клике присылает два события click
// перед dblclick, поэтому одинарный клик откладывается на таймер: если
// приходит второй click или dblclick, отложенный открываемый инспектора
// отменяется. Используется и галереей (loadImages), и выдачей поиска
// (renderSearchResults); таймеры обеих отрисовок живут в одном реестре
// cardClickTimers и отменяются при замене сетки.
//   getItem()    — элемент, который откроет Инспектор;
//   viewerTarget() — { items, index } для просмотра: список и индекс элемента.
function bindCardClicks(card, it, getItem, viewerTarget) {
  card.clickTimer = null;
  // Отмена отложенного таймера карточки: clearTimeout + удаление
  // идентификатора из реестра cardClickTimers.
  const clearCardClickTimer = () => {
    if (!card.clickTimer) return;
    clearTimeout(card.clickTimer);
    dropCardClickTimer(card.clickTimer);
    card.clickTimer = null;
  };
  card.onclick = event => {
    if (event.ctrlKey || event.metaKey) {
      clearCardClickTimer();
      const t = viewerTarget();
      openViewer(t.items[t.index], t.index, t.items);
      return;
    }
    clearCardClickTimer();
    card.clickTimer = setTimeout(() => {
      dropCardClickTimer(card.clickTimer);
      card.clickTimer = null;
      setInspector(getItem());
    }, CARD_CLICK_DELAY_MS);
    // Таймер хранится в списке текущей отрисовки: при обновлении сетки
    // (замена innerHTML) вызывающий отменяет все накопленные таймеры.
    cardClickTimers.push(card.clickTimer);
  };
  card.ondblclick = event => {
    clearCardClickTimer();
    if (event.ctrlKey || event.metaKey) return; // просмотрщик уже открыт Ctrl-кликом
    const t = viewerTarget();
    openViewer(t.items[t.index], t.index, t.items);
  };
}

async function loadImages(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const grid = $("#grid");
  if (!G.volumeId) {
    G.items = []; G.total = 0;
    grid.innerHTML = '<div class="empty"><div class="big">🗀</div>Носители не зарегистрированы.' +
      '<div class="go"><button class="btn" id="emptyGo" type="button">Зарегистрировать носитель</button></div></div>';
    const go = $("#emptyGo");
    if (go) go.onclick = () => openWizard();
    renderPager();
    return;
  }
  if (G.viewMode === "folders" && !G.rootId) {
    G.items = []; G.total = 0;
    grid.innerHTML = '<div class="empty"><div class="big">🗀</div>Выберите папку каталога в навигаторе.</div>';
    renderPager();
    return;
  }
  let data;
  // Единое представление содержимого папки: в режиме «Папки» плитки папок
  // и изображения загружаются одновременно и рисуются в одной области.
  const foldersMode = G.viewMode === "folders";
  const foldersPromise = foldersMode ? loadFoldersData(token) : Promise.resolve(null);
  try { data = await api("/api/images?" + galleryQueryParams()); }
  catch (e) {
    if (navStale(token)) return;
    grid.innerHTML = '<div class="empty"><div class="big err">' + esc(e.message) + "</div></div>";
    return;
  }
  if (navStale(token)) return;
  const folders = await foldersPromise;
  if (navStale(token)) return;
  G.items = data.items || [];
  G.total = data.total || 0;
  // Карточки будут заменены: отменяем отложенные одинарные клики по старым,
  // иначе их таймеры откроют Inspector с изображениями прежней галереи.
  takeCardClickTimers().forEach(t => clearTimeout(t));
  grid.innerHTML = "";
  if (foldersMode && folders) {
    for (const f of folders) grid.appendChild(folderTile(f));
  }
  if (!G.items.length) {
    let message;
    if ($("#fStatus").value) {
      message = "Ничего не найдено. Измените фильтры.";
    } else if (foldersMode) {
      // Плитки папок уже нарисованы: сообщение нужно только действительно
      // пустой папке, а не «вместо содержимого папки».
      message = (folders && folders.length)
        ? ""
        : (G.prefix
            ? "Папка пуста."
            : "В каталоге пока нет изображений. Добавьте корни и выполните сканирование.");
    } else {
      message = "В каталоге пока нет изображений. Добавьте корни и выполните сканирование.";
    }
    if (message) {
      grid.innerHTML = '<div class="empty"><div class="big">🗀</div>' + esc(message) + "</div>";
    }
    renderPager();
    if (AUTHED && gallerySaveReady && !galleryRestoreRunning && !galleryAnchorHold) scheduleGallerySave();
    return;
  }
  for (let i = 0; i < G.items.length; i++) {
    const it = G.items[i];
    const card = document.createElement("div");
    const selected = G.selection.has(it.id);
    const isSample = !!(SEARCH.sample && !SEARCH.sample.global && SEARCH.sample.image_id === it.id);
    card.className = "card" + (selected ? " sel" : "") + (isSample ? " smp" : "");
    card.dataset.id = it.id;
    const thumb = "/api/images/" + it.id + "/thumbnail?v=" + (it.mtime_ns || 0);
    const parent = it.relative_path.includes("/")
      ? it.relative_path.slice(0, it.relative_path.lastIndexOf("/")) : "";
    const statusLabels = { corrupt: "Повреждён", missing: "Не найден", offline: "Оффлайн" };
    const statusBadge = it.scan_status !== "ok" || it.volume_status === "offline"
      ? '<span class="badge' + (it.volume_status === "offline" ? " off" : "") + '">' +
        esc(it.volume_status === "offline" ? "Оффлайн" : (statusLabels[it.scan_status] || it.scan_status)) +
        (it.volume_status === "offline" ? " · нет связи" : "") + "</span>"
      : "";
    card.innerHTML =
      '<span class="chk">' + (selected ? "✓" : "") + "</span>" +
      '<img class="thumb" loading="lazy" src="' + thumb + '" alt="">' +
      statusBadge +
      '<div class="cardacts">' +
      '<button type="button" data-act="similar" title="Найти похожие на это изображение">Похожие</button>' +
      '<button type="button" data-act="sample" title="Использовать как образец">Образец</button>' +
      "</div>" +
      (isSample ? '<span class="smpmark">образец</span>' : "") +
      '<div class="cap" title="' + esc(it.relative_path) + '">' +
      '<div class="nm1">' + esc(it.filename) + "</div>" +
      (parent ? '<div class="mt1">' + esc(parent) + "</div>" : "") +
      "</div>";
    const preview = card.querySelector("img");
    preview.onerror = () => {
      const placeholder = document.createElement("div");
      placeholder.className = "thumb ph";
      placeholder.textContent = "нет миниатюры";
      preview.replaceWith(placeholder);
    };
    card.querySelectorAll(".cardacts button").forEach(btn => {
      btn.onclick = event => {
        event.stopPropagation();
        assignSample(it);
        if (btn.dataset.act === "similar") { setMode("sample"); runSearch(); }
      };
    });
    // Чекбокс выделяет отдельное изображение и не открывает панель или
    // просмотрщик; двойной клик по чекбоксу не всплывает до карточки.
    const chk = card.querySelector(".chk");
    chk.onclick = event => {
      event.stopPropagation();
      if (G.selection.has(it.id)) G.selection.delete(it.id);
      else if (eligibleForSelection(it) && G.selection.size < 500) G.selection.add(it.id);
      syncSelectionMarks();
      updateSelBar();
    };
    chk.ondblclick = event => { event.stopPropagation(); };
    // Одинаковый клик открывает инспектор, двойной — просмотрщик,
    // Ctrl/Meta+клик — просмотрщик сразу. Общая обвязка для галереи и выдачи
    // поиска (см. bindCardClicks).
    bindCardClicks(card, it, () => G.items[i], () => ({ items: G.items.slice(), index: i }));
    grid.appendChild(card);
  }
  renderPager();
  updateSelBar();
  // Завершившуюся отрисовку использует и автосохранение состояния галереи:
  // якорь пересчитывается по реально видимой карточке, отправка — с задержкой.
  // Во время восстановления якорем владеет restoreGalleryState.
  if (AUTHED && gallerySaveReady && !galleryRestoreRunning && !galleryAnchorHold) {
    updateGalleryAnchorFromViewport();
    scheduleGallerySave();
  }
}

// ===== Поиск «модель C» =====
//
// Разделяются три вещи:
//  - живые условия (режим, запрос, участие образца, образец);
//  - снимок фактически использованных условий (SEARCH.snapshot.snapshot);
//  - показанные результаты — всегда снимок последнего runSearch.
// Изменения живых условий НЕ запускают поиск автоматически: они лишь помечают
// результаты маркером «условия изменены». Удаление образца или очистка запроса
// не уничтожают показанные результаты. Единственная точка входа в поиск —
// runSearch (кнопка «Найти» или Enter); явный запуск разрешён и для
// «Найти похожие» из просмотрщика.

const SEARCH = {
  mode: "text",
  q: "",
  withSample: false,   // участие образца в совместном поиске (активность)
  sample: null,        // {image_id, name} — изображение текущей библиотеки
  seq: 0,              // токен последнего запущенного поиска
  snapshot: null,      // {items, label, snapshot:{mode,q,withSample,sampleId,sampleName,sampleGlobal,limit}}
  lastExport: null,
  restoreGen: 0,       // поколение восстановления образца (защита от гонки)
  partialWarning: "",  // предупреждение о частичном отказе источника
};

const SEARCH_PLACEHOLDERS = {
  text: "Имя файла или текст на изображении (OCR)…",
  semantic: "Опишите, что искать (поиск по смыслу)…",
  sample: "Поиск по образцу — текст запроса здесь не участвует",
};

function liveConditions() {
  return {
    mode: SEARCH.mode,
    q: (SEARCH.q || "").trim(),
    withSample: !!(SEARCH.withSample && SEARCH.sample),
    sampleId: SEARCH.sample ? SEARCH.sample.image_id : null,
    sampleName: SEARCH.sample ? SEARCH.sample.name : "",
    // Глобальный образец: хранится вне библиотеки, поиск идёт через
    // /api/sample/similar и работает в любой библиотеке.
    sampleGlobal: !!(SEARCH.sample && SEARCH.sample.global),
  };
}

// Живые условия против снимка последнего запуска — маркер «условия изменены».
// Снимок поиска по файлу («Файл…») условия не имеет: его маркер всегда скрыт.
function updateStaleTag() {
  const s = SEARCH.snapshot;
  const tag = $("#staleTag");
  if (!s || s.snapshot.mode === "image") { tag.hidden = true; return; }
  const live = liveConditions();
  const snap = s.snapshot;
  const stale = live.mode !== snap.mode || live.q !== snap.q ||
    live.withSample !== snap.withSample || live.sampleId !== snap.sampleId ||
    (!!live.sampleGlobal !== !!snap.sampleGlobal);
  tag.hidden = !stale;
}

// Подсказка о том, какие условия участвуют в следующем запуске.
function updateSearchHint() {
  const parts = [];
  if (SEARCH.mode === "text") parts.push("текст «" + (SEARCH.q || "…") + "» (имя + OCR)");
  else if (SEARCH.mode === "semantic") parts.push("описание «" + (SEARCH.q || "…") + "»");
  else parts.push("образец «" + (SEARCH.sample ? SEARCH.sample.name : "…") + "»");
  if (SEARCH.mode !== "sample" && SEARCH.withSample && SEARCH.sample)
    parts.push("образец «" + SEARCH.sample.name + "»");
  if (SEARCH.mode === "sample" && (SEARCH.q || "").trim())
    parts.push("текст «" + SEARCH.q.trim() + "» сохранён, но не участвует");
  $("#qHint").textContent = "Участвуют: " + parts.join(" + ");
}

// Активность образца: в режиме «По образцу» он всегда активен; в совместном
// поиске — по SEARCH.withSample. Нет образца — нет активности и рамки.
function sampleActive() {
  return !!(SEARCH.sample && (SEARCH.mode === "sample" || SEARCH.withSample));
}

function updateSearchUi() {
  document.querySelectorAll("#searchModes button").forEach(b =>
    b.classList.toggle("on", b.dataset.mode === SEARCH.mode));
  const input = $("#qInput");
  input.placeholder = SEARCH_PLACEHOLDERS[SEARCH.mode];
  input.readOnly = SEARCH.mode === "sample";
  // Образец: чип и контур активности (цвет — как у активной кнопки режима).
  $("#smpChip").classList.toggle("hidden", !SEARCH.sample);
  $("#smpThumb").classList.toggle("active", sampleActive());
  updateSearchHint();
  updateStaleTag();
}

// Восстановление условий поиска из сохранённого состояния галереи.
function applySearchCriteria(saved) {
  SEARCH.mode = ["text", "semantic", "sample"].includes(saved.search_mode) ? saved.search_mode : "text";
  const input = $("#qInput");
  input.value = typeof saved.search_q === "string" ? saved.search_q.slice(0, 200) : "";
  SEARCH.q = input.value;
  SEARCH.withSample = saved.search_with_sample === true;
  const sample = saved.sample;
  const hasLocalId = !!(sample && typeof sample === "object" &&
                        typeof sample.image_id === "string" && sample.image_id);
  const hasGlobalName = !!(sample && typeof sample === "object" &&
                           typeof sample.name === "string" && sample.name);
  if (hasLocalId || hasGlobalName) {
    SEARCH.sample = {
      image_id: hasLocalId ? sample.image_id : null,
      name: hasLocalId ? (typeof sample.name === "string" && sample.name ? sample.name : sample.image_id)
                       : sample.name,
      // Образец без локального идентификатора — глобальный (из общего
      // хранилища); его existence-проверка по каталогу не нужна.
      global: !hasLocalId,
    };
    renderSampleThumb();
    if (!hasLocalId) { updateSearchUi(); return; }
    // Проверка существования асинхронная: при 404 чип снимается. Это не
    // запускает и не отменяет поиск — снимок результатов в этот момент пуст.
    // Защита от гонки: пока запрос летит, пользователь мог сменить библиотеку
    // или назначить другой образец — снимаем чип, только если живой образец
    // всё ещё тот же самый и поколение восстановления не сменилось.
    const gen = ++SEARCH.restoreGen;
    const checkedId = SEARCH.sample.image_id;
    api("/api/images/" + encodeURIComponent(checkedId))
      .then(() => {
        if (gen !== SEARCH.restoreGen) return;
        updateSearchUi();
      })
      .catch(() => {
        if (gen !== SEARCH.restoreGen) return;
        if (!SEARCH.sample || SEARCH.sample.image_id !== checkedId) return;
        SEARCH.sample = null; SEARCH.withSample = false;
        renderSampleThumb(); updateSearchUi();
      });
  } else {
    SEARCH.sample = null; SEARCH.withSample = false;
  }
  updateSearchUi();
}

// Кэш изображения глобального образца: ключ — (name, created_at) версии,
// устаревший object URL освобождается, чтобы не накапливать утечки.
let globalSampleBlobUrl = null;
let globalSampleBlobKey = "";

// Загружает байты глобального образца из /api/sample/image и возвращает
// blob-URL (или "" если образца нет / файл повреждён — запасной вид).
// Сетевая ошибка — исключение; состояние образца не меняется.
async function ensureGlobalSampleImage() {
  if (!SEARCH.sample || !(SEARCH.sample.global && !SEARCH.sample.image_id)) return "";
  const data = await api("/api/sample");
  const meta = data && data.sample;
  const key = meta && typeof meta.name === "string"
    ? meta.name + "|" + (meta.created_at || "")
    : (SEARCH.sample.name || "");
  if (globalSampleBlobUrl && globalSampleBlobKey === key) return globalSampleBlobUrl;
  const resp = await fetch("/api/sample/image");
  if (resp.status === 404) return "";
  if (!resp.ok) throw new Error("HTTP " + resp.status);
  const blob = await resp.blob();
  if (globalSampleBlobUrl) URL.revokeObjectURL(globalSampleBlobUrl);
  globalSampleBlobUrl = URL.createObjectURL(blob);
  globalSampleBlobKey = key;
  return globalSampleBlobUrl;
}

function renderSampleThumb() {
  const img = $("#smpThumb");
  if (!SEARCH.sample) { img.removeAttribute("src"); return; }
  $("#smpName").textContent = SEARCH.sample.name;
  if (SEARCH.sample.global && !SEARCH.sample.image_id) {
    // Глобальный образец: изображение берётся из общего хранилища. Пока не
    // загружено (или при 404) показываем происхождение образца — запасной вид.
    img.removeAttribute("src");
    img.style.visibility = "hidden";
    $("#smpSrc").textContent = "Глобальный образец" +
      (SEARCH.sample.source ? " (из библиотеки: " + SEARCH.sample.source + ")" : "");
    ensureGlobalSampleImage().then(url => {
      if (!SEARCH.sample || !(SEARCH.sample.global && !SEARCH.sample.image_id)) return;
      if (!url) return; // 404: остаётся запасной вид, состояние не чистим
      img.src = url;
      img.style.visibility = "";
    }).catch(e => {
      status("Не удалось загрузить изображение образца: " +
        ((e && e.message) || "сеть недоступна"));
    });
    return;
  }
  img.onerror = () => { img.style.visibility = "hidden"; };
  img.style.visibility = "";
  img.src = "/api/images/" + encodeURIComponent(SEARCH.sample.image_id) + "/thumbnail";
  $("#smpSrc").textContent = SEARCH.sample.global
    ? "Глобальный образец" + (SEARCH.sample.source ? " (из библиотеки: " + SEARCH.sample.source + ")" : "")
    : "Библиотека: " + (searchLibraryLabel() || "—");
}

// Ключ просмотра образца: независим от активности, нужен чтобы повторные
// клики не пересоздавали уже открытый в панели образец.
function samplePreviewKey() {
  const s = SEARCH.sample;
  if (!s) return "";
  return s.image_id ? "local:" + s.image_id : "global:" + s.name;
}

// Открывает образец в правой панели без переназначения. Для глобального
// образца без локального id сначала загружает изображение из хранилища.
// Работает при любой галерее: образец, отсутствующий в текущем списке
// (пустая галерея, другая папка), показывается синтетической карточкой —
// Inspector открывается всегда, миниатюра для этого не требуется.
async function openSampleInInspector() {
  const s = SEARCH.sample;
  if (!s) return;
  const key = samplePreviewKey();
  if (inspItem && inspItem.samplePreviewKey === key) {
    // Клик по чипу гарантированно показывает образец справа: если панель
    // свёрнута в рельс, возвращаем её в нормальное состояние.
    showInspectorPanel();
    return;
  }
  if (s.image_id) {
    const found = G.items.find(x => x.id === s.image_id);
    const it = found
      ? Object.assign({}, found, { samplePreviewKey: key })
      : { id: s.image_id, filename: s.name, relative_path: "",
          volume_status: "online", scan_status: "ok", samplePreviewKey: key };
    setInspector(it);
    return;
  }
  let url = "";
  try {
    url = await ensureGlobalSampleImage();
  } catch (e) {
    status("Не удалось загрузить изображение образца: " +
      ((e && e.message) || "сеть недоступна"));
  }
  setInspector({ id: null, filename: s.name, relative_path: "",
                 globalSample: true, imageUrl: url, samplePreviewKey: key });
}

// Назначение образца: локальный чип ставится сразу, затем копия изображения
// сохраняется в ГЛОБАЛЬНОЕ хранилище (общее для всех библиотек). Если
// хранилище недоступно, образец остаётся локальным для текущей библиотеки —
// это честно показывается в статусе.
async function assignSample(it, note) {
  if (!it || !it.id) return;
  SEARCH.sample = { image_id: it.id, name: it.filename || it.id };
  renderSampleThumb();
  updateSearchUi();
  scheduleGallerySave();
  updateStaleTag();
  $("#semantic-status").textContent = (note || "Образец: ") + SEARCH.sample.name;
  const name = SEARCH.sample.name;
  try {
    const resp = await fetch("/api/images/" + encodeURIComponent(it.id) + "/original");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const blob = await resp.blob();
    const meta = (await api("/api/sample?name=" + encodeURIComponent(name), {
      method: "POST", headers: { "Content-Type": blob.type || "image/*" }, body: blob,
    })).sample;
    if (SEARCH.sample && SEARCH.sample.image_id === it.id) {
      SEARCH.sample.global = true;
      SEARCH.sample.source = (meta && meta.source_library) || "";
      renderSampleThumb();
      scheduleGallerySave();
      $("#semantic-status").textContent = "Глобальный образец сохранён: " + name +
        " — доступен во всех библиотеках";
    }
  } catch (e) {
    if (SEARCH.sample && SEARCH.sample.image_id === it.id) {
      $("#semantic-status").textContent = "Образец сохранён только для текущей библиотеки: " +
        ((e && e.message) || "глобальное хранилище недоступно");
    }
  }
}

// Модель C: снятие образца НЕ уничтожает показанные результаты — исчезает
// только условие; результаты остаются снимком прошлого запуска. Глобальный
// образец удаляется и из общего хранилища (он больше не доступен нигде).
function clearSample() {
  const wasGlobal = !!(SEARCH.sample && SEARCH.sample.global);
  SEARCH.sample = null;
  SEARCH.withSample = false;
  renderSampleThumb();
  updateSearchUi();
  scheduleGallerySave();
  $("#semantic-status").textContent = "Образец убран; показанные результаты сохранены до следующего поиска";
  if (wasGlobal) api("/api/sample", { method: "DELETE" }).catch(() => {});
}

// Глобальный образец при запуске/переключении библиотеки: если в общем
// хранилище есть образец, чип восстанавливается из него и в любой библиотеке
// (локально сохранённый образец остаётся запасным вариантом).
async function loadGlobalSample() {
  try {
    const data = await api("/api/sample");
    const meta = data && data.sample;
    if (meta && typeof meta.name === "string" && meta.name) {
      SEARCH.sample = { image_id: null, name: meta.name, global: true,
                        source: (typeof meta.source_library === "string" && meta.source_library) || "" };
      renderSampleThumb();
      updateSearchUi();
      updateStaleTag();
    }
  } catch {
    // Глобальное хранилище недоступно — остаётся локальный образец.
  }
}

// ---- Запросы к реальным API ----

function normalizeHit(x, source) {
  return {
    id: x.image_id,
    filename: x.filename || "",
    relative_path: x.relative_path || "",
    score: Number.isFinite(Number(x.score)) ? Number(x.score) : undefined,
    source_verified: x.source_verified !== false,
    ocr_text: x.text_content || "",
    hits: new Set([source]),
  };
}

async function fetchSemantic(q, limit) {
  const data = await api("/api/semantic/search?" + new URLSearchParams({ q, limit: String(limit) }));
  return (data.items || []).filter(x => x.image_id).map(x => normalizeHit(x, "semantic"));
}

// Текстовый режим объединяет два реальных источника: подстрока по имени
// (GET /api/images?q=) и полнотекстовый OCR (GET /api/ocr/search?q=).
async function fetchTextAndOcr(q, limit) {
  const nameParams = new URLSearchParams({ q, page: "1", page_size: String(Math.min(200, limit)) });
  const ocrParams = new URLSearchParams({ q, limit: String(limit) });
  const [nameRes, ocrRes] = await Promise.allSettled([
    api("/api/images?" + nameParams),
    api("/api/ocr/search?" + ocrParams),
  ]);
  if (nameRes.status === "rejected" && ocrRes.status === "rejected") throw nameRes.reason;
  // Частичный отказ честно показывается пользователю: неполная выдача
  // не должна выглядеть как полная.
  if (nameRes.status === "rejected")
    SEARCH.partialWarning = "Поиск по имени не выполнен, показаны только совпадения по OCR (" +
      ((nameRes.reason && nameRes.reason.message) || "источник недоступен") + ")";
  else if (ocrRes.status === "rejected")
    SEARCH.partialWarning = "Поиск по OCR не выполнен, показаны только совпадения по имени (" +
      ((ocrRes.reason && ocrRes.reason.message) || "источник недоступен") + ")";
  else SEARCH.partialWarning = "";
  const byId = new Map();
  const out = [];
  const add = (item, hit) => {
    if (!item.id) return;
    let it = byId.get(item.id);
    if (!it) { it = Object.assign({ hits: new Set() }, item); byId.set(item.id, it); out.push(it); }
    it.hits.add(hit);
  };
  if (nameRes.status === "fulfilled") {
    for (const raw of (nameRes.value.items || [])) {
      add({ id: raw.id, filename: raw.filename || "", relative_path: raw.relative_path || "",
            source_verified: raw.volume_status !== "offline" && raw.scan_status === "ok" }, "name");
    }
  }
  if (ocrRes.status === "fulfilled") {
    for (const raw of (ocrRes.value.items || [])) {
      add({ id: raw.image_id, filename: raw.filename || "", relative_path: raw.relative_path || "",
            source_verified: raw.source_verified !== false, ocr_text: raw.text_content || "" }, "ocr");
    }
  }
  return out;
}

// Поиск похожих: глобальный образец ищется через /api/sample/similar
// (работает в любой библиотеке), локальный — через каталог текущей.
async function fetchSimilar(cond, limit) {
  const url = cond.sampleGlobal
    ? "/api/sample/similar?" + new URLSearchParams({ limit: String(limit) })
    : "/api/images/" + encodeURIComponent(cond.sampleId) + "/similar?" +
      new URLSearchParams({ limit: String(limit) });
  const data = await api(url);
  return (data.items || []).filter(x => x.image_id).map(x => normalizeHit(x, "similar"));
}

// ===== Состояние embedding образца: поиск во время индексирования =====
// «У образца нет embedding» — состояние незавершённой индексации, а не
// фатальная ошибка поиска: галерея остаётся на месте, действия предлагаются
// внутри строки статуса. Коды приходят из контракта ошибок API (err.code).

let sampleEmbedWatcher = 0;

const isSampleEmbedStateCode = (code) =>
  code === "embedding_not_ready" || code === "unavailable";

function jobCoversImage(job, imageId) {
  if (job.kind !== "embedding_images") return false;
  try {
    return (JSON.parse(job.payload_json || "{}").image_ids || []).includes(imageId);
  } catch { return false; }
}

// Единственный источник истины о том, что образец уже в очереди или
// обрабатывается: активные задания embedding_images из /api/jobs.
async function findActiveEmbeddingJob(imageId) {
  const data = await api("/api/jobs?limit=500");
  return (data.items || []).find(
    (j) => ["pending", "running"].includes(j.status) && jobCoversImage(j, imageId)
  ) || null;
}

function clearSampleEmbedAction() {
  sampleEmbedWatcher++;
  const box = $("#sampleEmbedAction");
  box.innerHTML = "";
  box.hidden = true;
}

function showEmbedServerDown() {
  clearSampleEmbedAction();
  $("#searchBar").hidden = false;
  $("#semantic-status").textContent =
    "Embedding-сервер недоступен. Проверьте его состояние и повторите позже.";
}

function renderQueueButton(imageId, token) {
  const box = $("#sampleEmbedAction");
  box.hidden = false;
  box.innerHTML =
    '<button class="btn sm" id="seQueue" type="button">Поставить образец в очередь</button>';
  $("#seQueue").onclick = () => {
    if (token === sampleEmbedWatcher) enqueueSampleEmbedding(imageId, token);
  };
}

async function watchSampleEmbedJob(jobId, imageId, token) {
  const box = $("#sampleEmbedAction");
  const alive = () => token === sampleEmbedWatcher;
  const setStatus = (text) => { if (alive()) $("#semantic-status").textContent = text; };
  for (;;) {
    let job;
    try { job = await api("/api/jobs/" + jobId); }
    catch (e) {
      if (!alive()) return;
      setStatus("Задание embedding образца: " + e.message);
      renderQueueButton(imageId, token);
      return;
    }
    if (!alive()) return;
    if (job.status === "pending") {
      setStatus("Образец в очереди на создание embedding.");
      box.hidden = false;
      box.innerHTML = '<span class="hint">В очереди…</span>';
      await new Promise((resolve) => setTimeout(resolve, 1500));
      continue;
    }
    if (job.status === "running") {
      setStatus("Создаётся embedding образца…");
      box.hidden = false;
      box.innerHTML = '<span class="hint">Обрабатывается…</span>';
      await new Promise((resolve) => setTimeout(resolve, 1500));
      continue;
    }
    if (job.status === "completed") {
      // Поиск автоматически не запускается: действие остаётся под контролем пользователя.
      setStatus("Embedding готов. Теперь можно повторить поиск.");
      box.hidden = false;
      box.innerHTML =
        '<button class="btn sm pri" id="seRetry" type="button">Повторить поиск</button>';
      $("#seRetry").onclick = () => { if (alive()) runSearch(); };
      return;
    }
    setStatus(
      "Задание embedding образца не выполнено" +
      (job.error ? ": " + job.error : ".") +
      " Можно поставить образец в очередь снова."
    );
    renderQueueButton(imageId, token);
    return;
  }
}

async function enqueueSampleEmbedding(imageId, token) {
  const box = $("#sampleEmbedAction");
  const alive = () => token === sampleEmbedWatcher;
  box.hidden = false;
  box.innerHTML = '<span class="hint">Ставлю в очередь…</span>';
  // Повторная проверка: если задание уже активно, наблюдаем за ним, не создавая нового.
  let jobId = null;
  try {
    const job = await findActiveEmbeddingJob(imageId);
    if (job) jobId = job.id;
  } catch {}
  if (!alive()) return;
  if (!jobId) {
    try {
      const result = await api("/api/embeddings/images", {
        method: "POST",
        json: { image_ids: [imageId] },
      });
      jobId = result.job_id;
    } catch (e) {
      $("#semantic-status").textContent =
        "Не удалось поставить образец в очередь: " + e.message;
      renderQueueButton(imageId, token);
      return;
    }
  }
  if (!alive()) return;
  await watchSampleEmbedJob(jobId, imageId, token);
}

async function showSampleNotReady(imageId, statusText) {
  const token = ++sampleEmbedWatcher;
  const box = $("#sampleEmbedAction");
  $("#searchBar").hidden = false;
  if (statusText) $("#semantic-status").textContent = statusText;
  box.hidden = false;
  box.innerHTML = '<span class="hint">Проверяю очередь…</span>';
  let job = null;
  try { job = await findActiveEmbeddingJob(imageId); } catch {}
  if (token !== sampleEmbedWatcher) return;
  if (job) { await watchSampleEmbedJob(job.id, imageId, token); return; }
  renderQueueButton(imageId, token);
}

// Комбинация «текст/смысл + образец»: два упорядоченных списка сливаются
// рекурсивным ранговым объединением (RRF, K=60). Изменений бэкенда нет:
// объединение клиентское, честная метка «сходство» показывается только там,
// где его вернул сервер.
function rrfMerge(listA, listB, cap) {
  const K = 60;
  const byId = new Map();
  const ensure = it => {
    let out = byId.get(it.id);
    if (!out) {
      out = { id: it.id, filename: it.filename, relative_path: it.relative_path,
              source_verified: true, score: undefined, ocr_text: "", hits: new Set(), rrf: 0 };
      byId.set(it.id, out);
    }
    return out;
  };
  const feed = (list, weight) => list.forEach((it, rank) => {
    const o = ensure(it);
    it.hits.forEach(h => o.hits.add(h));
    o.rrf += weight / (K + rank + 1);
    if (o.score == null && it.score != null) o.score = it.score;
    if (!o.ocr_text && it.ocr_text) o.ocr_text = it.ocr_text;
    o.source_verified = o.source_verified && it.source_verified !== false;
  });
  feed(listA, 1);
  feed(listB, 1);
  return Array.from(byId.values()).sort((a, b) => b.rrf - a.rrf).slice(0, cap);
}

// ---- Отрисовка результатов в общую сетку ----

const SEARCH_HIT_LABELS = { name: "имя", ocr: "OCR", semantic: "смысл", similar: "сходство" };

function renderSearchResults() {
  const snap = SEARCH.snapshot;
  const grid = $("#grid");
  grid.hidden = false;
  $("#folders").classList.add("hidden");
  document.querySelector(".pager").hidden = true;
  // Карточки будут заменены: отменяем отложенные одинарные клики по старым,
  // иначе их таймеры откроют Inspector с изображениями прежней выдачи.
  takeCardClickTimers().forEach(t => clearTimeout(t));
  grid.innerHTML = "";
  const items = snap ? snap.items : [];
  const snapSampleId = snap && snap.snapshot ? snap.snapshot.sampleId : null;
  if (!items.length) {
    grid.innerHTML = '<div class="empty"><div class="big">🔍</div>Совпадений не найдено. Измените условия и выполните поиск заново.</div>';
    return;
  }
  for (let i = 0; i < items.length; i++) {
    const it = items[i];
    const cell = document.createElement("div");
    cell.className = "card";
    cell.dataset.id = it.id;
    const thumb = "/api/images/" + encodeURIComponent(it.id) + "/thumbnail";
    const tags = [];
    // «сходство» как метка источника не дублируется, когда сервер уже дал
    // процент — тогда достаточно чипа «сходство NN%».
    it.hits.forEach(h => {
      if (!SEARCH_HIT_LABELS[h]) return;
      if (h === "similar" && it.score != null && Number.isFinite(it.score)) return;
      tags.push('<span class="tag hit">' + SEARCH_HIT_LABELS[h] + "</span>");
    });
    // Метка «образец» описывает условия ТОГО поиска, которым получены
    // результаты, поэтому берётся из снимка, а не из живого SEARCH.sample:
    // замена или снятие образца не должна перекрашивать показанные карточки.
    if (snapSampleId && it.id === snapSampleId) tags.push('<span class="tag is-sample">образец</span>');
    if (it.score != null && Number.isFinite(it.score)) tags.push('<span class="tag score">сходство ' + Math.round(it.score * 100) + "%</span>");
    if (!it.source_verified) tags.push('<span class="tag">источник недоступен</span>');
    const preview = it.ocr_text
      ? '<div class="ocr-preview" title="' + esc(it.ocr_text.slice(0, 360)) + '">' + esc(it.ocr_text.slice(0, 120)) + "</div>"
      : (it.relative_path ? '<div class="mt1">' + esc(it.relative_path) + "</div>" : "");
    cell.innerHTML =
      '<img class="thumb" loading="lazy" src="' + thumb + '" alt="">' +
      (tags.length ? '<div class="tags">' + tags.join("") + "</div>" : "") +
      '<div class="cardacts">' +
      '<button type="button" data-act="similar" title="Найти похожие на это изображение">Похожие</button>' +
      '<button type="button" data-act="sample" title="Использовать как образец">Образец</button>' +
      "</div>" +
      '<div class="cap" title="' + esc(it.relative_path || it.filename) + '">' +
      '<div class="nm1">' + esc(it.filename) + "</div>" + preview + "</div>";
    const img = cell.querySelector("img");
    img.onerror = () => {
      const placeholder = document.createElement("div");
      placeholder.className = "thumb ph";
      placeholder.textContent = "нет миниатюры";
      img.replaceWith(placeholder);
    };
    cell.querySelectorAll(".cardacts button").forEach(btn => {
      btn.onclick = event => {
        event.stopPropagation();
        assignSample(it, "Образец: ");
        if (btn.dataset.act === "similar") { setMode("sample"); runSearch(); }
      };
    });
    // Одинаковый клик открывает инспектор с выбранным похожим изображением,
    // двойной — просмотрщик, Ctrl/Meta+клик — просмотрщик сразу. Общая
    // обвязка с галереей (см. bindCardClicks). Инспектору и просмотрщику
    // передаётся galleryLike-объект ячейки: у результатов поиска нет полей
    // местоположения, openViewer восстанавливает их из каталога.
    const list = items.slice();
    const galleryLike = list.map(x => ({
      id: x.id, filename: x.filename, relative_path: x.relative_path || "",
      volume_id: null, scan_status: "ok",
      volume_status: x.source_verified ? "online" : "offline",
    }));
    bindCardClicks(cell, galleryLike[i], () => galleryLike[i], () => ({ items: galleryLike, index: i }));
    grid.appendChild(cell);
  }
}

// ---- Экспорт снимка результатов ----

function setSearchExport(snapshot) {
  const cond = snapshot.snapshot;
  SEARCH.lastExport = {
    schema_version: 2,
    search_type: cond.mode,
    query: cond.q,
    with_sample: cond.withSample,
    sample: (cond.sampleId || cond.sampleGlobal)
      ? { image_id: cond.sampleId || null, name: cond.sampleName,
          global: !!cond.sampleGlobal }
      : null,
    limit: cond.limit,
    exported_at: new Date().toISOString(),
    total: snapshot.items.length,
    items: snapshot.items.map(it => ({
      image_id: it.id,
      filename: it.filename,
      relative_path: it.relative_path,
      matches: Array.from(it.hits),
      score: it.score != null ? it.score : null,
      source_verified: it.source_verified !== false,
      ocr_text: it.ocr_text || "",
    })),
  };
  $("#search-export").disabled = !snapshot.items.length;
}

function downloadSearchJSON() {
  if (!SEARCH.lastExport) return;
  const payload = JSON.stringify(SEARCH.lastExport, null, 2);
  const blob = new Blob([payload], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const safeQuery = (SEARCH.lastExport.query || "").toLowerCase()
    .replace(/[^\p{L}\p{N}-]+/gu, "_").replace(/^_+|_+$/g, "").slice(0, 40) ||
    (SEARCH.lastExport.sample ? SEARCH.lastExport.sample.name.toLowerCase()
      .replace(/[^\p{L}\p{N}-]+/gu, "_").replace(/^_+|_+$/g, "").slice(0, 40) : "") || "query";
  a.href = url;
  a.download = "imagevault-" + SEARCH.lastExport.search_type + "-" + safeQuery + ".json";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}
$("#search-export").onclick = downloadSearchJSON;

// ---- Единственная точка входа в поиск ----

function setMode(mode) {
  if (!["text", "semantic", "sample"].includes(mode)) return;
  SEARCH.mode = mode;
  // Модель C: смена режима не запускает поиск и не сбрасывает текст.
  updateSearchUi();
  scheduleGallerySave();
}

async function runSearch() {
  const q = ($("#qInput").value || "").trim();
  SEARCH.q = q;
  const limit = Number($("#semantic-limit").value) || 10;
  const cond = liveConditions();
  if (cond.mode !== "sample" && !cond.q) {
    $("#semantic-status").textContent = "Введите поисковый запрос";
    $("#qInput").focus();
    return;
  }
  if (cond.mode === "sample" && !cond.sampleId && !cond.sampleGlobal) {
    $("#semantic-status").textContent = "Нет образца: нажмите «Образец» на карточке изображения или «Использовать как образец» в просмотрщике";
    return;
  }
  const seq = ++SEARCH.seq;
  SEARCH.partialWarning = "";
  clearSampleEmbedAction();
  const button = $("#qGo");
  button.disabled = true;
  $("#search-export").disabled = true;
  $("#semantic-status").textContent = "Идёт поиск…";
  try {
    let items, label;
    let sampleEmbedErr = null;
    // Локальный образец из каталога: для него возможно состояние
    // «embedding ещё не создан» и его можно поставить в очередь.
    const localSample = !!cond.sampleId && !cond.sampleGlobal &&
      (cond.mode === "sample" || cond.withSample);
    if (cond.mode === "sample") {
      try {
        items = await fetchSimilar(cond, limit);
      } catch (e) {
        if (seq !== SEARCH.seq) return;
        if (localSample && e.code === "embedding_not_ready") {
          // Галерея остаётся на месте; состояние объясняется в строке статуса.
          label = "Похожие на образец «" + cond.sampleName + "»";
          $("#searchLabel").textContent = label;
          $("#searchBar").hidden = false;
          await showSampleNotReady(
            cond.sampleId,
            "У образца «" + (cond.sampleName || "") + "» ещё нет embedding: он не участвует " +
            "в поиске, пока не будет проиндексирован. Поиск по готовым векторам работает."
          );
          return;
        }
        if (e.code === "unavailable") {
          showEmbedServerDown();
          return;
        }
        throw e;
      }
      label = "Похожие на образец «" + cond.sampleName + "»";
    } else {
      // Основной запрос и (при участии образца) поиск похожих стартуют
      // одновременно — комбинированный поиск не ждёт два раунда.
      const primaryPromise = cond.mode === "semantic"
        ? fetchSemantic(cond.q, limit)
        : fetchTextAndOcr(cond.q, limit);
      // Отказ части образца из-за состояния embedding не топит весь поиск:
      // основные результаты показываются, состояние сообщается отдельно.
      const simPromise = cond.withSample
        ? fetchSimilar(cond, limit).catch((err) =>
            isSampleEmbedStateCode(err.code) ? { __embedErr: err } : Promise.reject(err))
        : null;
      const [primary, sim] = await Promise.all([primaryPromise, simPromise]);
      items = primary;
      label = (cond.mode === "semantic" ? "По смыслу: " : "Текст: ") + "«" + cond.q + "»";
      if (sim && sim.__embedErr) {
        sampleEmbedErr = sim.__embedErr;
      } else if (sim) {
        items = rrfMerge(primary, sim, limit * 2);
        label += " + образец «" + cond.sampleName + "»";
      }
    }
    if (seq !== SEARCH.seq) return;
    SEARCH.snapshot = {
      items,
      label,
      snapshot: { mode: cond.mode, q: cond.q, withSample: cond.withSample,
                  sampleId: cond.sampleId, sampleName: cond.sampleName,
                  sampleGlobal: cond.sampleGlobal, limit },
    };
    $("#searchBar").hidden = false;
    $("#searchLabel").textContent = "Результаты · " + label + " · " + items.length;
    setSearchExport(SEARCH.snapshot);
    renderSearchResults();
    updateStaleTag();
    if (sampleEmbedErr) {
      SEARCH.partialWarning = sampleEmbedErr.code === "embedding_not_ready"
        ? "образец «" + (cond.sampleName || "") + "» ещё не проиндексирован и в поиске не участвует"
        : "embedding-сервер недоступен; поиск по образцу не выполнялся";
    }
    $("#semantic-status").textContent = "Результатов: " + items.length +
      (SEARCH.partialWarning ? ". Частичный результат: " + SEARCH.partialWarning : "");
    if (sampleEmbedErr && sampleEmbedErr.code === "embedding_not_ready" && localSample) {
      await showSampleNotReady(cond.sampleId, null);
    }
  } catch (e) {
    if (seq !== SEARCH.seq) return;
    $("#semantic-status").textContent = "Ошибка поиска";
    $("#searchBar").hidden = false;
    $("#grid").innerHTML = '<div class="empty"><div class="big err">' + esc(e.message) + "</div></div>";
  } finally {
    if (seq === SEARCH.seq) button.disabled = false;
  }
}

$("#qGo").onclick = () => { runSearch(); };
$("#qInput").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); runSearch(); } });
$("#qInput").addEventListener("input", () => {
  // Модель C: набор текста не запускает поиск — только обновляет условия,
  // подсказку и маркер «условия изменены».
  SEARCH.q = $("#qInput").value;
  updateSearchHint();
  updateStaleTag();
  scheduleGallerySave();
});
$("#qClear").onclick = () => {
  $("#qInput").value = "";
  SEARCH.q = "";
  updateSearchHint();
  updateStaleTag();
  scheduleGallerySave();
  $("#semantic-status").textContent = "Запрос очищен; показанные результаты сохранены до следующего поиска";
};
document.querySelectorAll("#searchModes button").forEach(b => {
  b.onclick = () => setMode(b.dataset.mode);
});
// Клик по изображению образца в чипе: в совместном поиске переключает его
// участие и открывает образец в правой панели; в режиме «По образцу»
// только открывает (активность всегда включена). Поиск автоматически не
// запускается: новое условие применится при следующем явном запуске.
// Клик по ЛЮБОМУ месту чипа образца (миниатюра, имя, строка источника)
// открывает образец в правой панели; в совместном поиске также переключает
// участие образца. Кнопка «✕» (smpClear) имеет собственный обработчик и
// здесь исключается. Обработчик висит на всём контейнере #smpChip, а не
// только на изображении: чип без миниатюры (глобальный образец, ошибка
// загрузки) остаётся кликабельным целиком.
$("#smpChip").onclick = event => {
  // Кнопка «✕» имеет собственный обработчик clearSample; её клик не должен
  // открывать образец. closest недоступен у событий без target — защита.
  const t = event && event.target;
  if (t && typeof t.closest === "function" && t.closest("#smpClear")) return;
  if (t && t.id === "smpClear") return;
  if (!SEARCH.sample) return;
  if (SEARCH.mode !== "sample") {
    SEARCH.withSample = !SEARCH.withSample;
    updateSearchUi();
    scheduleGallerySave();
  }
  openSampleInInspector();
};
$("#smpClear").onclick = clearSample;
$("#smpClear").onkeydown = e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); clearSample(); } };
$("#search-close").onclick = onGalleryChange(async () => {
  // Возврат к галерее: снимок результатов не уничтожается, просто скрывается.
  $("#searchBar").hidden = true;
  $("#semantic-status").textContent = "";
  document.querySelector(".pager").hidden = G.viewMode === "folders";
  applyGalleryViewMode(G.viewMode);
  await loadImages();
});

// ---- Поиск по загруженному файлу (существующая возможность) ----

async function runUploadedImageSearch() {
  const file = $("#image-query-file").files[0];
  if (!file) {
    $("#semantic-status").textContent = "Сначала выберите файл изображения";
    return;
  }
  const seq = ++SEARCH.seq;
  const limit = Number($("#semantic-limit").value) || 10;
  $("#search-export").disabled = true;
  $("#semantic-status").textContent = "Создаю вектор изображения и ищу похожие…";
  try {
    const params = new URLSearchParams({ limit: String(limit) });
    const data = await api("/api/semantic/by-image?" + params, {
      method: "POST",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: file,
    });
    if (seq !== SEARCH.seq) return;
    const items = (data.items || []).filter(x => x.image_id).map(x => normalizeHit(x, "semantic"));
    const warning = data.verification_window_exhausted ? " · выдача ограничена окном проверки" : "";
    SEARCH.snapshot = {
      items,
      label: "Похожие на файл «" + file.name + "»",
      snapshot: { mode: "image", q: file.name, withSample: false,
                  sampleId: null, sampleName: "", limit },
    };
    $("#searchBar").hidden = false;
    $("#searchLabel").textContent = "Результаты · " + SEARCH.snapshot.label + " · " + items.length + warning;
    setSearchExport(SEARCH.snapshot);
    renderSearchResults();
    $("#staleTag").hidden = true;
    $("#semantic-status").textContent = "Результатов: " + items.length;
  } catch (e) {
    if (seq !== SEARCH.seq) return;
    $("#semantic-status").textContent = "Ошибка поиска по изображению";
    $("#searchBar").hidden = false;
    $("#grid").innerHTML = '<div class="empty"><div class="big err">' + esc(e.message) + "</div></div>";
  } finally {
    $("#image-query-file").value = "";
  }
}
$("#image-query-btn").onclick = () => $("#image-query-file").click();
$("#image-query-file").onchange = runUploadedImageSearch;

// ===== Просмотрщик =====

const V = { idx: 0, items: G.items, gallery: true, scale: 1, tx: 0, ty: 0, drag: null };

function vTransform() {
  $("#vImg").style.transform =
    "translate(" + V.tx + "px," + V.ty + "px) scale(" + V.scale + ")";
}

function updateViewerNav() {
  // Счётчик и стрелки описывают тот список, на котором открыт просмотрщик:
  // галерея использует абсолютную позицию между страницами, результаты
  // поиска — собственную длину (G.total ничего не говорит о списке поиска).
  const absolute = V.gallery ? (G.page - 1) * G.pageSize + V.idx : V.idx;
  const total = V.gallery ? G.total : V.items.length;
  $("#vCounter").textContent = total ? (absolute + 1) + " / " + total : "0 / 0";
  $("#vPrev").disabled = absolute <= 0;
  $("#vNext").disabled = absolute >= total - 1;
}

// Нормализация метаданных каталога отдельно от отрисовки DOM. Это
// намеренно небольшой шов для будущих модулей метаданных просмотрщика.
function normalizeViewerMetadata(meta, item) {
  let exif = {};
  try {
    const parsed = JSON.parse(meta.exif_json || "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) exif = parsed;
  } catch {}
  return {
    filename: meta.filename || item.filename || "",
    // Метка тома из каталога — как есть; человекочитаемое имя с буквой диска
    // показывает список носителей (volumeDisplayName), здесь это сводка файла.
    volumeLabel: meta.volume_label || "",
    volumeStatus: meta.volume_status || item.volume_status || "",
    relativePath: meta.relative_path || item.relative_path || "",
    width: meta.width,
    height: meta.height,
    format: meta.format,
    mode: meta.mode,
    fileSize: meta.file_size,
    orientation: meta.orientation,
    createdAtFs: meta.created_at_fs,
    exif,
  };
}

function renderViewerMetadata(metadata) {
  // Компактная сводка в просмотрщике; полный EXIF — в правой панели.
  const dimensions = metadata.width != null && metadata.height != null
    ? metadata.width + "×" + metadata.height : "размер неизвестен";
  const fileSize = metadata.fileSize != null && Number.isFinite(Number(metadata.fileSize))
    ? (Number(metadata.fileSize) / 1024).toFixed(1) + " KB" : "размер файла неизвестен";
  const technical = [dimensions, metadata.format, metadata.mode].filter(Boolean).join(" · ");
  const where = [metadata.volumeLabel, metadata.volumeStatus].filter(Boolean).join(" · ");
  $("#vMeta").innerHTML =
    "<b>" + esc(metadata.filename) + "</b>" +
    (where ? " · " + esc(where) : "") +
    "<br>/" + esc(metadata.relativePath) +
    "<br>" + esc(technical || "Технические данные недоступны") + " · " + esc(fileSize) +
    " · ориентация " + esc(String(metadata.orientation ?? "—")) +
    " · дата файла: " + esc(fmtDate(metadata.createdAtFs));
}

let viewerRequestSeq = 0;
function closeViewer() {
  viewerRequestSeq++;
  $("#viewer").classList.remove("vis");
}

async function openViewer(it, i, items = G.items) {
  V.items = items;
  V.gallery = items === G.items;
  V.idx = i; V.scale = 1; V.tx = V.ty = 0;
  if (!it) return;
  const requestSeq = ++viewerRequestSeq;
  const isCurrentRequest = () => requestSeq === viewerRequestSeq && V.items[V.idx] === it;
  $("#viewer").classList.add("vis");
  const note = $("#vNote");
  note.classList.remove("hidden");
  note.textContent = "Загрузка оригинала…";
  $("#vMeta").textContent = "Загрузка метаданных…";
  const img = $("#vImg");
  img.hidden = false;
  img.onload = () => {
    if (!isCurrentRequest()) return;
    note.classList.add("hidden");
  };
  img.onerror = () => {
    if (!isCurrentRequest()) return;
    img.hidden = true;
    note.textContent = it.volume_status === "offline"
      ? "Носитель недоступен. Подключите его и обновите каталог."
      : (it.scan_status === "missing" ? "Файл отсутствует на диске." : "Предпросмотр недоступен: файл повреждён или не поддерживается браузером.");
  };
  img.removeAttribute("src");
  if (it.volume_status === "online" && it.scan_status !== "missing") {
    img.src = "/api/images/" + it.id + "/original";
  } else {
    img.hidden = true;
    note.textContent = it.volume_status === "offline"
      ? "Носитель недоступен. Подключите его и обновите каталог."
      : "Файл отсутствует на диске.";
  }
  vTransform(); updateViewerNav();
  try {
    const rawMetadata = await api("/api/images/" + it.id);
    if (!isCurrentRequest()) return;
    // Результаты поиска могут не содержать полей местоположения —
    // восстанавливаем их из записи каталога.
    if (!it.volume_id && rawMetadata.volume_id) it.volume_id = rawMetadata.volume_id;
    if (!it.relative_path && rawMetadata.relative_path) it.relative_path = rawMetadata.relative_path;
    const metadata = normalizeViewerMetadata(rawMetadata, it);
    renderViewerMetadata(metadata);
    inspMeta = metadata;
    if (inspItem && inspItem.id === it.id) renderInspector();
  } catch (err) {
    if (!isCurrentRequest()) return;
    $("#vMeta").innerHTML = '<p class="err">Не удалось загрузить метаданные: ' + esc(err.message) + "</p>";
  }
}

async function vStep(d) {
  const n = V.idx + d;
  if (n >= 0 && n < V.items.length) { openViewer(V.items[n], n, V.items); return; }
  // Переход через границу страницы применим только к списку галереи,
  // а не к результатам поиска.
  if (!V.gallery) return;
  if (d > 0 && G.page * G.pageSize < G.total) {
    G.page++; await loadImages(); if (G.items.length) openViewer(G.items[0], 0, G.items);
  } else if (d < 0 && G.page > 1) {
    G.page--; await loadImages(); if (G.items.length) openViewer(G.items[G.items.length - 1], G.items.length - 1, G.items);
  }
}

// «Использовать как образец» в просмотрщике: назначает образец и больше
// ничего — поиск не запускается (модель C), просмотрщик остаётся открытым.
$("#vSample").onclick = () => {
  const current = V.items[V.idx];
  if (!current?.id) return;
  assignSample(current, "Образец: ");
};

// «Найти похожие»: явный запуск поиска — единственное исключение из правила
// «изменения условий не ищут сами». Изображение становится образцом, режим
// переключается на «По образцу», результаты заменяются.
$("#vSimilar").onclick = async () => {
  const current = V.items[V.idx];
  if (!current?.id) return;
  await assignSample(current, "Образец: ");
  setMode("sample");
  closeViewer();
  await runSearch();
};
$("#vClose").onclick = closeViewer;

// «Открыть папку» меняет носитель, корень, префикс, режим и страницу
// галереи — это путь изменения состояния: под блокировкой переключения
// не запускается. Общая логика используется и из правой панели.
async function openFolderForItem(item) {
  // Просмотрщик показывает V.items; для результатов поиска этот список —
  // не список галереи, поэтому индексация по G.items открыла бы не ту папку.
  const token = beginNav();
  let volumeId = item.volume_id || null;
  let rel = (item.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  if ((!volumeId || !rel) && item.id) {
    // Упрощённые пакеты поиска могут не содержать полей местоположения;
    // запись каталога для того же изображения всегда их имеет.
    const meta = await api("/api/images/" + encodeURIComponent(item.id));
    if (navStale(token)) return;
    if (!volumeId) volumeId = meta.volume_id || null;
    if (!rel) rel = (meta.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  }
  if (!volumeId) {
    throw new Error("У изображения «" + (item.filename || item.id) + "» не указан носитель. Обновите каталог и повторите.");
  }
  if (!rel) {
    throw new Error("У изображения «" + (item.filename || item.id) + "» нет пути в каталоге. Обновите каталог и повторите.");
  }
  const { items: roots } = await api("/api/volumes/" + volumeId + "/roots");
  if (navStale(token)) return;
  volumeRootsCache[volumeId] = roots;
  const candidates = roots.filter(root => {
    const base = (root.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
    const path = rel.toLowerCase(), rootPath = base.toLowerCase();
    return !rootPath || path === rootPath || path.startsWith(rootPath + "/");
  }).sort((a, b) => (b.relative_path || "").length - (a.relative_path || "").length);
  const root = candidates[0];
  if (!root) {
    status("Не удалось определить папку каталога для этого изображения. Режим галереи не изменён.");
    return;
  }
  // Носитель, корень и родительский путь задаются вместе: не полагаемся на
  // предыдущее состояние навигатора и на loadRoots() для выбора корня.
  clearGallerySelection();
  G.volumeId = volumeId;
  G.rootId = root.id;
  G.rootPath = (root.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  const slash = rel.lastIndexOf("/");
  const parent = slash >= 0 ? rel.slice(0, slash) : "";
  const base = G.rootPath;
  G.prefix = (!base || parent.toLowerCase() === base.toLowerCase() ||
    parent.toLowerCase().startsWith(base.toLowerCase() + "/")) ? parent : base;
  G.page = 1;
  G.expVolumes.add(volumeId);
  applyGalleryViewMode("folders");
  renderNavTree();
  renderCrumb();
  await loadFolders(token);
  await loadImages(token);
  if (navStale(token)) return;
  status("Открыта папка изображения: /" + G.prefix);
}

$("#vFolder").onclick = onGalleryChange(async () => {
  const item = V.items[V.idx];
  if (!item) return;
  closeViewer();
  try { await openFolderForItem(item); }
  catch (err) { status("Не удалось открыть папку: " + err.message); }
});

// Переход просмотрщика через границу страницы меняет G.page и перезагружает
// список — тоже изменение состояния галереи: под блокировкой не запускается,
// а запущенная цепочка видна flushGalleryState.
const trackedVStep = onGalleryChange(vStep);
const safeVStep = d => trackedVStep(d).catch(err => status("Не удалось перейти к изображению: " + err.message));
$("#vPrev").onclick = () => safeVStep(-1);
$("#vNext").onclick = () => safeVStep(1);
document.addEventListener("keydown", e => {
  if (!$("#viewer").classList.contains("vis")) return;
  // При открытой палитре команд Escape принадлежит ей (общий обработчик ниже).
  if ($("#cmd").classList.contains("vis")) return;
  if (e.key === "Escape") { e.preventDefault(); closeViewer(); }
  if (e.key === "ArrowLeft") { e.preventDefault(); safeVStep(-1); }
  if (e.key === "ArrowRight") { e.preventDefault(); safeVStep(1); }
});

// ===== C3d: Video Inspector — режим «Видео» и видеопросмотрщик =====
//
// Отдельный от галереи и просмотрщика изображений: список видео корня/тома,
// карточки с постерами и отдельный просмотрщик. Оригинал недоступен —
// показываем постер (если есть) и метаданные, без неработающих контролов.

// Единая точка загрузки содержимого рабочей области: «Видео» — свой
// список; «Папки»/«Изображения» — прежний путь (порядок вызовов сохранён).
async function loadGalleryContent(token) {
  if (G.viewMode === "videos") { await loadVideos(token); return; }
  if (G.viewMode === "folders") await loadFolders(token);
  await loadImages(token);
}

function videoQueryParams() {
  const p = new URLSearchParams({ page: G.page, page_size: G.pageSize });
  if (G.volumeId) p.set("volume_id", G.volumeId);
  if (G.prefix) p.set("prefix", G.prefix);
  return p.toString();
}

function fmtVideoDuration(s) {
  if (s == null || !Number.isFinite(Number(s))) return "";
  const total = Math.max(0, Math.round(Number(s)));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const sec = total % 60;
  return (h ? h + ":" : "") + (h ? String(m).padStart(2, "0") : m) +
    ":" + String(sec).padStart(2, "0");
}

async function loadVideos(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const grid = $("#grid");
  if (!G.volumeId) {
    G.total = 0;
    grid.innerHTML = '<div class="empty"><div class="big">🗀</div>Носители не зарегистрированы.' +
      '<div class="go"><button class="btn" id="emptyGo" type="button">Зарегистрировать носитель</button></div></div>';
    const go = $("#emptyGo");
    if (go) go.onclick = () => openWizard();
    renderPager();
    return;
  }
  let data;
  try { data = await api("/api/videos?" + videoQueryParams()); }
  catch (e) {
    if (navStale(token)) return;
    grid.innerHTML = '<div class="empty"><div class="big err">' + esc(e.message) + "</div></div>";
    return;
  }
  if (navStale(token)) return;
  G.total = data.total || 0;
  grid.innerHTML = "";
  const items = data.items || [];
  if (!items.length) {
    grid.innerHTML = '<div class="empty"><div class="big">🗀</div>' +
      "В каталоге пока нет видео. Добавьте корни и выполните сканирование.</div>";
    renderPager();
    return;
  }
  for (const it of items) grid.appendChild(videoCard(it));
  renderPager();
}

function videoCard(it) {
  const card = document.createElement("div");
  card.className = "card vid";
  card.dataset.id = it.id;
  const badge = !it.available
    ? '<span class="badge' + (it.volume_status === "offline" ? " off" : "") + '">' +
      esc(it.volume_status === "offline" ? "Оффлайн" : "Не найден") + "</span>"
    : "";
  const dur = fmtVideoDuration(it.duration_s);
  card.innerHTML =
    '<img class="thumb" loading="lazy" src="/api/videos/' + encodeURIComponent(it.id) +
      '/poster?v=' + esc(it.mtime_ns || 0) + '" alt="">' +
    badge +
    (dur ? '<span class="badge dur">' + esc(dur) + "</span>" : "") +
    '<div class="cap" title="' + esc(it.relative_path || "") + '">' +
    '<div class="nm1">' + esc(it.filename) + "</div>" +
    "</div>";
  // Отсутствие постера не блокирует просмотр: нейтральный placeholder,
  // клик по карточке открывает просмотрщик в любом случае.
  const preview = card.querySelector("img");
  preview.onerror = () => {
    const placeholder = document.createElement("div");
    placeholder.className = "thumb ph";
    placeholder.textContent = "нет постера";
    preview.replaceWith(placeholder);
  };
  // Одинарный клик: при готовом постере — полноразмерный просмотр постера
  // (кнопка «Воспроизвести видео» ведёт в видеопросмотрщик); при отсутствии
  // постера — видеопросмотрщик напрямую (инспектора у видео нет).
  card.onclick = () => {
    if (it.poster_status === "ready") openPosterViewer(it);
    else openVideoViewer(it);
  };
  return card;
}

let VV = { item: null };

function videoStateLabel(it) {
  const parts = [];
  parts.push(it.available ? "оригинал доступен"
    : (it.volume_status === "offline" ? "носитель оффлайн" : "оригинал недоступен"));
  const idx = { pending: "ожидает индексации", indexed: "проиндексировано",
                failed: "ошибка индексации", missing: "нет на диске", stale: "изменено" };
  if (idx[it.index_status]) parts.push("каталог: " + idx[it.index_status]);
  const post = { ready: "постер готов", pending: "постер в очереди",
                 unavailable: "постер недоступен", failed: "ошибка постера",
                 stale: "постер устарел" };
  if (post[it.poster_status]) parts.push(post[it.poster_status]);
  return parts.join(" · ");
}

function renderVideoMeta(it) {
  const parts = [];
  const dur = fmtVideoDuration(it.duration_s);
  if (dur) parts.push("длительность " + dur);
  if (it.width && it.height) parts.push(it.width + "×" + it.height);
  if (it.fps != null && Number.isFinite(Number(it.fps))) {
    parts.push((Math.round(Number(it.fps) * 100) / 100) + " fps");
  }
  if (it.video_codec) parts.push(it.video_codec);
  if (it.audio_codec) parts.push(it.audio_codec);
  if (it.bitrate != null && Number.isFinite(Number(it.bitrate))) {
    parts.push((Number(it.bitrate) / 1e6).toFixed(1) + " Мбит/с");
  }
  $("#vvMeta").innerHTML =
    "<b>" + esc(it.filename) + "</b>" +
    (parts.length ? " · " + esc(parts.join(" · ")) : "") +
    "<br>/" + esc(it.relative_path || "") +
    "<br>" + esc(videoStateLabel(it));
}

// Недоступный оригинал: <video> с неработающими контролами не показываем —
// постер (если он есть) и метаданные.
function videoFallback(it, message) {
  const video = $("#vvVideo");
  try { video.pause(); } catch (e) {}
  video.hidden = true;
  video.removeAttribute("src");
  try { video.load(); } catch (e) {}
  const poster = $("#vvPoster");
  if (it.poster_status === "ready") {
    poster.hidden = false;
    poster.src = "/api/videos/" + encodeURIComponent(it.id) +
      "/poster?v=" + esc(it.mtime_ns || 0);
    poster.onerror = () => { poster.hidden = true; };
  } else {
    poster.hidden = true;
    poster.removeAttribute("src");
  }
  const note = $("#vvNote");
  note.classList.remove("hidden");
  note.textContent = message;
}

function openVideoViewer(it) {
  VV.item = it;
  $("#videoViewer").classList.add("vis");
  $("#vvName").textContent = it.filename || "";
  const video = $("#vvVideo");
  const poster = $("#vvPoster");
  poster.hidden = true;
  poster.removeAttribute("src");
  $("#vvNote").classList.add("hidden");
  renderVideoMeta(it);
  if (!it.available) {
    videoFallback(it, it.volume_status === "offline"
      ? "Носитель недоступен. Подключите его и обновите каталог."
      : "Оригинал недоступен: файл отсутствует на диске или том оффлайн.");
    return;
  }
  // Плеер: controls без autoplay — запуск только явным действием
  // пользователя. Ошибка загрузки оригинала — тот же fallback.
  video.onerror = () => {
    if (VV.item !== it) return;
    videoFallback(it, "Не удалось загрузить видео. Показаны постер и метаданные.");
  };
  video.hidden = false;
  video.poster = it.poster_status === "ready"
    ? "/api/videos/" + encodeURIComponent(it.id) + "/poster?v=" + esc(it.mtime_ns || 0)
    : "";
  video.src = "/api/videos/" + encodeURIComponent(it.id) + "/original";
  try { video.load(); } catch (e) {}
}

function closeVideoViewer() {
  // Останавливаем воспроизведение и сбрасываем src: браузер не должен
  // продолжать держать файл открытым после закрытия (требование C3d #4).
  const video = $("#vvVideo");
  try { video.pause(); } catch (e) {}
  video.removeAttribute("src");
  try { video.load(); } catch (e) {}
  $("#videoViewer").classList.remove("vis");
  VV.item = null;
}

$("#vvClose").onclick = closeVideoViewer;

// ===== C3d: Полноразмерный просмотр постера =====
//
// Отдельный простой оверлей: карточка открывает его при готовом постере;
// кнопка «Воспроизвести видео» (только при доступном оригинале) ведёт
// в видеопросмотрщик. Просмотрщики изображений и видео не затрагивает.

let PV = { item: null };

function renderPosterMeta(it) {
  const parts = [];
  const dur = fmtVideoDuration(it.duration_s);
  if (dur) parts.push("длительность " + dur);
  if (it.width && it.height) parts.push(it.width + "×" + it.height);
  if (it.video_codec) parts.push(it.video_codec);
  $("#pvMeta").innerHTML =
    "<b>" + esc(it.filename) + "</b>" +
    (parts.length ? " · " + esc(parts.join(" · ")) : "") +
    "<br>/" + esc(it.relative_path || "") +
    "<br>" + esc(videoStateLabel(it));
}

function openPosterViewer(it) {
  PV.item = it;
  $("#posterViewer").classList.add("vis");
  $("#pvName").textContent = it.filename || "";
  const img = $("#pvImg");
  img.hidden = false;
  img.src = "/api/videos/" + encodeURIComponent(it.id) +
    "/poster?v=" + esc(it.mtime_ns || 0);
  img.onerror = () => {
    if (PV.item !== it) return;
    img.hidden = true;
    status("Постер недоступен.");
  };
  // Кнопка воспроизведения — только при доступном оригинале:
  // никаких неработающих контролов (требование C3d #4).
  $("#pvPlay").hidden = !it.available;
  renderPosterMeta(it);
}

function closePosterViewer() {
  $("#pvImg").removeAttribute("src");
  $("#posterViewer").classList.remove("vis");
  PV.item = null;
}

$("#pvClose").onclick = closePosterViewer;
$("#pvPlay").onclick = () => {
  const it = PV.item;
  if (!it) return;
  closePosterViewer();
  openVideoViewer(it);
};
document.addEventListener("keydown", e => {
  if (!$("#posterViewer").classList.contains("vis")) return;
  // При открытой палитре команд Escape принадлежит ей (общий обработчик ниже).
  if ($("#cmd").classList.contains("vis")) return;
  if (e.key === "Escape") { e.preventDefault(); closePosterViewer(); }
});
document.addEventListener("keydown", e => {
  if (!$("#videoViewer").classList.contains("vis")) return;
  // При открытой палитре команд Escape принадлежит ей (общий обработчик ниже).
  if ($("#cmd").classList.contains("vis")) return;
  if (e.key === "Escape") { e.preventDefault(); closeVideoViewer(); }
});
// Зум колесом и панорама перетаскиванием.
$("#vBody").addEventListener("wheel", e => {
  e.preventDefault();
  V.scale = Math.min(12, Math.max(0.2, V.scale * Math.pow(1.15, -e.deltaY / 100)));
  vTransform();
}, { passive: false });
$("#vBody").addEventListener("mousedown", e => {
  if (e.target.closest("button")) return;
  V.drag = { x: e.clientX - V.tx, y: e.clientY - V.ty };
  $("#vBody").classList.add("dragging");
});
window.addEventListener("mousemove", e => {
  if (!V.drag) return;
  V.tx = e.clientX - V.drag.x;
  V.ty = e.clientY - V.drag.y;
  vTransform();
});
window.addEventListener("mouseup", () => {
  V.drag = null;
  $("#vBody").classList.remove("dragging");
});

// ===== Задания и очередь =====

let jobsPaused = false;
let hideDoneJobs = false;

function renderTask(j) {
  const active = ["pending", "running"].includes(j.status);
  const done = j.status === "completed";
  const failed = j.status === "failed";
  const cls = done ? "task done" : failed ? "task fail" : active ? "task" : "task que";
  const tagCls = done ? "tag ok" : failed ? "tag err" : active ? "tag info" : "tag";
  const pct = done ? 100 : Math.max(0, Math.min(100, Math.round((Number(j.progress) || 0) * 100)));
  const cancel = active
    ? '<button data-cancel="' + esc(j.id) + '" type="button" title="Отменить задание">Отменить</button>'
    : "";
  return '<div class="' + cls + '">' +
    '<div class="thead"><span class="tname">' + esc(jobKind(j.kind)) + "</span>" +
    '<span class="twhere">' + esc(jobDetails(j)) + "</span>" +
    '<span class="' + tagCls + '">' + esc(jobStatus(j.status)) + "</span></div>" +
    '<div class="tbar"><i class="' + (done ? "done" : "") + '" style="width:' + (done ? 100 : pct) + '%"></i></div>' +
    '<div class="tfoot"><span>' + esc(j.error || j.progress_msg || "") + "</span>" +
    '<span class="sp"></span><span>' + esc(fmtDate(j.created_at)) + "</span>" + cancel + "</div></div>";
}

async function loadJobs() {
  const { items, paused } = await api("/api/jobs?limit=100");
  jobsPaused = !!paused;
  $("#queueState").textContent = paused ? "Очередь приостановлена" : "Очередь работает";
  $("#qToggle").textContent = paused ? "Возобновить очередь" : "Приостановить очередь";
  const active = items.filter(j => ["pending", "running"].includes(j.status)).length;
  $("#actCount").textContent = active ? "активных: " + active : "нет активных";
  const filter = $("#jobsFilter").value;
  const visible = items.filter(j => {
    if (hideDoneJobs && ["completed", "cancelled"].includes(j.status)) return false;
    if (filter === "active") return ["pending", "running"].includes(j.status);
    if (filter === "done") return ["completed", "cancelled"].includes(j.status);
    if (filter === "failed") return j.status === "failed";
    return true;
  });
  $("#taskList").innerHTML = visible.length
    ? visible.map(renderTask).join("")
    : '<div class="nempty">Заданий в этой категории нет.</div>';
}

$("#jobsFilter").onchange = () => loadJobs().catch(e => status(e.message));
$("#actClear").onclick = () => {
  hideDoneJobs = !hideDoneJobs;
  $("#actClear").textContent = hideDoneJobs ? "Показать завершённые" : "Скрыть завершённые";
  loadJobs().catch(() => {});
};
$("#qToggle").onclick = async () => {
  try {
    await api(jobsPaused ? "/api/jobs/resume" : "/api/jobs/pause", { method: "POST" });
    await loadJobs();
    status(jobsPaused ? "Очередь приостановлена" : "Очередь возобновлена");
  } catch (e) {
    status("Не удалось изменить состояние очереди: " + e.message);
  }
};
$("#taskList").onclick = async e => {
  const b = e.target.closest("button[data-cancel]");
  if (!b) return;
  try {
    await api("/api/jobs/" + b.dataset.cancel + "/cancel", { method: "POST" });
    await loadJobs();
  } catch (err) {
    status("Не удалось отменить задание: " + err.message);
  }
};
$("#actHead").onclick = () => $("#act").classList.toggle("exp");
setInterval(() => { if (AUTHED) loadJobs().catch(() => {}); }, 2000);

// Наблюдение за сканированием: опрос задания до завершения, затем
// перезагрузка каталога. Пока корень сканируется именно этим заданием,
// цикл продолжается; повторный запуск замещает наблюдателя.
async function watchScan(rootId, jobId) {
  while (activeScans.get(rootId) === jobId) {
    await new Promise(resolve => setTimeout(resolve, 900));
    const job = await api("/api/jobs/" + jobId);
    if (job.status === "pending" || job.status === "running") {
      status("Сканирование: " + (job.progress_msg || "подготовка…"));
      await loadVolumes();
      continue;
    }
    activeScans.delete(rootId);
    await loadVolumes();
    await loadGalleryContent();
    if (job.status === "completed") {
      let result = {};
      try { result = JSON.parse(job.result_json || "{}"); } catch {}
      status("Сканирование завершено: " + (result.files ?? 0) + " файлов, новых " + (result.new ?? 0) + ", изменено " + (result.changed ?? 0) + ". Миниатюры создаются в фоне.");
    } else {
      status("Сканирование " + jobStatus(job.status) + (job.error ? ": " + job.error : ""));
    }
    return;
  }
}

// ===== Правая панель: выбранное изображение =====

let inspItem = null;   // карточка галереи, выбранная для панели
let inspMeta = null;   // нормализованные метаданные, если уже загружены

// Панель инспектора: свёрнута в рельс 44px (.rail) или развёрнута. На узких
// экранах (<640px) свёрнутая панель — right-оверлей за краем (.open показывает).
// Семантика кнопки #inspToggle: .on = панель СВЁРНУТА (едино для ◧/◨).
//
// Задача №4: состояние панелей = адаптивное (matchMedia-полосы 900/640) +
// пользовательское (userNavOpen/userInspOpen, null = по адаптивному умолчанию).
// Единая идемпотентная applyPanelState() выводит классы .rail/.open/.on;
// listeners matchMedia срабатывают только на пересечении breakpoint, поэтому
// мелкий resize внутри полосы ничего не сбрасывает.
function inspectorCollapsed() {
  const box = $("#insp");
  return box.classList.contains("rail") || box.classList.contains("hidden");
}

function showInspectorPanel() {
  userInspOpen = true;
  applyPanelState();
  if (!inspItem) renderEmptyInspector();
}

function collapseInspectorPanel() {
  userInspOpen = false;
  applyPanelState();
}

function toggleInspectorPanel() {
  const box = $("#insp");
  const tiny = MQ_TINY.matches;
  const expanded = tiny ? box.classList.contains("open") : !box.classList.contains("rail");
  userInspOpen = !expanded;
  applyPanelState();
  if (userInspOpen && !inspItem) renderEmptyInspector();
}

// Пустое состояние панели: шапка с кнопкой ◨ и подсказка. Вызывается, когда
// панель показывается без выбранного изображения.
function renderEmptyInspector() {
  const box = $("#insp");
  box.innerHTML =
    '<div class="ihead phead"><span class="ititle">Инспектор</span>' +
    '<button class="ptoggle" id="inspToggle" type="button" title="Свернуть панель" aria-label="Свернуть или развернуть правую панель">◨</button></div>' +
    '<div class="isec" style="color:var(--mut2);font-size:12px">Выберите изображение в галерее — здесь появятся его свойства и действия.</div>';
  bindInspToggle();
}

function setInspector(it) {
  inspItem = it || null;
  inspMeta = null;
  renderInspector();
  // №58: в узкой полосе (640–899) панель следует за содержимым: открытие
  // элемента разворачивает её, закрытие — схлопывает. Действует только без
  // ручного переопределения (userInspOpen === null); полосы ≥900 и <640 не
  // затрагиваются.
  if (userInspOpen === null && MQ_NARROW.matches && !MQ_TINY.matches) {
    applyPanelState();
  }
}

function renderInspector() {
  const box = $("#insp");
  if (!inspItem) { renderEmptyInspector(); return; }
  box.classList.remove("hidden");
  const it = inspItem;
  const statusLabels = { corrupt: "повреждён", missing: "не найден", offline: "оффлайн" };
  // Образец-превью: у глобального образца нет локального id (картинка —
  // blob-URL из общего хранилища), у локального может не быть relative_path.
  const thumb = it.globalSample
    ? (it.imageUrl || "")
    : "/api/images/" + encodeURIComponent(it.id) + "/thumbnail?v=" + (it.mtime_ns || 0);
  const state = it.globalSample ? "глобальный образец"
    : it.volume_status === "offline" ? "носитель оффлайн"
    : it.scan_status === "ok" ? "в каталоге"
    : (statusLabels[it.scan_status] || it.scan_status || "—");
  // Доступность действий: глобальному образцу доступны только просмотр и
  // закрытие; локальному.preview без relative_path — всё, кроме «папки».
  const actEnabled = {
    open: !it.globalSample,
    smp: !it.globalSample,
    sim: !it.globalSample,
    folder: !it.globalSample && !!it.relative_path,
    ocr: !it.globalSample,
    vec: !it.globalSample,
    raw: !it.globalSample,
  };
  const dis = k => actEnabled[k] ? "" : " disabled";
  const rows = [
    ["Имя файла", it.filename || "—"],
    ["Путь", it.relative_path ? "/" + it.relative_path : "—"],
    ["Состояние", state],
  ];
  if (inspMeta) {
    const dimensions = inspMeta.width != null && inspMeta.height != null
      ? inspMeta.width + "×" + inspMeta.height : "—";
    rows.push(["Технические данные", [dimensions, inspMeta.format, inspMeta.mode].filter(Boolean).join(" · ") || "—"]);
    rows.push(["Размер файла", inspMeta.fileSize != null && Number.isFinite(Number(inspMeta.fileSize))
      ? (Number(inspMeta.fileSize) / 1024).toFixed(1) + " KB" : "—"]);
    rows.push(["Дата файла", fmtDate(inspMeta.createdAtFs)]);
  }
  box.innerHTML =
    '<div class="ihead phead"><span class="ititle">Инспектор</span>' +
    '<button class="ptoggle" id="inspToggle" type="button" title="Свернуть панель" aria-label="Свернуть или развернуть правую панель">◨</button></div>' +
    '<div class="iprev"><img id="inspImg" src="' + thumb + '" alt="" title="Открыть в просмотрщике"></div>' +
    '<div class="isec"><div class="it2">Сведения</div>' +
    rows.map(r => '<div class="row"><span class="l">' + esc(r[0]) + '</span>' +
      '<span class="v" title="' + esc(r[1]) + '">' + esc(r[1]) + "</span></div>").join("") +
    "</div>" +
    '<div class="isec"><div class="it2">Действия</div>' +
    '<div class="acts">' +
    '<button class="btn" id="iOpen" type="button"' + dis("open") + ">Открыть в просмотрщике</button>" +
    '<button class="btn" id="iSmp" type="button"' + dis("smp") + ">Назначить образцом</button>" +
    '<button class="btn" id="iSim" type="button"' + dis("sim") + ">Найти похожие</button>" +
    '<button class="btn" id="iFolder" type="button"' + dis("folder") + ">Открыть папку в каталоге</button>" +
    '<button class="btn" id="iOcr" type="button"' + dis("ocr") + ">Распознать текст (OCR)</button>" +
    '<button class="btn" id="iVec" type="button"' + dis("vec") + ">Подготовить поиск по сходству</button>" +
    '<button class="btn ghost" id="iRaw" type="button"' + dis("raw") + ">Показать EXIF</button>" +
    "</div>" +
    '<div class="raw hidden" id="iRawBox" style="margin-top:7px"></div>' +
    "</div>";
  const openInViewer = () => {
    if (it.globalSample) return; // у глобального образца нет локального id
    const i = G.items.findIndex(x => x.id === it.id);
    if (i >= 0) openViewer(G.items[i], i, G.items);
    else openViewer(it, 0, [it]);
  };
  bindInspToggle();
  $("#inspImg").onclick = openInViewer;
  $("#iOpen").onclick = openInViewer;
  $("#iSmp").onclick = () => assignSample(it, "Образец: ");
  $("#iSim").onclick = async () => {
    await assignSample(it, "Образец: ");
    setMode("sample");
    closeViewer();
    runSearch();
  };
  $("#iFolder").onclick = onGalleryChange(async () => {
    try { await openFolderForItem(it); }
    catch (err) { status("Не удалось открыть папку: " + err.message); }
  });
  $("#iOcr").onclick = async () => {
    try {
      const result = await api("/api/ocr/images", { method: "POST", json: { image_ids: [it.id] } });
      status("OCR поставлен в очередь · задание " + String(result.job_id || "").slice(0, 8));
      loadJobs().catch(() => {});
    } catch (e) {
      status("Не удалось поставить OCR в очередь: " + e.message);
    }
  };
  $("#iVec").onclick = async () => {
    try {
      const result = await api("/api/embeddings/images", { method: "POST", json: { image_ids: [it.id] } });
      status("Задание на вектор поставлено в очередь · задание " + String(result.job_id || "").slice(0, 8));
      loadJobs().catch(() => {});
    } catch (e) {
      status("Не удалось поставить задание в очередь: " + e.message);
    }
  };
  $("#iRaw").onclick = async () => {
    const raw = $("#iRawBox");
    if (!raw.classList.contains("hidden")) {
      raw.classList.add("hidden");
      $("#iRaw").textContent = "Показать EXIF";
      return;
    }
    raw.classList.remove("hidden");
    $("#iRaw").textContent = "Скрыть EXIF";
    raw.textContent = "Загрузка…";
    try {
      const meta = await api("/api/images/" + encodeURIComponent(it.id));
      inspMeta = normalizeViewerMetadata(meta, it);
      let text = meta.exif_json || "";
      try { text = JSON.stringify(JSON.parse(text), null, 2); } catch {}
      raw.textContent = text || "EXIF отсутствует.";
    } catch (e) {
      raw.textContent = "Не удалось загрузить метаданные: " + e.message;
    }
  };
}

// Кнопка ◨ перерисовывается вместе с содержимым панели (renderInspector /
// renderEmptyInspector), поэтому обработчик вешается на каждый рендер.
function bindInspToggle() {
  const btn = $("#inspToggle");
  if (btn) btn.onclick = toggleInspectorPanel;
}

// ===== Мастер подключения папок =====

const WIZ_STEPS = ["Носитель", "Источники", "Подтверждение"];
let wizState = null;

function openWizard() {
  wizState = {
    step: 0, busy: false,
    volumeId: "", volumeLabel: "",
    newPath: "", mode: "",
    roots: [], newRootIds: new Set(), scanIds: new Set(),
  };
  renderWizStep();
  openOv("ovWizard");
}

function wizError(msg) {
  const box = $("#wizError");
  if (box) box.textContent = msg || "";
}

function renderWizStep() {
  const steps = $("#wizSteps");
  steps.innerHTML = WIZ_STEPS.map((label, i) =>
    '<div class="step ' + (i === wizState.step ? "on" : i < wizState.step ? "dn" : "") +
    '" data-step="' + i + '">' + (i < wizState.step ? "✓ " : (i + 1) + ". ") + esc(label) + "</div>").join("");
  steps.querySelectorAll(".step").forEach(s => {
    s.onclick = () => {
      const i = Number(s.dataset.step);
      if (i < wizState.step && !wizState.busy) { wizState.step = i; renderWizStep(); }
    };
  });
  const body = $("#wizBody");
  const next = $("#wizNext");
  next.disabled = wizState.busy;
  next.textContent = wizState.step === 2 ? "Сканировать" : "Далее";
  if (wizState.step === 0) {
    const vols = volumeCache.current || [];
    body.innerHTML =
      "<p>Выберите носитель, который уже подключён, или укажите путь к новому.</p>" +
      (vols.length ? '<div class="plist">' + vols.map(v => {
        const on = v.id === wizState.volumeId;
        return '<div class="pitem" data-vol="' + esc(v.id) + '" style="' + (on ? "border-color:#4a6a9a" : "") + '">' +
          '<span class="nm">' + esc(volumeDisplayName(v)) + "</span>" +
          '<span class="tag" title="' + esc(volumeTypeLabel(v)) + '">' + esc(volumeTypeLabel(v)) + "</span>" +
          '<span class="tag ' + (v.status === "online" ? "ok" : "warn") + '">' +
          esc(v.status === "online" ? "онлайн" : (v.status || "—")) + "</span></div>";
      }).join("") + "</div>" : '<p class="hint">Подключённых носителей нет — укажите путь ниже.</p>') +
      '<div class="field"><label for="wizNewPath">Путь к носителю</label>' +
      '<input type="text" id="wizNewPath" placeholder="Например, D:\\Фото" value="' + esc(wizState.newPath) + '"></div>' +
      '<div class="err" id="wizError"></div>';
    body.querySelectorAll(".pitem[data-vol]").forEach(p => {
      p.onclick = () => {
        wizState.volumeId = p.dataset.vol;
        wizState.newPath = "";
        const v = (volumeCache.current || []).find(x => x.id === p.dataset.vol);
        wizState.volumeLabel = v ? volumeDisplayName(v) : p.dataset.vol;
        renderWizStep();
      };
    });
  } else if (wizState.step === 1) {
    // Шаг «Источники»: два прямых действия без промежуточной кнопки «Далее».
    // «Выбрать папки» СРАЗУ открывает нативный диалог Windows (мультивыбор);
    // «Добавить весь носитель» добавляет корень всего носителя. После успеха —
    // переход к шагу подтверждения; при отмене диалога остаёмся на шаге.
    body.innerHTML =
      "<p>Носитель: <b>" + esc(wizState.volumeLabel) + "</b></p>" +
      '<div class="opt" id="wizPick"><div><div class="tt">Выбрать папки</div>' +
      '<div class="dd">Откроется системный выбор одной или нескольких папок; каждая станет корнем каталога.</div></div></div>' +
      '<div class="opt" id="wizFull"><div><div class="tt">Добавить весь носитель</div>' +
      '<div class="dd">В каталог будет добавлен корень всего носителя.</div></div></div>' +
      '<div class="err" id="wizError"></div>';
    $("#wizPick").classList.toggle("on", wizState.mode === "pick");
    $("#wizFull").classList.toggle("on", wizState.mode === "full");
    $("#wizPick").onclick = () => wizAddSources("pick");
    $("#wizFull").onclick = () => wizAddSources("full");
  } else {
    const roots = wizState.roots;
    body.innerHTML =
      "<p>Отметьте папки для первичного сканирования. Без сканирования миниатюры не появятся.</p>" +
      (roots.length ? '<div class="plist">' + roots.map(r => {
        const label = r.relative_path ? "/" + r.relative_path : "/ (весь носитель)";
        return '<label class="pitem"><input type="checkbox" data-scan="' + esc(r.id) + '"' +
          (wizState.scanIds.has(r.id) ? " checked" : "") + '>' +
          '<span class="nm">' + esc(label) + "</span>" +
          (wizState.newRootIds.has(r.id) ? '<span class="tag ok">новая</span>' : "") + "</label>";
      }).join("") + "</div>" : '<p class="hint">Корней нет — вернитесь на шаг «Папки».</p>') +
      '<div class="err" id="wizError"></div>';
    body.querySelectorAll("input[data-scan]").forEach(cb => {
      cb.onchange = () => {
        if (cb.checked) wizState.scanIds.add(cb.dataset.scan);
        else wizState.scanIds.delete(cb.dataset.scan);
      };
    });
  }
}

$("#wizNext").onclick = async () => {
  if (!wizState || wizState.busy) return;
  wizState.busy = true;
  $("#wizNext").disabled = true;
  try {
    if (wizState.step === 0) {
      const input = $("#wizNewPath");
      const path = ((input && input.value) || "").trim();
      if (!wizState.volumeId && !path) { wizError("Выберите носитель или укажите путь."); return; }
      if (path) {
        const volume = await api("/api/volumes", {
          method: "POST", json: { path, create_marker: false, allow_system_marker: false },
        });
        wizState.volumeId = volume.id;
        // После регистрации носитель есть в каталоге: берём его человекочитаемое
        // имя из свежего списка (loadVolumes ниже обновит volumeCache), а не из
        // ответа API, где может не быть media_type/anchor.
        const fresh = (volumeCache.current || []).find(x => x.id === volume.id);
        wizState.volumeLabel = fresh ? volumeDisplayName(fresh) : (volume.label || volume.path || volume.id);
        await loadVolumes();
      }
      wizState.step = 1;
      wizState.mode = "";
    } else if (wizState.step === 1) {
      // Прямое действие уже выполнено в wizAddSources; «Далее» на этом шаге
      // не нужно — но если пользователь нажал его без выбора, просим выбрать.
      if (!wizState.mode) { wizError("Выберите, как добавлять папки."); return; }
    } else {
      const ids = Array.from(wizState.scanIds);
      if (!ids.length) { wizError("Отметьте хотя бы одну папку."); return; }
      for (const rid of ids) {
        const job = await api("/api/roots/" + rid + "/scan", { method: "POST" });
        if (job && job.job_id) {
          activeScans.set(rid, job.job_id);
          watchScan(rid, job.job_id).catch(() => {});
        }
      }
      status("Сканирование поставлено в очередь: папок — " + ids.length + ".");
      loadJobs().catch(() => {});
      closeOv("ovWizard");
      await loadVolumes();
    }
  } catch (e) {
    wizError(e.message);
  } finally {
    wizState.busy = false;
    const next = $("#wizNext");
    if (next) next.disabled = false;
  }
  renderWizStep();
};

// Прямое действие шага «Источники»: mode "pick" — нативный мультивыбор папок
// (POST /{vid}/roots/pick), mode "full" — корень всего носителя
// (POST /{vid}/roots {relative_path:""}). После успеха — шаг подтверждения;
// при cancelled:true пользователь остаётся на шаге. Общая блокировка busy,
// как у wizNext, чтобы не запустить два действия одновременно.
async function wizAddSources(mode) {
  if (!wizState || wizState.busy) return;
  wizState.busy = true;
  const next = $("#wizNext");
  if (next) next.disabled = true;
  try {
    let addedIds = [];
    if (mode === "pick") {
      const result = await api("/api/volumes/" + wizState.volumeId + "/roots/pick", { method: "POST" });
      if (result.cancelled) return; // отмена диалога — остаёмся на шаге
      addedIds = (result.added || []).map(r => r.id);
    } else {
      const root = await api("/api/volumes/" + wizState.volumeId + "/roots", {
        method: "POST", json: { relative_path: "" },
      });
      if (root && root.id) addedIds = [root.id];
    }
    const { items } = await api("/api/volumes/" + wizState.volumeId + "/roots");
    wizState.roots = items;
    wizState.newRootIds = new Set(addedIds);
    wizState.scanIds = new Set(addedIds);
    delete volumeRootsCache[wizState.volumeId];
    await loadVolumes();
    await loadRoots();
    renderNavTree();
    renderCrumb();
    wizState.mode = mode;
    wizState.step = 2;
  } catch (e) {
    wizError(e.message);
  } finally {
    wizState.busy = false;
    const next2 = $("#wizNext");
    if (next2) next2.disabled = false;
  }
  renderWizStep();
}

// ===== Палитра команд =====

let cmdIndex = 0;
let cmdFiltered = [];

function getCmds() {
  const cmds = [];
  cmds.push({ grp: "Библиотеки", label: "Переключить библиотеку", hint: "менеджер",
              run: () => { renderLibs(); openOv("ovLibs"); } });
  cmds.push({ grp: "Библиотеки", label: "Создать библиотеку", run: () => openOv("ovCreate") });
  cmds.push({ grp: "Носители", label: "Подключить папку к библиотеке", run: () => openWizard() });
  cmds.push({ grp: "Носители", label: "Открыть очередь заданий",
              run: () => { $("#act").classList.add("exp"); loadJobs().catch(() => {}); } });
  if (SEARCH.sample) cmds.push({ grp: "Поиск", label: "Убрать образец", run: () => clearSample() });
  cmds.push({ grp: "Поиск", label: "Текстовый поиск", run: () => { setMode("text"); $("#qInput").focus(); } });
  cmds.push({ grp: "Поиск", label: "Поиск по смыслу", run: () => { setMode("semantic"); $("#qInput").focus(); } });
  cmds.push({ grp: "Поиск", label: "Поиск по образцу", run: () => { setMode("sample"); $("#qInput").focus(); } });
  cmds.push({ grp: "Интерфейс", label: "О программе", run: () => openAbout() });
  cmds.push({ grp: "Интерфейс", label: "Выйти", run: () => $("#logout").click() });
  return cmds;
}

function renderCmd() {
  const q = ($("#cmdInput").value || "").trim().toLowerCase();
  const all = getCmds();
  cmdFiltered = q ? all.filter(c => (c.label + " " + (c.grp || "")).toLowerCase().includes(q)) : all;
  if (cmdIndex >= cmdFiltered.length) cmdIndex = 0;
  const list = $("#cmdList");
  if (!cmdFiltered.length) { list.innerHTML = '<div class="cm grp">Ничего не найдено</div>'; return; }
  let html = "";
  let lastGrp = null;
  cmdFiltered.forEach((c, i) => {
    if (c.grp && c.grp !== lastGrp) { html += '<div class="cm grp">' + esc(c.grp) + "</div>"; lastGrp = c.grp; }
    html += '<div class="cm' + (i === cmdIndex ? " on" : "") + '" data-cmd="' + i + '">' +
      "<span>" + esc(c.label) + "</span>" +
      (c.hint ? '<span class="h">' + esc(c.hint) + "</span>" : "") + "</div>";
  });
  list.innerHTML = html;
  list.querySelectorAll(".cm[data-cmd]").forEach(el => {
    el.onclick = () => { cmdIndex = Number(el.dataset.cmd); runCmd(); };
    el.onmouseenter = () => { cmdIndex = Number(el.dataset.cmd); renderCmd(); };
  });
}

function runCmd() {
  const c = cmdFiltered[cmdIndex];
  closeCmd();
  if (c && c.run) c.run();
}

function openCmd() {
  $("#cmdInput").value = "";
  cmdIndex = 0;
  renderCmd();
  $("#cmd").classList.add("vis");
  $("#cmdInput").focus();
}
function closeCmd() { $("#cmd").classList.remove("vis"); }

$("#cmdInput").addEventListener("input", () => { cmdIndex = 0; renderCmd(); });
$("#cmdInput").addEventListener("keydown", e => {
  if (e.key === "ArrowDown") { e.preventDefault(); cmdIndex = Math.min(cmdFiltered.length - 1, cmdIndex + 1); renderCmd(); }
  else if (e.key === "ArrowUp") { e.preventDefault(); cmdIndex = Math.max(0, cmdIndex - 1); renderCmd(); }
  else if (e.key === "Enter") { e.preventDefault(); runCmd(); }
  else if (e.key === "Escape") { e.preventDefault(); closeCmd(); }
});
$("#cmd").addEventListener("mousedown", e => { if (e.target === $("#cmd")) closeCmd(); });
$("#btnCmd").onclick = openCmd;
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K")) { e.preventDefault(); openCmd(); }
});

// ===== Навигатор и общие клавиши =====

// Кнопка ◧ в шапке навигатора. На широком экране (>899px) — рельс 44px
// (.rail, .on = свёрнута). На узком (640–899px) — по умолчанию ВИДИМЫЙ рельс;
// клик снимает rail и открывает fixed-оверлей (.open), повторный клик снимает
// .open и возвращает в рельс.
$("#navToggle").onclick = () => {
  const nav = $("#nav");
  const narrow = MQ_NARROW.matches;
  const expanded = narrow ? nav.classList.contains("open") : !nav.classList.contains("rail");
  userNavOpen = !expanded;
  applyPanelState();
};

// Escape закрывает по приоритету: палитра → оверлей → (просмотрщик —
// собственным обработчиком выше).
document.addEventListener("keydown", e => {
  if (e.key !== "Escape") return;
  if ($("#cmd").classList.contains("vis")) { closeCmd(); return; }
  const open = document.querySelector(".ov.vis");
  if (open) {
    if (open.id === "ovConfirm") settleConfirm(null);
    else open.classList.remove("vis");
  }
});

// ===== Инициализация =====

let initStarted = false;

async function initAfterAuth() {
  // Защита от двойного запуска: при старте инициализацию вызывают и вход
  // по токену, и продолжение основного сценария после showLogin.
  if (initStarted) return;
  initStarted = true;
  try {
    await loadVolumes(beginNav());
    await refreshLibraryControl();
    loadJobs().catch(() => {});
    await restoreGalleryState();
  } catch (e) {
    initStarted = false;
    throw e;
  }
}

// Задача №4: адаптивное состояние панелей + пересчёт при пересечении
// breakpoint в обе стороны. Полосы: ≥900 — обе колонками; 640–899 — навигатор
// рельс+оверлей, инспектор развёрнут ⇔ inspItem != null (№58: пустая панель
// схлопывается в рельс, зеркаля навигатору); <640 — инспектор рельс+оверлей.
// Пользовательский выбор (userNavOpen/userInspOpen) переживает пересечение
// полосы там, где это логично; внутри полосы resize ничего не меняет.
const MQ_NARROW = window.matchMedia("(max-width: 899px)");
const MQ_TINY = window.matchMedia("(max-width: 639px)");
let userNavOpen = null;
let userInspOpen = null;

// expanded в узкой полосе = оверлей (.open), в широкой = колонка без .rail;
// collapsed = рельс 44px с видимой кнопкой.
function panelExpanded(box, expanded, narrow) {
  if (narrow) {
    box.classList.toggle("open", expanded);
    box.classList.toggle("rail", !expanded);
  } else {
    box.classList.remove("open");
    box.classList.toggle("rail", !expanded);
  }
}

function applyPanelState() {
  const narrowNav = MQ_NARROW.matches;
  const tiny = MQ_TINY.matches;
  const navExp = userNavOpen !== null ? userNavOpen : !narrowNav;
  // №58: в узкой полосе (640–899) инспектор по умолчанию следует за
  // содержимым: развёрнут ⇔ inspItem != null. Полосы ≥900 и <640 сохраняют
  // прежнее адаптивное поведение; ручной выбор приоритетнее правила.
  const inspExp = userInspOpen !== null ? userInspOpen
    : (narrowNav && !tiny ? inspItem !== null : !tiny);
  panelExpanded($("#nav"), navExp, narrowNav);
  panelExpanded($("#insp"), inspExp, tiny);
  $("#navToggle").classList.toggle("on", !navExp);
  $("#inspToggle").classList.toggle("on", !inspExp);
}

MQ_NARROW.addEventListener("change", applyPanelState);
MQ_TINY.addEventListener("change", applyPanelState);

(async () => {
  try {
    renderCaps();
    renderNotices();
    renderNavSteps();
    renderCrumb();
    renderLibs();
    renderNavTree();
    updateSearchUi();
    renderEmptyInspector();
    applyPanelState();
    const s = await (await fetch("/api/auth/status")).json();
    $("#logout").hidden = !s.auth_required;
    AUTHED = s.authenticated;
    if (!AUTHED) await showLogin();
    await initAfterAuth();
  } catch (e) {
    status(e.message);
  }
})();