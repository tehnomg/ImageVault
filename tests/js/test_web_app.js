// Тесты веб-приложения (headless). web/app.js запускается в vm-контексте
// с Proxy-заглушками DOM и подменой fetch. Сценарии повторяют ключевые
// пользовательские пути: инициализация, просмотрщик (счётчик/стрелки между
// страницами галереи), «Открыть папку в каталоге», поиск (частичные отказы,
// гонки запросов), гонки навигации, переключение/создание библиотек,
// сохранение и восстановление состояния галереи, очередь заданий, палитра
// команд и мастер подключения папки.
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

// ===== Заглушки DOM =====
//
// makeEl создаёт Proxy-стаб элемента. Неинициализированные свойства
// автосоздаются (get-трап), поэтому числовые/строковые поля (value,
// options, scrollTop) выставляются явно в разделе «Преднастройка».

function makeEl(name) {
  const t = {
    __name: name,
    id: "", value: "", checked: false, placeholder: "", readOnly: false,
    textContent: "", innerHTML: "", hidden: false, disabled: false,
    files: [], dataset: {}, style: {}, children: [], __listeners: [],
    __removedAttrs: [],
    classList: {
      _set: new Set(),
      add(...c) { c.forEach(x => this._set.add(x)); },
      remove(...c) { c.forEach(x => this._set.delete(x)); },
      toggle(c, force) {
        const want = force === undefined ? !this._set.has(c) : !!force;
        if (want) this._set.add(c);
        else this._set.delete(c);
        return want;
      },
      contains(c) { return this._set.has(c); },
    },
    onclick: null, onsubmit: null, onchange: null, onkeydown: null,
    oninput: null, onload: null, onerror: null,
    addEventListener(type, fn) { this.__listeners.push({ type, fn }); },
    appendChild(ch) { this.children.push(ch); return ch; },
    removeChild(ch) {
      const i = this.children.indexOf(ch);
      if (i >= 0) this.children.splice(i, 1);
      return ch;
    },
    remove() {},
    click() { if (this.onclick) this.onclick({ stopPropagation() {}, preventDefault() {} }); },
    focus() {}, scrollIntoView() {},
    setAttribute() {},
    // Аддитивно: имя удалённого атрибута запоминается (для проверок сброса
    // src у видеоплеера); поведение предыдущих сценариев не меняется.
    removeAttribute(name) { this.__removedAttrs.push(name); },
    getBoundingClientRect() {
      return { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 };
    },
    // Кэш вложенных стаби свой для каждого элемента: у карточек галереи
    // свои .chk/img-стабы, обработчики независимы (как в реальном DOM).
    querySelector(sel) {
      if (!t.__qs) t.__qs = new Map();
      if (!t.__qs.has(sel)) t.__qs.set(sel, makeEl(name + " " + sel));
      return t.__qs.get(sel);
    },
    // Управляемый набор вложенных элементов: тест выставляет __qsa(sel)
    // до рендера, чтобы обработчики повесились на известные стабы. Без
    // __qsa — фильтрация распарсенных innerHTML-детей по ".class" и
    // ".class[атрибут]" (достаточно для мастера носителей).
    querySelectorAll(sel) {
      if (t.__qsa) return t.__qsa(sel);
      const cm = /^\.([\w-]+)(?:\[([\w-]+)\])?$/.exec(sel);
      if (!cm) return [];
      return t.children.filter(c => {
        const cn = String(c.className || "");
        if (cn.split(/\s+/).indexOf(cm[1]) < 0) return false;
        if (cm[2]) {
          const dk = cm[2].replace(/^data-/, "");
          return c.dataset && c.dataset[dk] !== undefined && c.dataset[dk] !== "";
        }
        return true;
      });
    },
    closest() { return null; },
    replaceWith() {},
  };
  return new Proxy(t, {
    get(o, p) {
      if (typeof p === "symbol") return o[p];
      if (!(p in o)) o[p] = makeEl(name + "?");
      return o[p];
    },
    set(o, p, v) {
      // Минимальный парсер: при установке innerHTML добавляет стабы-детей
      // (класс/dataset из атрибутов), чтобы querySelectorAll после рендера
      // возвращал реальные для теста элементы (мастер носителей и т.п.).
      // Как в браузере: присваивание innerHTML ЗАМЕНЯЕТ детей — старые
      // очищаются при ЛЮБОМ строковом значении (включая пустую строку),
      // парсинг новых выполняется только если строка непустая.
      if (p === "innerHTML" && typeof v === "string") {
        o.children.length = 0;
        if (v) {
          const re = /<([a-zA-Z]\w*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*\/?>/g;
          let m;
          while ((m = re.exec(v))) {
            const el = makeEl(m[1]);
            const cm = /class="([^"]*)"/.exec(m[2]);
            if (cm) el.className = cm[1];
            const dm = /data-([\w-]+)="([^"]*)"/g;
            let d;
            while ((d = dm.exec(m[2]))) el.dataset[d[1]] = d[2];
            o.children.push(el);
          }
        }
      }
      o[p] = v;
      return true;
    },
  });
}

const elCache = new Map();
function elFor(sel) {
  if (!elCache.has(sel)) elCache.set(sel, makeEl(sel));
  return elCache.get(sel);
}
const $ = sel => elFor(sel);

// Обработчики document/window — в массивы, чтобы их можно было «нажать».
const docListeners = {};
const winListeners = {};

// Управляемые наборы для document.querySelectorAll. Определяются ДО запуска
// app.js, чтобы обработчики повесились на эти же стабы.
const searchModeButtons = ["text", "semantic", "sample"].map(m => {
  const b = makeEl("search-mode-" + m);
  b.dataset.mode = m;
  return b;
});
const modeSegButtons = ["folders", "images", "videos"].map(m => {
  const b = makeEl("mode-seg-" + m);
  b.dataset.m = m;
  return b;
});
// Карточки галереи: тест сам управляет списком и их rect-ами.
let gridCards = [];
// Оверлеи: id-свойство выставляется явно, обработчик mousedown на подложке
// сверяется с ov.id.
const ovStubs = ["ovWizard", "ovCreate", "ovLibs", "ovAbout", "ovConfirm"].map(id => {
  const el = elFor("#" + id);
  el.id = id;
  return el;
});

const documentStub = {
  body: makeEl("#body"),
  createElement: name => makeEl("<" + name + ">"),
  querySelector: sel => elFor(sel),
  querySelectorAll: sel => {
    if (sel === "#searchModes button") return searchModeButtons;
    if (sel === "#modeSeg button") return modeSegButtons;
    if (sel === "#grid .card[data-id]" || sel === "#grid .card") return gridCards;
    if (sel === ".ov") return ovStubs;
    return [];
  },
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

const windowStub = {
  location: { href: "" },
  innerWidth: 1200, innerHeight: 800, scrollY: 0,
  openedUrls: [],
  open(url) { this.openedUrls.push(String(url)); },
  addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
};

// matchMedia-заглушка: matches вычисляется из текущего innerWidth. Как в
// настоящем браузере, change-слушатели хранятся на самом MQL, а resizeTo(w)
// рассылает change ТОЛЬКО тем MQL, у которых его собственный matches
// переключился (пересечение breakpoint), — не всем сразу.
const mqList = [];
windowStub.matchMedia = q => {
  const m = /max-width:\s*(\d+)px/.exec(q);
  const limit = m ? Number(m[1]) : Infinity;
  const mql = {
    media: q,
    __last: windowStub.innerWidth <= limit,
    __listeners: [],
    get matches() { return windowStub.innerWidth <= limit; },
    addEventListener: (ev, fn) => { if (ev === "change") mql.__listeners.push(fn); },
    removeEventListener: () => {},
  };
  mqList.push(mql);
  return mql;
};
function resizeTo(w) {
  windowStub.innerWidth = w;
  for (const mql of mqList) {
    const cur = mql.matches;
    if (cur !== mql.__last) {
      mql.__last = cur;
      for (const fn of mql.__listeners) fn({ matches: cur });
    }
  }
}

// ===== Маршрутизатор fetch =====

const MANAGER = "http://127.0.0.1:8764";

const st = {
  volumes: [{ id: "vol-1", label: "Фото (D:)", status: "online" }],
  roots: { "vol-1": [{ id: "r1", relative_path: "fotos" }] },
  folders: [],
  galleryState: null,
  galleryPuts: [],
  galleryPutFails: false,
  rank: null,
  images: { items: [], total: 0 },
  imagesFail: false,
  videos: { items: [], total: 0 },
  videosFail: false,
  imagesGate: null,
  rootsGate: null,
  semanticGates: null,
  meta: {},
  ocr: { items: [] },
  semantic: { items: [] },
  byImage: { items: [] },
  similar: { items: [] },
  sample: { sample: null },
  sampleImage: { bytes: "fake-image-bytes", fail404: false },
  jobs: { items: [], paused: false },
  // Сценарии «поиск во время индексирования»: список заданий для
  // /api/jobs/{id}, журнал постановок embeddings и переопределения ответа
  // /api/images/{id}/similar (в том числе ошибки с кодом).
  jobsList: [],
  embedEnqueues: [],
  similarCatalog: {},
  manager: {
    status: { running: true, library: { id: "lib-1", name: "Основная" } },
    libraries: { libraries: [{ id: "lib-1", name: "Основная", data_dir: "E:\\lib1" }],
                 home_dir: "C:\\Users\\test\\ImageVault.lib" },
    postLibraries: [],
    postSwitch: { url: "http://127.0.0.1:8766/" },
    lastSwitch: null,
  },
};

const reply = (body, opts = {}) => ({
  ok: opts.ok !== false,
  status: typeof opts.status === "number" ? opts.status : (opts.ok === false ? 500 : 200),
  statusText: opts.statusText || (opts.ok === false ? "Server Error" : "OK"),
  json: async () => body,
  text: async () => JSON.stringify(body),
});

function route(url, opts = {}) {
  const u = String(url);
  const method = (opts.method || "GET").toUpperCase();
  // --- Менеджер библиотек ---
  if (u.startsWith(MANAGER)) {
    const p = u.slice(MANAGER.length);
    if (p === "/status") return reply(st.manager.status);
    if (p === "/libraries" && method === "GET") return reply(st.manager.libraries);
    if (p === "/libraries" && method === "POST") {
      const lib = st.manager.postLibraries.shift() ||
        { id: "lib-new", name: "Новая", data_dir: "E:\\libnew" };
      st.manager.libraries.libraries.push(lib);
      return reply(lib);
    }
    if (p === "/switch") {
      st.manager.lastSwitch = JSON.parse(opts.body || "{}");
      return reply(st.manager.postSwitch);
    }
    return reply({}, { ok: false, status: 404, statusText: "Not Found" });
  }
  // --- Аутентификация ---
  if (u === "/api/auth/status") return reply({ auth_required: false, authenticated: true });
  // --- Состояние галереи ---
  if (u.startsWith("/api/gallery/state")) {
    if (method === "PUT") {
      const payload = JSON.parse(opts.body || "{}");
      st.galleryPuts.push(payload);
      if (st.galleryPutFails) return reply({ message: "boom" }, { ok: false, status: 500 });
      return reply({ ok: true });
    }
    if (st.galleryState) return reply(st.galleryState);
    return reply({ message: "нет состояния" }, { ok: false, status: 404, statusText: "Not Found" });
  }
  if (u.startsWith("/api/gallery/rank")) return reply(st.rank || { rank: -1 });
  // --- Носители и корни ---
  if (u === "/api/volumes") return reply({ items: st.volumes });
  const rootsMatch = u.match(/^\/api\/volumes\/([^\/?]+)\/roots$/);
  if (rootsMatch && method === "GET") {
    const vid = decodeURIComponent(rootsMatch[1]);
    if (st.rootsGate && st.rootsGate[vid]) {
      return new Promise(resolve => st.rootsGate[vid].push(resolve));
    }
    return reply({ items: st.roots[vid] || [] });
  }
  // --- Задания ---
  if (u.startsWith("/api/jobs")) {
    if (u === "/api/jobs/pause") { st.jobs.paused = true; return reply({ ok: true }); }
    if (u === "/api/jobs/resume") { st.jobs.paused = false; return reply({ ok: true }); }
    // Активные задания сценариев (jobsList) и обычные (st.jobs.items)
    // видны одинаково: и списком, и по идентификатору.
    const allJobs = st.jobsList.concat(st.jobs.items || []);
    const jobMatch = u.match(/^\/api\/jobs\/([^\/?]+)$/);
    if (jobMatch) {
      const job = allJobs.find(j => j.id === jobMatch[1]);
      if (job) return reply(job);
      return reply({ message: "задание не найдено" }, { ok: false, status: 404 });
    }
    return reply({ items: allJobs, paused: st.jobs.paused });
  }
  if (u === "/api/embeddings/images" && (opts.method || "GET").toUpperCase() === "POST") {
    const payload = JSON.parse(opts.body || "{}");
    st.embedEnqueues.push(payload);
    const job = st.embedEnqueueResult ||
      { id: "embed-job-" + st.embedEnqueues.length, kind: "embedding_images",
        status: "pending", payload_json: JSON.stringify({ image_ids: payload.image_ids || [] }) };
    st.jobsList.push(job);
    return reply({ job_id: job.id });
  }
  // --- Папки, поиск, образцы ---
  if (u.startsWith("/api/images/folders")) return reply({ items: st.folders });
  if (u.startsWith("/api/semantic/by-image")) return reply(st.byImage);
  if (u.startsWith("/api/semantic/search")) {
    if (st.semanticGates) return new Promise(resolve => st.semanticGates.push(resolve));
    return reply(st.semantic);
  }
  if (u.startsWith("/api/ocr/search")) return reply(st.ocr);
  if (u.startsWith("/api/sample/similar")) return reply(st.similar);
  if (u === "/api/sample/image") {
    if (st.sampleImage && st.sampleImage.fail404) {
      return { ok: false, status: 404, statusText: "Not Found",
               json: async () => ({ error: "not_found" }),
               blob: async () => new Blob([]) };
    }
    const bytes = (st.sampleImage && st.sampleImage.bytes) || "fake-image-bytes";
    return { ok: true, status: 200, statusText: "OK",
             json: async () => ({ ok: true }), text: async () => String(bytes),
             blob: async () => new Blob([bytes]) };
  }
  if (u.startsWith("/api/sample")) return reply(st.sample);
  // --- Мастер: выбор папок и добавление корней (сценарий W3) ---
  if (u.endsWith("/roots/pick") && (opts.method || "GET").toUpperCase() === "POST") {
    return reply(st.pickResult || { cancelled: true });
  }
  const rootsAddMatch = u.match(/^\/api\/volumes\/([^\/]+)\/roots$/);
  if (rootsAddMatch && (opts.method || "GET").toUpperCase() === "POST") {
    return reply(st.rootAddResult || { id: "root-stub" });
  }
  const scanMatch = u.match(/^\/api\/roots\/([^\/]+)\/scan$/);
  if (scanMatch && (opts.method || "GET").toUpperCase() === "POST") {
    st.scanCalls = st.scanCalls || [];
    st.scanCalls.push(u);
    return reply({ job_id: "job-" + scanMatch[1] });
  }
  // --- Изображения ---
  if (u.startsWith("/api/images?")) {
    if (st.imagesFail) return reply({ message: "каталог недоступен" }, { ok: false, status: 500 });
    if (st.imagesGate) return new Promise(resolve => st.imagesGate.push(resolve));
    return reply(st.images);
  }
  // --- Видео (C3d) ---
  if (u.startsWith("/api/videos?")) {
    if (st.videosFail) return reply({ message: "каталог недоступен" }, { ok: false, status: 500 });
    return reply(st.videos);
  }
  const similarMatch = u.match(/^\/api\/images\/([^\/?]+)\/similar/);
  if (similarMatch && (opts.method || "GET").toUpperCase() === "GET") {
    const id = decodeURIComponent(similarMatch[1]);
    const override = st.similarCatalog[id];
    if (override && override.__error) {
      return reply(
        { error: override.__error, message: override.__message || "ошибка" },
        { ok: false, status: override.__status || 409 }
      );
    }
    return reply(override || st.similar);
  }
  const imgMatch = u.match(/^\/api\/images\/([^\/?]+)/);
  if (imgMatch) {
    const id = decodeURIComponent(imgMatch[1]);
    if (st.meta[id] !== undefined) return reply(st.meta[id]);
    return reply({ filename: id + ".jpg", volume_id: "vol-1", relative_path: "fotos/" + id + ".jpg" });
  }
  return reply({ items: [], total: 0 });
}

const fetchLog = [];
function fetchStub(url, opts = {}) {
  fetchLog.push({ url: String(url), opts });
  return Promise.resolve().then(() => route(url, opts));
}

// ===== Контекст vm и запуск приложения =====

// Node-версия URL.createObjectURL требует instance of Blob, а стаб-Blob им
// не является — подменяем статические методы, сохраняя конструктор (new URL
// используется в приложении).
let urlStubSeq = 0;
class StubURL extends URL {
  static createObjectURL() { return "blob:stub-" + (++urlStubSeq); }
  static revokeObjectURL() {}
}

const context = vm.createContext({
  document: documentStub,
  window: windowStub,
  fetch: fetchStub,
  setTimeout, clearTimeout,
  setInterval: () => 0, clearInterval: () => {},
  requestAnimationFrame: fn => { fn(0); return 0; },
  alert: () => {},
  console,
  URL: StubURL, URLSearchParams,
  Blob: class Blob { constructor(parts) { this.parts = parts; } },
  Intl,
});

const appPath = path.resolve(__dirname, "..", "..", "web", "app.js");
vm.runInContext(fs.readFileSync(appPath, "utf8"), context, { filename: "app.js" });

// ===== Преднастройка стабов =====
//
// Proxy-стабы автосоздают неинициализированные свойства как элементы
// (truthy), поэтому поля, с которыми app.js выполняет арифметику/строковое
// сравнение, выставляются явно до инициализации.

$("#fSort").options = [{ value: "name" }, { value: "mtime" }, { value: "score" }];
$("#fSort").value = "name";
$("#fStatus").options = [{ value: "" }, { value: "ok" }, { value: "corrupt" }];
$("#fStatus").value = "";
$("#semantic-limit").value = "10";
$("#jobsFilter").value = "";
$("#newLibName").value = "";
$("#newLibDir").value = "";
$("#cmdInput").value = "";
$("#cfInputWrap").hidden = true;
$("#gwrap").scrollTop = 0;

// ===== Вспомогательные функции =====

const run = code => vm.runInContext(code, context);
const tick = () => new Promise(r => setImmediate(r));
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function settle(n = 8) { for (let i = 0; i < n; i++) await tick(); }

// Отменить отложенное автосохранение, чтобы незакрытые 400-мс таймеры не
// попадали в последующие проверки fetch-лога.
function quietSaving() {
  run("if (gallerySaveTimer) { clearTimeout(gallerySaveTimer); gallerySaveTimer = null; }");
}

function fireDoc(ev, e) { (docListeners[ev] || []).forEach(fn => fn(e)); }
function fireWin(ev, e) { (winListeners[ev] || []).forEach(fn => fn(e || {})); }
function fireEl(sel, ev, e) {
  elFor(sel).__listeners.filter(l => l.type === ev).forEach(l => l.fn(e || {}));
}

// Вызвать именованный обработчик стаба (onclick/ondblclick) с заданными
// свойствами события (detail, ctrlKey, …). Возвращает false, если обработчик
// не назначен.
function fire(el, type, props = {}) {
  const fn = el["on" + type];
  if (typeof fn !== "function") return false;
  fn(Object.assign({ type, stopPropagation() {}, preventDefault() {} }, props));
  return true;
}

// Цепочка всплытия: обработчики вызываются от target вверх по chain;
// stopPropagation в обработчике прекращает всплытие (как в реальном DOM).
function fireBubble(chain, type, props = {}) {
  let stopped = false;
  const ev = Object.assign({
    type, stopPropagation() { stopped = true; }, preventDefault() {},
  }, props);
  for (const node of chain) {
    const fn = node["on" + type];
    if (typeof fn === "function") fn(ev);
    if (stopped) break;
  }
  return stopped;
}

async function waitForInit() {
  for (let i = 0; i < 400 && !run("galleryRestored"); i++) await sleep(5);
  await settle(4);
  assert.strictEqual(run("galleryRestored"), true,
    "начальная инициализация не завершилась: " + $("#status-line").textContent);
}

// ===== Сценарии =====

async function main() {
  // ---------------------------------------------------------------
  // 0. Инициализация: авторизация, носители, корни, состояние галереи.
  // ---------------------------------------------------------------
  await waitForInit();
  assert.strictEqual(run("AUTHED"), true);
  assert.strictEqual(run("G.volumeId"), "vol-1");
  assert.strictEqual(run("G.rootId"), "r1");
  assert.strictEqual(run("G.prefix"), "fotos");
  assert.strictEqual(run("managerState.ok"), true);
  assert.strictEqual(run("managerState.activeId"), "lib-1");
  assert.strictEqual($("#qInput").placeholder, run("SEARCH_PLACEHOLDERS.text"));
  quietSaving();

  // ---------------------------------------------------------------
  // Самопроверка стаба: присваивание innerHTML = "" очищает children,
  // как в браузере (раньше очистка случалась только для непустых строк).
  // ---------------------------------------------------------------
  const stubHost = makeEl("stubHost");
  stubHost.innerHTML = '<div class="card" data-id="1"></div><span class="chk"></span>';
  assert.strictEqual(stubHost.children.length, 2, "стаб: непустой innerHTML создал детей");
  stubHost.innerHTML = "";
  assert.strictEqual(stubHost.children.length, 0, "стаб: innerHTML = \"\" очистил детей");

  // ---------------------------------------------------------------
  // A0. normalizeViewerMetadata — чистая функция нормализации меты.
  // ---------------------------------------------------------------
  const m1 = run(`normalizeViewerMetadata({
    id: "x1", filename: "", width: 100, height: 50,
    volume_status: "online", scan_status: "ok",
  }, { id: "x1", filename: "fallback.jpg" })`);
  assert.strictEqual(m1.filename, "fallback.jpg");
  // exif_json: сбой парсинга не роняет нормализацию, валидный JSON читается.
  // Сравниваем через JSON внутри vm: объекты из чужого realms имеют другой
  // прототип, deepStrictEqual их не приемлет.
  assert.strictEqual(run(`JSON.stringify([
    normalizeViewerMetadata({ id: "x2", exif_json: "{не json" }, { id: "x2" }).exif,
    normalizeViewerMetadata({ id: "x3", exif_json: "{\\"Make\\":\\"Canon\\"}" }, { id: "x3" }).exif.Make,
  ])`), '[{},"Canon"]');

  // ---------------------------------------------------------------
  // A-race. Гонка меты просмотрщика: поздний ответ устаревшего
  // openViewer не должен перезаписать метаданные более свежего.
  // ---------------------------------------------------------------
  const origApi = context.api;
  const raceGates = {};
  context.api = p => new Promise(resolve => { raceGates[p] = resolve; });
  // Элементы берём из одного массива: isCurrentRequest() сверяет
  // V.items[V.idx] === it по ссылке.
  run(`var RACE = [{ id: "old-1", filename: "old.png" }, { id: "new-1", filename: "new.png" }];`);
  const pOld = run(`openViewer(RACE[0], 0, RACE)`);
  const pNew = run(`openViewer(RACE[1], 1, RACE)`);
  raceGates["/api/images/new-1"]({ filename: "new.png", width: 10, height: 10 });
  await pNew;
  raceGates["/api/images/old-1"]({ filename: "old.png" });
  await pOld;
  assert.ok($("#vMeta").innerHTML.includes("new.png"),
    "устаревший ответ просмотрщика не перезаписал мету");
  context.api = origApi;

  // ---------------------------------------------------------------
  // A1..A5. Просмотрщик: абсолютный счётчик и переходы между страницами.
  // ---------------------------------------------------------------
  const itemsA = [
    { id: "a1", filename: "a1.jpg", volume_id: "vol-1", relative_path: "fotos/a1.jpg", volume_status: "online", scan_status: "ok" },
    { id: "a2", filename: "a2.jpg", volume_id: "vol-1", relative_path: "fotos/a2.jpg", volume_status: "online", scan_status: "ok" },
    { id: "a3", filename: "a3.jpg", volume_id: "vol-1", relative_path: "fotos/a3.jpg", volume_status: "online", scan_status: "ok" },
  ];
  st.images = { items: itemsA, total: 150 };
  run(`G.items = ${JSON.stringify(itemsA)}; G.total = 150; G.pageSize = 60; G.page = 2;`);
  await run(`openViewer(G.items[1], 1, G.items)`);
  assert.strictEqual($("#vCounter").textContent, "62 / 150");
  assert.strictEqual($("#vPrev").disabled, false);
  assert.strictEqual($("#vNext").disabled, false);

  // Шага назад внутри страницы.
  await $("#vPrev").onclick();
  assert.strictEqual($("#vCounter").textContent, "61 / 150");
  // Шага назад через границу страницы: страница уменьшается, открыт
  // последний элемент предыдущей страницы.
  await $("#vPrev").onclick();
  assert.strictEqual($("#vCounter").textContent, "3 / 150");
  assert.strictEqual(run("G.page"), 1);
  // Шаг вперёд через границу страницы: page 1 → 2, открыт первый элемент.
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "61 / 150");
  assert.strictEqual(run("G.page"), 2);
  // Шаги внутри страницы.
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "62 / 150");
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "63 / 150");
  // Шаг вперёд через границу: page 2 → 3.
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "121 / 150");
  assert.strictEqual(run("G.page"), 3);
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "122 / 150");
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "123 / 150");
  // Дальше двигаться некуда: страница * pageSize >= total.
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "123 / 150");

  // Список результатов поиска: абсолютной нумерации нет, пагинации нет.
  run(`V.gallery = false;
       V.items = [{ id: "s1" }, { id: "s2" }, { id: "s3" }, { id: "s4" }, { id: "s5" }];
       V.idx = 4;`);
  run("updateViewerNav()");
  assert.strictEqual($("#vCounter").textContent, "5 / 5");
  await $("#vNext").onclick();
  assert.strictEqual($("#vCounter").textContent, "5 / 5");

  // A6. Escape закрывает просмотрщик.
  await run(`openViewer(G.items[0], 0, G.items)`);
  assert.strictEqual($("#viewer").classList.contains("vis"), true);
  fireDoc("keydown", { key: "Escape", preventDefault() {} });
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "Escape закрывает просмотрщик");

  // ---------------------------------------------------------------
  // B. «Открыть папку в каталоге»: выбор самого конкретного корня,
  // догрузка меты, понятные ошибки, поведение без кандидата.
  // ---------------------------------------------------------------
  st.roots["vol-1"] = [
    { id: "r-fotos", relative_path: "fotos" },
    { id: "r-2024", relative_path: "fotos/2024" },
    { id: "r-other", relative_path: "archive" },
  ];
  st.images = { items: [], total: 0 };

  // B1. Изображение из глубокой папки выбирает самый конкретный корень.
  await run(`openFolderForItem({
    id: "img-9", filename: "img-9.jpg",
    volume_id: "vol-1", relative_path: "fotos/2024/sub/img-9.jpg",
  })`);
  assert.strictEqual(run("G.rootId"), "r-2024");
  assert.strictEqual(run("G.rootPath"), "fotos/2024");
  assert.strictEqual(run("G.prefix"), "fotos/2024/sub");
  assert.ok($("#status-line").textContent.includes("Открыта папка изображения"),
    "статус об открытой папке");
  assert.ok($("#status-line").textContent.includes("fotos/2024/sub"));

  // B2. Упрощённый объект изображения: недостающие volume_id/relative_path
  // догружаются через /api/images/{id}.
  st.meta["img-5"] = {
    filename: "img-5.jpg", volume_id: "vol-1", relative_path: "fotos/2024/img-5.jpg",
  };
  const markB2 = fetchLog.length;
  await run(`openFolderForItem({ id: "img-5", filename: "img-5.jpg" })`);
  assert.ok(fetchLog.slice(markB2).some(f => f.url === "/api/images/img-5"),
    "мета догружается по id");
  assert.strictEqual(run("G.rootId"), "r-2024");
  assert.strictEqual(run("G.prefix"), "fotos/2024");

  // B3. Нет носителя — понятная ошибка.
  st.meta["img-x"] = { filename: "x.jpg" };
  await assert.rejects(
    run(`openFolderForItem({ id: "img-x", filename: "x.jpg" })`),
    /не указан носитель/
  );

  // B4. Носитель есть, пути в каталоге нет.
  st.meta["img-y"] = { volume_id: "vol-1" };
  await assert.rejects(
    run(`openFolderForItem({ id: "img-y" })`),
    /нет пути в каталоге/
  );

  // B5. Кандидатов нет: галерея не меняется, сообщение в статус-строке.
  await run(`openFolderForItem({
    id: "img-z", volume_id: "vol-1", relative_path: "docs/scan/img-z.jpg",
  })`);
  assert.ok($("#status-line").textContent.includes("Не удалось определить папку"),
    "сообщение без кандидата");
  assert.strictEqual(run("G.rootId"), "r-2024");

  // Возврат в режим изображений и тишина автосохранений.
  await run(`applyGalleryViewMode("images")`);
  quietSaving();

  // ---------------------------------------------------------------
  // D0. Переключение режимов поиска меняет плейсхолдер и подсветку.
  // ---------------------------------------------------------------
  searchModeButtons[1].click();
  assert.strictEqual(run("SEARCH.mode"), "semantic");
  assert.strictEqual($("#qInput").placeholder, run("SEARCH_PLACEHOLDERS.semantic"));
  assert.strictEqual(searchModeButtons[1].classList.contains("on"), true);
  searchModeButtons[0].click();
  assert.strictEqual(run("SEARCH.mode"), "text");
  assert.strictEqual($("#qInput").placeholder, run("SEARCH_PLACEHOLDERS.text"));

  // ---------------------------------------------------------------
  // D-partial. Частичный отказ текстового поиска: имя файла не работает,
  // OCR отвечает — показываем частичный результат и предупреждение.
  // ---------------------------------------------------------------
  $("#qInput").value = "закат";
  st.imagesFail = true;
  st.ocr = { items: [{ image_id: "ocr-1", filename: "ocr-1.jpg", score: 0.9 }] };
  await run("runSearch()");
  assert.ok($("#semantic-status").textContent.includes("Частичный результат"),
    "статус помечает частичный результат");
  assert.ok(run("SEARCH.partialWarning").includes("Поиск по имени не выполнен"),
    "предупреждение о частичном отказе");
  assert.strictEqual(run("SEARCH.snapshot.items.length"), 1);
  assert.strictEqual(run("SEARCH.snapshot.items[0].id"), "ocr-1");
  assert.strictEqual(run("SEARCH.snapshot.items[0].hits.has(\"ocr\")"), true);
  assert.ok($("#searchLabel").textContent.includes("«закат»"));
  st.imagesFail = false;

  // ---------------------------------------------------------------
  // D1. Гонка текстовых/семантических запросов: старый ответ не должен
  // перезаписать новый; кнопки не зависают заблокированными.
  // ---------------------------------------------------------------
  searchModeButtons[1].click();
  $("#qInput").value = "первый";
  st.semanticGates = [];
  const pD1a = run("runSearch()");
  await settle(4);
  $("#qInput").value = "второй";
  const pD1b = run("runSearch()");
  await settle(4);
  assert.strictEqual(st.semanticGates.length, 2);
  // Разрешаем более свежий запрос первым.
  st.semanticGates[1](reply({ items: [{ image_id: "s-new", score: 0.8 }] }));
  await pD1b;
  assert.strictEqual(run("SEARCH.snapshot.items[0].id"), "s-new");
  assert.ok($("#semantic-status").textContent.includes("Результатов: 1"));
  // Теперь устаревший первый запрос: его ответ игнорируется.
  st.semanticGates[0](reply({ items: [{ image_id: "s-old", score: 0.95 }] }));
  await pD1a;
  assert.strictEqual(run("SEARCH.snapshot.items[0].id"), "s-new",
    "устаревший ответ не перезаписал новый");
  assert.strictEqual($("#qGo").disabled, false, "кнопка поиска снова активна");

  // Метка «условия изменены» появляется при расхождении с живыми условиями.
  $("#qInput").value = "изменено";
  fireEl("#qInput", "input");
  assert.strictEqual($("#staleTag").hidden, false);
  $("#qInput").value = "второй";
  fireEl("#qInput", "input");
  assert.strictEqual($("#staleTag").hidden, true);
  quietSaving();

  // ---------------------------------------------------------------
  // D2. Поиск по загруженному файлу: подпись, снимок в режиме "image",
  // сброс поля файла.
  // ---------------------------------------------------------------
  $("#image-query-file").files = [{ name: "запрос.png" }];
  st.byImage = { items: [{ image_id: "bi-1", score: 0.7 }] };
  await run("runUploadedImageSearch()");
  assert.ok($("#searchLabel").textContent.includes("Похожие на файл «запрос.png»"));
  assert.strictEqual(run("SEARCH.snapshot.snapshot.mode"), "image");
  assert.strictEqual($("#staleTag").hidden, true);
  assert.strictEqual($("#image-query-file").value, "");
  assert.ok(fetchLog.some(f => f.url.startsWith("/api/semantic/by-image")));

  // ---------------------------------------------------------------
  // D3. «К галерее» скрывает панель поиска и возвращает сетку.
  // ---------------------------------------------------------------
  $("#search-close").onclick();
  await settle(6);
  assert.strictEqual($("#searchBar").hidden, true);
  assert.strictEqual($("#grid").classList.contains("hidden"), false);
  assert.strictEqual($("#folders").classList.contains("hidden"), true);
  quietSaving();

  // ---------------------------------------------------------------
  // H1. Гонка навигации по носителям: устаревшая цепочка обрывается на
  // navStale и не перезаписывает состояние более свежей.
  // ---------------------------------------------------------------
  st.volumes = [
    { id: "vol-1", label: "Фото (D:)", status: "online" },
    { id: "vol-2", label: "Второй", status: "online" },
    { id: "vol-3", label: "Третий", status: "online" },
  ];
  st.roots["vol-2"] = [{ id: "q2", relative_path: "pics" }, { id: "q3", relative_path: "pics/x" }];
  st.roots["vol-1"] = [{ id: "r1", relative_path: "fotos" }];
  run(`G.volumeId = "vol-3";`);
  // Кэш корней намеренно очищен: loadRoots тянет корни через шлюз-гейт.
  run(`delete volumeRootsCache["vol-1"]; delete volumeRootsCache["vol-2"];`);
  st.rootsGate = { "vol-2": [], "vol-1": [] };
  st.images = { items: [{ id: "v1-img" }], total: 1 };
  const pH1a = run(`navSelectVolume("vol-2")`);
  const pH1b = run(`navSelectVolume("vol-1")`);
  assert.strictEqual(run("G.volumeId"), "vol-1");
  await settle(6);
  assert.strictEqual(st.rootsGate["vol-2"].length, 1);
  assert.strictEqual(st.rootsGate["vol-1"].length, 1);
  // Разрешаем более свежий запрос первым.
  st.rootsGate["vol-1"][0](reply({ items: st.roots["vol-1"] }));
  await pH1b;
  assert.strictEqual(run("G.volumeId"), "vol-1");
  assert.strictEqual(run("G.items[0].id"), "v1-img");
  // Теперь устаревший: navStale обрывает его до загрузки изображений.
  st.rootsGate["vol-2"][0](reply({ items: st.roots["vol-2"] }));
  await pH1a;
  assert.strictEqual(run("G.items[0].id"), "v1-img",
    "устаревшая цепочка навигации не перезаписала галерею");
  st.rootsGate = null;
  quietSaving();

  // ---------------------------------------------------------------
  // H2. Выбор корня из каталога.
  // ---------------------------------------------------------------
  run(`G.volumeId = "vol-2";`);
  run(`volumeRootsCache["vol-2"] = [
    { id: "q2", relative_path: "pics" }, { id: "q3", relative_path: "pics/x" },
  ];`);
  await run(`navSelectRoot("q2")`);
  assert.strictEqual(run("G.rootId"), "q2");
  assert.strictEqual(run("G.rootPath"), "pics");
  assert.strictEqual(run("G.prefix"), "pics");
  assert.strictEqual(run("G.page"), 1);
  quietSaving();

  // ---------------------------------------------------------------
  // H3. Переключатель режимов отображения (папки/изображения).
  // Единое представление: рабочая область — сетка #grid в обоих режимах,
  // отдельная область #folders скрыта; в режиме «Папки» сетка содержит
  // плитки папок и изображения текущей папки одновременно.
  // ---------------------------------------------------------------
  modeSegButtons[0].click();
  await settle(6);
  assert.strictEqual(run("G.viewMode"), "folders");
  assert.strictEqual($("#folders").classList.contains("hidden"), true,
    "отдельная область #folders скрыта в едином представлении");
  assert.strictEqual($("#grid").classList.contains("hidden"), false,
    "сетка #grid — рабочая область в обоих режимах");
  modeSegButtons[1].click();
  await settle(6);
  assert.strictEqual(run("G.viewMode"), "images");
  assert.strictEqual($("#folders").classList.contains("hidden"), true);
  assert.strictEqual($("#grid").classList.contains("hidden"), false);
  quietSaving();

  // ---------------------------------------------------------------
  // H4. Хлебные крошки: клик по сегменту меняет префикс и сбрасывает
  // страницу на первую.
  // ---------------------------------------------------------------
  const crumbEvent = {
    target: {
      closest: () => ({
        dataset: { prefix: "pics/x" },
        classList: { contains: () => false },
      }),
    },
  };
  $("#crumb").onclick(crumbEvent);
  await settle(6);
  assert.strictEqual(run("G.prefix"), "pics/x");
  assert.strictEqual(run("G.page"), 1);
  quietSaving();

  // ---------------------------------------------------------------
  // K1. Переключение библиотеки при сбое пред-сохранения состояния:
  // /switch не отправляется, controls разблокированы, ошибка в статусе.
  // ---------------------------------------------------------------
  st.galleryPutFails = true;
  const pK1 = run(`switchLibrary("lib-2")`);
  assert.strictEqual(run("gallerySwitching"), true);
  assert.strictEqual(run("libraryOperationInProgress"), true);
  assert.strictEqual($("#qGo").disabled, true);
  assert.strictEqual($("#ovConfirm").classList.contains("vis"), true);
  await $("#cfOk").onclick();
  await pK1;
  assert.strictEqual($("#qGo").disabled, false);
  assert.strictEqual(run("gallerySwitching"), false);
  assert.strictEqual(run("libraryOperationInProgress"), false);
  assert.ok($("#status-line").textContent.includes(
    "не удалось сохранить состояние галереи: boom"),
    "ошибка пред-сохранения доходит до статус-строки");
  assert.strictEqual(st.manager.lastSwitch, null);
  quietSaving();

  // ---------------------------------------------------------------
  // K2. Успешное переключение: PUT состояния до /switch, переход на адрес
  // worker, управление зафиксировано до перехода.
  // ---------------------------------------------------------------
  st.galleryPutFails = false;
  st.manager.postSwitch = { url: "http://127.0.0.1:8766/" };
  const markK2 = fetchLog.length;
  const pK2 = run(`switchLibrary("lib-2")`);
  await $("#cfOk").onclick();
  await pK2;
  assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8766/");
  assert.strictEqual(run("galleryTransitionDone"), true);
  const sliceK2 = fetchLog.slice(markK2);
  const iPutK2 = sliceK2.findIndex(f => f.url.startsWith("/api/gallery/state"));
  const iSwitchK2 = sliceK2.findIndex(
    f => f.url.startsWith(MANAGER) && f.url.endsWith("/switch"));
  assert.ok(iPutK2 >= 0 && iPutK2 < iSwitchK2,
    "состояние сохраняется в СТАРУЮ библиотеку до /switch");
  assert.deepStrictEqual(st.manager.lastSwitch, { library_id: "lib-2" });

  // ---------------------------------------------------------------
  // K3. Отмена подтверждения: клика по подложке оверлея (settleConfirm(null))
  // /switch не отправляется.
  // ---------------------------------------------------------------
  const markK3 = fetchLog.length;
  const pK3 = run(`switchLibrary("lib-3")`);
  const md = elFor("#ovConfirm").__listeners.find(l => l.type === "mousedown");
  assert.ok(md, "mousedown на оверлее подтверждён подписан");
  md.fn({ target: elFor("#ovConfirm"), preventDefault() {} });
  await pK3;
  assert.deepStrictEqual(st.manager.lastSwitch, { library_id: "lib-2" },
    "отмена не отправляет новый /switch");
  assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8766/");

  // ---------------------------------------------------------------
  // K4. Создание библиотеки: валидация пустых полей, затем порядок
  // PUT-состояния → POST /libraries → POST /switch.
  // ---------------------------------------------------------------
  run(`galleryTransitionDone = false; gallerySwitching = false;
       libraryOperationInProgress = false; setGalleryControlsBusy(false);`);
  $("#newLibName").value = "";
  $("#newLibDir").value = "";
  const markK4a = fetchLog.length;
  await run(`$("#createLib").onclick()`);
  assert.ok($("#library-error").textContent.includes("Укажите имя и каталог данных"),
    "валидация пустых полей");
  assert.strictEqual(fetchLog.slice(markK4a).length, 0);

  $("#newLibName").value = "Третья";
  $("#newLibDir").value = "E:\\lib3";
  st.manager.postLibraries = [{ id: "lib-3", name: "Третья", data_dir: "E:\\lib3" }];
  st.manager.postSwitch = { url: "http://127.0.0.1:8767/" };
  const markK4 = fetchLog.length;
  await run(`$("#createLib").onclick()`);
  assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8767/");
  const sliceK4 = fetchLog.slice(markK4);
  const iPutK4 = sliceK4.findIndex(f => f.url.startsWith("/api/gallery/state"));
  const iCreateK4 = sliceK4.findIndex(f =>
    f.url.startsWith(MANAGER) && f.opts.method === "POST" && !f.url.endsWith("/switch"));
  const iSwitchK4 = sliceK4.findIndex(
    f => f.url.startsWith(MANAGER) && f.url.endsWith("/switch"));
  assert.ok(iPutK4 >= 0 && iPutK4 < iCreateK4 && iCreateK4 < iSwitchK4,
    "порядок: сохранение → создание → переключение");
  assert.deepStrictEqual(JSON.parse(sliceK4[iCreateK4].opts.body),
    { name: "Третья", data_dir: "E:\\lib3" });
  assert.deepStrictEqual(st.manager.lastSwitch, { library_id: "lib-3" });
  assert.strictEqual($("#createLib").textContent, "Создать",
    "finally возвращает надпись кнопке");
  assert.strictEqual($("#createLib").disabled, false);
  quietSaving();

  // ---------------------------------------------------------------
  // K6. №59: автоподстановка домашнего каталога при вводе названия
  // новой библиотеки; ручное правка поля пути останавливает
  // автоподстановку; без homeDir поле не меняется.
  // ---------------------------------------------------------------
  const HOME59 = "C:\\Users\\test\\ImageVault.lib";
  st.manager.libraries.home_dir = HOME59;
  await run("refreshLibraryControl()");
  assert.strictEqual(run("managerState.homeDir"), HOME59,
    "homeDir получен из /libraries");
  $("#newLibDir").value = "";
  $("#newLibName").value = "Архив: 2026<test>";
  fireEl("#newLibName", "input");
  assert.strictEqual($("#newLibDir").value, HOME59 + "\\Архив_ 2026_test_",
    "автоподстановка: домашний каталог +-sanitize имени");
  // Ручное редактирование пути останавливает автоподстановку.
  $("#newLibDir").value = "E:\\custom";
  $("#newLibName").value = "Другая";
  fireEl("#newLibName", "input");
  assert.strictEqual($("#newLibDir").value, "E:\\custom",
    "ручной путь не перезаписывается");
  // Очистка поля возвращает автоподстановку.
  $("#newLibDir").value = "";
  fireEl("#newLibName", "input");
  assert.strictEqual($("#newLibDir").value, HOME59 + "\\Другая",
    "после очистки поля автоподстановка возобновилась");
  // Без homeDir (менеджер недоступен) поле остаётся пустым.
  run("managerState.homeDir = \"\";");
  $("#newLibDir").value = "";
  $("#newLibName").value = "Без дома";
  fireEl("#newLibName", "input");
  assert.strictEqual($("#newLibDir").value, "",
    "без homeDir поле не меняется");
  // Уборка, чтобы не влиять на последующие сценарии.
  $("#newLibName").value = "";
  $("#newLibDir").value = "";
  delete st.manager.libraries.home_dir;
  await run("refreshLibraryControl()");
  assert.strictEqual(run("managerState.homeDir"), "",
    "без home_dir в ответе менеджера homeDir пуст");

  // ---------------------------------------------------------------
  // K5. Кнопка «Менеджер библиотек» (#libsManage): при доступном
  // менеджере открывает его постоянный адрес в новой вкладке; при
  // недоступном — объясняет причину текстом, без перехода.
  // ---------------------------------------------------------------
  run("managerState.ok = true;");
  await run(`$("#libsManage").onclick()`);
  assert.ok(windowStub.openedUrls.some(u => u === MANAGER + "/"),
    "кнопка открывает адрес менеджера в новой вкладке");
  run("managerState.ok = false;");
  const markK5 = windowStub.openedUrls.length;
  $("#library-status").textContent = "";
  await run(`$("#libsManage").onclick()`);
  assert.strictEqual(windowStub.openedUrls.length, markK5,
    "при недоступном менеджере переходов нет");
  assert.ok($("#library-status").textContent.includes("недоступен"),
    "при недоступном менеджере показывается понятная причина");
  run("managerState.ok = true;");

  // После секции K переход библиотеки «подготовлен»: в тесте страница не
  // перезагружается, поэтому сбрасываем флаги перехода, иначе R не пройдёт.
  run("galleryTransitionDone = false; gallerySwitching = false;");

  // ---------------------------------------------------------------
  // R1. Восстановление состояния: носитель сохранённой библиотеки исчез —
  // выбирается первый доступный; условия поиска и сортировки применяются.
  // ---------------------------------------------------------------
  st.volumes = [{ id: "vol-1", label: "Фото (D:)", status: "online" }];
  st.roots["vol-1"] = [{ id: "r1", relative_path: "fotos" }];
  st.images = {
    items: Array.from({ length: 10 }, (_, i) => ({
      id: "img-" + i, filename: "img-" + i + ".jpg",
      relative_path: "fotos/" + i + ".jpg", mtime_ns: 1,
      volume_status: "online", scan_status: "ok",
    })),
    total: 150,
  };
  st.galleryState = {
    version: 1,
    volume_id: "vol-2",
    root_id: "r1",
    prefix: "fotos/2024",
    view_mode: "all",
    order: "mtime",
    direction: "desc",
    status: "ok",
    search_q: "закат",
    search_mode: "semantic",
    search_with_sample: false,
    anchor_image_id: null,
  };
  const markR1 = fetchLog.length;
  await run("restoreGalleryState()");
  assert.strictEqual(run("G.volumeId"), "vol-1");
  assert.strictEqual(run("G.rootId"), "r1");
  assert.strictEqual(run("G.prefix"), "fotos/2024");
  assert.strictEqual($("#fSort").value, "mtime");
  assert.strictEqual($("#fStatus").value, "ok");
  assert.strictEqual(run("G.direction"), "desc");
  assert.strictEqual(run("SEARCH.mode"), "semantic");
  assert.strictEqual(run("SEARCH.q"), "закат");
  assert.strictEqual($("#qInput").value, "закат");
  assert.strictEqual(run("G.page"), 1);
  assert.strictEqual(
    fetchLog.slice(markR1).filter(f => f.url.startsWith("/api/gallery/rank")).length, 0,
    "без якоря rank не запрашивается");
  const imgR1 = fetchLog.slice(markR1).find(f => f.url.startsWith("/api/images?"));
  assert.ok(imgR1.url.includes("order=mtime"), "сортировка применена в запросе");
  assert.ok(imgR1.url.includes("direction=desc"));
  assert.ok(imgR1.url.includes("status=ok"));
  assert.ok(imgR1.url.includes("prefix=fotos%2F2024"));
  quietSaving();

  // ---------------------------------------------------------------
  // R2. Восстановление с якорем: rank → страница, прокрутка к карточке
  // с учётом anchor_offset_px.
  // ---------------------------------------------------------------
  gridCards = [
    { dataset: { id: "img-0" }, getBoundingClientRect: () => ({ top: 100, bottom: 200 }) },
    { dataset: { id: "img-77" }, getBoundingClientRect: () => ({ top: 500, bottom: 600 }) },
  ];
  st.galleryState = {
    version: 1,
    volume_id: "vol-1",
    root_id: "r1",
    prefix: "",
    view_mode: "all",
    order: "name",
    direction: "asc",
    status: "",
    search_q: "",
    search_mode: "text",
    anchor_image_id: "img-77",
    anchor_offset_px: 40,
  };
  st.rank = { rank: 65 };
  elFor("#gwrap").scrollTop = 0;
  await run("restoreGalleryState()");
  await settle(4);
  assert.strictEqual(run("G.page"), 2);
  assert.strictEqual(run("galleryAnchor.imageId"), "img-77");
  assert.strictEqual(run("galleryAnchor.offsetPx"), 40);
  assert.strictEqual(elFor("#gwrap").scrollTop, 460,
    "прокрутка к якорю: scrollTop + top - wrapTop - offsetPx");
  assert.ok(fetchLog.some(f => f.url.includes("image_id=img-77")),
    "rank запрошен с image_id якоря");
  quietSaving();

  // ---------------------------------------------------------------
  // R3. Автосохранение при прокрутке: якорь обновляется, PUT содержит
  // актуальные условия и активную вкладку.
  // ---------------------------------------------------------------
  gridCards = [
    { dataset: { id: "top-card" }, getBoundingClientRect: () => ({ top: 100, bottom: 180 }) },
  ];
  elFor("#gwrap").scrollTop = 100;
  st.galleryPuts.length = 0;
  quietSaving();
  fireEl("#gwrap", "scroll");
  await sleep(650);
  const putR3 = st.galleryPuts[st.galleryPuts.length - 1];
  assert.ok(putR3, "PUT состояния галереи после прокрутки");
  assert.strictEqual(putR3.anchor_image_id, "top-card");
  assert.strictEqual(putR3.anchor_offset_px, 100);
  assert.strictEqual(putR3.version, 1);
  assert.strictEqual(putR3.active_tab, "gallery");
  assert.strictEqual(putR3.volume_id, "vol-1");
  assert.strictEqual(putR3.root_id, "r1");
  assert.strictEqual(putR3.view_mode, "all");
  assert.strictEqual(putR3.order, "name");
  assert.strictEqual(putR3.direction, "asc");
  assert.strictEqual(putR3.search_mode, "text");
  quietSaving();

  // ---------------------------------------------------------------
  // R4. pagehide: сохранение с keepalive, затем тишина после перехода.
  // ---------------------------------------------------------------
  quietSaving();
  st.galleryPuts.length = 0;
  fireWin("pagehide");
  await sleep(30);
  assert.ok(st.galleryPuts.length >= 1, "pagehide сохраняет состояние");
  const lastFetchR4 = fetchLog[fetchLog.length - 1];
  assert.strictEqual(lastFetchR4.url, "/api/gallery/state");
  assert.strictEqual(lastFetchR4.opts.keepalive, true);
  run("galleryTransitionDone = true");
  fireWin("pagehide");
  await sleep(30);
  assert.strictEqual(st.galleryPuts.length, 1,
    "во время перехода pagehide молчит");
  run("galleryTransitionDone = false");

  // ---------------------------------------------------------------
  // J. Очередь заданий: индикаторы, фильтр, пауз/возобновление, сворачивание.
  // ---------------------------------------------------------------
  st.jobs = {
    paused: false,
    items: [
      { id: "j1", kind: "scan_root", status: "running", progress: 0.5,
        created_at: "2026-01-01T00:00:00", payload_json: "{\"root_id\":\"r1\"}" },
      { id: "j2", kind: "thumbnail", status: "completed", progress: 1,
        created_at: "2026-01-01T00:00:00" },
      { id: "j3", kind: "thumbnail", status: "failed", progress: 0,
        error: "битый файл", created_at: "2026-01-01T00:00:00" },
    ],
  };
  await run("loadJobs()");
  assert.strictEqual($("#queueState").textContent, "Очередь работает");
  assert.strictEqual($("#qToggle").textContent, "Приостановить очередь");
  assert.strictEqual($("#actCount").textContent, "активных: 1");
  assert.ok($("#taskList").innerHTML.includes("Сканирование папки"));
  assert.ok($("#taskList").innerHTML.includes("битый файл"));

  $("#jobsFilter").value = "failed";
  await run(`$("#jobsFilter").onchange()`);
  assert.ok($("#taskList").innerHTML.includes("битый файл"));
  assert.ok(!$("#taskList").innerHTML.includes("Сканирование"));
  $("#jobsFilter").value = "";
  await run(`$("#jobsFilter").onchange()`);

  await run(`$("#qToggle").onclick()`);
  assert.strictEqual(st.jobs.paused, true);
  assert.strictEqual($("#queueState").textContent, "Очередь приостановлена");
  assert.strictEqual($("#qToggle").textContent, "Возобновить очередь");
  await run(`$("#qToggle").onclick()`);
  assert.strictEqual(st.jobs.paused, false);
  assert.strictEqual($("#queueState").textContent, "Очередь работает");
  assert.strictEqual($("#status-line").textContent, "Очередь возобновлена");

  $("#actHead").onclick();
  assert.strictEqual($("#act").classList.contains("exp"), true);
  $("#actHead").onclick();
  assert.strictEqual($("#act").classList.contains("exp"), false);

  // ---------------------------------------------------------------
  // P. Палитра команд: Ctrl+K, фильтр по вводу, Enter, Escape.
  // ---------------------------------------------------------------
  fireDoc("keydown", { key: "k", ctrlKey: true, preventDefault() {} });
  assert.strictEqual($("#cmd").classList.contains("vis"), true);
  assert.ok($("#cmdList").innerHTML.includes("О программе"));
  assert.ok($("#cmdList").innerHTML.includes("Переключить библиотеку"));
  assert.ok(!$("#cmdList").innerHTML.includes("Убрать образец"),
    "без образца команда не предлагается");
  $("#cmdInput").value = "очередь";
  fireEl("#cmdInput", "input");
  assert.ok($("#cmdList").innerHTML.includes("Открыть очередь заданий"));
  assert.ok(!$("#cmdList").innerHTML.includes("О программе"));
  fireEl("#cmdInput", "keydown", { key: "Enter", preventDefault() {} });
  assert.strictEqual($("#cmd").classList.contains("vis"), false);
  assert.strictEqual($("#act").classList.contains("exp"), true);
  $("#btnCmd").onclick();
  assert.strictEqual($("#cmd").classList.contains("vis"), true);
  assert.strictEqual(run("SEARCH.sample"), null);
  fireDoc("keydown", { key: "Escape", preventDefault() {} });
  assert.strictEqual($("#cmd").classList.contains("vis"), false);
  run(`$("#act").classList.remove("exp")`);

  // ---------------------------------------------------------------
  // W. Мастер подключения папки: шаг носителя и валидация.
  // ---------------------------------------------------------------
  await run("openWizard()");
  assert.strictEqual($("#ovWizard").classList.contains("vis"), true);
  assert.strictEqual(run("wizState.step"), 0);
  assert.strictEqual($("#wizError").textContent, "");
  await run(`$("#wizNext").onclick()`);
  assert.ok($("#wizError").textContent.includes("Выберите носитель или укажите путь"),
    "валидация шага носителя");
  assert.strictEqual(run("wizState.step"), 0);
  assert.strictEqual($("#wizNext").textContent, "Далее");
  assert.strictEqual($("#wizNext").disabled, false);
  run(`closeOv("ovWizard")`);
  assert.strictEqual($("#ovWizard").classList.contains("vis"), false);

  // ---------------------------------------------------------------
  // W2. Навигатор: «Добавить диск…», «Открыть» и шаг «Зарегистрируйте
  // носитель». До исправления эти элементы были мёртвыми; все три должны
  // открывать существующий мастер подключения.
  // ---------------------------------------------------------------
  await run(`$("#navAddDisk").onclick()`);
  assert.strictEqual($("#ovWizard").classList.contains("vis"), true,
    "«Добавить диск…» открывает мастер");
  run(`closeOv("ovWizard")`);
  await run(`$("#navWizard").onclick()`);
  assert.strictEqual($("#ovWizard").classList.contains("vis"), true,
    "«Открыть» открывает мастер");
  run(`closeOv("ovWizard")`);

  // Новая библиотека (носителей нет): шаг 1 шагов помечен кликабельным
  // и открывает мастер.
  const navStepLines = [makeEl("navstepline")];
  $("#navSteps").__qsa = sel => (sel === ".stepline[data-wiz]" ? navStepLines : []);
  st.volumes = [];
  await run("loadVolumes()");
  assert.ok($("#navSteps").innerHTML.includes("data-wiz"),
    "шаг «Зарегистрируйте носитель» помечен как кликабельный");
  assert.strictEqual(typeof navStepLines[0].onclick, "function",
    "на шаг «Зарегистрируйте носитель» повешен обработчик");
  navStepLines[0].onclick();
  assert.strictEqual($("#ovWizard").classList.contains("vis"), true,
    "шаг «Зарегистрируйте носитель» открывает мастер");
  run(`closeOv("ovWizard")`);

  // ---------------------------------------------------------------
  // S1..S9. Образец: три независимых состояния (наличие, активность,
  // просмотр), клик по чипу, глобальный образец без локального id,
  // сохранение активности в состоянии библиотеки.
  // ---------------------------------------------------------------
  // S1. Нет образца — чип скрыт, ложного активного состояния нет.
  run(`SEARCH.sample = null; SEARCH.withSample = false; SEARCH.mode = "text";
       updateSearchUi();`);
  assert.strictEqual($("#smpChip").classList.contains("hidden"), true);
  assert.strictEqual($("#smpThumb").classList.contains("active"), false,
    "без образца нет ложного активного состояния");

  // S2. Локальный образец: клик по чипу в совместном поиске включает
  // активность и открывает образец в правой панели; галерея и поиск не
  // меняются.
  run(`SEARCH.sample = { image_id: "a1", name: "a1.jpg" };
       SEARCH.withSample = false; updateSearchUi();`);
  assert.strictEqual($("#smpChip").classList.contains("hidden"), false);
  assert.strictEqual($("#smpThumb").classList.contains("active"), false);
  const markS2 = fetchLog.length;
  $("#smpChip").click();
  assert.strictEqual(run("SEARCH.withSample"), true,
    "клик по чипу в совместном поиске включает активность");
  assert.strictEqual($("#smpThumb").classList.contains("active"), true,
    "активность показана контуром");
  assert.strictEqual($("#insp").classList.contains("hidden"), false,
    "образец открыт в правой панели");
  assert.strictEqual(run("inspItem && inspItem.id"), "a1");
  assert.strictEqual(run("G.selection.has('a1')"), false,
    "клик по чипу не меняет выбор карточек галереи");
  assert.strictEqual(
    fetchLog.slice(markS2).filter(f => f.url.startsWith("/api/images?")).length, 0,
    "переключение активности не запускает поиск автоматически");
  // Локальный preview без relative_path: кнопка «папки» отключена.
  assert.ok($("#insp").innerHTML.includes('id="iFolder" type="button" disabled'),
    "для образца без пути кнопка «Открыть папку» отключена");
  quietSaving();

  // S3. Повторные клики: активность переключается, образец не удаляется,
  // инспектор не закрывается и не пересоздаётся.
  const inspS3 = run("inspItem");
  $("#smpChip").click();
  assert.strictEqual(run("SEARCH.withSample"), false);
  assert.strictEqual($("#smpThumb").classList.contains("active"), false,
    "выключение активности снимает контур");
  assert.strictEqual(run("SEARCH.sample && SEARCH.sample.image_id"), "a1",
    "выключение активности не удаляет образец");
  $("#smpChip").click();
  assert.strictEqual(run("inspItem"), inspS3,
    "повторный клик не пересоздаёт открытый в панели образец");
  assert.strictEqual(run("SEARCH.withSample"), true);
  quietSaving();

  // S4. Режим «По образцу»: контур горит постоянно, клик не переключает
  // активность, только открывает образец справа.
  run(`SEARCH.mode = "sample"; updateSearchUi();`);
  assert.strictEqual($("#smpThumb").classList.contains("active"), true,
    "в режиме «По образцу» активность постоянна");
  const withBefore = run("SEARCH.withSample");
  $("#smpChip").click();
  assert.strictEqual(run("SEARCH.withSample"), withBefore,
    "клик по чипу в режиме «По образцу» не переключает активность");
  assert.strictEqual($("#smpThumb").classList.contains("active"), true);
  run(`SEARCH.mode = "text"; updateSearchUi();`);
  quietSaving();

  // S5. «Убрать образец» — полное удаление: нет образца и активности.
  run("clearSample()");
  assert.strictEqual(run("SEARCH.sample"), null);
  assert.strictEqual(run("SEARCH.withSample"), false);
  assert.strictEqual($("#smpThumb").classList.contains("active"), false);
  assert.strictEqual($("#smpChip").classList.contains("hidden"), true);
  quietSaving();

  // S6. Глобальный образец без локального id: изображение загружается из
  // /api/sample/image (blob URL); клик открывает его в панели с отключёнными
  // действиями, требующими локальный каталог.
  st.sample = { sample: { name: "g.png", source_library: "Lib A",
                          created_at: "2026-01-01T00:00:00Z" } };
  st.sampleImage = { bytes: "fake-image-bytes", fail404: false };
  run(`SEARCH.sample = { image_id: null, name: "g.png", global: true, source: "Lib A" };
       SEARCH.withSample = false; renderSampleThumb(); updateSearchUi();`);
  await settle(6);
  assert.strictEqual($("#smpThumb").style.visibility, "",
    "глобальный образец получил изображение из хранилища");
  assert.ok(String($("#smpThumb").src).startsWith("blob:"),
    "изображение глобального образца отдаётся blob URL");
  assert.strictEqual($("#smpThumb").classList.contains("active"), false);
  $("#smpChip").click();
  await settle(6);
  assert.strictEqual(run("SEARCH.withSample"), true,
    "клик по чипу с глобальным образцом включает активность");
  assert.strictEqual(run("inspItem && inspItem.globalSample"), true);
  assert.strictEqual(run("inspItem && inspItem.id"), null);
  const htmlS6 = $("#insp").innerHTML;
  assert.ok(htmlS6.includes("глобальный образец"),
    "панель помечает глобальный образец");
  assert.ok(htmlS6.includes('id="iOpen" type="button" disabled'),
    "действия без локального id отключены");
  assert.ok(htmlS6.includes('id="iFolder" type="button" disabled'));
  quietSaving();

  // S7. 404 от endpoint образца: запасной вид с источником, состояние не
  // очищается.
  st.sampleImage = { fail404: true };
  run(`globalSampleBlobUrl = null; globalSampleBlobKey = "";
       renderSampleThumb();`);
  await settle(6);
  assert.ok(run("SEARCH.sample") && run("SEARCH.sample.image_id") === null,
    "404 не очищает состояние образца");
  assert.strictEqual($("#smpThumb").style.visibility, "hidden",
    "при 404 показан запасной вид");
  assert.ok($("#smpSrc").textContent.includes("Глобальный образец"));
  quietSaving();

  // S8. Клик по обычной карточке галереи не переключает активность образца.
  run(`SEARCH.sample = { image_id: "a1", name: "a1.jpg" };
       SEARCH.withSample = true; updateSearchUi();`);
  st.images = { items: [{ id: "g1", filename: "g1.jpg", relative_path: "fotos/g1.jpg",
                          mtime_ns: 1, volume_status: "online", scan_status: "ok" }],
                total: 1 };
  await run("loadImages()");
  const cardS8 = $("#grid").children[$("#grid").children.length - 1];
  assert.ok(cardS8 && typeof cardS8.onclick === "function",
    "карточка галереи отрисована с обработчиком");
  cardS8.click();
  // Одинарный клик открывает инспектор с задержкой (ожидание двойного клика).
  await sleep(run("CARD_CLICK_DELAY_MS") + 80);
  await settle(4);
  assert.strictEqual(run("SEARCH.withSample"), true,
    "клик по карточке не переключает активность образца");
  assert.strictEqual(run("inspItem && inspItem.id"), "g1");
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "одинарный клик по карточке не открывает просмотрщик");
  quietSaving();

  // S9. Состояние библиотеки: активность и образец восстанавливаются из
  // своего сохранённого состояния (search_with_sample), не глобально.
  // Глобальный образец в хранилище отсутствует, иначе loadGlobalSample()
  // честно перезаписывает сохранённый локальный образец глобальным.
  st.sample = { sample: null };
  st.images = { items: [{ id: "a1", filename: "a1.jpg", relative_path: "fotos/a1.jpg",
                          mtime_ns: 1, volume_status: "online", scan_status: "ok" }],
                total: 1 };
  st.galleryState = {
    version: 1, volume_id: "vol-1", root_id: "r1", prefix: "", view_mode: "all",
    order: "name", direction: "asc", status: "", search_q: "", search_mode: "text",
    search_with_sample: true, sample: { image_id: "a1", name: "a1.jpg" },
    anchor_image_id: null,
  };
  await run("restoreGalleryState()");
  await settle(6);
  assert.strictEqual(run("SEARCH.withSample"), true,
    "активность образца восстановлена из состояния библиотеки");
  assert.strictEqual($("#smpThumb").classList.contains("active"), true,
    "контур активности восстановлен");
  assert.strictEqual(run("SEARCH.sample && SEARCH.sample.image_id"), "a1");
  quietSaving();

  // S10. Повторное открытие после сворачивания панели: образец открыт в
  // инспекторе, панель свёрнута в рельс кнопкой переключения — клик по чипу
  // обязан снова показать панель (не ранний выход по совпадению ключа).
  // Новая семантика: .on у кнопки = панель СВЁРНУТА (.rail), не hidden.
  run(`SEARCH.sample = { image_id: "a1", name: "a1.jpg" };
       SEARCH.withSample = false; SEARCH.mode = "text"; updateSearchUi();
       $("#insp").classList.remove("rail");
       $("#inspToggle").classList.remove("on");`);
  $("#smpChip").click();
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "образец открыт в панели (не рельс)");
  assert.strictEqual(run("inspItem && inspItem.samplePreviewKey"), "local:a1",
    "инспектор помечен ключом образца");
  const inspS10 = run("inspItem");
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "кнопка переключения сворачивает панель в рельс");
  assert.strictEqual($("#inspToggle").classList.contains("on"), true,
    ".on = панель свёрнута");
  $("#smpChip").click();
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "клик по чипу снова показывает свёрнутую панель");
  assert.strictEqual($("#inspToggle").classList.contains("on"), false,
    "кнопка панели синхронизирована: .on снят при разворачивании");
  assert.strictEqual(run("inspItem"), inspS10,
    "повторный клик не пересоздаёт открытый образец");
  assert.strictEqual(run("SEARCH.withSample"), false,
    "активность в совместном поиске по-прежнему переключается кликом");
  quietSaving();

  // S11. Клики по карточкам галереи: одинарный — инспектор, двойной —
  // просмотрщик, Ctrl+клик — просмотрщик, чекбокс — только выделение.
  const DELAY = run("CARD_CLICK_DELAY_MS");
  st.images = {
    items: [
      { id: "g1", filename: "g1.jpg", relative_path: "fotos/g1.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
      { id: "g2", filename: "g2.jpg", relative_path: "fotos/g2.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
    ],
    total: 2,
  };
  await run("loadImages()");
  // Рендер галереи очищает #grid (innerHTML = ""), поэтому в детях только
  // свежие карточки — срез по накопленному gridBefore больше не нужен.
  const cards = $("#grid").children.slice();
  assert.strictEqual(cards.length, 2, "две карточки отрисованы");
  assert.strictEqual(typeof cards[0].onclick, "function", "карточки имеют onclick");
  assert.strictEqual(typeof cards[0].ondblclick, "function", "карточки имеют ondblclick");
  // Для syncSelectionMarks список карточек должен быть актуальным
  // (в R-сценариях gridCards — устаревшие плоские стабы).
  gridCards = cards;
  // Исходное состояние: панель закрыта, просмотрщик закрыт, выделения нет.
  run(`inspItem = null; renderInspector(); G.selection.clear();
       syncSelectionMarks(); updateSelBar();
       $("#viewer").classList.remove("vis");`);

  // 1–2. Одинарный клик: инспектор открывается (с задержкой), просмотрщик — нет.
  fire(cards[0], "click", { detail: 1 });
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "одинарный клик не открывает просмотрщик");
  await sleep(DELAY + 80); await settle(2);
  assert.strictEqual(run("inspItem && inspItem.id"), "g1",
    "одинарный клик открывает инспектор");
  assert.strictEqual($("#insp").classList.contains("hidden"), false,
    "панель инспектора видима");
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "просмотрщик по-прежнему закрыт");

  // 3. Двойной клик: просмотрщик открывается, отложенный инспектор — нет.
  run("inspItem = null; renderInspector();");
  fire(cards[1], "click", { detail: 1 });
  fire(cards[1], "click", { detail: 2 });
  assert.ok(fire(cards[1], "dblclick", { detail: 2 }), "ondblclick назначен");
  await sleep(DELAY + 80); await settle(2);
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "двойной клик открывает просмотрщик");
  assert.strictEqual(run("inspItem"), null,
    "двойной клик не оставляет пользователя в инспекторе");

  // 4. Ctrl+клик: просмотрщик открывается сразу, без ожидания двойного клика.
  $("#viewer").classList.remove("vis");
  fire(cards[0], "click", { ctrlKey: true, detail: 1 });
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "Ctrl+клик открывает просмотрщик");
  assert.strictEqual(run("inspItem"), null,
    "Ctrl+клик не открывает инспектор");
  // Ctrl+двойной клик: просмотрщик не ломается повторными событиями.
  fire(cards[0], "click", { ctrlKey: true, detail: 1 });
  fire(cards[0], "click", { ctrlKey: true, detail: 2 });
  fire(cards[0], "dblclick", { ctrlKey: true, detail: 2 });
  await sleep(DELAY + 80); await settle(2);
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "Ctrl+двойной клик оставляет просмотрщик открытым");
  assert.strictEqual(run("inspItem"), null,
    "Ctrl+двойной клик не открывает инспектор");

  // 5–6. Чекбокс: только выделение; клик и двойной клик по чекбоксу не
  // всплывают до карточки (ни инспектор, ни просмотрщик).
  $("#viewer").classList.remove("vis");
  const chk = cards[0].querySelector(".chk");
  assert.ok(fire(chk, "click"), "chk.onclick назначен");
  assert.strictEqual(run("G.selection.has('g1')"), true,
    "клик по чекбоксу выделяет карточку");
  assert.strictEqual(run("G.selection.has('g2')"), false,
    "выделена только карточка чекбокса");
  await sleep(DELAY + 80); await settle(2);
  assert.strictEqual(run("inspItem"), null,
    "клик по чекбоксу не открывает инспектор");
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "клик по чекбоксу не открывает просмотрщик");
  fireBubble([chk, cards[0]], "dblclick", { detail: 2 });
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "двойной клик по чекбоксу не открывает просмотрщик");
  assert.strictEqual(run("inspItem"), null,
    "двойной клик по чекбоксу не открывает инспектор");
  assert.strictEqual(run("G.selection.has('g1')"), true,
    "двойной клик по чекбоксу не снимает выделение");

  // 7. После закрытия просмотрщика повторные клики работают корректно.
  fire(cards[1], "dblclick", { detail: 2 });
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "двойной клик снова открывает просмотрщик");
  $("#vClose").click();
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "просмотрщик закрыт");
  fire(cards[1], "click", { detail: 1 });
  await sleep(DELAY + 80); await settle(2);
  assert.strictEqual(run("inspItem && inspItem.id"), "g2",
    "одинарный клик после закрытия просмотрщика открывает инспектор");
  fire(cards[0], "dblclick", { detail: 2 });
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "двойной клик после закрытия просмотрщика открывает просмотрщик");
  quietSaving();

  // S12. Гонка отложенного таймера: обновление галереи до истечения
  // задержки не должно открывать Inspector со старым изображением; клики
  // по карточкам новой галереи работают как обычно.
  run("inspItem = null; renderInspector();");
  st.images = {
    items: [
      { id: "h1", filename: "h1.jpg", relative_path: "fotos/h1.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
      { id: "h2", filename: "h2.jpg", relative_path: "fotos/h2.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
    ],
    total: 2,
  };
  await run("loadImages()");
  const cards12a = $("#grid").children.slice();
  assert.strictEqual(cards12a.length, 2, "карточки первой галереи отрисованы");
  // Одинарный клик по первой карточке: таймер ещё не истёк.
  fire(cards12a[0], "click", { detail: 1 });
  assert.strictEqual(run("inspItem"), null,
    "инспектор ещё не открыт до истечения задержки");
  // До истечения задержки — реальное обновление галереи другим набором.
  st.images = {
    items: [
      { id: "h3", filename: "h3.jpg", relative_path: "fotos/h3.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
    ],
    total: 1,
  };
  await run("loadImages()");
  const cards12b = $("#grid").children.slice();
  assert.strictEqual(cards12b.length, 1, "карточки новой галереи отрисованы");
  gridCards = cards12b;
  // Ждём задержку: старый таймер отменён, Inspector не открылся.
  await sleep(DELAY + 80); await settle(4);
  assert.strictEqual(run("inspItem"), null,
    "устаревший таймер не открывает инспектор со старым изображением");
  // Клик по карточке новой галереи: инспектор открывается с новым изображением.
  fire(cards12b[0], "click", { detail: 1 });
  await sleep(DELAY + 80); await settle(4);
  assert.strictEqual(run("inspItem && inspItem.id"), "h3",
    "клик по карточке новой галереи открывает инспектор");
  // Реестр таймеров не накапливает устаревшие записи: сработавший таймер
  // удалён из cardClickTimers.
  assert.strictEqual(run("cardClickTimers.length"), 0,
    "сработавший таймер удалён из реестра cardClickTimers");
  quietSaving();

  // S13. Реестр cardClickTimers: отменённые таймеры (двойной клик,
  // Ctrl+клик) удаляются из реестра; актуальный таймер остаётся.
  st.images = {
    items: [
      { id: "k1", filename: "k1.jpg", relative_path: "fotos/k1.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
      { id: "k2", filename: "k2.jpg", relative_path: "fotos/k2.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
    ],
    total: 2,
  };
  await run("loadImages()");
  const cards13 = $("#grid").children.slice();
  assert.strictEqual(cards13.length, 2, "карточки отрисованы");
  gridCards = cards13;
  // Двойной клик: отложенный таймер отменён и удалён из реестра.
  fire(cards13[0], "click", { detail: 1 });
  assert.strictEqual(run("cardClickTimers.length"), 1,
    "одинарный клик зарегистрировал таймер в реестре");
  fire(cards13[0], "dblclick", { detail: 2 });
  assert.strictEqual(run("cardClickTimers.length"), 0,
    "двойной клик удалил отменённый таймер из реестра");
  // Ctrl+клик: отложенный таймер тоже удалён из реестра.
  fire(cards13[1], "click", { detail: 1 });
  assert.strictEqual(run("cardClickTimers.length"), 1,
    "одинарный клик зарегистрировал таймер в реестре");
  fire(cards13[1], "click", { ctrlKey: true, detail: 1 });
  assert.strictEqual(run("cardClickTimers.length"), 0,
    "Ctrl+клик удалил отменённый таймер из реестра");
  // Актуальный таймер остаётся в реестре до срабатывания.
  fire(cards13[0], "click", { detail: 1 });
  assert.strictEqual(run("cardClickTimers.length"), 1,
    "активный таймер присутствует в реестре");
  await sleep(DELAY + 80); await settle(4);
  assert.strictEqual(run("cardClickTimers.length"), 0,
    "после срабатывания реестр пуст");
  assert.strictEqual(run("inspItem && inspItem.id"), "k1",
    "инспектор открыт актуальным изображением");
  quietSaving();

  // S14. Единое содержимое папки: режим «Папки» рисует плитки вложенных
  // папок и изображения текущей папки в одной сетке #grid; отдельная
  // область #folders не используется; дерево навигатора и галерея
  // остаются видимыми одновременно (ни одна не скрывает другую).
  run(`SEARCH.sample = null; SEARCH.withSample = false; SEARCH.mode = "text";
       updateSearchUi(); inspItem = null; renderInspector();`);
  st.folders = [
    { name: "podpal", path: "fotos/podpal", availability: "available" },
    { name: "arkhiv", path: "fotos/arkhiv", availability: "empty" },
  ];
  st.images = {
    items: [
      { id: "f1", filename: "f1.jpg", relative_path: "fotos/f1.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
    ],
    total: 1,
  };
  // Переключение в режим «Папки» через реальную кнопку сегмента.
  const btnFolders = modeSegButtons.find(b => b.dataset.m === "folders");
  assert.ok(btnFolders && typeof btnFolders.onclick === "function",
    "кнопка режима «Папки» имеет обработчик");
  await btnFolders.onclick();
  await settle(6);
  assert.strictEqual(run("G.viewMode"), "folders", "режим «Папки» включён");
  // Единое содержимое: обе плитки папок и изображение — в одной сетке.
  const grid14 = $("#grid").children.slice();
  const tiles14 = grid14.filter(c => c.className === "ftile");
  const cards14 = grid14.filter(c => String(c.className).indexOf("card") === 0);
  assert.strictEqual(tiles14.length, 2,
    "плитки вложенных папок нарисованы в сетке #grid");
  assert.strictEqual(cards14.length, 1,
    "изображения текущей папки нарисованы вместе с плитками");
  assert.strictEqual(tiles14[0].dataset.prefix, "fotos/podpal",
    "плитка несёт префикс вложенной папки");
  // Отдельная область #folders скрыта (единое представление).
  assert.strictEqual($("#folders").classList.contains("hidden"), true,
    "отдельная область #folders не используется");
  // Дерево навигатора и галерея видны одновременно: ни одна область не
  // скрывает другую при переключении режима.
  assert.strictEqual($("#nav").hidden, false, "навигатор виден");
  assert.strictEqual($("#grid").classList.contains("hidden"), false,
    "галерея видна в режиме «Папки»");
  gridCards = cards14;
  // Клик по плитке папки: переход в неё показывает её содержимое.
  st.folders = [];
  st.images = {
    items: [
      { id: "f2", filename: "f2.jpg", relative_path: "fotos/podpal/f2.jpg",
        mtime_ns: 1, volume_status: "online", scan_status: "ok" },
    ],
    total: 1,
  };
  // Событие с target, у которого closest находит саму плитку (как в DOM:
  // клик по содержимому плитки всплывает до обработчика сетки).
  tiles14[0].onclick = null; // на случай прямого обработчика плитки
  const tileEvent = { target: { closest: sel => (sel === ".ftile[data-prefix]" ? tiles14[0] : null) } };
  $("#grid").onclick(tileEvent);
  await settle(6);
  assert.strictEqual(run("G.prefix"), "fotos/podpal",
    "клик по плитке перешёл в папку");
  const gridAfter14 = $("#grid").children.slice()
    .filter(c => String(c.className).indexOf("card") === 0);
  assert.strictEqual(gridAfter14.length, 1,
    "содержимое выбранной папки показано в галерее");
  // Возврат в режим «Изображения» — сетка снова только с изображениями.
  const btnImages = modeSegButtons.find(b => b.dataset.m === "images");
  await btnImages.onclick();
  await settle(6);
  assert.strictEqual(run("G.viewMode"), "images", "режим «Изображения» включён");
  assert.strictEqual($("#grid").classList.contains("hidden"), false,
    "галерея видна в режиме «Изображения»");
  quietSaving();

  // S15. Sample Chip: обработчик открытия Inspector висит на всём чипе —
  // клик по имени/источнику (не только по миниатюре) открывает образец;
  // кнопка «✕» чип не открывает. Работает при пустой галерее и для
  // глобального образца без миниатюры.
  run(`inspItem = null; renderInspector();`);
  st.images = { items: [], total: 0 };
  await run("loadImages()");
  // После рендера в #grid только свежие дети: проверяем всех текущих,
  // срез по gridBefore15 мог бы скрыть внезапно появившуюся карточку.
  assert.strictEqual($("#grid").children
    .filter(c => String(c.className).indexOf("card") === 0).length, 0,
    "галерея пуста для проверки S15");
  // Клик по имени образца (метка внутри чипа, не изображение).
  run(`SEARCH.sample = { image_id: "z1", name: "z1.jpg" };
       SEARCH.withSample = false; SEARCH.mode = "text"; updateSearchUi();`);
  assert.strictEqual($("#smpChip").classList.contains("hidden"), false);
  // Клик по имени образца: событие всплывает до обработчика чипа; target —
  // метка внутри контейнера (closest находит только #smpClear, не его).
  const nameEvent = { target: { id: "smpName", closest: sel => (sel === "#smpClear" ? null : null) } };
  $("#smpChip").onclick(nameEvent);
  await settle(4);
  assert.strictEqual(run("inspItem && inspItem.id"), "z1",
    "клик по имени на чипе открывает образец в Inspector");
  assert.strictEqual($("#insp").classList.contains("hidden"), false,
    "Inspector открыт при пустой галерее");
  // Клик по строке источника тоже работает: событие всплывает до чипа.
  run("inspItem = null; renderInspector();");
  $("#smpChip").onclick({ target: { id: "smpSrc", closest: () => null } });
  await settle(4);
  assert.strictEqual(run("inspItem && inspItem.id"), "z1",
    "клик по источнику на чипе открывает образец в Inspector");
  // Глобальный образец без миниатюры: Inspector открывается (запасной вид).
  st.sampleImage = { fail404: true };
  run(`globalSampleBlobUrl = null; globalSampleBlobKey = "";
       SEARCH.sample = { image_id: null, name: "gz.png", global: true, source: "Lib A" };
       renderSampleThumb(); updateSearchUi();`);
  await settle(6);
  assert.strictEqual($("#smpThumb").style.visibility, "hidden",
    "миниатюра глобального образца скрыта (запасной вид)");
  run("inspItem = null; renderInspector();");
  $("#smpChip").onclick({ target: { id: "smpName", closest: () => null } });
  await settle(6);
  assert.strictEqual(run("inspItem && inspItem.globalSample"), true,
    "клик по чипу без миниатюры открывает глобальный образец в Inspector");
  // Кнопка «✕» на чипе не открывает Inspector (убирает образец).
  run("inspItem = null; renderInspector();");
  fire($("#smpClear"), "click", {});
  await settle(4);
  assert.strictEqual(run("SEARCH.sample"), null,
    "«✕» убирает образец");
  assert.strictEqual(run("inspItem"), null,
    "клик по «✕» не открывает Inspector");
  quietSaving();

  // S16. Выдача поиска: клики по карточкам результатов работают так же, как
  // в галерее — одинарный клик открывает Inspector с выбранным похожим
  // изображением (с задержкой), двойной — просмотрщик РОВНО ОДИН раз,
  // Ctrl+клик — просмотрщик сразу. Новый renderSearchResults отменяет
  // накопленные таймеры (единый реестр cardClickTimers).
  const DELAY16 = run("CARD_CLICK_DELAY_MS");
  run(`inspItem = null; renderInspector();
       $("#viewer").classList.remove("vis");`);
  st.semantic = { items: [
    { image_id: "s1", filename: "s1.jpg", relative_path: "fotos/s1.jpg", score: 0.9 },
    { image_id: "s2", filename: "s2.jpg", relative_path: "fotos/s2.jpg", score: 0.8 },
  ] };
  // D1 оставил стейт gates включённым: каждый semantic-запрос висел бы в
  // нерезолвнутом промисе. Выключаем gates для честной выдачи S16.
  st.semanticGates = null;
  searchModeButtons[1].click(); // режим «По смыслу»
  $("#qInput").value = "похожие";
  await run("runSearch()");
  await settle(4);
  assert.strictEqual(run("SEARCH.snapshot.items.length"), 2,
    "выдача поиска содержит два результата");
  // Стаб innerHTML теперь очищает детей как в браузере: после рендера в #grid
  // остаются ровно новые карточки.
  const cells16 = $("#grid").children.filter(c => String(c.className).indexOf("card") === 0);
  assert.strictEqual(cells16.length, 2, "карточки выдачи отрисованы");
  gridCards = cells16;
  // Счётчик открытий просмотрщика: обёртка вокруг openViewer.
  run(`var OV16_COUNT = 0;
       var OV16_ORIG = openViewer;
       openViewer = function (it, i, items) { OV16_COUNT++; return OV16_ORIG(it, i, items); };`);

  // (а) Одинарный клик: Inspector открывается с задержкой и показывает
  // ВЫБРАННОЕ похожее изображение (galleryLike-объект ячейки), а не образец.
  fire(cells16[0], "click", { detail: 1 });
  assert.strictEqual(run("inspItem"), null,
    "инспектор ещё не открыт до истечения задержки");
  await sleep(DELAY16 + 80); await settle(2);
  assert.strictEqual(run("inspItem && inspItem.id"), "s1",
    "одинарный клик открывает Inspector с выбранным похожим изображением");
  assert.strictEqual($("#insp").classList.contains("hidden"), false,
    "панель инспектора видима");
  assert.strictEqual($("#viewer").classList.contains("vis"), false,
    "одинарный клик не открывает просмотрщик");
  assert.strictEqual(run("OV16_COUNT"), 0,
    "одинарный клик не открывал просмотрщик");

  // (б) Двойной клик: просмотрщик открывается РОВНО ОДИН раз; отложенный
  // инспектор не остаётся.
  run("inspItem = null; renderInspector(); OV16_COUNT = 0;");
  fire(cells16[1], "click", { detail: 1 });
  fire(cells16[1], "click", { detail: 2 });
  assert.ok(fire(cells16[1], "dblclick", { detail: 2 }), "ondblclick назначен");
  await sleep(DELAY16 + 80); await settle(2);
  assert.strictEqual(run("OV16_COUNT"), 1,
    "двойной клик открывает просмотрщик ровно один раз");
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "просмотрщик открыт после двойного клика");
  assert.strictEqual(run("inspItem"), null,
    "двойной клик не оставляет пользователя в инспекторе");

  // (в) Ctrl+клик: просмотрщик открывается сразу, без ожидания.
  run("OV16_COUNT = 0;");
  fire(cells16[0], "click", { ctrlKey: true, detail: 1 });
  assert.strictEqual(run("OV16_COUNT"), 1,
    "Ctrl+клик открывает просмотрщик сразу");
  assert.strictEqual($("#viewer").classList.contains("vis"), true,
    "просмотрщик виден после Ctrl+клика");
  assert.strictEqual(run("inspItem"), null,
    "Ctrl+клик не открывает инспектор");

  // (г) Новый renderSearchResults отменяет накопленные таймеры: клик по
  // карточке первой выдачи, затем повторный рендер — реестр пуст и старый
  // таймер не открывает Inspector.
  run("inspItem = null; renderInspector();");
  fire(cells16[0], "click", { detail: 1 });
  assert.strictEqual(run("cardClickTimers.length"), 1,
    "одинарный клик зарегистрировал таймер в реестре");
  await run("renderSearchResults()");
  assert.strictEqual(run("cardClickTimers.length"), 0,
    "новый renderSearchResults отменил накопленные таймеры");
  await sleep(DELAY16 + 80); await settle(2);
  assert.strictEqual(run("inspItem"), null,
    "отменённый таймер не открыл Inspector со старым изображением");
  run("openViewer = OV16_ORIG;");
  quietSaving();

  // ---------------------------------------------------------------
  // W3. Мастер: прямой выбор источников на шаге «Источники» и скан только
  // по явному клику на шаге «Подтверждение». Клик «Выбрать папки» СРАЗУ
  // вызывает POST /{vid}/roots/pick (без промежуточной кнопки «Далее»);
  // cancelled:true оставляет пользователя на шаге; «Добавить весь носитель»
  // вызывает POST /{vid}/roots {relative_path:""}; переход к подтверждению;
  // скан запускается только кликом «Сканировать».
  // ---------------------------------------------------------------
  st.volumes = [{ id: "vol-w3", label: "Тест (D:)", status: "online" }];
  await run("loadVolumes()");
  await run("openWizard()");
  assert.strictEqual(run("wizState.step"), 0);
  // Шаг носителя: выбираем подключённый носитель и идём дальше. Фильтруем
  // по data-vol, а не по позиции: порядок детей после рендера не гарантирован.
  const volItems = $("#wizBody").querySelectorAll(".pitem[data-vol]")
    .filter(p => p.dataset.vol === "vol-w3");
  assert.ok(volItems.length >= 1, "список носителей отрисован");
  volItems[0].onclick();
  await run(`$("#wizNext").onclick()`);
  assert.strictEqual(run("wizState.step"), 1, "переход на шаг «Источники»");
  // Шаг «Источники»: два прямых действия. Обработчики app.js вешает на
  // глобальные $("#wizPick")/$("#wizFull") (тот же elCache, что и в тесте).
  const pickBtn = $("#wizPick");
  const fullBtn = $("#wizFull");
  assert.ok(pickBtn && typeof pickBtn.onclick === "function",
    "кнопка «Выбрать папки» имеет обработчик");
  assert.ok(fullBtn && typeof fullBtn.onclick === "function",
    "кнопка «Добавить весь носитель» имеет обработчик");
  // (а) Клик «Выбрать папки» СРАЗУ вызывает pick: диалог отменён → остаёмся.
  st.pickResult = { cancelled: true };
  await pickBtn.onclick();
  assert.strictEqual(run("wizState.step"), 1,
    "отмена выбора папок оставляет на шаге «Источники»");
  // (б) Клик «Выбрать папки» с успехом → подтверждение.
  st.pickResult = { cancelled: false, added: [{ id: "root-w3a" }] };
  await pickBtn.onclick();
  assert.strictEqual(run("wizState.step"), 2,
    "успешный выбор папок переходит к подтверждению");
  // (в) Скан запускается только явным кликом «Сканировать».
  st.scanCalls = [];
  await run(`$("#wizNext").onclick()`);
  assert.ok(st.scanCalls.some(c => c.includes("/api/roots/root-w3a/scan")),
    "скан запущен для выбранного корня");
  // (г) «Добавить весь носитель»: прямой вызов roots {relative_path:""}.
  await run("openWizard()");
  const volItems2 = $("#wizBody").querySelectorAll(".pitem[data-vol]")
    .filter(p => p.dataset.vol === "vol-w3");
  volItems2[0].onclick();
  await run(`$("#wizNext").onclick()`);
  assert.strictEqual(run("wizState.step"), 1);
  st.rootAddResult = { id: "root-w3full" };
  await fullBtn.onclick();
  assert.strictEqual(run("wizState.step"), 2,
    "добавление всего носителя переходит к подтверждению");
  run(`closeOv("ovWizard")`);
  quietSaving();

  // ---------------------------------------------------------------
  // V. Отображение носителей: «METKA (H:)», родовой тип без метки,
  // тип отдельно; одинаковые метки не путают носители. Внутренняя
  // идентификация (id/guid/якорь) не меняется.
  // ---------------------------------------------------------------
  st.volumes = [
    { id: "vol-a", label: "BACKUP", media_type: "fixed", anchor: "H:\\", status: "online" },
    { id: "vol-b", label: null, media_type: "removable", anchor: "D:\\", status: "online" },
    { id: "vol-c", label: "BACKUP", media_type: "fixed", anchor: "E:\\", status: "online" },
    { id: "vol-d", label: null, media_type: "network", anchor: "\\\\nas\\photos", status: "online" },
  ];
  await run("loadVolumes()");
  // (а) Навигатор: метка + буква диска; тип — отдельной подписью.
  const navHtml = $("#navTree").innerHTML;
  assert.ok(navHtml.includes("BACKUP (H:)"), "навигатор показывает «METKA (H:)»");
  assert.ok(navHtml.includes("Локальный диск"), "тип «Локальный диск» показан отдельно");
  assert.ok(navHtml.includes("Съёмный диск (D:)"), "диск без метки — родовой тип с буквой");
  // (б) Одинаковые метки не путают носители: у обоих BACKUP разные буквы.
  assert.ok(navHtml.includes("BACKUP (E:)"), "второй носитель с той же меткой — своя буква");
  const navNames = [...navHtml.matchAll(/class="nm">([^<]+)</g)].map(m => m[1]);
  assert.ok(navNames.includes("BACKUP (H:)") && navNames.includes("BACKUP (E:)"),
    "оба носителя с меткой BACKUP различимы в списке");
  // (в) Сетевой носитель: UNC-путь не ломается, тип «Сетевой диск».
  assert.ok(navHtml.includes("\\\\nas\\photos") || navHtml.includes("nas/photos") ||
    navHtml.includes("Сетевой диск"), "сетевой носитель отображается по UNC-пути");
  assert.ok(navHtml.includes("Сетевой диск"), "тип «Сетевой диск» показан отдельно");
  // (г) Мастер, шаг «Носитель»: тот же формат в списке и при выборе.
  await run("openWizard()");
  const wizHtml = $("#wizBody").innerHTML;
  assert.ok(wizHtml.includes("BACKUP (H:)"), "мастер показывает «METKA (H:)»");
  assert.ok(wizHtml.includes("Локальный диск") && wizHtml.includes("Съёмный диск"),
    "мастер показывает тип носителя отдельно");
  // Берём пitem нужного носителя по data-vol, а не по позиции: порядок
  // детей после рендера не гарантирован.
  const pitems = $("#wizBody").querySelectorAll(".pitem[data-vol]");
  const pitemA = pitems.filter(p => p.dataset.vol === "vol-a")[0];
  assert.ok(pitemA, "мастер показывает носитель vol-a");
  pitemA.onclick();
  assert.strictEqual(run("wizState.volumeLabel"), "BACKUP (H:)",
    "выбранный носитель получает имя «BACKUP (H:)»");
  run(`closeOv("ovWizard")`);
  // (д) Внутренняя идентификация не тронута: id/якорь остаются как в API.
  const cached = run("volumeCache.current");
  const va = cached.find(v => v.id === "vol-a");
  assert.strictEqual(va.anchor, "H:\\", "якорь носителя не изменён отображением");
  assert.strictEqual(va.id, "vol-a", "id носителя не изменён");
  quietSaving();

  // ---------------------------------------------------------------
  // P. Унификация панелей: одна кнопка на панель в шапке (.phead),
  // свёрнутое состояние = рельс 44px (.rail), .on = панель СВЁРНУТА.
  // На узкой ширине (640–899) клик ◧ открывает оверлей (.open).
  // ---------------------------------------------------------------
  // Сброс в исходное: обе панели развёрнуты, кнопки не .on.
  run(`$("#nav").classList.remove("rail", "open");
       $("#insp").classList.remove("rail", "open");
       $("#navToggle").classList.remove("on");
       $("#inspToggle").classList.remove("on");`);
  // (а) Широкая ширина: клик ◧ сворачивает навигатор в рельс, повторный —
  // разворачивает. Семантика .on = свёрнута.
  assert.strictEqual(windowStub.innerWidth, 1200, "тестовая ширина широкая");
  $("#navToggle").click();
  assert.strictEqual($("#nav").classList.contains("rail"), true,
    "клик ◧ сворачивает навигатор в рельс");
  assert.strictEqual($("#navToggle").classList.contains("on"), true,
    ".on = навигатор свёрнут");
  $("#navToggle").click();
  assert.strictEqual($("#nav").classList.contains("rail"), false,
    "повторный клик ◧ разворачивает навигатор");
  assert.strictEqual($("#navToggle").classList.contains("on"), false,
    ".on снят при разворачивании");
  // (б) Клик ◨ сворачивает инспектор в рельс и обратно.
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "клик ◨ сворачивает инспектор в рельс");
  assert.strictEqual($("#inspToggle").classList.contains("on"), true,
    ".on = инспектор свёрнут");
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "повторный клик ◨ разворачивает инспектор");
  assert.strictEqual($("#inspToggle").classList.contains("on"), false);
  // (в) Узкая ширина (640–899): навигатор по умолчанию ВИДИМЫЙ рельс; клик ◧
  // снимает rail и открывает оверлей (.open); повторный клик снимает .open и
  // возвращает в рельс. Кнопка #navToggle достижима (не offscreen).
  resizeTo(800);
  run("userNavOpen = null; userInspOpen = null;");
  run("applyPanelState()");
  assert.strictEqual($("#nav").classList.contains("rail"), true,
    "при 640–899 навигатор по умолчанию в рельсе (кнопка видна)");
  $("#navToggle").click();
  assert.strictEqual($("#nav").classList.contains("open"), true,
    "клик ◧ из рельса открывает оверлей навигатора");
  assert.strictEqual($("#nav").classList.contains("rail"), false,
    "оверлей не рельс");
  $("#navToggle").click();
  assert.strictEqual($("#nav").classList.contains("open"), false,
    "повторный клик прячет оверлей");
  assert.strictEqual($("#nav").classList.contains("rail"), true,
    "возврат в рельс после закрытия оверлея");
  // (г) Узкая ширина <640: инспектор по умолчанию ВИДИМЫЙ рельс; клик ◨
  // открывает right-оверлей (.open); повторный — возвращает в рельс.
  resizeTo(466);
  run("userNavOpen = null; userInspOpen = null;");
  run("applyPanelState()");
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "при <640 инспектор по умолчанию в рельсе (кнопка видна)");
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("open"), true,
    "клик ◨ из рельса открывает оверлей инспектора");
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "оверлей инспектора не рельс");
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("open"), false,
    "повторный клик прячет оверлей инспектора");
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "возврат инспектора в рельс после закрытия оверлея");
  resizeTo(1200);
  // (д) Заголовок инспектора — «Инспектор» и кнопка ◨ в шапке.
  run("renderEmptyInspector()");
  const inspHtml = $("#insp").innerHTML;
  assert.ok(inspHtml.includes("Инспектор"), "заголовок инспектора — «Инспектор»");
  assert.ok(inspHtml.includes("inspToggle") && inspHtml.includes("◨"),
    "в пустом инспекторе есть кнопка ◨");
  assert.ok(inspHtml.includes("phead"), "шапка инспектора использует общую геометрию .phead");
  quietSaving();

  // ---------------------------------------------------------------
  // R. Задача №4: пересчёт breakpoint в обе стороны + сохранение
  // пользовательского состояния при resize и пересечениях.
  // ---------------------------------------------------------------
  resizeTo(1200);
  run("userNavOpen = null; userInspOpen = null;");
  run("applyPanelState()");
  assert.strictEqual($("#nav").classList.contains("rail"), false, "1200: навигатор колонкой");
  assert.strictEqual($("#insp").classList.contains("rail"), false, "1200: инспектор колонкой");
  // №58: в узкой полосе инспектор привязан к inspItem; детерминированный
  // элемент снимает зависимость утверждений R («820: инспектор колонкой»)
  // от состояния, оставшегося после прошлых сценариев.
  run(`setInspector({ id: "r-item", filename: "r.jpg", relative_path: "fotos/r.jpg",
        volume_status: "online", scan_status: "ok" })`);
  // 1280 → 820: навигатор в рельс, инспектор колонкой.
  resizeTo(820);
  assert.strictEqual($("#nav").classList.contains("rail"), true, "820: навигатор в рельсе");
  assert.strictEqual($("#insp").classList.contains("rail"), false, "820: инспектор колонкой");
  // 820 → 1280: возврат навигатора.
  resizeTo(1280);
  assert.strictEqual($("#nav").classList.contains("rail"), false, "1280: навигатор снова колонкой");
  // 1280 → 466: обе панели в рельсах.
  resizeTo(466);
  assert.strictEqual($("#nav").classList.contains("rail"), true, "466: навигатор в рельсе");
  assert.strictEqual($("#insp").classList.contains("rail"), true, "466: инспектор в рельсе");
  // 466 → 820: инспектор колонкой, навигатор рельс.
  resizeTo(820);
  assert.strictEqual($("#insp").classList.contains("rail"), false, "820: инспектор колонкой");
  // 466 → 820 → 1280: полное восстановление широкого режима.
  resizeTo(1280);
  assert.strictEqual($("#nav").classList.contains("rail"), false);
  assert.strictEqual($("#insp").classList.contains("rail"), false);
  // Ручное закрытие + resize внутри той же полосы: выбор не сбрасывается.
  $("#navToggle").click();
  assert.strictEqual($("#nav").classList.contains("rail"), true, "ручное закрытие навигатора");
  resizeTo(1100);
  assert.strictEqual($("#nav").classList.contains("rail"), true,
    "resize внутри полосы не сбрасывает ручной выбор");
  // Переход через breakpoint после ручного закрытия: выбор сохранён.
  resizeTo(820);
  assert.strictEqual($("#nav").classList.contains("rail"), true, "ручной выбор переживает breakpoint");
  // Ручное открытие на узкой + переход на широкую: колонка развёрнута.
  $("#navToggle").click();
  assert.strictEqual($("#nav").classList.contains("open"), true, "оверлей на узкой ширине");
  resizeTo(1280);
  assert.strictEqual($("#nav").classList.contains("open"), false, "на широкой оверлей снят");
  assert.strictEqual($("#nav").classList.contains("rail"), false, "ручное открытие переживает breakpoint");
  // Инспектор: ручное закрытие → 466 (остаётся рельс) → ручное открытие → 1280.
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("rail"), true, "ручное закрытие инспектора");
  resizeTo(466);
  assert.strictEqual($("#insp").classList.contains("rail"), true, "инспектор остаётся в рельсе");
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("open"), true, "оверлей инспектора на 466");
  resizeTo(1280);
  assert.strictEqual($("#insp").classList.contains("open"), false);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "ручное открытие инспектора переживает breakpoint");
  // .on синхронны с фактическим состоянием (обе развёрнуты).
  assert.strictEqual($("#navToggle").classList.contains("on"), false);
  assert.strictEqual($("#inspToggle").classList.contains("on"), false);

  // ---------------------------------------------------------------
  // N. Задача №58: авто-схлопывание инспектора в узкой полосе
  // (640–899): по умолчанию развёрнут ⇔ inspItem != null. Ручной выбор
  // приоритетнее правила; полосы ≥900 и <640 — без изменений.
  // ---------------------------------------------------------------
  resizeTo(1200);
  run("userNavOpen = null; userInspOpen = null;");
  run("setInspector(null);");
  run("applyPanelState()");
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "1200: пустой инспектор колонкой (полоса ≥900 без изменений)");
  // 1200 → 820 без элемента: инспектор схлопывается в рельс.
  resizeTo(820);
  assert.strictEqual($("#nav").classList.contains("rail"), true, "820: навигатор в рельсе");
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "820: пустой инспектор авто-схлопнут в рельс");
  assert.strictEqual($("#inspToggle").classList.contains("on"), true,
    ".on = инспектор свёрнут");
  // Пустое открытие в узкой полосе — no-op: повторный setInspector(null)
  // ничего не меняет.
  run("setInspector(null);");
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "пустое открытие в узкой полосе — no-op");
  // Открытие элемента разворачивает панель (ручного перекрытия нет).
  run(`setInspector({ id: "n1", filename: "n1.jpg", relative_path: "fotos/n1.jpg",
        volume_status: "online", scan_status: "ok" })`);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "820: элемент открыт — инспектор развёрнут");
  assert.strictEqual($("#inspToggle").classList.contains("on"), false,
    ".on снят при разворачивании");
  // Повторные resize: внутри полосы состояние стабильно, через breakpoint —
  // следует правилу, без дрейфа.
  resizeTo(700);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "700: внутри полосы состояние не меняется");
  resizeTo(1200);
  assert.strictEqual($("#insp").classList.contains("rail"), false, "1200: колонкой");
  resizeTo(820);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "820: снова развёрнут (элемент открыт)");
  // Закрытие элемента в узкой полосе схлопывает панель.
  run("setInspector(null);");
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "820: элемент закрыт — инспектор схлопнут");
  // Ручной выбор приоритетнее правила: ручное открытие пустой панели не
  // схлопывается ни открытием, ни закрытием элемента.
  $("#inspToggle").click();
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "ручное открытие пустого инспектора в узкой полосе");
  assert.strictEqual($("#inspToggle").classList.contains("on"), false);
  run(`setInspector({ id: "n2", filename: "n2.jpg", relative_path: "fotos/n2.jpg",
        volume_status: "online", scan_status: "ok" })`);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "ручной выбор не переопределён открытием элемента");
  run("setInspector(null);");
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "ручной выбор не переопределён закрытием элемента");
  // Ручной выбор переживает обратное расширение и повторное сужение.
  resizeTo(1200);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "ручное открытие переживает расширение");
  resizeTo(820);
  assert.strictEqual($("#insp").classList.contains("rail"), false,
    "ручное открытие переживает повторное сужение");
  // Полоса <640 без изменений: правило №58 не применяется.
  run("userNavOpen = null; userInspOpen = null;");
  run(`setInspector({ id: "n3", filename: "n3.jpg", relative_path: "fotos/n3.jpg",
        volume_status: "online", scan_status: "ok" })`);
  resizeTo(466);
  assert.strictEqual($("#insp").classList.contains("rail"), true,
    "466: правило №58 не применяется, инспектор в рельсе");
  quietSaving();

  // ---------------------------------------------------------------
  // E-sample. Поиск во время индексирования: «у образца нет embedding» —
  // состояние, а не фатальная ошибка. Галерея не затирается, действия
  // предлагаются в строке статуса; дедуп по активным заданиям.
  // ---------------------------------------------------------------
  run(`SEARCH.mode = "sample";
       SEARCH.sample = { image_id: "img-sample", name: "образец" };`);
  st.similarCatalog = {
    "img-sample": { __error: "embedding_not_ready",
                    __message: "This image has no current embedding. Run its embedding job, then retry." },
  };
  st.jobsList = [];
  st.embedEnqueues = [];

  // E1. образца нет в индексе: объяснение в статусе, кнопка очереди,
  // сетка галерея остаётся нетронутой.
  const gridBeforeE = $("#grid").innerHTML;
  await run("runSearch()");
  assert.strictEqual($("#searchBar").hidden, false, "E1: строка поиска видна");
  assert.ok($("#semantic-status").textContent.includes("ещё нет embedding"),
    "E1: понятное объяснение состояния");
  assert.ok($("#sampleEmbedAction").innerHTML.includes("Поставить образец в очередь"),
    "E1: предложена постановка образца в очередь");
  assert.strictEqual($("#grid").innerHTML, gridBeforeE,
    "E1: сетка не заменена полноэкранной ошибкой");
  const snapshotAfterE1 = run("SEARCH.snapshot");

  // E2. постановка в очередь: одно задание, состояния «в очереди» → «готово»,
  // затем явный «Повторить поиск» (без автоматического запуска).
  $("#seQueue").click();
  await settle(6);
  assert.strictEqual(st.embedEnqueues.length, 1, "E2: ровно одно задание создано");
  assert.deepStrictEqual(st.embedEnqueues[0], { image_ids: ["img-sample"] },
    "E2: задание содержит образец");
  assert.ok($("#semantic-status").textContent.includes("в очереди"),
    "E2: состояние «в очереди» показано");
  assert.ok($("#sampleEmbedAction").innerHTML.includes("В очереди"),
    "E2: кнопка очереди заменена состоянием (блокировка повторного нажатия)");
  // Дожидаемся завершения задания и перехода в состояние «готово».
  st.jobsList[0].status = "completed";
  for (let i = 0; i < 30 && !$("#semantic-status").textContent.includes("Embedding готов"); i++)
    await sleep(150);
  assert.ok($("#semantic-status").textContent.includes("Embedding готов. Теперь можно повторить поиск"),
    "E2: готовое сообщение показано");
  assert.ok($("#sampleEmbedAction").innerHTML.includes("Повторить поиск"),
    "E2: предложен явный повтор поиска");
  assert.strictEqual(run("SEARCH.snapshot"), snapshotAfterE1,
    "E2: поиск не запустился автоматически");
  // Явный повтор: образец теперь проиндексирован.
  st.similarCatalog["img-sample"] = {
    items: [{ image_id: "img-1", filename: "1.jpg", relative_path: "fotos/1.jpg" }],
  };
  $("#seRetry").click();
  await settle(8);
  assert.ok($("#semantic-status").textContent.includes("Результатов: 1"),
    "E2: повторный поиск выполнен вручную и дал результат");
  assert.strictEqual(run("SEARCH.snapshot.items.length"), 1);

  // E3. образец уже в очереди: повторный поиск показывает состояние задания,
  // а не кнопку постановки (защита от дублей на стороне UI).
  st.jobsList = [{ id: "job-active", kind: "embedding_images", status: "pending",
                   payload_json: JSON.stringify({ image_ids: ["img-sample"] }) }];
  st.similarCatalog["img-sample"] = { __error: "embedding_not_ready" };
  const pE3 = run("runSearch()");
  await settle(6);
  assert.ok($("#semantic-status").textContent.includes("в очереди"),
    "E3: показано состояние активного задания");
  assert.ok(!$("#sampleEmbedAction").innerHTML.includes("Поставить образец в очередь"),
    "E3: дубль-кнопка не предлагается");
  st.jobsList[0].status = "completed";
  await pE3;
  assert.ok($("#semantic-status").textContent.includes("Embedding готов"),
    "E3: завершение активного задания отображено");

  // E4. сервер эмбеддингов недоступен: понятное сообщение, без кнопки
  // постановки в очередь (она не решила бы проблему).
  st.jobsList = [];
  st.similarCatalog["img-sample"] = { __error: "unavailable", __status: 503,
                                      __message: "embedding server is down" };
  const gridBeforeE4 = $("#grid").innerHTML;
  await run("runSearch()");
  assert.ok($("#semantic-status").textContent.includes("Embedding-сервер недоступен"),
    "E4: сообщение о недоступном сервере");
  assert.strictEqual($("#sampleEmbedAction").hidden, true,
    "E4: кнопка очереди не показана при недоступном сервере");
  assert.strictEqual($("#grid").innerHTML, gridBeforeE4,
    "E4: сетка не заменена полноэкранной ошибкой");

  // E5. комбинированный поиск (текст + образец): основной результат
  // показывается, состояние образца — как частичное предупреждение.
  run(`SEARCH.mode = "text"; SEARCH.withSample = true;`);
  $("#qInput").value = "закат";
  st.images = { items: [], total: 0 };
  st.ocr = { items: [] };
  st.similarCatalog["img-sample"] = { __error: "embedding_not_ready" };
  await run("runSearch()");
  assert.ok($("#semantic-status").textContent.includes("Частичный результат"),
    "E5: частичный результат помечен");
  assert.ok(run("SEARCH.partialWarning").includes("не проиндексирован"),
    "E5: предупреждение объясняет состояние образца");
  assert.ok($("#sampleEmbedAction").innerHTML.includes("Поставить образец в очередь"),
    "E5: действие для образца доступно");
  // Восстановление состояния для последующих проверок.
  run(`SEARCH.sample = null; SEARCH.withSample = false; SEARCH.mode = "text";
       SEARCH.partialWarning = "";`);
  st.similarCatalog = {};
  st.jobsList = [];
  quietSaving();

  // ---------------------------------------------------------------
  // V1..V7. C3d: Video Inspector — режим «Видео», карточки с постерами,
  // отдельный видеопросмотрщик (плеер только при доступном оригинале,
  // controls без autoplay), остановка и сброс src при закрытии.
  // ---------------------------------------------------------------
  const videoItem = (over = {}) => Object.assign({
    id: "vid-1", filename: "clip.mp4", extension: ".mp4",
    relative_path: "fotos/clip.mp4", volume_status: "online",
    available: true, index_status: "indexed", ffprobe_status: "ok",
    poster_status: "ready", duration_s: 65, width: 1920, height: 1080,
    fps: 30, video_codec: "h264", audio_codec: "aac",
    bitrate: 5000000, mtime_ns: 1234567890,
  }, over);

  // Стабы видеоплеера: неизвестные свойства харнесс автосоздаёт как
  // элементы (не вызываемые), поэтому pause/load выставляем явно.
  const vvVideo = $("#vvVideo");
  let vvPaused = 0, vvLoaded = 0;
  vvVideo.pause = () => { vvPaused++; };
  vvVideo.load = () => { vvLoaded++; };

  // V1. Режим «Видео»: список загружается из /api/videos, карточки
  // рисуются, фильтры изображений скрыты.
  st.videos = {
    items: [videoItem(), videoItem({ id: "vid-2", filename: "clip2.mp4", duration_s: null })],
    total: 2,
  };
  modeSegButtons[2].click();
  await settle(8);
  assert.strictEqual(run("G.viewMode"), "videos", "V1: режим переключён");
  assert.ok(fetchLog.some(f => f.url.startsWith("/api/videos?")),
    "V1: список запрошен у /api/videos");
  assert.strictEqual($("#grid").children.length, 2, "V1: две карточки нарисованы");
  assert.strictEqual($("#fStatus").hidden, true, "V1: фильтр состояния скрыт");
  assert.strictEqual($("#fSort").hidden, true, "V1: сортировка скрыта");
  quietSaving();

  // V2. Клик по карточке с готовым постером — полноразмерный просмотр
  // постера (отдельный оверлей), а не видеопросмотрщик.
  $("#grid").children[0].click();
  await settle(4);
  assert.strictEqual($("#posterViewer").classList.contains("vis"), true,
    "V2: просмотр постера открыт");
  assert.strictEqual($("#videoViewer").classList.contains("vis"), false,
    "V2: видеопросмотрщик кликом по карточке не открыт");
  assert.ok(String($("#pvImg").src).includes("/api/videos/vid-1/poster"),
    "V2: постер загружается из API");
  assert.strictEqual($("#pvPlay").hidden, false,
    "V2: кнопка воспроизведения показана (оригинал доступен)");
  assert.ok($("#pvMeta").innerHTML.includes("clip.mp4"),
    "V2: метаданные в просмотре постера");

  // V2b. Кнопка «Воспроизвести видео» — явное действие: закрывает
  // просмотр постера и открывает видеопросмотрщик с плеером.
  $("#pvPlay").click();
  await settle(4);
  assert.strictEqual($("#posterViewer").classList.contains("vis"), false,
    "V2b: просмотр постера закрыт");
  assert.strictEqual($("#videoViewer").classList.contains("vis"), true,
    "V2b: видеопросмотрщик открыт");
  assert.strictEqual(vvVideo.hidden, false,
    "V2b: при доступном оригинале показан плеер");
  assert.ok(String(vvVideo.src).includes("/api/videos/vid-1/original"),
    "V2b: src указывает на оригинал");
  assert.ok(String(vvVideo.poster).includes("/api/videos/vid-1/poster"),
    "V2b: готовый постер выставлен poster'ом плеера");
  assert.strictEqual($("#vvNote").classList.contains("hidden"), true,
    "V2b: сообщение для доступного видео не показано");
  assert.ok($("#vvMeta").innerHTML.includes("clip.mp4"), "V2b: имя файла в метах");
  assert.ok($("#vvMeta").innerHTML.includes("1:05"), "V2b: длительность отформатирована");
  assert.ok(vvLoaded >= 1, "V2b: load() вызван для установки src");
  // Без autoplay: просмотрщик не запускает воспроизведение сам.
  assert.strictEqual(vvPaused, 0, "V2b: воспроизведение не запускалось автоматически");

  // V2c. Видео без постера: карточка открывает видеопросмотрщик напрямую.
  st.videos = {
    items: [videoItem({ id: "vid-np", filename: "np.mp4", poster_status: "pending" })],
    total: 1,
  };
  await run("loadVideos()");
  await settle(4);
  $("#grid").children[0].click();
  await settle(4);
  assert.strictEqual($("#posterViewer").classList.contains("vis"), false,
    "V2c: без постера просмотр постера не открыт");
  assert.strictEqual($("#videoViewer").classList.contains("vis"), true,
    "V2c: видеопросмотрщик открыт напрямую");
  run("closeVideoViewer()");

  // V2d. Постер-просмотр при недоступном оригинале: кнопки воспроизведения
  // нет — никаких неработающих контролов (требование #4).
  run(`openPosterViewer(${JSON.stringify(videoItem({ available: false }))})`);
  assert.strictEqual($("#pvPlay").hidden, true,
    "V2d: без доступного оригинала кнопки воспроизведения нет");
  assert.ok($("#pvMeta").innerHTML.includes("оригинал недоступен"),
    "V2d: состояние недоступности в метаданных");
  run("closePosterViewer()");
  assert.strictEqual($("#posterViewer").classList.contains("vis"), false,
    "V2d: просмотр постера закрыт");

  // V3. Закрытие: остановка, сброс src и очистка состояния (требование #4).
  run("closeVideoViewer()");
  assert.strictEqual($("#videoViewer").classList.contains("vis"), false,
    "V3: просмотрщик закрыт");
  assert.ok(vvPaused >= 1, "V3: воспроизведение остановлено");
  assert.ok((vvVideo.__removedAttrs || []).includes("src"),
    "V3: src сброшен — файл не удерживается браузером");
  assert.strictEqual(run("VV.item"), null, "V3: состояние просмотрщика очищено");

  // V4. Оригинал недоступен (том online, файл исчез): плеера нет —
  // только постер и метаданные, без неработающих контролов.
  run(`openVideoViewer(${JSON.stringify(videoItem({ available: false }))})`);
  await settle(2);
  assert.strictEqual(vvVideo.hidden, true, "V4: плеер со скрытым оригиналом не показан");
  assert.strictEqual($("#vvPoster").hidden, false, "V4: постер показан");
  assert.ok(String($("#vvPoster").src).includes("/api/videos/vid-1/poster"),
    "V4: постер загружается из API");
  assert.strictEqual($("#vvNote").classList.contains("hidden"), false,
    "V4: сообщение показано");
  assert.ok($("#vvNote").textContent.includes("Оригинал недоступен"),
    "V4: текст о недоступности оригинала");

  // V4b. Том оффлайн.
  run(`openVideoViewer(${JSON.stringify(videoItem({ available: false, volume_status: "offline" }))})`);
  assert.ok($("#vvNote").textContent.includes("Носитель недоступен"),
    "V4b: сообщение об оффлайн-носителе");

  // V4c. Недоступен и постер: placeholder-состояние, метаданы есть.
  run(`openVideoViewer(${JSON.stringify(videoItem({ available: false, poster_status: "pending" }))})`);
  assert.strictEqual($("#vvPoster").hidden, true, "V4c: постера нет — скрыт");
  assert.strictEqual(vvVideo.hidden, true, "V4c: плеер не показан");
  assert.strictEqual($("#vvNote").classList.contains("hidden"), false,
    "V4c: сообщение показано");
  assert.ok($("#vvMeta").innerHTML.includes("clip.mp4"),
    "V4c: метаданные показаны и без постера");

  // V4d. Оригинал доступен, постера нет: просмотр не блокируется
  // (требование #3) — плеер работает, poster-атрибут пуст.
  run(`openVideoViewer(${JSON.stringify(videoItem({ poster_status: "pending" }))})`);
  assert.strictEqual(vvVideo.hidden, false, "V4d: плеер показан без постера");
  assert.strictEqual(String(vvVideo.poster), "", "V4d: poster-атрибут пуст");

  // V5. Ошибка загрузки оригинала — тот же fallback, что и для
  // предсказуемой недоступности.
  run(`openVideoViewer(${JSON.stringify(videoItem())})`);
  assert.strictEqual(vvVideo.hidden, false, "V5: сначала показан плеер");
  if (typeof vvVideo.onerror === "function") vvVideo.onerror();
  assert.strictEqual(vvVideo.hidden, true, "V5: ошибка загрузки — fallback");
  assert.ok($("#vvNote").textContent.includes("Не удалось загрузить видео"),
    "V5: сообщение об ошибке загрузки");

  // V6. Esc закрывает видеопросмотрщик и останавливает воспроизведение.
  run(`openVideoViewer(${JSON.stringify(videoItem())})`);
  const pausedBeforeEsc = vvPaused;
  fireDoc("keydown", { key: "Escape", preventDefault() {} });
  assert.strictEqual($("#videoViewer").classList.contains("vis"), false,
    "V6: Esc закрыл просмотрщик");
  assert.ok(vvPaused > pausedBeforeEsc, "V6: воспроизведение остановлено при закрытии");

  // V6b. Esc закрывает и полноразмерный просмотр постера.
  run(`openPosterViewer(${JSON.stringify(videoItem())})`);
  fireDoc("keydown", { key: "Escape", preventDefault() {} });
  assert.strictEqual($("#posterViewer").classList.contains("vis"), false,
    "V6b: Esc закрыл просмотр постера");
  assert.strictEqual(run("PV.item"), null, "V6b: состояние просмотра постера очищено");

  // V7. Пустой список и ошибка загрузки — понятные состояния сетки.
  st.videos = { items: [], total: 0 };
  await run("loadVideos()");
  await settle(4);
  assert.ok($("#grid").innerHTML.includes("нет видео"), "V7: пустое состояние");
  st.videosFail = true;
  await run("loadVideos()");
  await settle(4);
  assert.ok($("#grid").innerHTML.includes("каталог недоступен"), "V7: состояние ошибки");
  st.videosFail = false;

  // Возврат в режим изображений: фильтры снова видны.
  modeSegButtons[1].click();
  await settle(8);
  assert.strictEqual(run("G.viewMode"), "images");
  assert.strictEqual($("#fStatus").hidden, false, "возврат: фильтр состояния видим");
  quietSaving();

  console.log("ALL WEB APP CHECKS PASSED");
  process.exit(0);
}

main().catch(err => {
  console.error((err && err.stack) || err);
  process.exit(1);
});

// Watchdog: если main зависнет (нерезолвнутый gate и т.п.), процесс раньше
// молча выходил с кодом 0. Теперь через 120 с — честная ошибка.
setTimeout(() => {
  console.error("HARNESS TIMEOUT: main не завершился за 120 с");
  process.exit(1);
}, 120000);

