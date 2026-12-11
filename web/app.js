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
    loadVolumes(beginNav()).catch(() => {});
  } else {
    $("#login-error").textContent = "Неверный токен";
  }
};
$("#logout").onclick = async () => {
  await fetch("/api/auth/logout", { method: "POST" });
  AUTHED = false;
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
    try { msg = (await r.json()).message || msg; } catch {}
    throw new Error(msg);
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

async function refreshLibraryControl() {
  const select = $("#library-select");
  const create = $("#library-create");
  const label = $("#library-status");
  try {
    const [statusInfo, list] = await Promise.all([
      managerApi("/status"), managerApi("/libraries")
    ]);
    const libraries = Array.isArray(list.libraries) ? list.libraries : [];
    select.innerHTML = libraries.map(item =>
      '<option value="' + esc(item.id) + '">' + esc(item.name) + '</option>'
    ).join("");
    const activeId = statusInfo.library && statusInfo.library.id;
    select.value = activeId || "";
    select.disabled = statusInfo.running && libraries.length < 2;
    create.disabled = false;
    label.textContent = statusInfo.running
      ? (statusInfo.library ? "Активна" : "Нет активной библиотеки")
      : "Worker остановлен";
    select.title = statusInfo.library ? statusInfo.library.data_dir : "";
  } catch (error) {
    select.innerHTML = '<option value="">Одна библиотека</option>';
    select.disabled = true;
    create.disabled = true;
    label.textContent = "Без менеджера";
    label.title = "Для управления несколькими библиотеками запустите менеджер из каталога ImageVault: python -m launcher.manager. " + error.message;
  }
}

let libraryOperationInProgress = false;
function workerUrl(result) {
  if (typeof result.url !== "string") return null;
  try {
    const url = new URL(result.url);
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port) return null;
    return url.href;
  } catch { return null; }
}
function setLibraryControlsBusy(busy) {
  $("#library-select").disabled = busy || $("#library-select").options.length < 2;
  $("#library-create").disabled = busy;
}
// Контролы галереи, изменяющие её состояние: отключаются на время
// переключения, чтобы DOM не расходился с G.*. Защита от изменений «мимо
// обработчика» — обёртки onGalleryChange — второй уровень на случай
// программных изменений и уже запущенных асинхронных цепочек.
const GALLERY_CONTROL_IDS = ["f-volume", "f-root", "f-folder", "f-up", "f-apply",
  "f-view-all", "f-view-folders", "f-order", "f-status", "f-q", "pg-prev", "pg-next",
  "qInput", "qClear", "qGo", "withSample", "smpBtn", "image-query-btn"];
function setGalleryControlsBusy(busy) {
  for (const id of GALLERY_CONTROL_IDS) {
    const el = $("#" + id);
    if (el) el.disabled = busy;
  }
  if (!busy) {
    // Контролы, состояния которых управляет рендер, включаются обратно
    // по фактическим данным, а не вслепую.
    $("#f-up").disabled = !G.rootId || G.prefix === G.rootPath;
    const pages = Math.max(1, Math.ceil(G.total / G.pageSize));
    $("#pg-prev").disabled = G.page <= 1;
    $("#pg-next").disabled = G.page >= pages;
  }
}
$("#library-select").onchange = async () => {
  if (libraryOperationInProgress) return;
  const libraryId = $("#library-select").value;
  if (!libraryId) return;
  libraryOperationInProgress = true;
  setLibraryControlsBusy(true);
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
    $("#library-status").textContent = "Переключение…";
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
    // Блокировка снимается, если переход не состоялся: отмена подтверждения,
    // ошибка сохранения или сбоя переключения. При успешном переходе
    // страница выгружается, и галерея остаётся под блокировкой.
    if (!galleryTransitionDone) {
      gallerySwitching = false;
      setGalleryControlsBusy(false);
    }
    await refreshLibraryControl();
  }
};

$("#library-create").onclick = () => {
  $("#library-error").textContent = "";
  $("#library-name").value = "";
  $("#library-data-dir").value = "";
  $("#library-dialog").showModal();
  $("#library-name").focus();
};
$("#library-cancel").onclick = () => $("#library-dialog").close();
$("#library-form").onsubmit = async event => {
  event.preventDefault();
  if (libraryOperationInProgress) return;
  const name = $("#library-name").value.trim();
  const dataDir = $("#library-data-dir").value.trim();
  if (!name || !dataDir) return;
  const confirm = $("#library-confirm");
  libraryOperationInProgress = true;
  confirm.disabled = true;
  confirm.textContent = "Создание…";
  $("#library-error").textContent = "";
  // Блокировка галереи до первого await — как при простом переключении.
  gallerySwitching = true;
  setGalleryControlsBusy(true);
  try {
    // Сначала сохраняется состояние ТЕКУЩЕЙ галереи: если сохранение
    // не удалось, новая библиотека не создаётся — лишней зарегистрированной
    // записи не остаётся, и старая библиотека продолжает работать.
    // Только после успешного сохранения создаётся запись новой библиотеки
    // и выполняется переключение worker.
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
    confirm.textContent = "Создать и переключиться";
  }
};
const status = m => { $("#status-line").textContent = m; };
let actionDialogResolve = null;
function askAction({ title, message, confirmText = "Продолжить", danger = false,
                     inputLabel = "", inputValue = "", placeholder = "" }) {
  const dialog = $("#action-dialog");
  $("#action-dialog-title").textContent = title;
  $("#action-dialog-message").textContent = message;
  $("#action-dialog-confirm").textContent = confirmText;
  $("#action-dialog-confirm").classList.toggle("danger", danger);
  const label = $("#action-dialog-input-label");
  const input = $("#action-dialog-input");
  label.hidden = !inputLabel;
  label.textContent = inputLabel;
  input.hidden = !inputLabel;
  input.value = inputValue;
  input.placeholder = placeholder;
  return new Promise(resolve => {
    actionDialogResolve = resolve;
    dialog.returnValue = "";
    dialog.showModal();
    if (inputLabel) input.focus();
    else $("#action-dialog-confirm").focus();
  });
}
$("#action-dialog-form").onsubmit = event => {
  event.preventDefault();
  $("#action-dialog").close("confirm");
};
$("#action-dialog-cancel").onclick = () => $("#action-dialog").close("cancel");
$("#action-dialog").addEventListener("close", () => {
  const confirmed = $("#action-dialog").returnValue === "confirm";
  const input = $("#action-dialog-input");
  const resolve = actionDialogResolve;
  actionDialogResolve = null;
  if (resolve) resolve(confirmed ? (input.hidden ? true : input.value.trim()) : null);
});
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

let activeTab = "volumes";
// Вкладки интерфейса, которые могут быть сохранены как активная для
// библиотеки: значение хранится в собственном состоянии галереи этой
// библиотеки (gallery_state_v1 в настройках её worker'а), поэтому при
// возврате открывается вкладка, на которой пользователь уходил из неё.
const GALLERY_TABS = ["volumes", "gallery", "jobs"];
// Пользователь явно переключил вкладку в этой сессии. Только после
// восстановления или явного переключения payload начинает нести active_tab:
// дефолтная «volumes» при загрузке страницы не должна затирать сохранённую
// вкладку до завершения восстановления.
let galleryTabTouched = false;
const activeScans = new Map();

function applyTabUi(name) {
  activeTab = name;
  document.querySelectorAll("nav button[data-tab]").forEach(x =>
    x.classList.toggle("active", x.dataset.tab === name));
  document.querySelectorAll("section").forEach(s =>
    s.hidden = s.id !== "tab-" + name);
}

document.querySelectorAll("nav button[data-tab]").forEach(b => b.onclick = async () => {
  // Во время переключения библиотек новая навигация не начинается: иначе
  // восстановление/загрузка стартовали бы уже после формирования payload.
  if (galleryLocked()) return;
  galleryTabTouched = true;
  applyTabUi(b.dataset.tab);
  try {
    const token = beginNav();
    if (activeTab === "volumes") await loadVolumes(token);
    if (activeTab === "gallery") {
      if (galleryRestored) {
        await loadRoots(token);
        if (G.viewMode === "folders") await loadFolders(token);
        await loadImages(token);
      } else {
        // Первое открытие вкладки: восстанавливаем сохранённое состояние
        // галереи (том, корень, папку, режим, сортировку, фильтры, якорь).
        await restoreGalleryState();
      }
    }
    if (activeTab === "jobs") await loadJobs();
  } catch (e) { status(e.message); }
});

async function loadVolumes(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const { items } = await api("/api/volumes");
  if (navStale(token)) return;
  const sel = $("#f-volume");
  const previousVolume = G.volumeId || sel.value;
  sel.innerHTML = '<option value="">выберите носитель</option>' +
    items.map(v => `<option value="${v.id}">${esc(v.label || v.anchor)}${v.status === "offline" ? " · оффлайн" : ""}</option>`).join("");
  sel.value = items.some(v => v.id === previousVolume) ? previousVolume : "";
  const previousResolved = G.volumeId;
  G.volumeId = sel.value;
  // Смена разрешённого тома — смена контекста просмотра: сбрасываем выделение.
  if (G.volumeId !== previousResolved) clearGallerySelection();
  const box = $("#volumes-list");
  box.innerHTML = "";
  if (!items.length) {
    box.innerHTML = '<div class="empty-state">Носители ещё не зарегистрированы. Укажите путь к диску или каталогу выше и нажмите «Зарегистрировать».</div>';
    return items;
  }
  for (const v of items) {
    const roots = (await api(`/api/volumes/${v.id}/roots`)).items;
    if (navStale(token)) return;
    const card = document.createElement("div");
    card.className = "vol-card";
    card.innerHTML = `
      <div class="vol-head">
        <b>${esc(v.label || "(без метки)")}</b>
        <span class="badge ${v.status}">${v.status === "online" ? "Онлайн" : "Оффлайн"}</span>
      </div>
      <details class="vol-details">
        <summary>Технические сведения</summary>
        <span class="muted">${esc(v.anchor || "")} · ${esc(v.fs_type || "?")} · ${esc(v.media_type || "?")}
          · серийный номер ${esc(v.fs_serial || "?")} · маркер ${v.marker_uuid ? "есть" : "нет"}
          · последнее сканирование ${esc(fmtDate(v.last_scan_at))}</span>
      </details>
      ${v.identity_warning ? `<div class="warn">⚠ ${esc(v.identity_warning)}</div>` : ""}
      <div class="root-row">
        <button data-act="addroot" data-vid="${v.id}">Добавить папки…</button>
        <button data-act="addroot-full" data-vid="${v.id}">Весь носитель</button>
        <button data-act="rebind" data-vid="${v.id}">Перепривязать…</button>
      </div>
      <div class="hint">${roots.length ? "ImageVault индексирует добавленные папки. Нажмите «Добавить папки…», чтобы подключить ещё, или «Сканировать», чтобы добавить изображения в каталог." : "Следующий шаг: нажмите «Добавить папки…» и выберите одну или несколько соседних папок либо добавьте весь носитель."}</div>
      ${roots.map(r => {
        const scan = activeScans.get(r.id);
        const failed = r.last_scan_status === "failed";
        const pending = !!r.enabled && !r.last_scan_at && !failed && v.status === "online" && r.availability === "available";
        const state = !r.enabled
          ? '<span class="badge muted">Отключена</span>'
          : r.availability === "offline"
            ? '<span class="badge offline">Оффлайн</span>'
            : r.availability === "missing"
              ? '<span class="badge missing">Не найдена</span>'
              : failed ? '<span class="badge failed" title="' + esc(r.last_scan_error || "") + '">Ошибка сканирования</span>'
                : (!r.last_scan_at ? '<span class="badge pending">Не сканировалась</span>' : "");
        return '<div class="root-row ' + (pending ? "root-pending" : (failed ? "root-error" : "")) + '">' +
          '<code class="root-path">/' + esc(r.relative_path || "(весь носитель)") + '</code>' +
          state +
          '<span class="muted">последнее сканирование: ' + esc(fmtDate(r.last_scan_at)) + '</span>' +
          (scan ? '<span class="badge running">Сканирование…</span>' : "") +
          '<button data-act="scan" data-rid="' + r.id + '" data-full="' + (r.relative_path ? "0" : "1") + '" data-anchor="' + esc(v.anchor || "") + '" ' + (scan || !r.enabled || r.availability !== "available" ? "disabled" : "") + '>' + (scan ? "Выполняется" : "Сканировать") + '</button>' +
          '<button data-act="ocr" data-rid="' + r.id + '" ' + (r.availability !== "available" || v.status !== "online" ? "disabled" : "") + '>Распознать текст (OCR)</button>' +
          '<button data-act="toggle-root" data-rid="' + r.id + '" data-enabled="' + (r.enabled ? "1" : "0") + '">' + (r.enabled ? "Отключить" : "Включить") + '</button>' +
          '<button data-act="remove-root" data-rid="' + r.id + '" ' + (scan ? "disabled" : "") + '>Убрать из каталога</button></div>';
      }).join("")}`;
    box.appendChild(card);
  }
  return items;
}
$("#vol-register").onclick = async () => {
  try {
    await api("/api/volumes", { method: "POST", json: {
      path: $("#vol-path").value.trim(), create_marker: $("#vol-marker").checked } });
    status("носитель зарегистрирован"); loadVolumes();
  } catch (e) { alert(e.message); }
};
$("#volumes-list").onclick = async e => {
  const b = e.target.closest("button"); if (!b) return;
  try {
    if (b.dataset.act === "addroot") {
      const result = await api(`/api/volumes/${b.dataset.vid}/roots/pick`, { method: "POST" });
      if (result.cancelled) return;
      const count = (result.added || []).length;
      const skipped = (result.skipped || []).length;
      status("Добавлено папок: " + count + (skipped ? "; уже были подключены: " + skipped : ""));
      await loadVolumes();
    } else if (b.dataset.act === "addroot-full") {
      await api(`/api/volumes/${b.dataset.vid}/roots`, { method: "POST", json: { relative_path: "" } });
      status("Весь носитель добавлен в каталог");
      await loadVolumes();
    } else if (b.dataset.act === "scan") {
      const rootId = b.dataset.rid;
      if (b.dataset.full === "1") {
        const anchor = b.dataset.anchor || "корень носителя";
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
      const { job_id } = await api(`/api/roots/${rootId}/scan`, { method: "POST" });
      activeScans.set(rootId, job_id);
      status("Сканирование запущено…");
      await loadVolumes();
      watchScan(rootId, job_id).catch(err => status("Не удалось отследить сканирование: " + err.message));
    } else if (b.dataset.act === "toggle-root") {
      const enabled = b.dataset.enabled !== "1";
      await api(`/api/volumes/roots/${b.dataset.rid}`, {
        method: "PATCH", json: { enabled }
      });
      await loadVolumes();
      status(enabled ? "Папка включена для сканирования" : "Папка исключена из сканирования");
    } else if (b.dataset.act === "remove-root") {
      const rootId = b.dataset.rid;
      const preview = await api(`/api/volumes/roots/${rootId}/cleanup-preview`);
      const label = preview.relative_path ? "/" + preview.relative_path : "весь носитель";
      const message = `Убрать папку ${label} из каталога?\nИз каталога будут удалены записи для ${preview.image_count} изображений и их миниатюры. Оригинальные файлы и сама папка на диске останутся нетронутыми.`;
      if (!await askAction({ title: "Убрать папку из каталога", message, confirmText: "Убрать из каталога", danger: true })) return;
      const result = await api(`/api/volumes/roots/${rootId}`, { method: "DELETE" });
      if (G.rootId === rootId) { G.rootId = ""; G.rootPath = ""; G.prefix = ""; }
      status(`Убрано из каталога: ${result.deleted_images} изображений; миниатюр удалено: ${result.deleted_thumbnails}.`);
      await loadVolumes();
      if (activeTab === "gallery") { await loadRoots(); await loadFolders(); await loadImages(); }
    } else if (b.dataset.act === "rebind") {
      const p = await askAction({
        title: "Перепривязать носитель",
        message: "Укажите новый путь к тому же физическому носителю. Не выбирайте другой диск с похожим содержимым.",
        confirmText: "Перепривязать",
        inputLabel: "Новый путь к носителю",
        placeholder: "Например, E:\\"
      });
      if (p) {
        await api(`/api/volumes/${b.dataset.vid}/rebind`, { method: "POST", json: { path: p } });
        await loadVolumes();
        status("Носитель перепривязан");
      }
    } else if (b.dataset.act === "ocr") {
      const { job_id } = await api(`/api/roots/${b.dataset.rid}/ocr`, { method: "POST" });
      status("OCR поставлен в очередь · задание " + job_id.slice(0, 8));
      if (activeTab === "jobs") await loadJobs();
    }
  } catch (err) { alert(err.message); }
};

const G = { page: 1, pageSize: 60, total: 0, items: [], selection: new Set(), prefix: "", rootId: "", rootPath: "", volumeId: "", viewMode: "all", direction: "asc" };

// Единый токен навигационной операции (navSeq). Каждая смена состояния
// навигации (том, корень, папка, режим просмотра, фильтры, загрузка вкладки,
// восстановление при старте) начинает новую операцию и получает новый токен.
// Токен передаётся через всю цепочку загрузки (loadVolumes → loadRoots →
// loadFolders → loadImages); каждый асинхронный шаг сверяет токен до и после
// ожидания. Устаревший ответ отбрасывается полностью: он не меняет ни DOM,
// ни G.*, ни состояние загрузки, ни текущий список изображений.
// Функции, вызванные без токена (пагинация, watchScan, служебные refresh),
// привязываются к текущему поколению navSeq и тоже отбрасываются, если
// началась более новая навигация.
let navSeq = 0;
function beginNav() { return ++navSeq; }
function navStale(token) { return token !== navSeq; }

// Блокировка переключения: gallerySwitching выставляется вызывающим ДО
// первого await (обработчики выбора/создания библиотеки), поэтому
// пользовательские изменения заблокированы на всю операцию;
// galleryTransitionDone означает, что переход подготовлен. Все пути
// пользовательского изменения состояния галереи обёрнуты в onGalleryChange:
// под блокировкой новые изменения не запускаются, а идущие цепочки
// регистрируются в galleryNavInFlight — flushGalleryState дожидается их
// завершения перед формированием payload, поэтому принудительный PUT
// содержит последнее полностью согласованное состояние, а не промежуточное.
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
  document.querySelectorAll("#grid .cell .sel").forEach(cb => { cb.checked = false; });
  updateBulkActions();
}

function updateBulkActions() {
  const count = G.selection.size;
  $("#bulk-selection-count").textContent = count + " выбрано";
  $("#bulk-ocr").disabled = count === 0 || count > 500;
  $("#bulk-embeddings").disabled = count === 0 || count > 500;
  $("#bulk-clear").disabled = count === 0;
  const pageFullySelected = G.items.length &&
    G.items.every(it => G.selection.has(it.id) || it.volume_status !== "online" || it.scan_status !== "ok");
  const pageHasUnselected = G.items.some(it =>
    it.volume_status === "online" && it.scan_status === "ok" && !G.selection.has(it.id));
  $("#bulk-select-page").disabled = count >= 500 || !pageHasUnselected;
  $("#bulk-select-page").textContent = pageFullySelected
    ? "Страница выбрана" : (count >= 500 ? "Лимит 500 выбран" : "Выбрать страницу");
  $("#bulk-selection-count").title = count > 500
    ? "API принимает не более 500 изображений за одно задание"
    : "Выбранные изображения можно обрабатывать пакетно";
}

async function runBulkImageJob(kind) {
  const imageIds = Array.from(G.selection);
  if (!imageIds.length) return;
  if (imageIds.length > 500) {
    status("За одно пакетное задание можно отправить не более 500 изображений.");
    return;
  }
  const isOCR = kind === "ocr";
  const button = isOCR ? $("#bulk-ocr") : $("#bulk-embeddings");
  const label = isOCR ? "OCR" : "Embeddings";
  button.disabled = true;
  try {
    const result = await api(isOCR ? "/api/ocr/images" : "/api/embeddings/images", {
      method: "POST", json: { image_ids: imageIds }
    });
    G.selection.clear();
    $("#grid").querySelectorAll(".sel").forEach(selector => { selector.checked = false; });
    updateBulkActions();
    status(label + " поставлен в очередь для " + imageIds.length +
      " изображений · задание " + String(result.job_id || "").slice(0, 8));
    if (activeTab === "jobs") await loadJobs();
  } catch (err) {
    status("Не удалось поставить " + label + " в очередь: " + err.message);
  } finally {
    updateBulkActions();
  }
}

$("#bulk-select-page").onclick = () => {
  const eligible = G.items.filter(it => it.volume_status === "online" && it.scan_status === "ok");
  const newIds = eligible.filter(it => !G.selection.has(it.id));
  const available = Math.max(0, 500 - G.selection.size);
  for (const it of newIds.slice(0, available)) G.selection.add(it.id);
  if (newIds.length > available) status("Выбрано 500 изображений — это лимит одного пакетного задания.");
  updateBulkActions();
  loadImages().catch(err => status(err.message));
};
$("#bulk-clear").onclick = () => {
  G.selection.clear();
  updateBulkActions();
  loadImages().catch(err => status(err.message));
};
$("#bulk-ocr").onclick = () => runBulkImageJob("ocr");
$("#bulk-embeddings").onclick = () => runBulkImageJob("embeddings");
function renderBreadcrumbs() {
  const box = $("#f-breadcrumb");
  box.innerHTML = "";
  const addCrumb = (label, prefix) => {
    const b = document.createElement("button");
    b.type = "button"; b.className = "crumb"; b.textContent = label;
    b.dataset.prefix = prefix; box.appendChild(b);
  };
  addCrumb("Все папки", G.rootPath);
  const suffix = G.prefix === G.rootPath ? "" :
    G.prefix.slice(G.rootPath.length).replace(/^\/+/, "");
  let prefix = G.rootPath;
  for (const part of (suffix ? suffix.split("/").filter(Boolean) : [])) {
    prefix = prefix ? prefix + "/" + part : part;
    const sep = document.createElement("span");
    sep.className = "muted"; sep.textContent = "/"; box.appendChild(sep);
    addCrumb(part, prefix);
  }
}
async function loadRoots(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const volumeId = $("#f-volume").value;
  const select = $("#f-root");
  if (!volumeId) {
    select.innerHTML = '<option value="">сначала выберите носитель</option>';
    select.disabled = true;
    G.rootId = ""; G.rootPath = ""; G.prefix = "";
    return [];
  }
  const { items } = await api("/api/volumes/" + volumeId + "/roots");
  if (navStale(token)) return;
  const previousRoot = G.rootId;
  select.innerHTML = '<option value="">выберите папку каталога…</option>' +
    items.map(root => '<option value="' + esc(root.id) + '">' +
      esc((root.relative_path ? "/" + root.relative_path : "/ (весь носитель)") +
        (root.availability === "offline" ? " · оффлайн" : root.availability === "missing" ? " · не найдена" : "")) + '</option>').join("");
  select.disabled = items.length === 0;
  const selected = items.find(root => root.id === previousRoot) || (items.length === 1 ? items[0] : null);
  if (selected) {
    select.value = selected.id;
    G.rootId = selected.id;
    G.rootPath = selected.relative_path || "";
    if (!G.prefix || (G.rootPath && !(G.prefix === G.rootPath || G.prefix.startsWith(G.rootPath + "/")))) G.prefix = G.rootPath;
  } else {
    select.value = "";
    G.rootId = ""; G.rootPath = ""; G.prefix = "";
  }
  return items;
}

async function loadFolders(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const volumeId = $("#f-volume").value;
  const select = $("#f-folder");
  const up = $("#f-up");
  const help = $("#f-folder-help");
  renderBreadcrumbs();
  if (!volumeId) {
    select.disabled = true;
    select.innerHTML = '<option value="">сначала выберите носитель</option>';
    help.textContent = "Сначала выберите носитель, затем папку каталога.";
    up.disabled = true;
    return;
  }
  if (!G.rootId) {
    select.disabled = true;
    select.innerHTML = '<option value="">сначала выберите папку каталога</option>';
    help.textContent = "Папки одного носителя просматриваются отдельно. Выберите папку каталога.";
    up.disabled = true;
    return;
  }
  const p = new URLSearchParams({ volume_id: volumeId, root_id: G.rootId });
  if (G.prefix) p.set("prefix", G.prefix);
  const { items } = await api("/api/images/folders?" + p);
  if (navStale(token)) return;
  const labels = { missing: " · не найдена", offline: " · оффлайн", empty: " · все прежние изображения отсутствуют" };
  select.innerHTML = '<option value="">Открыть вложенную папку…</option>' +
    items.map(folder => '<option value="' + esc(folder.path) + '">' +
      esc(folder.name + (labels[folder.availability] || "")) + '</option>').join("");
  select.disabled = items.length === 0;
  help.textContent = items.length
    ? "Старые папки остаются в каталоге, даже если их уже нет на диске."
    : "Вложенных папок с проиндексированными изображениями нет.";
  up.disabled = G.prefix === G.rootPath;
}
$("#f-root").onchange = onGalleryChange(async () => {
  const token = beginNav();
  clearGallerySelection();
  const volumeId = $("#f-volume").value;
  const roots = volumeId ? (await api("/api/volumes/" + volumeId + "/roots")).items : [];
  if (navStale(token)) return;
  const root = roots.find(item => item.id === $("#f-root").value);
  G.rootId = root ? root.id : "";
  G.rootPath = root ? (root.relative_path || "") : "";
  G.prefix = G.rootPath;
  G.page = 1;
  try { await loadFolders(token); await loadImages(token); } catch (err) { alert(err.message); }
});
$("#f-breadcrumb").onclick = onGalleryChange(async e => {
  const b = e.target.closest("button[data-prefix]");
  if (!b) return;
  const target = b.dataset.prefix;
  if (target !== G.rootPath && G.rootPath && !target.startsWith(G.rootPath + "/")) return;
  const token = beginNav();
  clearGallerySelection();
  G.prefix = target; G.page = 1;
  try { await loadFolders(token); await loadImages(token); } catch (err) { alert(err.message); }
});

$("#f-volume").onchange = onGalleryChange(async () => {
  const token = beginNav();
  clearGallerySelection();
  G.volumeId = $("#f-volume").value;
  G.rootId = ""; G.rootPath = ""; G.prefix = "";
  G.page = 1;
  try {
    if (G.viewMode === "folders") { await loadRoots(token); await loadFolders(token); }
    await loadImages(token);
  } catch (e) { alert(e.message); }
});
$("#f-folder").onchange = onGalleryChange(async () => {
  const value = $("#f-folder").value;
  if (!value) return;
  const token = beginNav();
  clearGallerySelection();
  G.prefix = value;
  G.page = 1;
  try { await loadFolders(token); await loadImages(token); }
  catch (e) { alert(e.message); }
});
$("#f-up").onclick = onGalleryChange(async () => {
  if (!G.rootId || G.prefix === G.rootPath) return;
  const suffix = G.prefix.slice(G.rootPath.length).replace(/^\/+/, "");
  G.prefix = suffix.includes("/")
    ? G.rootPath + (G.rootPath ? "/" : "") + suffix.slice(0, suffix.lastIndexOf("/"))
    : G.rootPath;
  const token = beginNav();
  clearGallerySelection();
  G.page = 1;
  try { await loadFolders(token); await loadImages(token); }
  catch (e) { alert(e.message); }
});

// --- Состояние галереи: восстановление и автосохранение (этап C) ---
//
// Состояние хранится на сервере отдельно для каждой библиотеки
// (GET/PUT /api/gallery/state). Восстанавливается один раз — при первом
// открытии вкладки «Галерея»: том, корень, папку, режим просмотра,
// сортировку, направление, фильтр, поиск, активную вкладку, затем позицию
// прокрутки через якорь (anchor_image_id + anchor_offset_px). Все
// асинхронные шаги защищены navSeq-токеном; устаревшие ответы отбрасываются
// полностью.
//
// Восстановление и сохранение управляются раздельными флагами (совместное
// использование одного флага было причиной гонки, исправленной для
// переключения библиотек):
//
//   galleryRestored       — начальное восстановление завершено хотя бы раз
//                           (обработчик вкладки решает, восстанавливать ли
//                           снова);
//   galleryRestoreRunning — начальное восстановление сейчас выполняется;
//   gallerySaveReady      — сохранение разрешено. Открывается и после
//                           успешного восстановления, и после прерванного
//                           пользовательской навигацией восстановления
//                           (abandonGalleryRestore): иначе сохранение
//                           оставалось заблокированным до конца сессии;
//   galleryTransitionDone — переход к другой библиотеке подготовлен:
//                           состояние сохранено в БД старой библиотеки, и
//                           ни debounce, ни pagehide больше не сохраняют;
//   gallerySwitching      — переключение выполняется: блокировка ставится
//                           ДО первого await операции и запрещает всем
//                           путям пользовательского изменения состояния
//                           галереи (обработчики через onGalleryChange,
//                           контролы через setGalleryControlsBusy);
//   galleryTabTouched     — пользователь явно переключил вкладку в этой
//                           сессии (объявлен рядом с activeTab). Только
//                           после этого или после завершения восстановления
//                           payload несёт active_tab: дефолтная «volumes»
//                           при загрузке страницы не затирает сохранённую
//                           вкладку библиотеки до восстановления.
//
// Если пользовательская навигация прерывает начальное восстановление,
// устаревшее восстановление не меняет флаги, DOM и G.* актуальной
// навигации; сохранённое состояние остаётся на сервере. Сохранение
// разблокируется, и по завершении актуальной навигации оно сохраняет
// фактическое состояние.
//
// Сохранение — с задержкой (debounce); очередь запросов сериализуется, а
// тело запроса вычисляется в момент отправки, поэтому запоздавший PUT
// старого состояния не может перезаписать новое (last-state-wins). Перед
// переключением на другую библиотеку flushGalleryState() гарантированно
// сохраняет текущее состояние в БД старой библиотеки до её остановки, и
// только затем выполняется переключение. Блокировка переключения
// (gallerySwitching) ставится вызывающим ДО первого await и запрещает всем
// путям изменения состояния галереи: flushGalleryState дожидается идущего
// восстановления и запущенных пользовательских навигационных цепочек
// (galleryNavInFlight), отменяет debounce и лишь затем формирует payload —
// в принудительный PUT попадает последнее полностью согласованное
// состояние, а не промежуточное. При ошибке сохранения вызывающий снимает
// блокировку, отменяет переключение, и старая библиотека продолжает
// работать; при создании библиотеки ошибка сохранения означает, что новая
// запись не создаётся вовсе. При выгрузке страницы актуальное состояние
// уходит keepalive-запросом (sendBeacon не годится — он умеет только POST).
//
// Известные ограничения интерфейса: направление (asc/desc) не имеет
// отдельного контрола и хранится в G.direction; серверная сортировка
// «scanned» в выпадающем списке отсутствует, поэтому при восстановлении
// заменяется на текущее значение («name»).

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

function galleryQueryParams() {
  // Текущая выборка для /api/images и /api/gallery/rank: те же условия,
  // что и у list_images, включая направление (когда оно отлично от asc).
  const p = new URLSearchParams({ page: G.page, page_size: G.pageSize, order: $("#f-order").value });
  p.set("volume_id", $("#f-volume").value);
  if (G.direction && G.direction !== "asc") p.set("direction", G.direction);
  if (G.viewMode === "folders" && G.prefix) p.set("prefix", G.prefix);
  if ($("#f-status").value) p.set("status", $("#f-status").value);
  if ($("#f-q").value.trim()) p.set("q", $("#f-q").value.trim());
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
    volume_id: G.volumeId || $("#f-volume").value || null,
    root_id: G.rootId || null,
    prefix: G.prefix || "",
    view_mode: G.viewMode,
    order: $("#f-order").value || "name",
    direction: G.direction,
    status: $("#f-status").value || "",
    q: ($("#f-q").value || "").trim().slice(0, GALLERY_MAX_Q),
    anchor_image_id: galleryAnchor.imageId,
    anchor_offset_px: galleryAnchor.offsetPx,
    // Состояние поиска «модель C» (режим, запрос, участие образца, образец).
    // Снимок результатов поиска сюда не входит: он пересобирается запуском.
    search_mode: SEARCH.mode,
    search_q: (SEARCH.q || "").trim().slice(0, 200),
    search_with_sample: !!(SEARCH.withSample && SEARCH.sample),
    sample: SEARCH.sample ? { image_id: SEARCH.sample.image_id, name: SEARCH.sample.name } : null,
  };
  // Активная вкладка включается только когда она достоверно относится к
  // этой сессии: восстановление завершено либо пользователь явно переключил
  // вкладку. Иначе дефолтная «volumes», установленная при загрузке страницы,
  // затирала бы сохранённую вкладку библиотеки до восстановления. Сервер
  // объединяет payload с текущим состоянием, поэтому отсутствующее поле
  // сохраняет прежнее значение.
  if (galleryRestored || galleryTabTouched) payload.active_tab = activeTab;
  return payload;
}

function galleryStateWorthSaving() {
  // Сохранённое состояние восстановлено либо у галереи есть реальный
  // контекст просмотра (выбранный носитель). Иначе снимок дефолтный/пустой
  // и только затрёт сохранённое состояние, ничего не добавив (например,
  // переключение сразу после открытия вкладки, до завершения восстановления).
  return galleryRestored || !!G.volumeId;
}

function scheduleGallerySave() {
  if (!AUTHED || !gallerySaveReady || gallerySwitching || galleryTransitionDone) return;
  if (!galleryStateWorthSaving()) return;
  clearTimeout(gallerySaveTimer);
  gallerySaveTimer = setTimeout(() => {
    // Тело вычисляется в момент отправки: если за время ожидания состояние
    // изменилось снова, уйдёт уже новое (очередь сериализует запросы,
    // поэтому запоздавший PUT не перезапишет более свежее состояние).
    gallerySaveQueue = gallerySaveQueue.then(() =>
      api("/api/gallery/state", { method: "PUT", json: galleryPayload() })
    ).catch(() => { /* сбой сохранения не рвёт навигацию; повторит следующее изменение */ });
  }, GALLERY_SAVE_DEBOUNCE_MS);
}

window.addEventListener("pagehide", () => {
  // После подготовленного перехода (flushGalleryState + /switch) состояние
  // уже лежит в БД старой библиотеки, а этот порт слушает worker новой —
  // повторный PUT не нужен и ушёл бы не туда.
  if (!AUTHED || !gallerySaveReady || galleryTransitionDone) return;
  if (!galleryStateWorthSaving()) return;
  clearTimeout(gallerySaveTimer);
  gallerySaveQueue = gallerySaveQueue.then(() =>
    fetch("/api/gallery/state", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(galleryPayload()),
      keepalive: true,
    })
  ).catch(() => {});
});

// Гарантированное сохранение перед переключением на другую библиотеку:
// старый worker должен получить актуальное состояние до остановки.
// Вызывающий выставляет gallerySwitching ДО первого await — пользовательские
// изменения уже заблокированы. Здесь дожидются идущее начальное восстановление
// и все запущенные пользовательские навигационные цепочки (galleryNavInFlight:
// под блокировкой новые не могут начаться), отменяется ожидающий debounce,
// ожидается очередь сохранений, и только затем отправляется актуальный payload
// немедленным запросом — в PUT попадает последнее полностью согласованное
// состояние, а не промежуточное. Тело вычисляется в момент отправки, поэтому
// запоздавший PUT из очереди не перезапишет более новое состояние старым
// снимком. При ошибке бросает исключение: вызывающий отменяет переключение и
// снимает блокировку, старая библиотека остаётся активной. Возвращает true,
// если состояние отправлено, false — если сохранять было нечего (дефолтный
// снимок не трогает сохранённое).
async function flushGalleryState() {
  if (galleryRestorePromise) {
    try { await galleryRestorePromise; } catch { /* ошибку восстановления показывает его вызывающий */ }
  }
  // Под блокировкой новые пользовательские навигации не запускаются
  // (обработчики отклоняются), поэтому ожидания снимка идущих цепочек
  // достаточно; цикл — страховка на цепочки, завершающиеся сразу после
  // снимка.
  while (galleryNavInFlight.size) {
    await Promise.allSettled(Array.from(galleryNavInFlight));
  }
  clearTimeout(gallerySaveTimer);
  await gallerySaveQueue;
  if (!AUTHED || !gallerySaveReady || !galleryStateWorthSaving()) return false;
  await gallerySaveQueue.then(() =>
    api("/api/gallery/state", { method: "PUT", json: galleryPayload() })
  );
  return true;
}

function updateGalleryAnchorFromViewport() {
  // Якорь — верхняя карточка, не ушедшая полностью за верхний край окна.
  // offsetPx — её смещение относительно вершины viewport (может быть
  // отрицательным, если карточка частично прокручена вверх).
  const cells = document.querySelectorAll("#grid .cell");
  for (let i = 0; i < cells.length; i++) {
    const rect = cells[i].getBoundingClientRect();
    if (rect.bottom > 0) {
      galleryAnchor = { imageId: cells[i].dataset.id || "", offsetPx: Math.round(rect.top) };
      return;
    }
  }
}

function scrollToGalleryAnchor() {
  const cells = document.querySelectorAll("#grid .cell");
  for (let i = 0; i < cells.length; i++) {
    if (cells[i].dataset.id === galleryAnchor.imageId) {
      const target = (window.scrollY || 0) + cells[i].getBoundingClientRect().top - (galleryAnchor.offsetPx || 0);
      window.scrollTo(0, Math.max(0, Math.round(target)));
      return;
    }
  }
}

function bindGalleryScrollSave() {
  if (galleryScrollBound) return;
  galleryScrollBound = true;
  window.addEventListener("scroll", () => {
    if (!AUTHED || !gallerySaveReady || galleryRestoreRunning || activeTab !== "gallery") return;
    updateGalleryAnchorFromViewport();
    scheduleGallerySave();
  }, { passive: true });
}

function applyGalleryViewMode(mode) {
  G.viewMode = mode;
  $("#f-view-all").classList.toggle("active", mode === "all");
  $("#f-view-folders").classList.toggle("active", mode === "folders");
  $("#folder-controls").hidden = mode !== "folders";
}

function enableGallerySaving() {
  // Открывает разрешение на сохранение и привязывает сохранение по
  // прокрутке. Вызывается и после успешного восстановления, и после
  // прерванного навигацией — сохранение не должно оставаться заблокированным
  // до конца сессии.
  gallerySaveReady = true;
  bindGalleryScrollSave();
}

function abandonGalleryRestore() {
  // начальное восстановление прервано новой навигацией (действием
  // пользователя или новой попыткой восстановления). Сохранённое состояние
  // не применяется и остаётся на сервере; флаги, DOM и G.* актуальной
  // навигации не трогаются. Сохранение разблокируется: по завершении
  // актуальной навигации хук loadImages сохранит фактическое состояние.
  enableGallerySaving();
}

async function restoreGalleryState() {
  const token = beginNav();
  galleryRestoreRunning = true;
  const running = runGalleryRestore(token).finally(() => {
    galleryRestoreRunning = false;
    if (galleryRestorePromise === running) galleryRestorePromise = null;
  });
  galleryRestorePromise = running;
  try {
    await running;
  } catch (e) {
    // Восстановление упало с ошибкой, и новую навигацию не начиналось:
    // сохранение не блокируем на всю сессию — сохранённое состояние
    // остаётся на сервере, сохранение откроет следующее действие
    // пользователя.
    if (!navStale(token) && !gallerySaveReady) enableGallerySaving();
    throw e;
  }
}

async function runGalleryRestore(token) {
  let saved = null;
  try { saved = await api("/api/gallery/state"); } catch (e) { saved = null; }
  if (navStale(token)) return abandonGalleryRestore();
  if (!saved || typeof saved !== "object") saved = {};

  // 0. Вкладка: сохранённая вкладка применяется, только если пользователь
  //    с момента загрузки страницы не переключал вкладку явно (явный клик —
  //    более свежее намерение). Если сохранённого значения в интерфейсе уже
  //    нет, остаётся текущая вкладка (безопасное значение по умолчанию).
  if (!galleryTabTouched) {
    const savedTab = typeof saved.active_tab === "string" ? saved.active_tab : "";
    if (savedTab && savedTab !== activeTab && GALLERY_TABS.includes(savedTab))
      applyTabUi(savedTab);
  }

  // 1. Том: сохранённый, если он ещё есть в списке; иначе первый доступный
  //    (безопасное значение по умолчанию, как и при первом запуске).
  const volumes = (await loadVolumes(token)) || [];
  if (navStale(token)) return abandonGalleryRestore();
  if (volumes.length) {
    const volume = volumes.find(v => v.id === saved.volume_id) || volumes[0];
    $("#f-volume").value = volume.id;
    G.volumeId = volume.id;
  }

  // 2. Корень и префикс: сохранённый корень подаётся в loadRoots как
  //    предпочтительный; если его больше нет, loadRoots применит своё
  //    правило (единственный корень — выбрать, иначе ничего). Префикс
  //    принимается только под текущим корнем.
  G.rootId = typeof saved.root_id === "string" ? saved.root_id : "";
  G.rootPath = ""; G.prefix = "";
  await loadRoots(token);
  if (navStale(token)) return abandonGalleryRestore();
  if (typeof saved.prefix === "string" && saved.root_id === G.rootId && G.rootPath &&
      (saved.prefix === G.rootPath || saved.prefix.startsWith(G.rootPath + "/"))) {
    G.prefix = saved.prefix;
  }

  // 3. Режим просмотра: «папки» сохраняются только если корень реально
  //    остался; иначе — «все изображения».
  let viewMode = saved.view_mode === "folders" ? "folders" : "all";
  if (viewMode === "folders" && !G.rootId) viewMode = "all";
  applyGalleryViewMode(viewMode);

  // 4. Сортировка, направление, фильтр и поиск. Сохранённая сортировка
  //    «scanned» в выпадающем списке отсутствует — остаётся текущее
  //    значение («name»); это известное ограничение интерфейса.
  const orderSel = $("#f-order");
  if (typeof saved.order === "string" && selectHasOption(orderSel, saved.order)) {
    orderSel.value = saved.order;
  }
  const statusSel = $("#f-status");
  if (typeof saved.status === "string" && selectHasOption(statusSel, saved.status)) {
    statusSel.value = saved.status;
  }
  const qEl = $("#f-q");
  if (typeof saved.q === "string") qEl.value = saved.q.slice(0, GALLERY_MAX_Q);
  G.direction = saved.direction === "desc" ? "desc" : "asc";

  // 4b. Условия поиска «модель C»: режим, запрос, участие образца и сам
  //     образец восстанавливаются на библиотеку. Результаты поиска не
  //     хранятся: отображается галерея, запуск поиска — явный. Образец
  //     проверяется по каталогу асинхронно: если изображения больше нет,
  //     чип образца снимается (это не ломает галерею). Глобальный образец
  //     подтягивается из общего хранилища параллельно (loadGlobalSample).
  applySearchCriteria(saved);
  loadGlobalSample();

  // 5. Якорь прокрутки: ранг считается для той же выборки, что и список
  //    (один COUNT на сервере; изображения до якоря не перечисляются).
  //    Ранг null (изображения нет или оно не входит в выборку) — якорь
  //    очищается и открывается первая страница.
  galleryAnchor = { imageId: null, offsetPx: 0 };
  let page = 1;
  const anchorId = typeof saved.anchor_image_id === "string" ? saved.anchor_image_id : null;
  let anchorCleared = false;
  if (anchorId && G.volumeId) {
    const rp = galleryQueryParams();
    rp.set("image_id", anchorId);
    let rank = null;
    try { rank = (await api("/api/gallery/rank?" + rp)).rank; } catch (e) { rank = null; }
    if (navStale(token)) return abandonGalleryRestore();
    if (typeof rank === "number" && rank >= 0) {
      page = Math.floor(rank / G.pageSize) + 1;
      galleryAnchor = { imageId: anchorId, offsetPx: Number(saved.anchor_offset_px) || 0 };
    } else {
      anchorCleared = true;
    }
  }
  G.page = page;

  // 6. Загрузка и прокрутка. До конца прокрутки якорь принадлежит
  //    восстановлению: автосохранение по отрисовке отключено.
  galleryAnchorHold = true;
  try {
    if (viewMode === "folders") await loadFolders(token);
    await loadImages(token);
    if (navStale(token)) return abandonGalleryRestore();
    scrollToGalleryAnchor();
  } finally {
    galleryAnchorHold = false;
  }
  galleryRestored = true;
  enableGallerySaving();
  // 7. Очистить неактуальный якорь на сервере, чтобы он не всплывал снова.
  if (anchorCleared) scheduleGallerySave();
}

async function loadImages(token) {
  if (token === undefined) token = navSeq;
  if (navStale(token)) return;
  const volumeId = $("#f-volume").value;
  if (!volumeId) {
    G.items = []; G.total = 0;
    $("#grid").innerHTML = '<div class="empty-state">Сначала выберите носитель. В режиме «Все изображения» будут показаны все изображения этого носителя.</div>';
    $("#pg-info").textContent = "—";
    $("#pg-prev").disabled = true; $("#pg-next").disabled = true;
    updateBulkActions();
    return;
  }
  if (G.viewMode === "folders" && !G.rootId) {
    G.items = []; G.total = 0;
    $("#grid").innerHTML = '<div class="empty-state">Выберите папку каталога для просмотра её содержимого.</div>';
    $("#pg-info").textContent = "—";
    $("#pg-prev").disabled = true; $("#pg-next").disabled = true;
    updateBulkActions();
    return;
  }
  const p = galleryQueryParams();
  const data = await api("/api/images?" + p);
  if (navStale(token)) return;
  G.items = data.items; G.total = data.total;
  const grid = $("#grid"); grid.innerHTML = "";
  if (!G.items.length) {
    const message = ($("#f-q").value.trim() || $("#f-status").value)
      ? "Ничего не найдено. Измените запрос или фильтры."
      : (G.viewMode === "folders" && G.prefix ? "В этой папке пока нет изображений." : "В каталоге пока нет изображений. Добавьте корни и выполните сканирование.");
    grid.innerHTML = '<div class="empty-state">' + esc(message) + "</div>";
  }
  for (let i = 0; i < G.items.length; i++) {
    const it = G.items[i];
    const cell = document.createElement("div");
    cell.className = "cell";
    cell.dataset.id = it.id;
    const thumb = `/api/images/${it.id}/thumbnail?v=${it.mtime_ns}`;
    const parent = it.relative_path.includes("/")
      ? it.relative_path.slice(0, it.relative_path.lastIndexOf("/")) : "";
    const statusLabels = { corrupt: "Повреждён", missing: "Не найден", offline: "Оффлайн" };
    const statusBadge = it.scan_status !== "ok" || it.volume_status === "offline"
      ? '<span class="st badge ' + esc(it.scan_status) + '">' +
        esc(it.volume_status === "offline" ? "Оффлайн" : (statusLabels[it.scan_status] || it.scan_status)) +
        (it.volume_status === "offline" ? " · нет связи" : "") + "</span>"
      : "";
    cell.innerHTML = '<input class="sel" type="checkbox" aria-label="Выбрать изображение" ' +
      (G.selection.has(it.id) ? "checked " : "") +
      (it.volume_status !== "online" || it.scan_status !== "ok" ? "disabled " : "") + '>' +
      '<img loading="lazy" src="' + thumb + '" alt="">' +
      statusBadge +
      '<div class="cardacts">' +
      '<button type="button" data-act="similar" title="Найти похожие на это изображение">Похожие</button>' +
      '<button type="button" data-act="sample" title="Использовать как образец">Образец</button>' +
      "</div>" +
      '<div class="cap" title="' + esc(it.relative_path) + '"><span>' + esc(it.filename) +
      "</span>" + (parent ? "<small>" + esc(parent) + "</small>" : "") + "</div>";
    const selector = cell.querySelector(".sel");
    selector.onclick = event => event.stopPropagation();
    selector.onchange = event => {
      event.stopPropagation();
      if (selector.checked) G.selection.add(it.id);
      else G.selection.delete(it.id);
      updateBulkActions();
    };
    cell.querySelectorAll(".cardacts button").forEach(btn => {
      btn.onclick = event => {
        event.stopPropagation();
        assignSample(it, "Образец: ");
        if (btn.dataset.act === "similar") { setMode("sample"); runSearch(); }
      };
    });
    const preview = cell.querySelector("img");
    preview.onerror = () => {
      const placeholder = document.createElement("div");
      placeholder.className = "thumb-placeholder";
      preview.replaceWith(placeholder);
    };
    cell.onclick = () => {
      // Режим назначения образца: клик по карточке назначает образец
      // вместо открытия просмотрщика.
      if (SEARCH.armed) { assignSample(it, "Образец: "); return; }
      openViewer(G.items[i], i, G.items);
    };
    grid.appendChild(cell);
  }
  const pages = Math.max(1, Math.ceil(G.total / G.pageSize));
  $("#pg-info").textContent = `${G.page} / ${pages} · всего ${G.total}`;
  $("#pg-prev").disabled = G.page <= 1;
  $("#pg-next").disabled = G.page >= pages;
  updateBulkActions();
  // Завершившуюся отрисовку использует и автосохранение состояния галереи:
  // якорь пересчитывается по реально видимой карточке, отправка — с задержкой.
  // Во время восстановления якорем владеет restoreGalleryState, поэтому
  // сохранение по отрисовке откладывается до его конца; после прерванного
  // навигацией восстановления сохранение разрешено и срабатывает на этой
  // отрисовке.
  if (AUTHED && gallerySaveReady && !galleryRestoreRunning && !galleryAnchorHold && activeTab === "gallery") {
    updateGalleryAnchorFromViewport();
    scheduleGallerySave();
  }
}
$("#f-apply").onclick = onGalleryChange(async () => { const token = beginNav(); G.page = 1; try { if (G.viewMode === "folders") await loadFolders(token); await loadImages(token); } catch (e) { alert(e.message); } });
$("#f-view-all").onclick = onGalleryChange(async () => {
  const token = beginNav();
  G.viewMode = "all";
  $("#f-view-all").classList.add("active"); $("#f-view-folders").classList.remove("active");
  $("#folder-controls").hidden = true;
  clearGallerySelection();
  G.page = 1;
  try { await loadImages(token); } catch (e) { status(e.message); }
});
$("#f-view-folders").onclick = onGalleryChange(async () => {
  const token = beginNav();
  G.viewMode = "folders";
  $("#f-view-folders").classList.add("active"); $("#f-view-all").classList.remove("active");
  $("#folder-controls").hidden = false;
  clearGallerySelection();
  G.page = 1;
  try { await loadRoots(token); await loadFolders(token); await loadImages(token); } catch (e) { status(e.message); }
});
$("#f-q").addEventListener("keydown", e => {
  if (e.key === "Enter") { e.preventDefault(); $("#f-apply").click(); }
});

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
  withSample: false,
  sample: null,        // {image_id, name} — изображение текущей библиотеки
  armed: false,        // режим назначения образца кликом по изображению
  seq: 0,              // токен последнего запущенного поиска
  snapshot: null,      // {items, label, snapshot:{mode,q,withSample,sampleId,sampleName,limit}}
  lastExport: null,
  restoreGen: 0,       // поколение восстановления образца (защита от гонки)
  partialWarning: "",  // предупреждение о частичном отказе источника
};

const SEARCH_PLACEHOLDERS = {
  text: "Имя файла или текст на изображении (OCR)…",
  semantic: "Опишите, что искать (поиск по смыслу)…",
  sample: "Поиск по образцу — текст запроса здесь не участвует",
};

function searchLibraryLabel() {
  const sel = $("#library-select");
  const opt = sel && sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex] : null;
  return opt ? opt.textContent : "";
}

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

function updateSearchUi() {
  document.querySelectorAll("#searchModes button").forEach(b =>
    b.classList.toggle("on", b.dataset.mode === SEARCH.mode));
  const input = $("#qInput");
  input.placeholder = SEARCH_PLACEHOLDERS[SEARCH.mode];
  input.readOnly = SEARCH.mode === "sample";
  // Образец: чип и кнопка назначения.
  $("#smpChip").hidden = !SEARCH.sample;
  $("#smpBtn").classList.toggle("armed", SEARCH.armed);
  $("#withSampleWrap").hidden = !(SEARCH.sample && SEARCH.mode !== "sample");
  $("#withSample").checked = !!(SEARCH.withSample && SEARCH.sample);
  $("#withSample").disabled = !SEARCH.sample;
  $("#grid").classList.toggle("armed", SEARCH.armed);
  updateSearchHint();
  updateStaleTag();
}

// Восстановление условий поиска из сохранённого состояния библиотеки.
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

function renderSampleThumb() {
  const img = $("#smpThumb");
  if (!SEARCH.sample) { img.removeAttribute("src"); return; }
  $("#smpName").textContent = SEARCH.sample.name;
  if (SEARCH.sample.global && !SEARCH.sample.image_id) {
    // Глобальный образец из другой библиотеки: миниатюры в текущем
    // каталоге может не быть — показываем происхождение образца.
    img.removeAttribute("src");
    img.style.visibility = "hidden";
    $("#smpSrc").textContent = "Глобальный образец" +
      (SEARCH.sample.source ? " (из библиотеки: " + SEARCH.sample.source + ")" : "");
    return;
  }
  img.onerror = () => { img.style.visibility = "hidden"; };
  img.style.visibility = "";
  img.src = "/api/images/" + encodeURIComponent(SEARCH.sample.image_id) + "/thumbnail";
  $("#smpSrc").textContent = SEARCH.sample.global
    ? "Глобальный образец" + (SEARCH.sample.source ? " (из библиотеки: " + SEARCH.sample.source + ")" : "")
    : "Библиотека: " + (searchLibraryLabel() || "—");
}

// Назначение образца: локальный чип ставится сразу, затем копия изображения
// сохраняется в ГЛОБАЛЬНОЕ хранилище (общее для всех библиотек). Если
// хранилище недоступно, образец остаётся локальным для текущей библиотеки —
// это честно показывается в статусе.
async function assignSample(it, note) {
  if (!it || !it.id) return;
  SEARCH.sample = { image_id: it.id, name: it.filename || it.id };
  SEARCH.armed = false;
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
  SEARCH.armed = false;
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
  } catch (e) {
    // Глобальное хранилище недоступно — остаётся локальный образец.
  }
}

function toggleArmed() {
  SEARCH.armed = !SEARCH.armed;
  updateSearchUi();
  $("#semantic-status").textContent = SEARCH.armed
    ? "Кликните по изображению в галерее или результатах, чтобы сделать его образцом"
    : "";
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
    : `/api/images/${encodeURIComponent(cond.sampleId)}/similar?` +
      new URLSearchParams({ limit: String(limit) });
  const data = await api(url);
  return (data.items || []).filter(x => x.image_id).map(x => normalizeHit(x, "similar"));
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
  document.querySelector(".pager").hidden = true;
  grid.innerHTML = "";
  const items = snap ? snap.items : [];
  const snapSampleId = snap && snap.snapshot ? snap.snapshot.sampleId : null;
  if (!items.length) {
    grid.innerHTML = '<div class="empty-state">Совпадений не найдено. Измените условия и выполните поиск заново.</div>';
    return;
  }
  for (let i = 0; i < items.length; i++) {
    const it = items[i];
    const cell = document.createElement("div");
    cell.className = "cell";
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
      ? '<small class="ocr-preview" title="' + esc(it.ocr_text.slice(0, 360)) + '">' + esc(it.ocr_text.slice(0, 120)) + "</small>"
      : (it.relative_path ? "<small>" + esc(it.relative_path) + "</small>" : "");
    cell.innerHTML =
      '<img loading="lazy" src="' + thumb + '" alt="">' +
      (tags.length ? '<div class="tags">' + tags.join("") + "</div>" : "") +
      '<div class="cardacts">' +
      '<button type="button" data-act="similar" title="Найти похожие на это изображение">Похожие</button>' +
      '<button type="button" data-act="sample" title="Использовать как образец">Образец</button>' +
      "</div>" +
      '<div class="cap" title="' + esc(it.relative_path || it.filename) + '"><span>' + esc(it.filename) + "</span>" + preview + "</div>";
    const img = cell.querySelector("img");
    img.onerror = () => {
      const placeholder = document.createElement("div");
      placeholder.className = "thumb-placeholder";
      img.replaceWith(placeholder);
    };
    cell.querySelectorAll(".cardacts button").forEach(btn => {
      btn.onclick = event => {
        event.stopPropagation();
        assignSample(it, "Образец: ");
        if (btn.dataset.act === "similar") { setMode("sample"); runSearch(); }
      };
    });
    cell.onclick = () => {
      if (SEARCH.armed) { assignSample(it, "Образец: "); return; }
      const list = items.slice();
      const galleryLike = list.map(x => ({
        id: x.id, filename: x.filename, relative_path: x.relative_path || "",
        volume_id: null, scan_status: "ok",
        volume_status: x.source_verified ? "online" : "offline",
      }));
      const target = galleryLike[i];
      openViewer(target, i, galleryLike);
    };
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
  a.download = `imagevault-${SEARCH.lastExport.search_type}-${safeQuery}.json`;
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
    $("#semantic-status").textContent = "Нет образца: нажмите «Образец» и кликните изображение или «Использовать как образец» в просмотрщике";
    return;
  }
  const seq = ++SEARCH.seq;
  SEARCH.partialWarning = "";
  const button = $("#qGo");
  button.disabled = true;
  $("#search-export").disabled = true;
  $("#semantic-status").textContent = "Идёт поиск…";
  try {
    let items, label;
    if (cond.mode === "sample") {
      items = await fetchSimilar(cond, limit);
      label = "Похожие на образец «" + cond.sampleName + "»";
    } else {
      // Основной запрос и (при участии образца) поиск похожих стартуют
      // одновременно — комбинированный поиск не ждёт два раунда.
      const primaryPromise = cond.mode === "semantic"
        ? fetchSemantic(cond.q, limit)
        : fetchTextAndOcr(cond.q, limit);
      const simPromise = cond.withSample ? fetchSimilar(cond, limit) : null;
      const [primary, sim] = await Promise.all([primaryPromise, simPromise]);
      items = primary;
      label = (cond.mode === "semantic" ? "По смыслу: " : "Текст: ") + "«" + cond.q + "»";
      if (sim) {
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
    $("#semantic-status").textContent = "Результатов: " + items.length +
      (SEARCH.partialWarning ? ". Частичный результат: " + SEARCH.partialWarning : "");
  } catch (e) {
    if (seq !== SEARCH.seq) return;
    $("#semantic-status").textContent = "Ошибка поиска";
    $("#searchBar").hidden = false;
    $("#grid").innerHTML = '<div class="empty-state err">' + esc(e.message) + "</div>";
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
$("#withSample").onchange = () => {
  SEARCH.withSample = $("#withSample").checked;
  updateSearchHint();
  updateStaleTag();
  scheduleGallerySave();
};
$("#smpBtn").onclick = toggleArmed;
$("#smpClear").onclick = clearSample;
$("#smpClear").onkeydown = e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); clearSample(); } };
$("#search-close").onclick = onGalleryChange(async () => {
  // Возврат к галерее: снимок результатов не уничтожается, просто скрывается.
  $("#searchBar").hidden = true;
  $("#semantic-status").textContent = "";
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
    $("#grid").innerHTML = '<div class="empty-state err">' + esc(e.message) + "</div>";
  } finally {
    $("#image-query-file").value = "";
  }
}
$("#image-query-btn").onclick = () => $("#image-query-file").click();
$("#image-query-file").onchange = runUploadedImageSearch;
// Пагинация меняет видимую страницу и якорь — это изменение состояния
// галереи: обёртка блокирует его во время переключения и регистрирует
// цепочку для flushGalleryState.
$("#pg-prev").onclick = onGalleryChange(async () => { if (G.page > 1) { G.page--; await loadImages(); } });
$("#pg-next").onclick = onGalleryChange(async () => { if (G.page * G.pageSize < G.total) { G.page++; await loadImages(); } });

const V = { idx: 0, items: G.items, gallery: true, scale: 1, tx: 0, ty: 0, drag: null };
function vTransform() {
  $("#viewer-img").style.transform = "translate(" + V.tx + "px," + V.ty + "px) scale(" + V.scale + ")";
}
function updateViewerNav() {
  // The counter and the arrows describe the list the viewer was opened on:
  // the gallery uses its absolute position across pages, search results use
  // their own length (G.total says nothing about a search list).
  const absolute = V.gallery ? (G.page - 1) * G.pageSize + V.idx : V.idx;
  const total = V.gallery ? G.total : V.items.length;
  $("#viewer-counter").textContent = total ? (absolute + 1) + " / " + total : "0 / 0";
  $("#viewer-prev").disabled = absolute <= 0;
  $("#viewer-next").disabled = absolute >= total - 1;
}
// Normalize catalogue metadata separately from DOM rendering. This is a
// deliberately small seam for future viewer-specific metadata modules.
function normalizeViewerMetadata(meta, item) {
  let exif = {};
  try {
    const parsed = JSON.parse(meta.exif_json || "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) exif = parsed;
  } catch {}
  return {
    filename: meta.filename || item.filename || "",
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
  const dimensions = metadata.width != null && metadata.height != null
    ? metadata.width + "×" + metadata.height : "размер неизвестен";
  const fileSize = metadata.fileSize != null && Number.isFinite(Number(metadata.fileSize))
    ? (Number(metadata.fileSize) / 1024).toFixed(1) + " KB" : "размер файла неизвестен";
  const technical = [dimensions, metadata.format, metadata.mode].filter(Boolean).join(" · ");
  $("#viewer-meta").innerHTML =
    "<h3>" + esc(metadata.filename) + "</h3>" +
    '<p class="muted">' + esc(metadata.volumeLabel) + " (" + esc(metadata.volumeStatus) + ")<br>/" + esc(metadata.relativePath) + "</p>" +
    "<p>" + esc(technical || "Технические данные недоступны") + "<br>" +
    esc(fileSize) + " · ориентация " + esc(metadata.orientation ?? "—") + "<br>дата файла: " + esc(fmtDate(metadata.createdAtFs)) + "</p>" +
    "<h4>EXIF</h4><pre>" + esc(JSON.stringify(metadata.exif, null, 2)) + "</pre>";
}

let viewerRequestSeq = 0;
function closeViewer() {
  viewerRequestSeq++;
  $("#viewer").hidden = true;
}

async function openViewer(it, i, items = G.items) {
  V.items = items;
  V.gallery = items === G.items;
  V.idx = i; V.scale = 1; V.tx = V.ty = 0;
  if (!it) return;
  const requestSeq = ++viewerRequestSeq;
  const isCurrentRequest = () => requestSeq === viewerRequestSeq && V.items[V.idx] === it;
  $("#viewer").hidden = false;
  $("#viewer-loading").hidden = false;
  $("#viewer-loading").textContent = "Загрузка оригинала…";
  $("#viewer-error").hidden = true;
  $("#viewer-meta").textContent = "Загрузка метаданных…";
  const img = $("#viewer-img");
  img.onload = () => {
    if (!isCurrentRequest()) return;
    img.hidden = false; $("#viewer-loading").hidden = true; $("#viewer-error").hidden = true;
  };
  img.hidden = false;
  img.onerror = () => {
    if (!isCurrentRequest()) return;
    img.hidden = true;
    $("#viewer-loading").hidden = true; $("#viewer-error").hidden = false;
    $("#viewer-error").textContent = it.volume_status === "offline"
      ? "Носитель недоступен. Подключите его и обновите каталог."
      : (it.scan_status === "missing" ? "Файл отсутствует на диске." : "Предпросмотр недоступен: файл повреждён или не поддерживается браузером.");
  };
  img.removeAttribute("src");
  if (it.volume_status === "online" && it.scan_status !== "missing") img.src = "/api/images/" + it.id + "/original";
  else {
    $("#viewer-loading").hidden = true; $("#viewer-error").hidden = false;
    $("#viewer-error").textContent = it.volume_status === "offline"
      ? "Носитель недоступен. Подключите его и обновите каталог." : "Файл отсутствует на диске.";
  }
  vTransform(); updateViewerNav();
  try {
    const rawMetadata = await api("/api/images/" + it.id);
    if (!isCurrentRequest()) return;
    // Search results can omit location fields; recover them from the catalogue.
    if (!it.volume_id && rawMetadata.volume_id) it.volume_id = rawMetadata.volume_id;
    if (!it.relative_path && rawMetadata.relative_path) it.relative_path = rawMetadata.relative_path;
    renderViewerMetadata(normalizeViewerMetadata(rawMetadata, it));
  } catch (err) {
    if (!isCurrentRequest()) return;
    $("#viewer-meta").innerHTML = '<p class="err">Не удалось загрузить метаданные: ' + esc(err.message) + "</p>";
  }
}
async function vStep(d) {
  const n = V.idx + d;
  if (n >= 0 && n < V.items.length) { openViewer(V.items[n], n, V.items); return; }
  // Cross-page stepping only applies to the gallery list, not to search results.
  if (!V.gallery) return;
  if (d > 0 && G.page * G.pageSize < G.total) {
    G.page++; await loadImages(); if (G.items.length) openViewer(G.items[0], 0, G.items);
  } else if (d < 0 && G.page > 1) {
    G.page--; await loadImages(); if (G.items.length) openViewer(G.items[G.items.length - 1], G.items.length - 1, G.items);
  }
}

// «Использовать как образец» в просмотрщике: назначает образец и больше
// ничего — поиск не запускается (модель C), просмотрщик остаётся открытым.
$("#viewer-sample").onclick = () => {
  const current = V.items[V.idx];
  if (!current?.id) return;
  assignSample(current, "Образец: ");
};

// «Найти похожие»: явный запуск поиска — единственное исключение из правила
// «изменения условий не ищут сами». Изображение становится образцом, режим
// переключается на «По образцу», результаты заменяются.
$("#viewer-similar").onclick = async () => {
  const current = V.items[V.idx];
  if (!current?.id) return;
  assignSample(current, "Образец: ");
  setMode("sample");
  $("#viewer").hidden = true;
  await runSearch();
};
$("#viewer-close").onclick = closeViewer;
// «Открыть папку» меняет том, корень, префикс, режим и страницу галереи —
// это путь изменения состояния: под блокировкой переключения не запускается.
$("#viewer-open-folder").onclick = onGalleryChange(async () => {
  // The viewer displays V.items; for search results that list is not the
  // gallery list, so indexing into G.items would open the wrong folder.
  const item = V.items[V.idx];
  if (!item) return;
  const token = beginNav();
  try {
    let volumeId = item.volume_id || null;
    let rel = (item.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
    if ((!volumeId || !rel) && item.id) {
      // Simplified search payloads may lack location fields; the catalogue
      // record for the same image always has them.
      const meta = await api("/api/images/" + encodeURIComponent(item.id));
      if (navStale(token)) return;
      if (!volumeId) volumeId = meta.volume_id || null;
      if (!rel) rel = (meta.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
    }
    if (!volumeId) {
      throw new Error(`У изображения «${item.filename || item.id}» не указан носитель. Обновите каталог и повторите.`);
    }
    if (!rel) {
      throw new Error(`У изображения «${item.filename || item.id}» нет пути в каталоге. Обновите каталог и повторите.`);
    }

    const { items: roots } = await api("/api/volumes/" + volumeId + "/roots");
    if (navStale(token)) return;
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

    // Set the volume, root and parent path together. Do not rely on the previous
    // dropdown state or on loadRoots() to infer which root should be selected.
    clearGallerySelection();
    $("#f-volume").value = volumeId;
    G.volumeId = volumeId;
    G.rootId = root.id;
    G.rootPath = (root.relative_path || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
    const slash = rel.lastIndexOf("/");
    const parent = slash >= 0 ? rel.slice(0, slash) : "";
    const base = G.rootPath;
    G.prefix = (!base || parent.toLowerCase() === base.toLowerCase() ||
      parent.toLowerCase().startsWith(base.toLowerCase() + "/")) ? parent : base;
    G.page = 1;

    const rootSelect = $("#f-root");
    rootSelect.innerHTML = '<option value="">выберите папку каталога…</option>' +
      roots.map(entry => '<option value="' + esc(entry.id) + '">' +
        esc(entry.relative_path ? "/" + entry.relative_path : "/ (весь носитель)") + '</option>').join("");
    rootSelect.disabled = roots.length === 0;
    rootSelect.value = root.id;
    if (rootSelect.value !== root.id) throw new Error("Не удалось выбрать папку каталога в списке.");

    G.viewMode = "folders";
    $("#f-view-folders").classList.add("active");
    $("#f-view-all").classList.remove("active");
    $("#folder-controls").hidden = false;

    if (activeTab !== "gallery") {
      // Переход на вкладку галереи по действию пользователя («открыть
      // папку» из просмотрщика) — такое переключение фиксируется, чтобы
      // сохранённая вкладка библиотеки обновила значение.
      galleryTabTouched = true;
      applyTabUi("gallery");
    }
    $("#viewer").hidden = true;
    await loadFolders(token);
    await loadImages(token);
    if (navStale(token)) return;
    status("Открыта папка изображения: /" + G.prefix);
  } catch (err) {
    status("Не удалось открыть папку: " + err.message);
  }
});
// Переход просмотрщика через границу страницы меняет G.page и перезагружает
// список — тоже изменение состояния галереи: под блокировкой не запускается,
// а запущенная цепочка видна flushGalleryState.
const trackedVStep = onGalleryChange(vStep);
const safeVStep = d => trackedVStep(d).catch(err => status("Не удалось перейти к изображению: " + err.message));
$("#viewer-prev").onclick = () => safeVStep(-1);
$("#viewer-next").onclick = () => safeVStep(1);
document.addEventListener("keydown", e => {
  if ($("#viewer").hidden) return;
  if (e.key === "Escape") closeViewer();
  if (e.key === "ArrowLeft") { e.preventDefault(); safeVStep(-1); }
  if (e.key === "ArrowRight") { e.preventDefault(); safeVStep(1); }
});
$("#viewer-img-wrap").addEventListener("wheel", e => {
  e.preventDefault();
  V.scale = Math.min(12, Math.max(0.2, V.scale * Math.pow(1.15, -e.deltaY / 100)));
  vTransform();
}, { passive: false });
$("#viewer-img-wrap").addEventListener("mousedown", e => { V.drag = { x: e.clientX - V.tx, y: e.clientY - V.ty }; });
window.addEventListener("mousemove", e => { if (V.drag) { V.tx = e.clientX - V.drag.x; V.ty = e.clientY - V.drag.y; vTransform(); } });
window.addEventListener("mouseup", () => { V.drag = null; });

async function watchScan(rootId, jobId) {
  while (activeScans.get(rootId) === jobId) {
    await new Promise(resolve => setTimeout(resolve, 900));
    const job = await api("/api/jobs/" + jobId);
    if (job.status === "pending" || job.status === "running") {
      status("Сканирование: " + (job.progress_msg || "подготовка…"));
      if (activeTab === "volumes") await loadVolumes();
      continue;
    }
    activeScans.delete(rootId);
    await loadVolumes();
    if (activeTab === "gallery") {
      if (G.viewMode === "folders") await loadFolders();
      await loadImages();
    }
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

async function loadJobs() {
  const { items, paused } = await api("/api/jobs?limit=100");
  $("#queue-state").textContent = paused ? "Очередь приостановлена" : "Очередь работает";
  const filter = $("#jobs-filter").value;
  const visible = items.filter(j => {
    if (filter === "active") return ["pending", "running"].includes(j.status);
    if (filter === "done") return ["completed", "cancelled"].includes(j.status);
    if (filter === "failed") return j.status === "failed";
    return true;
  });
  const tb = $("#jobs-table tbody");
  tb.innerHTML = visible.map(j => {
    const cancel = ["pending", "running"].includes(j.status) ? '<button data-jid="' + j.id + '">Отменить</button>' : "";
    const progress = ["pending", "running"].includes(j.status) ? '<progress max="1" value="' + (j.progress ?? 0) + '"></progress>' : "—";
    return "<tr><td>" + esc(jobKind(j.kind)) + '<small class="job-detail">' + esc(jobDetails(j)) + "</small></td>" +
      '<td><span class="badge ' + esc(j.status) + '">' + esc(jobStatus(j.status)) + "</span></td>" +
      "<td>" + progress + '</td><td class="muted">' + esc(j.error || j.progress_msg || "") + "</td>" +
      '<td class="muted">' + esc(fmtDate(j.created_at)) + "</td><td>" + cancel + "</td></tr>";
  }).join("");
  if (!visible.length) tb.innerHTML = '<tr><td colspan="6" class="empty-cell">Нет заданий в этой категории.</td></tr>';
  const active = items.filter(j => ["pending", "running"].includes(j.status)).length;
  $("#jobs-badge").textContent = active ? "(" + active + ")" : "";
}
$("#jobs-filter").onchange = () => loadJobs().catch(e => status(e.message));
$("#jobs-table").onclick = async e => {
  const b = e.target.closest("button"); if (!b) return;
  await api(`/api/jobs/${b.dataset.jid}/cancel`, { method: "POST" }); loadJobs();
};
$("#jobs-pause").onclick = async () => { await api("/api/jobs/pause", { method: "POST" }); loadJobs(); };
$("#jobs-resume").onclick = async () => { await api("/api/jobs/resume", { method: "POST" }); loadJobs(); };
setInterval(() => { if (AUTHED && activeTab === "jobs") loadJobs().catch(() => {}); }, 2000);
setInterval(async () => {
  if (!AUTHED) return;
  try {
    const { items } = await api("/api/jobs?status=running&limit=50");
    $("#jobs-badge").textContent = items.length ? `(${items.length})` : "";
  } catch {}
}, 5000);

(async () => {
  try {
    updateSearchUi();
    const s = await (await fetch("/api/auth/status")).json();
    $("#logout").hidden = !s.auth_required;
    AUTHED = s.authenticated;
    if (!AUTHED) await showLogin();
    await loadVolumes(beginNav());
    await refreshLibraryControl();
    await restoreInitialTab();
  } catch (e) { status(e.message); }
})();

// При загрузке страницы применяется сохранённая активная вкладка этой
// библиотеки. Вкладка хранится в собственном состоянии галереи библиотеки
// (каждый worker держит свой снимок gallery_state_v1), поэтому возврат в
// библиотеку открывает вкладку, на которой пользователь уходил из неё.
// Нет сохранённого состояния, оно не пришло или сохранённая вкладка в
// интерфейсе больше не существует — остаётся вкладка по умолчанию
// («volumes»). Здесь флаг galleryTabTouched не выставляется: применяется
// сохранённое значение, а не новое намерение пользователя.
async function restoreInitialTab() {
  let saved = null;
  try { saved = await api("/api/gallery/state"); } catch (e) { return; }
  if (!saved || typeof saved !== "object") return;
  const tab = typeof saved.active_tab === "string" ? saved.active_tab : "";
  if (!tab || !GALLERY_TABS.includes(tab)) return;
  if (tab === "gallery") {
    // Пользователь ушёл на вкладке галереи: применяем вкладку и сразу
    // восстанавливаем галерею, иначе осталась бы пустая секция.
    applyTabUi("gallery");
    restoreGalleryState().catch(e => status(e.message));
    return;
  }
  if (tab !== activeTab) applyTabUi(tab);
  if (tab === "jobs") loadJobs().catch(e => status(e.message));
}