"use strict";
// Headless regression checks for web/app.js (run: node tests/js/test_web_app.js).
//
// Covers the defects fixed on integration/search-stack:
//  A. viewer counter/arrows follow the list the viewer was opened on
//     (gallery pages vs search lists of different lengths), gallery
//     cross-page paging preserved, search lists never page;
//  B. «Открыть папку» resolves V.items[V.idx], falls back to the catalogue
//     meta for simplified search payloads, picks the most specific
//     registered root and reports a clear error when fields are missing;
//  D. concurrent semantic / OCR / by-image searches keep independent state:
//     stale responses never overwrite newer results and no button stays
//     locked.
//  H/I. gallery navigation races and selection reset: a stale navigation
//     chain (fast volume switching) never overwrites the newer chain's DOM
//     or G state (navSeq), and the gallery selection resets whenever the
//     browsing context changes (volume, root, folder, view mode).
//  K. library switching: a restore interrupted by user navigation unblocks
//     saving (the stale response changes nothing of the current state),
//     and switching/creating a library saves the current gallery into the
//     OLD library's database before /switch stops its worker; a failed
//     pre-save cancels the switch, and pagehide after a prepared
//     transition stays silent.

const vm = require("vm");
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const APP_PATH = path.join(__dirname, "..", "..", "web", "app.js");
const source = fs.readFileSync(APP_PATH, "utf8");

// ---------- DOM stubs ----------

function makeEl(name) {
  const target = {
    __name: name,
    id: "",
    value: "",
    checked: false,
    textContent: "",
    innerHTML: "",
    hidden: false,
    disabled: false,
    files: [],
    dataset: {},
    style: {},
    children: [],
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, force) {
        const on = force === undefined ? !this._set.has(c) : !!force;
        if (on) this._set.add(c); else this._set.delete(c);
        return on;
      },
      contains(c) { return this._set.has(c); },
    },
    onclick: null, onsubmit: null, onchange: null, onkeydown: null,
    onload: null, onerror: null,
    addEventListener() {},
    appendChild(child) { this.children.push(child); return child; },
    removeChild(child) { return child; },
    remove() {},
    click() {},
    // Прямоугольник по умолчанию: видимая карточка (bottom > 0) — хук
    // автосохранения по отрисовке должен находить якорь, а не падать.
    // Индивидуальные тесты подменяют его точечно.
    getBoundingClientRect() {
      return { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 };
    },
    setAttribute() {}, removeAttribute() {}, focus() {}, scrollIntoView() {},
    querySelector(sel) { return elFor(name + " " + sel); },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
  return new Proxy(target, {
    get(t, p) {
      if (p in t) return t[p];
      if (typeof p === "symbol") return undefined;
      t[p] = makeEl(name + "." + String(p));
      return t[p];
    },
    set(t, p, v) { t[p] = v; return true; },
  });
}

const elements = new Map();
function elFor(sel) {
  if (!elements.has(sel)) elements.set(sel, makeEl(sel));
  return elements.get(sel);
}
const $ = elFor;

// Кнопки вкладок и секции существуют как стабы: приложение навешивает
// обработчики на кнопки при загрузке, а тесты вкладок кликают по ним.
const navTabButtons = ["volumes", "gallery", "jobs"].map(name => {
  const b = makeEl("nav-button-" + name);
  b.dataset.tab = name;
  return b;
});
const tabSections = ["volumes", "gallery", "jobs"].map(name => {
  const s = makeEl("section-" + name);
  s.id = "tab-" + name;
  return s;
});

const documentStub = {
  querySelector: sel => elFor(sel),
  querySelectorAll: sel =>
    sel === "nav button[data-tab]" ? navTabButtons
      : sel === "section" ? tabSections
        : [],
  createElement: tag => makeEl("created:" + tag),
  addEventListener() {},
  body: makeEl("body"),
};

const defaultResponses = url =>
  String(url).startsWith("/api/auth/status")
    ? { auth_required: false, authenticated: true }
    : { items: [], total: 0 };

const windowListeners = {};
const windowStub = {
  scrollY: 0,
  scrollTo(x, y) { windowStub.scrollY = y; windowStub._scrolledTo = [x, y]; },
  addEventListener(ev, fn) { (windowListeners[ev] = windowListeners[ev] || []).push(fn); },
  location: { href: "" },
};

const context = vm.createContext({
  document: documentStub,
  window: windowStub,
  fetch: async url => ({
    ok: true, status: 200, statusText: "OK",
    json: async () => defaultResponses(url),
  }),
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: id => clearTimeout(id),
  alert: () => {},
  console,
  URLSearchParams,
  Intl,
  Blob: class Blob {},
  // Настоящий конструктор URL (workerUrl делает `new URL(...)`), плюс
  // стабовые статические методы для object-URL.
  URL: Object.assign(URL, {
    createObjectURL: () => "blob:stub",
    revokeObjectURL() {},
  }),
});

vm.runInContext(source, context, { filename: "web/app.js" });

const run = code => vm.runInContext(code, context);
const tick = () => new Promise(resolve => setImmediate(resolve));
process.on("unhandledRejection", err =>
  console.error("UNHANDLED REJECTION:", (err && err.stack) || err));

// ---------- checks ----------

async function main() {
  // Let the bootstrap (auth status + loadVolumes) settle.
  await tick(); await tick(); await tick();

  const V = run("V");
  const G = run("G");
  const realLoadImages = context.loadImages;

  // ---------- A0. metadata normalization and viewer request races ----------
  const normalized = context.normalizeViewerMetadata({
    filename: "new.png", width: 640, height: 480, format: "PNG",
    file_size: 2048, exif_json: '{"camera":"test"}', volume_id: "v-new",
    relative_path: "new/new.png",
  }, { filename: "fallback.png" });
  assert.strictEqual(normalized.filename, "new.png");
  assert.strictEqual(normalized.exif.camera, "test");
  const malformed = context.normalizeViewerMetadata({ exif_json: "{bad json" }, {});
  assert.deepStrictEqual(JSON.parse(JSON.stringify(malformed.exif)), {});

  const raceItems = [
    { id: "old", filename: "old.png", scan_status: "ok", volume_status: "online" },
    { id: "new", filename: "new.png", scan_status: "ok", volume_status: "online" },
  ];
  V.items = raceItems;
  let resolveOld, resolveNew;
  context.api = url => new Promise(resolve => {
    if (String(url).includes("/old")) resolveOld = resolve;
    else resolveNew = resolve;
  });
  const oldOpen = context.openViewer(raceItems[0], 0, raceItems);
  const newOpen = context.openViewer(raceItems[1], 1, raceItems);
  resolveNew({ id: "new", filename: "new.png", width: 800, height: 600, exif_json: "{}" });
  await newOpen;
  assert.match($("#viewer-meta").innerHTML, /new\.png/);
  resolveOld({ id: "old", filename: "old.png", width: 10, height: 10, exif_json: "{}" });
  await oldOpen;
  assert.match($("#viewer-meta").innerHTML, /new\.png/,
    "late metadata from the previous item must not overwrite current metadata");
  assert.doesNotMatch($("#viewer-meta").innerHTML, /old\.png/);
  console.log("ok - viewer normalizes metadata and discards stale responses");

  // ---------- A. viewer navigation follows the opened list ----------

  const galleryItems = Array.from({ length: 10 }, (_, i) => ({
    id: "g" + i, filename: "g" + i + ".png",
    relative_path: "gallery/g" + i + ".png", volume_id: "v1",
    scan_status: "ok", volume_status: "online",
  }));
  G.items = galleryItems; G.total = 100; G.pageSize = 10; G.page = 3;
  V.items = galleryItems; V.gallery = true;

  V.idx = 4;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "25 / 100",
    "gallery counter uses the absolute position across pages");
  assert.strictEqual($("#viewer-prev").disabled, false);
  assert.strictEqual($("#viewer-next").disabled, false);

  V.idx = 0;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "21 / 100");
  assert.strictEqual($("#viewer-prev").disabled, false,
    "prev enabled mid-gallery");

  G.page = 1; V.idx = 0;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "1 / 100");
  assert.strictEqual($("#viewer-prev").disabled, true,
    "prev disabled at the first position of the gallery");

  G.page = 10; V.idx = 9;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "100 / 100");
  assert.strictEqual($("#viewer-next").disabled, true,
    "next disabled at the last position of the gallery");

  // Search list of 3: the counter must use the list length, not G.total.
  const search3 = [{ id: "s0" }, { id: "s1" }, { id: "s2" }];
  V.items = search3; V.gallery = false; V.idx = 0;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "1 / 3");
  assert.strictEqual($("#viewer-prev").disabled, true);
  assert.strictEqual($("#viewer-next").disabled, false);
  V.idx = 2;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "3 / 3");
  assert.strictEqual($("#viewer-next").disabled, true);

  // Single-item and empty search lists.
  V.items = [{ id: "s0" }]; V.idx = 0;
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "1 / 1");
  assert.strictEqual($("#viewer-prev").disabled, true);
  assert.strictEqual($("#viewer-next").disabled, true);

  V.items = [];
  context.updateViewerNav();
  assert.strictEqual($("#viewer-counter").textContent, "0 / 0");
  assert.strictEqual($("#viewer-prev").disabled, true);
  assert.strictEqual($("#viewer-next").disabled, true);
  console.log("ok - viewer counter and arrows follow the opened list");

  // ---------- B1. openViewer marks the list kind, backfills locations ----------

  context.api = async p => {
    if (String(p).startsWith("/api/images/")) {
      return { id: "s0", filename: "pic.png", volume_id: "v2", relative_path: "other/deep/pic.png" };
    }
    return { items: [], total: 0 };
  };

  V.items = galleryItems;
  await context.openViewer(galleryItems[2], 2, galleryItems);
  assert.strictEqual(V.gallery, true, "gallery list stays marked as gallery");
  assert.strictEqual(V.idx, 2);

  const searchItem = { id: "s0", filename: "pic.png", scan_status: "ok", volume_status: "online" };
  V.items = [searchItem];
  await context.openViewer(searchItem, 0, V.items);
  assert.strictEqual(V.gallery, false, "search list is marked as search");
  assert.strictEqual(V.items[0].volume_id, "v2", "volume_id recovered from meta");
  assert.strictEqual(V.items[0].relative_path, "other/deep/pic.png",
    "relative_path recovered from meta");
  console.log("ok - openViewer marks list kind and backfills location fields");

  // ---------- C. gallery paging preserved, search lists never page ----------

  G.items = galleryItems; G.total = 25; G.pageSize = 10; G.page = 1;
  V.items = galleryItems; V.gallery = true; V.idx = 9;
  const page2Items = Array.from({ length: 10 }, (_, i) => ({ id: "p2-" + i, filename: "p2-" + i }));
  context.loadImages = async () => { G.items = page2Items; };
  await context.vStep(1);
  assert.strictEqual(G.page, 2, "gallery steps onto the next page");
  assert.strictEqual(V.idx, 0);
  assert.strictEqual(V.gallery, true);

  V.idx = 0;
  await context.vStep(-1);
  assert.strictEqual(G.page, 1, "gallery steps back onto the previous page");
  assert.strictEqual(V.idx, 9, "backwards paging lands on the last item");

  // Search lists stop at their own boundaries.
  V.items = search3; V.gallery = false; V.idx = 2; G.page = 1; G.total = 100;
  await context.vStep(1);
  assert.strictEqual(V.idx, 2, "search list does not page past its end");
  assert.strictEqual(G.page, 1);
  V.idx = 0;
  await context.vStep(-1);
  assert.strictEqual(V.idx, 0, "search list does not page before its start");
  assert.strictEqual(G.page, 1);
  context.loadImages = realLoadImages;
  console.log("ok - gallery pages across boundaries, search lists do not");

  // ---------- D. search model C: criteria vs snapshot ----------

  let pending = [];
  context.api = (p) => new Promise((resolve, reject) => {
    pending.push({ path: String(p), resolve, reject });
  });
  const SEARCH = run("SEARCH");
  const settleSearch = async () => { for (let i = 0; i < 6; i++) await tick(); };

  // D1. Text mode queries both the name endpoint and OCR in parallel and
  // merges results by image id, marking which source produced each hit.
  pending = [];
  context.setMode("text");
  $("#qInput").value = "cat";
  $("#semantic-limit").value = "10";
  const pText = context.runSearch();
  await settleSearch();
  assert.strictEqual(pending.length, 2, "text search queries name and OCR endpoints together");
  const nameReq = pending.find(x => x.path.startsWith("/api/images?"));
  const ocrReq = pending.find(x => x.path.startsWith("/api/ocr/search"));
  assert.ok(nameReq && ocrReq, "both text sources requested");
  assert.strictEqual($("#qGo").disabled, true);
  assert.strictEqual($("#search-export").disabled, true);

  ocrReq.resolve({
    items: [{ image_id: "a1", filename: "a1.png", relative_path: "a/a1.png",
              text_content: "cat food", source_verified: true }],
    total: 1,
  });
  nameReq.resolve({
    items: [{ id: "a1", filename: "a1.png", relative_path: "a/a1.png", scan_status: "ok", volume_status: "online" },
            { id: "o1", filename: "o1.png", relative_path: "o/o1.png", scan_status: "ok", volume_status: "online" }],
    total: 2,
  });
  await pText;
  assert.strictEqual(SEARCH.snapshot.items.length, 2,
    "same image found by name and OCR merges into one result");
  const mergedA1 = SEARCH.snapshot.items.find(x => x.id === "a1");
  assert.ok(mergedA1.hits.has("name") && mergedA1.hits.has("ocr"),
    "merged result keeps the hit sources of both endpoints");
  assert.match($("#semantic-status").textContent, /Результатов: 2/);
  assert.strictEqual($("#qGo").disabled, false, "finished search unlocks the button");
  assert.strictEqual($("#search-export").disabled, false);
  assert.strictEqual($("#staleTag").hidden, true,
    "fresh results are not marked stale");
  console.log("ok - text search merges name and OCR results and marks hit sources");

  // D2. Changing live conditions never searches by itself: results survive,
  // the stale marker appears; assigning a sample also does not search.
  context.assignSample({ id: "smp1", filename: "sample.png" });
  assert.strictEqual(SEARCH.sample.image_id, "smp1");
  await settleSearch();
  assert.strictEqual(pending.length, 2, "assigning a sample issues no request");
  run('SEARCH.q = "dog"');
  context.updateStaleTag();
  assert.strictEqual($("#staleTag").hidden, false,
    "stale marker appears once live conditions diverge from the snapshot");
  assert.strictEqual(pending.length, 2, "criteria change does not trigger a search");
  assert.ok(SEARCH.snapshot, "displayed results survive the criteria change");
  context.clearSample();
  assert.strictEqual(SEARCH.sample, null);
  assert.strictEqual($("#smpChip").hidden, true);
  assert.ok(SEARCH.snapshot, "snapshot survives sample removal");
  console.log("ok - criteria changes never search by themselves; results survive");

  // D3. Sample mode without a sample explains itself and issues no request.
  pending = [];
  context.setMode("sample");
  await context.runSearch();
  await settleSearch();
  assert.strictEqual(pending.length, 0);
  assert.match($("#semantic-status").textContent, /Нет образца/);

  // D4. Sample mode queries the similar endpoint for the sample image.
  context.assignSample({ id: "smp1", filename: "sample.png" });
  context.setMode("sample");
  const pSim = context.runSearch();
  await settleSearch();
  assert.strictEqual(pending.length, 1);
  assert.match(pending[0].path, /\/api\/images\/smp1\/similar/);
  pending[0].resolve({
    items: [{ image_id: "sim1", filename: "sim1.png", relative_path: "s/sim1.png",
              score: 0.8, source_verified: true }],
    total: 1,
  });
  await pSim;
  assert.strictEqual(SEARCH.snapshot.items.length, 1);
  assert.ok(SEARCH.snapshot.items[0].hits.has("similar"));
  assert.strictEqual(SEARCH.snapshot.snapshot.mode, "sample");
  console.log("ok - sample search uses the similar endpoint");

  // D5. Text + sample combines three endpoints; RRF merge keeps items from
  // both the text search and the similar list.
  pending = [];
  context.assignSample({ id: "smp1", filename: "sample.png" });
  context.setMode("text");
  $("#qInput").value = "cat";
  SEARCH.withSample = true;
  const pComb = context.runSearch();
  await settleSearch();
  assert.strictEqual(pending.length, 3, "combined search queries name, OCR and similar");
  for (const req of pending) {
    if (req.path.includes("/similar")) {
      req.resolve({ items: [{ image_id: "sim1", filename: "sim1.png",
                              relative_path: "s/sim1.png", score: 0.8, source_verified: true }], total: 1 });
    } else if (req.path.startsWith("/api/ocr/")) {
      req.resolve({ items: [{ image_id: "a1", filename: "a1.png", relative_path: "a/a1.png",
                              text_content: "cat", source_verified: true }], total: 1 });
    } else {
      req.resolve({ items: [{ id: "a1", filename: "a1.png", relative_path: "a/a1.png",
                              scan_status: "ok", volume_status: "online" }], total: 1 });
    }
  }
  await pComb;
  const combIds = SEARCH.snapshot.items.map(x => x.id);
  assert.ok(combIds.includes("a1") && combIds.includes("sim1"),
    "RRF merge keeps results from the text search and the similar list");
  assert.match($("#searchLabel").textContent, /образец/);
  console.log("ok - text+sample combination merges all three endpoints");

  // D6. Clearing the query keeps the displayed results (model C).
  $("#qClear").onclick();
  assert.strictEqual(SEARCH.q, "");
  assert.ok(SEARCH.snapshot, "results survive the query being cleared");
  assert.strictEqual(pending.length, 3, "clearing the query issues no request");
  console.log("ok - clearing the query does not destroy displayed results");

  // D7. By-image upload search: snapshot is labelled "image" and never stale.
  pending = [];
  $("#image-query-file").files = [{ name: "q.png", type: "image/png" }];
  const pImg = context.runUploadedImageSearch();
  await settleSearch();
  assert.strictEqual(pending.length, 1);
  assert.match(pending[0].path, /\/api\/semantic\/by-image/);
  pending[0].resolve({ items: [{ image_id: "i1", filename: "i1.png", source_verified: true }], total: 1 });
  await pImg;
  assert.strictEqual(SEARCH.snapshot.snapshot.mode, "image");
  assert.strictEqual($("#staleTag").hidden, true,
    "image-mode snapshot has no live conditions to compare with");
  assert.strictEqual($("#image-query-file").value, "");
  console.log("ok - by-image search works and never shows the stale marker");

  // D8. Restoring saved criteria applies them without searching.
  pending = [];
  context.applySearchCriteria({
    search_mode: "semantic", search_q: "кот",
    search_with_sample: true,
    sample: { image_id: "s9", name: "nine.png" },
  });
  assert.strictEqual(SEARCH.mode, "semantic");
  assert.strictEqual($("#qInput").value, "кот");
  assert.strictEqual(SEARCH.withSample, true);
  assert.strictEqual(SEARCH.sample.image_id, "s9");
  await settleSearch();
  const checkReq = pending.find(x => x.path === "/api/images/s9");
  assert.ok(checkReq, "restored sample is validated against the catalogue");
  checkReq.resolve({ id: "s9", filename: "nine.png" });
  await settleSearch();
  assert.strictEqual($("#smpChip").hidden, false);
  assert.strictEqual(pending.length, 1, "restore applies criteria but does not search");
  // A sample that no longer exists is dropped from the chip.
  context.applySearchCriteria({
    search_mode: "text", search_q: "", search_with_sample: false,
    sample: { image_id: "gone", name: "gone.png" },
  });
  await settleSearch();
  const goneReq = pending.find(x => x.path === "/api/images/gone");
  goneReq.reject(new Error("404"));
  await settleSearch();
  assert.strictEqual(SEARCH.sample, null, "a missing sample image is dropped");
  // Unknown mode falls back to text.
  context.applySearchCriteria({ search_mode: "bogus", search_q: "x",
                                search_with_sample: false, sample: null });
  assert.strictEqual(SEARCH.mode, "text");
  assert.strictEqual(SEARCH.sample, null);
  console.log("ok - saved criteria restore without searching; missing sample is dropped");

  // ---------- D9. Метка «образец» берётся из снимка, а не из живого образца ----------

  SEARCH.withSample = true;
  SEARCH.sample = { image_id: "smpX", name: "smpX.png" };
  run("SEARCH.snapshot = {" +
      " items: [" +
      "  { id: 'x1', filename: 'x1.png', relative_path: '', score: null," +
      "    source_verified: true, ocr_text: '', hits: new Set(['name']) }," +
      "  { id: 'x2', filename: 'x2.png', relative_path: '', score: null," +
      "    source_verified: true, ocr_text: '', hits: new Set(['name']) }" +
      " ]," +
      " label: 'Тест', snapshot: { mode: 'text', q: 't', withSample: true," +
      " sampleId: 'x2', sampleName: 'x2.png', limit: 10 }, warning: '' }");
  const grid9 = $("#grid");
  const taggedCells = () => grid9.children
    .filter(c => typeof c.innerHTML === "string" && c.innerHTML.includes("tag is-sample"));
  grid9.children.length = 0; context.renderSearchResults();
  let tagged = taggedCells();
  assert.strictEqual(tagged.length, 1, "the snapshot's sample gets exactly one «образец» tag");
  assert.match(tagged[0].innerHTML, /x2\.png/);
  // Живой образец заменён на другой — метка обязана остаться на x2 (снимок).
  SEARCH.sample = { image_id: "x1", name: "x1.png" };
  grid9.children.length = 0; context.renderSearchResults();
  tagged = taggedCells();
  assert.strictEqual(tagged.length, 1);
  assert.match(tagged[tagged.length - 1].innerHTML, /x2\.png/,
    "replacing the live sample must not repaint the shown cards");
  // Образец снят — метка всё равно описывает условия того поиска.
  SEARCH.sample = null; SEARCH.withSample = false;
  grid9.children.length = 0; context.renderSearchResults();
  tagged = taggedCells();
  assert.strictEqual(tagged.length, 1);
  assert.match(tagged[tagged.length - 1].innerHTML, /x2\.png/,
    "clearing the sample must not repaint the shown cards");
  console.log("ok - «образец» tag follows the search snapshot, not the live sample");

  // ---------- D10. Частичный отказ имени/OCR показывается пользователю ----------

  context.api = async p => {
    if (String(p).startsWith("/api/ocr/search")) throw new Error("OCR down");
    return { items: [{ image_id: "a1", filename: "a1.png", relative_path: "p/a1.png", source_verified: true }], total: 1 };
  };
  run("SEARCH.mode = 'text'"); SEARCH.q = "a"; SEARCH.snapshot = null;
  context.runSearch();
  await settleSearch();
  assert.match(SEARCH.partialWarning, /OCR/, "OCR failure is reported");
  assert.match($("#semantic-status").textContent, /Частичный результат/);

  context.api = async p => {
    if (String(p).startsWith("/api/images?")) throw new Error("name search down");
    return { items: [{ image_id: "b1", filename: "b1.png", relative_path: "p/b1.png",
                       source_verified: true, text_content: "hi" }] };
  };
  context.runSearch();
  await settleSearch();
  assert.match(SEARCH.partialWarning, /имени/, "name failure is reported");

  context.api = async () => ({ items: [{ image_id: "a1", filename: "a1.png", relative_path: "", source_verified: true }], total: 1 });
  context.runSearch();
  await settleSearch();
  assert.strictEqual(SEARCH.partialWarning, "", "a full success leaves no warning");
  assert.doesNotMatch($("#semantic-status").textContent, /Частичный/);
  console.log("ok - partial text/OCR failure surfaces as an explicit warning");

  // ---------- D11. Конкурирующие поиски: запоздавший ответ не перекрывает новый ----------

  const racePending = [];
  context.api = p => new Promise((resolve, reject) => {
    racePending.push({ p: String(p), resolve, reject });
  });
  run("SEARCH.mode = 'text'");
  $("#qInput").value = "first";
  context.runSearch();
  $("#qInput").value = "second";
  context.runSearch();
  const secondReqs = racePending.filter(x => x.p.includes("q=second"));
  secondReqs.forEach(x => x.resolve({ items: [{ image_id: "n1", filename: "n1.png", relative_path: "", source_verified: true }], total: 1 }));
  await settleSearch();
  const firstReqs = racePending.filter(x => x.p.includes("q=first"));
  firstReqs.forEach(x => x.resolve({ items: [{ image_id: "o1", filename: "o1.png", relative_path: "", source_verified: true }], total: 1 }));
  await settleSearch();
  assert.strictEqual(SEARCH.snapshot.snapshot.q, "second",
    "the stale response must not overwrite newer results");
  assert.ok(SEARCH.snapshot.items.every(it => it.id === "n1"));
  assert.strictEqual($("#qGo").disabled, false,
    "no search button stays locked after concurrent searches");
  console.log("ok - concurrent searches: stale response never overwrites newer results");

  // ---------- D12. Гонка проверки восстановленного образца ----------

  const racePending2 = [];
  context.api = p => new Promise((resolve, reject) => {
    racePending2.push({ p: String(p), resolve, reject });
  });
  context.applySearchCriteria({ search_mode: "text", search_q: "", search_with_sample: false,
                                 sample: { image_id: "slow", name: "slow.png" } });
  assert.strictEqual(SEARCH.sample.image_id, "slow");
  // Пока проверка «slow» летит, пользователь назначает другой образец.
  SEARCH.sample = { image_id: "fresh", name: "fresh.png" };
  SEARCH.withSample = false;
  racePending2.find(x => x.p === "/api/images/slow").reject(new Error("404"));
  await settleSearch();
  assert.strictEqual(SEARCH.sample.image_id, "fresh",
    "a stale 404 must not drop the freshly assigned sample");
  // Образец снят до завершения проверки — старый ответ не ломает состояние.
  context.applySearchCriteria({ search_mode: "text", search_q: "", search_with_sample: false,
                                 sample: { image_id: "slow2", name: "slow2.png" } });
  const slow2 = racePending2.find(x => x.p === "/api/images/slow2");
  context.clearSample();
  slow2.reject(new Error("404"));
  await settleSearch();
  assert.strictEqual(SEARCH.sample, null, "clearing before the check completes stays clear");
  console.log("ok - sample restore race: stale check never touches newer sample state");

  // ---------- D13. Глобальный образец: назначение, поиск, снятие, восстановление ----------

  // Назначение образца грузит исходник и кладёт копию в общее хранилище.
  const posted = [];
  context.api = async (p, opts) => {
    const method = (opts && opts.method) || "GET";
    if (String(p).startsWith("/api/sample") && method === "GET") return { sample: null };
    posted.push({ p: String(p), method });
    return { sample: { name: "pic.png", source_library: "Lib A" } };
  };
  const realFetch = context.fetch;
  context.fetch = async () => ({ ok: true, status: 200, blob: async () => ({ type: "image/png" }) });
  await context.assignSample({ id: "img-7", filename: "pic.png" }, "Образец: ");
  assert.ok(posted.some(x => x.p.startsWith("/api/sample?name=pic.png") && x.method === "POST"),
    "assignment uploads a copy to the global store");
  assert.strictEqual(SEARCH.sample.global, true);
  assert.strictEqual(SEARCH.sample.source, "Lib A");
  context.fetch = realFetch;

  // Поиск по глобальному образцу идёт через /api/sample/similar.
  const similarUrls = [];
  context.api = async p => {
    similarUrls.push(String(p));
    return { items: [{ image_id: "r1", filename: "r1.png", relative_path: "", score: 0.9, source_verified: true }] };
  };
  SEARCH.mode = "sample";
  SEARCH.sample = { image_id: null, name: "pic.png", global: true };
  context.runSearch();
  await settleSearch();
  assert.ok(similarUrls.some(u => u.startsWith("/api/sample/similar")),
    "global sample search uses the shared-store endpoint");
  assert.strictEqual(SEARCH.snapshot.items.length, 1);

  // Снятие глобального образца удаляет его и из общего хранилища.
  const deleted = [];
  context.api = async (p, opts) => {
    if ((opts && opts.method) === "DELETE") deleted.push(String(p));
    return { sample: null };
  };
  context.clearSample();
  await settleSearch();
  assert.ok(deleted.includes("/api/sample"), "clearing removes the global sample too");

  // Восстановление при запуске: глобальный образец подтягивается из хранилища.
  context.api = async () => ({ sample: { name: "from-lib-a.png", source_library: "Lib A" } });
  await context.loadGlobalSample();
  assert.ok(SEARCH.sample && SEARCH.sample.global && SEARCH.sample.name === "from-lib-a.png");
  assert.strictEqual(SEARCH.sample.source, "Lib A");
  console.log("ok - global sample: upload on assign, shared search endpoint, delete on clear, restore");

  // ---------- E. «Открыть папку» uses the viewer's own item ----------

  const apiCalls = [];
  const metaById = {};
  context.api = async p => {
    const url = String(p);
    apiCalls.push(url);
    if (url.startsWith("/api/images/folders")) return { items: [] };
    if (url.startsWith("/api/volumes/v1/roots")) {
      return { items: [{ id: "r1", relative_path: "collection" }] };
    }
    if (url.startsWith("/api/volumes/v2/roots")) {
      return { items: [{ id: "r3", relative_path: "other" }, { id: "r4", relative_path: "" }] };
    }
    if (url.startsWith("/api/volumes/v7/roots")) {
      return { items: [{ id: "r7", relative_path: "seven" }] };
    }
    if (url.startsWith("/api/images/")) return metaById[url] || { id: "unknown" };
    return { items: [], total: 0 };
  };

  // E1. Simplified search payload: location recovered via meta, the most
  // specific root wins, the gallery item at the same index is a decoy.
  apiCalls.length = 0;
  G.items = [{
    id: "g0", filename: "g0.png", volume_id: "v1",
    relative_path: "collection/g0.png", scan_status: "ok", volume_status: "online",
  }];
  V.items = [{ id: "s0", filename: "pic.png", scan_status: "ok", volume_status: "online" }];
  V.idx = 0; V.gallery = false;
  metaById["/api/images/s0"] = { id: "s0", filename: "pic.png", volume_id: "v2", relative_path: "other/deep/pic.png" };
  $("#f-volume").value = "v1";
  await $("#viewer-open-folder").onclick();
  assert.strictEqual($("#f-volume").value, "v2", "opens the volume of the viewer item");
  assert.strictEqual($("#f-root").value, "r3", "most specific registered root wins");
  assert.strictEqual(G.rootId, "r3");
  assert.strictEqual(G.prefix, "other/deep");
  assert.strictEqual($("#status-line").textContent, "Открыта папка изображения: /other/deep");
  assert.ok(apiCalls.includes("/api/images/s0"), "meta fallback used for simplified payload");
  assert.ok(!apiCalls.some(p => p.includes("g0")), "G.items decoy never consulted");

  // E2. No registered root matches: clear message, gallery state untouched.
  apiCalls.length = 0;
  $("#f-volume").value = "keep";
  V.items = [{ id: "s1", filename: "x.png", volume_id: "v1", relative_path: "other/x.png", scan_status: "ok", volume_status: "online" }];
  V.idx = 0;
  await $("#viewer-open-folder").onclick();
  assert.strictEqual($("#status-line").textContent,
    "Не удалось определить папку каталога для этого изображения. Режим галереи не изменён.");
  assert.strictEqual($("#f-volume").value, "keep");

  // E3. Missing location data: clear, actionable error.
  metaById["/api/images/ghost"] = { id: "ghost", filename: "ghost.png" };
  V.items = [{ id: "ghost", filename: "ghost.png", scan_status: "ok", volume_status: "online" }];
  V.idx = 0;
  await $("#viewer-open-folder").onclick();
  assert.strictEqual($("#status-line").textContent,
    "Не удалось открыть папку: У изображения «ghost.png» не указан носитель. Обновите каталог и повторите.");

  // E4. Full gallery item: no meta round-trip, correct root and prefix.
  apiCalls.length = 0;
  const gal = [{
    id: "g9", filename: "g9.png", volume_id: "v1",
    relative_path: "collection/sub/g9.png", scan_status: "ok", volume_status: "online",
  }];
  V.items = gal; V.idx = 0; V.gallery = true;
  await $("#viewer-open-folder").onclick();
  assert.strictEqual($("#f-volume").value, "v1");
  assert.strictEqual($("#f-root").value, "r1");
  assert.strictEqual(G.prefix, "collection/sub");
  assert.strictEqual($("#status-line").textContent, "Открыта папка изображения: /collection/sub");
  assert.ok(!apiCalls.some(p => p.startsWith("/api/images/g9")),
    "no meta round-trip when the item already carries location fields");
  console.log("ok - open-folder uses the viewer item, meta fallback and clear errors");

  // ---------- F. search card -> viewer -> open folder chain ----------

  metaById["/api/images/a9"] = {
    id: "a9", filename: "a9.png", volume_id: "v7", relative_path: "seven/deep/a9.png",
  };
  const gridEl = $("#grid");
  const cellsBefore = gridEl.children.length;
  run(`SEARCH.snapshot = {
    items: [{ id: "a9", filename: "a9.png", relative_path: "seven/deep/a9.png",
              score: 0.5, source_verified: true, ocr_text: "", hits: new Set(["semantic"]) }],
    label: "тест",
    snapshot: { mode: "semantic", q: "cat", withSample: false,
                sampleId: null, sampleName: "", limit: 10 }
  }`);
  context.renderSearchResults();
  const card = gridEl.children[gridEl.children.length - 1];
  assert.ok(card, "search results render as cells into the shared grid");
  assert.strictEqual(gridEl.children.length, cellsBefore + 1);
  card.onclick();
  await tick(); await tick(); await tick();
  assert.strictEqual(V.gallery, false);
  assert.strictEqual(V.items.length, 1);
  assert.strictEqual(V.items[0].relative_path, "seven/deep/a9.png",
    "viewer item built from a search card keeps its relative path");
  assert.strictEqual(V.items[0].volume_id, "v7",
    "viewer item recovers the volume from the catalogue meta");

  await $("#viewer-open-folder").onclick();
  assert.strictEqual($("#f-volume").value, "v7");
  assert.strictEqual(G.prefix, "seven/deep");
  assert.strictEqual($("#status-line").textContent, "Открыта папка изображения: /seven/deep");
  console.log("ok - search card opens the viewer, open-folder resolves the right root");

  // ---------- G. gallery selection and batch OCR / embeddings ----------
  G.items = [
    { id: "bulk-1", volume_status: "online", scan_status: "ok" },
    { id: "bulk-2", volume_status: "online", scan_status: "ok" },
    { id: "bulk-offline", volume_status: "offline", scan_status: "ok" },
  ];
  G.selection = new Set(["bulk-1"]);
  context.updateBulkActions();
  assert.strictEqual($("#bulk-selection-count").textContent, "1 выбрано");
  assert.strictEqual($("#bulk-ocr").disabled, false);
  assert.strictEqual($("#bulk-embeddings").disabled, false);

  let bulkCall = null;
  context.api = async (url, opts) => {
    bulkCall = { url, opts };
    return { job_id: "job-bulk-1234" };
  };
  await context.runBulkImageJob("ocr");
  assert.strictEqual(bulkCall.url, "/api/ocr/images");
  assert.deepStrictEqual(Array.from(bulkCall.opts.json.image_ids), ["bulk-1"]);
  assert.strictEqual(bulkCall.opts.method, "POST");
  assert.strictEqual(G.selection.size, 0, "selection clears after queue accepts the batch");

  G.selection = new Set(["bulk-2"]);
  await context.runBulkImageJob("embeddings");
  assert.strictEqual(bulkCall.url, "/api/embeddings/images");
  assert.deepStrictEqual(Array.from(bulkCall.opts.json.image_ids), ["bulk-2"]);
  console.log("ok - selected gallery images can be queued for batch OCR and embeddings");

  G.selection = new Set(Array.from({ length: 501 }, (_, i) => "id-" + i));
  context.updateBulkActions();
  assert.strictEqual($("#bulk-ocr").disabled, true, "batch actions enforce the 500-image API limit");
  assert.strictEqual($("#bulk-embeddings").disabled, true);
  assert.strictEqual($("#bulk-select-page").disabled, true);
  G.selection = new Set(Array.from({ length: 500 }, (_, i) => "id-" + i));
  context.updateBulkActions();
  assert.strictEqual($("#bulk-select-page").disabled, true,
    "page selection is disabled once the 500-image limit is reached");
  console.log("ok - bulk actions enforce the 500-image limit");

  // ---------- H. navigation races: a stale chain never touches DOM or G ----------
  {
    const requests = [];
    context.api = p => new Promise(resolve => {
      requests.push({ path: String(p), resolve, done: false });
    });
    const settle = async () => { for (let i = 0; i < 4; i++) await tick(); };
    const answer = async (pred, payload) => {
      const req = requests.find(r => !r.done && pred(r.path));
      assert.ok(req, "expected a pending request for " + pred);
      req.done = true;
      req.resolve(payload);
      await settle();
    };

    G.viewMode = "folders";
    G.items = []; G.total = 0;
    $("#grid").children.length = 0;
    $("#pg-info").textContent = "MARKER";
    $("#f-volume").value = "vol-A";
    const navA = $("#f-volume").onchange();
    $("#f-volume").value = "vol-B";
    const navB = $("#f-volume").onchange();
    await settle();
    assert.strictEqual(requests.length, 2, "each volume switch starts its own request chain");
    assert.ok(requests[0].path.includes("vol-A"), "the first chain targets volume A");
    assert.ok(requests[1].path.includes("vol-B"), "the second chain targets volume B");

    // The older chain answers last, with older data.
    await answer(p => p.includes("vol-A"), { items: [{ id: "root-A", relative_path: "A" }] });
    await navA;
    assert.strictEqual(G.items.length, 0, "stale chain must not populate G.items");
    assert.strictEqual(G.total, 0, "stale chain must not populate G.total");
    assert.strictEqual($("#pg-info").textContent, "MARKER",
      "stale chain must not touch the pager state");
    assert.doesNotMatch($("#f-root").innerHTML, /root-A/,
      "stale roots response must not overwrite the root selector");

    await answer(p => p.includes("vol-B"), { items: [{ id: "root-B", relative_path: "B" }] });
    await answer(p => p.includes("/api/images/folders"), { items: [] });
    await answer(p => p.startsWith("/api/images?"), {
      items: [{ id: "img-B", filename: "b.png", relative_path: "b.png", mtime_ns: 1, volume_status: "online", scan_status: "ok" }],
      total: 1,
    });
    await navB;
    assert.strictEqual(G.items.length, 1, "the newest chain renders");
    assert.strictEqual(G.items[0].id, "img-B");
    assert.strictEqual(G.total, 1);
    assert.strictEqual($("#grid").children.length, 1, "exactly one cell rendered");
    assert.match($("#grid").children[0].innerHTML, /b\.png/);
    assert.match($("#pg-info").textContent, /всего 1/);
    assert.match($("#f-root").innerHTML, /root-B/);
    console.log("ok - stale navigation chain changes neither DOM nor G");
  }

  // ---------- I. selection resets when the browsing context changes ----------
  {
    context.api = async p => {
      const url = String(p);
      if (url.includes("/roots")) return { items: [{ id: "root-1", relative_path: "collection" }] };
      if (url.startsWith("/api/images/folders")) return { items: [] };
      return { items: [], total: 0 };
    };
    const expectCleared = async (label, trigger) => {
      G.selection = new Set(["keep-1", "keep-2"]);
      await trigger();
      assert.strictEqual(G.selection.size, 0, "selection must clear on " + label);
    };

    G.viewMode = "folders";
    G.volumeId = "vol-1"; G.rootId = "root-0"; G.rootPath = "old"; G.prefix = "old";
    $("#f-volume").value = "vol-2";
    await expectCleared("volume change", () => $("#f-volume").onchange());

    await expectCleared("root change", () => $("#f-root").onchange());

    $("#f-folder").value = "collection/sub";
    await expectCleared("folder change", () => $("#f-folder").onchange());

    G.rootId = "root-1"; G.rootPath = "collection"; G.prefix = "collection/sub";
    await expectCleared("up navigation", () => $("#f-up").onclick());

    G.prefix = "collection/sub";
    const crumb = makeEl("crumb");
    crumb.dataset = { prefix: "collection" };
    await expectCleared("breadcrumb click",
      () => $("#f-breadcrumb").onclick({ target: { closest: () => crumb } }));

    await expectCleared("view mode switch to all", () => $("#f-view-all").onclick());
    await expectCleared("view mode switch to folders", () => $("#f-view-folders").onclick());

    // Open-folder from the viewer changes volume, root and prefix together.
    V.items = [{
      id: "g9", filename: "g9.png", volume_id: "v1",
      relative_path: "collection/deep/g9.png", scan_status: "ok", volume_status: "online",
    }];
    V.idx = 0; V.gallery = true;
    await expectCleared("open-folder", () => $("#viewer-open-folder").onclick());

    // Filter changes keep the selection.
    G.selection = new Set(["keep-1"]);
    await $("#f-apply").onclick();
    assert.strictEqual(G.selection.size, 1, "applying filters must keep the selection");

    // loadVolumes clears the selection when the resolved volume changes.
    G.volumeId = "vol-X";
    G.selection = new Set(["vol-change-1"]);
    await context.loadVolumes();
    assert.strictEqual(G.selection.size, 0,
      "loadVolumes clears the selection when the resolved volume changes");
    console.log("ok - selection resets on context changes and only there");
  }

  // ---------- J. состояние галереи: восстановление, якорь, сохранение ----------
  {
    assert.ok(run("AUTHED") === true, "tests must run as an authenticated user");
    run("activeTab = 'gallery';");
    // Предыдущие секции могли изменить параметры списка — возвращаем значения по умолчанию.
    run("G.pageSize = 60; G.page = 1;");
    const settle = async (n = 12) => { for (let i = 0; i < n; i++) await tick(); };
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

    // Выпадающие списки в стабе — Proxy; назначаем настоящие массивы options.
    $("#f-order").options = [{ value: "name" }, { value: "mtime" }, { value: "size" }, { value: "created" }];
    $("#f-status").options = [{ value: "" }, { value: "ok" }, { value: "corrupt" }, { value: "missing" }];
    $("#f-view-all").classList.add("active");
    $("#f-view-folders").classList.remove("active");

    // "#grid .cell" должен возвращать реально отрисованные ячейки.
    const realQSA = documentStub.querySelectorAll;
    documentStub.querySelectorAll = sel =>
      sel === "#grid .cell" ? Array.from($("#grid").children) : realQSA(sel);

    const pageItems = n => Array.from({ length: n }, (_, i) => ({
      id: "img-" + (120 + i), filename: "f" + (120 + i) + ".jpg",
      volume_id: "vol-1", relative_path: "collection/f.jpg",
      scan_status: "ok", volume_status: "online",
    }));

    let savedState = null;
    let rootsResponse = { items: [{ id: "root-1", name: "collection", relative_path: "collection" }] };
    let rankResponse = { rank: 130 };
    const apiCalls = [];
    context.api = async (p, opts) => {
      const url = String(p);
      const method = (opts && opts.method) || "GET";
      apiCalls.push({ url, method, json: opts && opts.json });
      if (url === "/api/gallery/state") return savedState;
      if (url.startsWith("/api/gallery/rank")) return rankResponse;
      if (url.startsWith("/api/volumes/") && url.endsWith("/roots")) return rootsResponse;
      if (url === "/api/volumes") {
        return { items: [{ id: "vol-1", label: "Vol 1", anchor: "G:\\", status: "online" }] };
      }
      if (url.startsWith("/api/images/folders")) return { items: [] };
      if (url.startsWith("/api/images?")) return { items: pageItems(60), total: 200 };
      return { items: [], total: 0 };
    };

    // J1: полное восстановление валидного состояния; якорь — через ранг.
    savedState = {
      version: 1, volume_id: "vol-1", root_id: "root-1", prefix: "collection",
      view_mode: "folders", order: "mtime", direction: "desc", status: "ok",
      q: "abc", anchor_image_id: "img-7", anchor_offset_px: 42,
    };
    $("#grid").children.length = 0;
    apiCalls.length = 0;
    await run("restoreGalleryState()");
    await settle();
    assert.strictEqual(run("G.volumeId"), "vol-1");
    assert.strictEqual(run("G.rootId"), "root-1");
    assert.strictEqual(run("G.rootPath"), "collection");
    assert.strictEqual(run("G.prefix"), "collection");
    assert.strictEqual(run("G.viewMode"), "folders");
    assert.strictEqual(run("G.direction"), "desc");
    assert.strictEqual($("#f-order").value, "mtime");
    assert.strictEqual($("#f-status").value, "ok");
    assert.strictEqual($("#f-q").value, "abc");
    assert.strictEqual(run("G.page"), 3, "rank 130 при размере страницы 60 даёт страницу 3");
    assert.strictEqual(run("galleryAnchor.imageId"), "img-7");
    assert.strictEqual(run("galleryAnchor.offsetPx"), 42);
    assert.strictEqual(run("galleryRestored"), true);
    assert.strictEqual($("#folder-controls").hidden, false);
    assert.ok($("#f-view-folders").classList.contains("active"));
    const rankCall = apiCalls.find(c => c.url.startsWith("/api/gallery/rank"));
    assert.ok(rankCall, "восстановление обязано запросить ранг якоря");
    for (const frag of ["image_id=img-7", "volume_id=vol-1", "order=mtime",
                        "direction=desc", "status=ok", "q=abc", "prefix=collection"]) {
      assert.ok(rankCall.url.includes(frag), "запрос ранга должен содержать " + frag);
    }
    const imgCall = apiCalls.find(c => c.url.startsWith("/api/images?"));
    assert.ok(imgCall, "восстановление обязано загрузить страницу якоря");
    assert.ok(imgCall.url.includes("page=3"), "запрос изображений должен целить в страницу якоря");
    assert.ok(imgCall.url.includes("direction=desc"), "запрос изображений должен нести направление");
    console.log("ok - gallery state restores volume, root, filters and anchor page");

    // J2: устаревший якорь (ранг null) -> первая страница и отложенное сохранение,
    //     которое очищает якорь на сервере.
    rankResponse = { rank: null };
    savedState = Object.assign({}, savedState, { anchor_offset_px: 0 });
    run("galleryRestored = false;");
    $("#grid").children.length = 0;
    apiCalls.length = 0;
    await run("restoreGalleryState()");
    await settle();
    assert.strictEqual(run("G.page"), 1);
    assert.strictEqual(run("galleryAnchor.imageId"), null);
    await wait(500);
    await settle();
    const putCleared = apiCalls.find(c => c.method === "PUT");
    assert.ok(putCleared, "устаревший якорь должен очищаться сохранением");
    assert.strictEqual(putCleared.json.anchor_image_id, null);
    console.log("ok - stale anchor falls back to page 1 and gets cleared");

    // J3: debounce сводит частые изменения к одному запросу; тело вычисляется
    //     в момент отправки, поэтому побеждает последнее состояние.
    apiCalls.length = 0;
    $("#f-order").value = "size";
    run("scheduleGallerySave()");
    $("#f-order").value = "created";
    run("scheduleGallerySave()");
    await wait(500);
    await settle();
    const puts = apiCalls.filter(c => c.method === "PUT");
    assert.strictEqual(puts.length, 1, "debounce должен свести сохранения к одному запросу");
    assert.strictEqual(puts[0].json.order, "created", "побеждает последнее состояние");
    console.log("ok - gallery saves are debounced and last-state-wins");

    // J4: pagehide сбрасывает актуальное состояние keepalive-запросом.
    const fetchCalls = [];
    const realFetch = context.fetch;
    context.fetch = async (url, opts) => {
      fetchCalls.push({ url: String(url), opts });
      return { ok: true, status: 200, statusText: "OK", json: async () => ({ items: [], total: 0 }) };
    };
    (windowListeners.pagehide || []).forEach(fn => fn());
    await settle();
    assert.strictEqual(fetchCalls.length, 1, "pagehide должен отправить ровно одно сохранение");
    assert.strictEqual(fetchCalls[0].opts.method, "PUT");
    assert.strictEqual(fetchCalls[0].opts.keepalive, true);
    assert.strictEqual(JSON.parse(fetchCalls[0].opts.body).order, "created");
    context.fetch = realFetch;
    console.log("ok - pagehide flushes the gallery state via keepalive");

    // J5: прокрутка пересчитывает якорь по видимым карточкам и сохраняет его.
    $("#grid").children.length = 0;
    const cellA = makeEl("cell-a");
    cellA.dataset = { id: "img-121" };
    cellA.getBoundingClientRect = () => ({ top: -30, bottom: 220 });
    const cellB = makeEl("cell-b");
    cellB.dataset = { id: "img-122" };
    cellB.getBoundingClientRect = () => ({ top: 220, bottom: 470 });
    $("#grid").appendChild(cellA);
    $("#grid").appendChild(cellB);
    apiCalls.length = 0;
    (windowListeners.scroll || []).forEach(fn => fn());
    assert.strictEqual(run("galleryAnchor.imageId"), "img-121");
    assert.strictEqual(run("galleryAnchor.offsetPx"), -30);
    await wait(500);
    await settle();
    const putScroll = apiCalls.filter(c => c.method === "PUT").pop();
    assert.ok(putScroll, "прокрутка должна ставить сохранение в очередь");
    assert.strictEqual(putScroll.json.anchor_image_id, "img-121");
    assert.strictEqual(putScroll.json.anchor_offset_px, -30);
    console.log("ok - scroll updates the anchor and schedules a save");

    // J6: scrollToGalleryAnchor вычисляет позицию окна из положения карточки.
    run("galleryAnchor = { imageId: 'img-122', offsetPx: 42 };");
    windowStub.scrollY = 1000;
    windowStub._scrolledTo = null;
    run("scrollToGalleryAnchor()");
    assert.deepStrictEqual(windowStub._scrolledTo, [0, 1000 + 220 - 42]);
    console.log("ok - scroll restore targets the anchor card with its offset");

    // J7: сломанные ссылки в сохранённом состоянии -> безопасные значения.
    rootsResponse = { items: [] };
    rankResponse = { rank: 0 };
    savedState = {
      version: 1, volume_id: "vol-gone", root_id: null, prefix: "x",
      view_mode: "folders", order: "scanned", direction: "desc",
      status: "bogus", q: "", anchor_image_id: "img-999",
    };
    run("galleryRestored = false; G.direction = 'asc'; G.prefix = 'old';");
    $("#f-order").value = "name";
    $("#f-status").value = "";
    $("#f-q").value = "";
    $("#grid").children.length = 0;
    apiCalls.length = 0;
    await run("restoreGalleryState()");
    await settle();
    assert.strictEqual(run("G.volumeId"), "vol-1", "пропавший том заменяется первым доступным");
    assert.strictEqual($("#f-order").value, "name", "сортировка без опции оставляет текущую");
    assert.strictEqual($("#f-status").value, "", "фильтр без опции оставляет текущий");
    assert.strictEqual(run("G.viewMode"), "all", "режим папок без корня откатывается в «все»");
    assert.strictEqual(run("G.rootId"), "");
    assert.strictEqual(run("G.prefix"), "");
    assert.strictEqual(run("G.direction"), "desc");
    assert.strictEqual(run("G.page"), 1);
    assert.strictEqual(run("galleryAnchor.imageId"), "img-999");
    assert.strictEqual(run("galleryAnchor.offsetPx"), 0);
    assert.strictEqual(apiCalls.filter(c => c.method === "PUT").length, 0,
      "валидному якорю при свежем восстановлении доп. сохранение не нужно");
    console.log("ok - broken saved references fall back to safe defaults");

    documentStub.querySelectorAll = realQSA;
  }

  // ---------- K. переключение библиотек: гонка восстановления (A1),
  //            гарантированное сохранение перед переключением (B1) и
  //            блокировка изменений галереи на время переключения (B2) ----------
  {
    const settle = async (n = 12) => { for (let i = 0; i < n; i++) await tick(); };
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

    const realQSA = documentStub.querySelectorAll;
    documentStub.querySelectorAll = sel =>
      sel === "#grid .cell" ? Array.from($("#grid").children) : realQSA(sel);

    $("#f-order").options = [{ value: "name" }, { value: "mtime" }, { value: "size" }, { value: "created" }];
    $("#f-status").options = [{ value: "" }, { value: "ok" }, { value: "corrupt" }, { value: "missing" }];

    const resetGallery = () => {
      run("activeTab = 'gallery'; G.pageSize = 60; G.page = 1; G.viewMode = 'all';");
      run("G.volumeId = ''; G.rootId = ''; G.rootPath = ''; G.prefix = ''; G.direction = 'asc';");
      run("galleryRestored = false; gallerySaveReady = false; galleryRestoreRunning = false;" +
          " galleryRestorePromise = null; galleryTransitionDone = false; gallerySwitching = false;");
      run("galleryAnchor = { imageId: null, offsetPx: 0 };");
      run("galleryNavInFlight.clear();");
      $("#f-volume").value = ""; $("#f-q").value = ""; $("#f-order").value = "name";
      $("#f-status").value = "";
      $("#grid").children.length = 0;
    };

    const deferred = () => {
      let resolve, reject;
      const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
      return { promise, resolve, reject };
    };

    const events = [];            // упорядоченный журнал: create / put / switch
    let apiCalls = [];
    let managerCalls = [];
    let workerFetches = [];
    let savedState = null;
    let stateGate = null;         // отложенный GET /api/gallery/state
    let imagesGate = null;        // отложенный GET /api/images
    let deferredPut = null;       // отложенный PUT /api/gallery/state
    let failPut = false;

    const realApi = context.api;
    context.api = async (p, opts) => {
      const url = String(p);
      const method = (opts && opts.method) || "GET";
      apiCalls.push({ url, method, json: opts && opts.json });
      if (url === "/api/gallery/state" && method === "GET") {
        if (stateGate) await stateGate.promise;
        return savedState;
      }
      if (url === "/api/gallery/state" && method === "PUT") {
        events.push({ kind: "put", json: opts.json });
        if (failPut) throw new Error("disk offline");
        if (deferredPut) return deferredPut.promise;
        return {};
      }
      if (url.startsWith("/api/gallery/rank")) return { rank: 0 };
      if (url === "/api/volumes") {
        return { items: [{ id: "vol-user", label: "Vol", anchor: "G:\\", status: "online" }] };
      }
      if (url.startsWith("/api/volumes/") && url.endsWith("/roots")) {
        return { items: [{ id: "root-1", name: "collection", relative_path: "collection" }] };
      }
      if (url.startsWith("/api/images/folders")) return { items: [] };
      if (url.startsWith("/api/images?")) {
        if (imagesGate) await imagesGate.promise;
        return {
          items: Array.from({ length: 3 }, (_, i) => ({
            id: "k-" + i, filename: "k" + i + ".jpg", volume_id: "vol-user",
            relative_path: "collection/k.jpg", scan_status: "ok", volume_status: "online",
          })),
          total: 3,
        };
      }
      return { items: [], total: 0 };
    };

    const realFetch = context.fetch;
    context.fetch = async (url, opts) => {
      const u = String(url);
      const method = (opts && opts.method) || "GET";
      if (u.startsWith("http://127.0.0.1:8764")) {
        managerCalls.push({
          url: u, method,
          json: opts && opts.body ? JSON.parse(opts.body) : null,
        });
        if (u.endsWith("/status")) {
          return { ok: true, status: 200, json: async () =>
            ({ running: true, library: { id: "lib-A", data_dir: "D:\\a" } }) };
        }
        if (u.endsWith("/libraries") && method === "GET") {
          return { ok: true, status: 200, json: async () => ({ libraries: [
            { id: "lib-A", name: "A", data_dir: "D:\\a" },
            { id: "lib-B", name: "B", data_dir: "D:\\b" },
          ] }) };
        }
        if (u.endsWith("/libraries") && method === "POST") {
          events.push({ kind: "create", json: opts.body ? JSON.parse(opts.body) : null });
          return { ok: true, status: 200, json: async () =>
            ({ id: "lib-C", name: "C", data_dir: "D:\\c" }) };
        }
        if (u.endsWith("/switch")) {
          events.push({ kind: "switch", json: opts.body ? JSON.parse(opts.body) : null });
          return { ok: true, status: 200, json: async () => ({
            url: "http://127.0.0.1:8765/", port: 8765,
            library: { id: "lib-B", name: "B", data_dir: "D:\\b" },
          }) };
        }
        return { ok: true, status: 200, json: async () => ({}) };
      }
      workerFetches.push({ url: u, method, opts });
      return { ok: true, status: 200, json: async () => ({ items: [], total: 0 }) };
    };

    context.askAction = async () => true;

    // K1: пользовательская навигация прерывает начальное восстановление:
    //     сохранение разблокировано, устаревший ответ ничего не перезаписал,
    //     следующее изменение сохраняется.
    resetGallery();
    events.length = 0; apiCalls = [];
    savedState = {
      version: 1, volume_id: "vol-saved", root_id: "root-saved", prefix: "",
      view_mode: "all", order: "mtime", direction: "desc", status: "ok",
      q: "saved-q", anchor_image_id: null, anchor_offset_px: 0,
    };
    stateGate = deferred();
    imagesGate = deferred();

    const restoring = run("restoreGalleryState()");
    await settle();
    assert.strictEqual(run("galleryRestoreRunning"), true);
    assert.strictEqual(run("gallerySaveReady"), false,
      "пока восстановление выполняется, сохранение ещё не разрешено");

    // Пользователь меняет носитель и поиск, пока восстановление ждёт ответ.
    run("G.viewMode = 'all';");
    $("#f-volume").value = "vol-user";
    $("#f-q").value = "user-q";
    const nav = $("#f-volume").onchange();
    await settle();
    assert.strictEqual(run("G.volumeId"), "vol-user");

    // Устаревший GET-ответ наконец приходит: восстановление уже отсталое.
    stateGate.resolve(savedState);
    await restoring;
    await settle();
    assert.strictEqual(run("galleryRestoreRunning"), false);
    assert.strictEqual(run("galleryRestored"), false,
      "прерванное восстановление не считается завершённым");
    assert.strictEqual(run("gallerySaveReady"), true,
      "после прерванного восстановления сохранение разблокировано (регрессия A1)");
    assert.strictEqual(run("G.volumeId"), "vol-user",
      "устаревший ответ не перезаписывает G.* актуальной навигации");
    assert.strictEqual($("#f-q").value, "user-q",
      "устаревший ответ не перезаписывает DOM актуальной навигации");

    // Актуальная навигация завершается: сохранение ставится хуком отрисовки.
    imagesGate.resolve(null);
    await nav;
    await settle();
    assert.strictEqual(apiCalls.filter(c => c.method === "PUT").length, 0,
      "сохранение отложено debounce: до таймаута ничего не отправлено");
    await wait(500);
    await settle();
    const k1Puts = apiCalls.filter(c => c.method === "PUT");
    assert.strictEqual(k1Puts.length, 1,
      "после прерванного восстановления изменение обязано сохраниться");
    assert.strictEqual(k1Puts[0].json.volume_id, "vol-user");
    assert.strictEqual(k1Puts[0].json.q, "user-q");
    assert.strictEqual(k1Puts[0].json.order, "name");
    console.log("ok - user navigation unblocks saving after an interrupted restore (A1)");

    // K2: контроль — восстановление без гонки завершается штатно и
    //     разблокирует сохранение.
    resetGallery();
    apiCalls = [];
    savedState = {
      version: 1, volume_id: "vol-user", root_id: null, prefix: "",
      view_mode: "all", order: "name", direction: "asc", status: "",
      q: "", anchor_image_id: null, anchor_offset_px: 0,
    };
    stateGate = null; imagesGate = null;
    await run("restoreGalleryState()");
    await settle();
    assert.strictEqual(run("galleryRestored"), true);
    assert.strictEqual(run("gallerySaveReady"), true);
    assert.strictEqual(run("galleryRestoreRunning"), false);
    assert.strictEqual(run("galleryRestorePromise"), null);
    $("#f-order").value = "size";
    run("scheduleGallerySave()");
    await wait(500);
    await settle();
    const k2Puts = apiCalls.filter(c => c.method === "PUT");
    assert.strictEqual(k2Puts.length, 1);
    assert.strictEqual(k2Puts[0].json.order, "size");
    console.log("ok - uninterrupted restore completes and enables saving");

    // K3: переключение библиотеки: сохранение уходит СТАРОМУ worker'у до
    //     /switch, и /switch дожидается ответа на сохранение.
    resetGallery();
    events.length = 0; apiCalls = []; workerFetches = []; managerCalls.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';");
    $("#f-order").value = "mtime";
    windowStub.location.href = "";
    $("#library-select").value = "lib-B";
    deferredPut = deferred();

    // Изменение ещё висит в debounce; пользователь сразу переключается.
    run("scheduleGallerySave()");
    const switching = $("#library-select").onchange();
    await settle();
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "flush обязан отправить сохранение сразу, не дожидаясь debounce");
    assert.strictEqual(events.some(e => e.kind === "switch"), false,
      "переключение не запускается, пока не пришёл ответ на сохранение");
    assert.strictEqual(events[0].kind, "put");
    assert.strictEqual(events[0].json.order, "mtime",
      "flush сохраняет актуальное состояние, а не дефолт");

    deferredPut.resolve({});
    await switching;
    await settle();
    assert.strictEqual(events[1].kind, "switch");
    assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8765/");
    assert.strictEqual(run("galleryTransitionDone"), true);
    assert.strictEqual(run("libraryOperationInProgress"), false);

    // Отменённый debounce не должен устроить второе сохранение.
    await wait(500);
    await settle();
    assert.strictEqual(events.filter(e => e.kind === "put").length, 1,
      "отменённый debounce не дублирует flush-сохранение");
    console.log("ok - switching saves the old library before /switch (B1)");

    // K4: сбой сохранения отменяет переключение: старая библиотека
    //     остаётся активной, UI разблокирован.
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';" +
        " G.rootId = 'root-1'; G.rootPath = ''; G.prefix = 'sub'; G.total = 200; G.page = 2;");
    windowStub.location.href = "";
    $("#library-select").value = "lib-B";
    deferredPut = null;
    failPut = true;
    const failingSwitch = $("#library-select").onchange();
    await failingSwitch;
    await settle();
    failPut = false;
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "сохранение обязано было отправиться до отмены");
    assert.strictEqual(events.some(e => e.kind === "switch"), false,
      "сбой сохранения отменяет переключение");
    assert.match($("#status-line").textContent, /не удалось сохранить состояние галереи/);
    assert.match($("#status-line").textContent, /disk offline/);
    assert.strictEqual(windowStub.location.href, "");
    assert.strictEqual(run("gallerySwitching"), false);
    assert.strictEqual(run("galleryTransitionDone"), false);
    assert.strictEqual(run("libraryOperationInProgress"), false);
    // Блокировка снята со всех путей изменения галереи: контролы снова
    // доступны (f-up и пагинация — по фактическому состоянию: есть корень,
    // страница не крайняя), старая библиотека продолжает работать.
    assert.strictEqual($("#library-select").disabled, false,
      "после сбоя выбор библиотеки снова доступен");
    for (const id of ["f-volume", "f-root", "f-folder", "f-up", "f-apply",
        "f-view-all", "f-view-folders", "f-order", "f-status", "f-q", "pg-prev", "pg-next"]) {
      assert.strictEqual($("#" + id).disabled, false, "контрол " + id + " разблокирован после сбоя");
    }
    assert.strictEqual(run("G.volumeId"), "vol-user",
      "состояние старой библиотеки не повреждено сбоем");
    assert.strictEqual($("#f-volume").value, "", "селектор тома прежней библиотеки не тронут");
    console.log("ok - a failed pre-save cancels the switch (B1)");

    // K5: после успешного перехода pagehide не шлёт повторный PUT: порт
    //     уже слушает worker НОВОЙ библиотеки.
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0; workerFetches.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';");
    windowStub.location.href = "";
    $("#library-select").value = "lib-B";
    const goodSwitch = $("#library-select").onchange();
    await goodSwitch;
    await settle();
    assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8765/");
    assert.strictEqual(events.filter(e => e.kind === "put").length, 1,
      "переход обязан один раз сохранить состояние старой библиотеки");
    workerFetches.length = 0;
    (windowListeners.pagehide || []).forEach(fn => fn());
    await settle();
    assert.strictEqual(workerFetches.length, 0,
      "pagehide после подготовленного перехода не должен слать PUT новому worker'у");
    console.log("ok - pagehide after the transition stays silent (B1)");

    // K6: создание новой библиотеки — порядок: гарантированное сохранение
    //     текущей галереи -> создание записи -> переключение. Если сохранение
    //     не удалось, новая запись не создаётся вовсе (см. K7).
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';");
    windowStub.location.href = "";
    $("#library-name").value = "C";
    $("#library-data-dir").value = "D:\\c";
    deferredPut = deferred();
    run("scheduleGallerySave()"); // изменение всё ещё висит в debounce
    const creating = $("#library-form").onsubmit({ preventDefault() {} });
    await settle();
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "галерея сохраняется до создания записи");
    assert.strictEqual(events.some(e => e.kind === "create"), false,
      "создание ждёт ответа на сохранение: при сбое лишней записи не остаётся");
    assert.strictEqual(events.some(e => e.kind === "switch"), false,
      "переключение ждёт ответа на сохранение");
    deferredPut.resolve({});
    await creating;
    await settle();
    assert.deepStrictEqual(events.map(e => e.kind), ["put", "create", "switch"]);
    assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8765/");
    assert.strictEqual(run("galleryTransitionDone"), true);
    await wait(500);
    await settle();
    assert.strictEqual(events.filter(e => e.kind === "put").length, 1,
      "отменённый debounce не дублирует flush-сохранение");
    console.log("ok - creating a library saves the old gallery before creating the record (B1)");

    // K7: тот же сбой в потоке создания: переключение отменяется, ошибка
    //     остаётся на форме, и лишней зарегистрированной библиотеки не
    //     остаётся — запись создаётся только после успешного сохранения.
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';");
    windowStub.location.href = "";
    $("#library-error").textContent = "";
    $("#library-name").value = "C";
    $("#library-data-dir").value = "D:\\c";
    failPut = true;
    const failingCreate = $("#library-form").onsubmit({ preventDefault() {} });
    await failingCreate;
    await settle();
    failPut = false;
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "сохранение обязано было отправиться до отмены");
    assert.strictEqual(events.some(e => e.kind === "create"), false,
      "при сбое предварительного сохранения новая запись не создаётся");
    assert.strictEqual(events.some(e => e.kind === "switch"), false,
      "сбой сохранения отменяет переключение и в потоке создания");
    assert.match($("#library-error").textContent, /не удалось сохранить состояние галереи/);
    assert.strictEqual(windowStub.location.href, "");
    assert.strictEqual(run("gallerySwitching"), false);
    assert.strictEqual(run("libraryOperationInProgress"), false);
    assert.strictEqual($("#f-volume").disabled, false,
      "контролы галереи разблокированы после сбоя создания");
    assert.strictEqual(run("G.volumeId"), "vol-user",
      "старая библиотека продолжает работать");
    console.log("ok - a failed pre-save leaves no stray library record (B1)");

    // K8: отложенный PUT + изменение фильтра во время ожидания: под
    //     блокировкой контролы отключены, обработчики не пропускают
    //     изменение, а уже отправленный PUT содержит состояние на момент
    //     отправки — промежуточное состояние не сохраняется.
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';");
    windowStub.location.href = "";
    $("#library-select").value = "lib-B";
    deferredPut = deferred();
    run("G.page = 2;"); // f-apply под блокировкой обязан оставить страницу нетронутой
    const delayedSwitch = $("#library-select").onchange();
    await settle();
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "принудительное сохранение отправлено сразу");
    assert.strictEqual(events[0].json.order, "name",
      "payload сформирован на момент отправки");
    // Пользователь пытается изменить фильтр, папку и сортировку, пока PUT ждёт.
    assert.strictEqual($("#f-volume").disabled, true,
      "контролы галереи отключены на время переключения");
    assert.strictEqual($("#f-order").disabled, true);
    assert.strictEqual($("#f-apply").disabled, true);
    $("#f-order").value = "size"; // DOM-изменение «мимо обработчика»
    const blockedNav = $("#f-volume").onchange();
    await blockedNav;
    await settle();
    const blockedApply = $("#f-apply").onclick();
    await blockedApply;
    await settle();
    assert.strictEqual(run("G.page"), 2, "f-apply под блокировкой не сдвинул страницу");
    assert.strictEqual(apiCalls.filter(c => c.url.startsWith("/api/images?")).length, 0,
      "блокировка запрещает новую загрузку и сохранение");
    assert.strictEqual(events.filter(e => e.kind === "put").length, 1,
      "изменение во время ожидания не породило второе сохранение");
    assert.strictEqual(events[0].json.order, "name",
      "уже отправленный PUT не содержит промежуточное состояние");
    assert.strictEqual(run("gallerySwitching"), true,
      "блокировка действует до конца операции");
    deferredPut.resolve({});
    await delayedSwitch;
    await settle();
    assert.strictEqual(events[1].kind, "switch");
    assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8765/");
    console.log("ok - user changes during a delayed PUT are blocked (B2)");

    // K9: переключение во время незавершённой загрузки изображений: flush
    //     дожидается идущей навигационной цепочки, и final-PUT содержит
    //     состояние уже завершившейся навигации.
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0;
    run("galleryRestored = true; gallerySaveReady = true; G.volumeId = 'vol-user';");
    windowStub.location.href = "";
    $("#library-select").value = "lib-B";
    imagesGate = deferred();
    $("#f-order").value = "mtime";
    // Пользователь меняет носитель; images ещё грузятся.
    $("#f-volume").value = "vol-user";
    const volNav = $("#f-volume").onchange();
    await settle();
    assert.strictEqual(apiCalls.filter(c => c.url.startsWith("/api/images?")).length, 1,
      "загрузка изображений идёт");
    assert.strictEqual(run("galleryNavInFlight.size"), 1,
      "идущая навигация зарегистрирована для flush");
    // Переключение стартует, пока загрузка не завершена.
    deferredPut = deferred();
    const navSwitching = $("#library-select").onchange();
    await settle();
    assert.strictEqual(events.some(e => e.kind === "put"), false,
      "flush дожидается завершения идущей навигации");
    assert.strictEqual(events.some(e => e.kind === "switch"), false);
    assert.strictEqual(run("gallerySwitching"), true,
      "блокировка действует на всю операцию переключения");
    // Навигация завершается: хук обновляет якорь, debounced-сохранение
    // блокировано, flush продолжает ожидание.
    imagesGate.resolve(null);
    await volNav;
    await settle();
    assert.strictEqual(run("galleryNavInFlight.size"), 0,
      "цепочка навигации завершена и снята с учёта");
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "после завершения навигации flush отправляет сохранение");
    assert.strictEqual(events[0].json.order, "mtime");
    assert.strictEqual(events[0].json.volume_id, "vol-user",
      "payload содержит последнее полностью согласованное состояние");
    deferredPut.resolve({});
    await navSwitching;
    await settle();
    assert.strictEqual(events[1].kind, "switch");
    assert.strictEqual(windowStub.location.href, "http://127.0.0.1:8765/");
    imagesGate = null;
    console.log("ok - switching waits for an in-flight navigation before flushing (B2)");

    // K10: переключение во время первоначального восстановления: flush ждёт
    //      восстановления, payload содержит восстановленное состояние, а
    //      повторное сохранение под блокировкой не происходит.
    resetGallery();
    events.length = 0; apiCalls = []; managerCalls.length = 0;
    savedState = {
      version: 1, volume_id: "vol-user", root_id: null, prefix: "",
      view_mode: "all", order: "mtime", direction: "desc", status: "",
      q: "", anchor_image_id: null, anchor_offset_px: 0,
    };
    stateGate = deferred();
    imagesGate = null;
    windowStub.location.href = "";
    $("#library-select").value = "lib-B";
    const initialRestore = run("restoreGalleryState()");
    await settle();
    assert.strictEqual(run("galleryRestoreRunning"), true);
    deferredPut = deferred();
    const restoreSwitching = $("#library-select").onchange();
    await settle();
    assert.strictEqual(events.some(e => e.kind === "put"), false,
      "flush дожидается завершения первоначального восстановления");
    assert.strictEqual(events.some(e => e.kind === "switch"), false);
    assert.strictEqual(run("gallerySwitching"), true);
    // Восстановление завершается под блокировкой: состояние применено.
    stateGate.resolve(savedState);
    await initialRestore;
    await settle();
    assert.strictEqual(run("galleryRestored"), true);
    assert.strictEqual(run("gallerySaveReady"), true);
    assert.strictEqual(run("galleryRestorePromise"), null);
    assert.strictEqual(events.some(e => e.kind === "put"), true,
      "после восстановления flush отправляет сохранение");
    assert.strictEqual(events[0].json.volume_id, "vol-user",
      "payload содержит восстановленное состояние");
    assert.strictEqual(events[0].json.order, "mtime");
    assert.strictEqual(events[0].json.direction, "desc");
    deferredPut.resolve({});
    await restoreSwitching;
    await settle();
    assert.strictEqual(events[1].kind, "switch");
    assert.strictEqual(events.filter(e => e.kind === "put").length, 1,
      "восстановление под блокировкой не дублирует flush-сохранение");
    stateGate = null;
    console.log("ok - switching waits for the initial restore before flushing (B2)");

    // Восстанавливаем стабы.
    context.api = realApi;
    context.fetch = realFetch;
    documentStub.querySelectorAll = realQSA;
  }

  // ---------- L. сохранение активной вкладки для каждой библиотеки ----------
  {
    const settle = async (n = 12) => { for (let i = 0; i < n; i++) await tick(); };

    const realApiL = context.api;
    let savedState = null;
    let apiCalls = [];
    context.api = async (p, opts) => {
      const url = String(p);
      const method = (opts && opts.method) || "GET";
      apiCalls.push({ url, method, json: opts && opts.json });
      if (url === "/api/gallery/state") return savedState;
      if (url === "/api/volumes") {
        return { items: [{ id: "vol-1", label: "Vol 1", anchor: "G:\\", status: "online" }] };
      }
      if (url.startsWith("/api/volumes/") && url.endsWith("/roots")) {
        return { items: [{ id: "root-1", name: "collection", relative_path: "collection" }] };
      }
      if (url.startsWith("/api/images?")) return { items: [], total: 0 };
      if (url.startsWith("/api/jobs")) return { items: [], paused: false };
      return { items: [], total: 0 };
    };

    const stateFor = (tab, extra) => Object.assign({
      version: 1, volume_id: "vol-1", root_id: null, prefix: "",
      view_mode: "all", order: "name", direction: "asc", status: "",
      q: "", active_tab: tab, anchor_image_id: null, anchor_offset_px: 0,
    }, extra || {});

    // Имитация открытия приложения на библиотеке с сохранённым состоянием:
    // сбрасываем флаги сессии и заново выполняем восстановление вкладки
    // при загрузке страницы.
    const pageLoad = async state => {
      savedState = state;
      run("activeTab = 'volumes'; galleryTabTouched = false; galleryRestored = false;" +
          " gallerySaveReady = false; galleryRestoreRunning = false; galleryRestorePromise = null;" +
          " galleryTransitionDone = false; gallerySwitching = false;");
      run("G.volumeId = ''; G.rootId = ''; G.rootPath = ''; G.prefix = '';" +
          " G.direction = 'asc'; G.page = 1; G.viewMode = 'all'; G.total = 0;");
      await context.restoreInitialTab();
      await settle();
    };

    // L1: библиотека A → библиотека B → снова A; у каждой своя вкладка.
    await pageLoad(stateFor("jobs"));
    assert.strictEqual(run("activeTab"), "jobs",
      "возврат в библиотеку A открывает её сохранённую вкладку (задания)");
    assert.strictEqual(tabSections.find(s => s.id === "tab-jobs").hidden, false,
      "секция заданий отображается");
    assert.strictEqual(tabSections.find(s => s.id === "tab-volumes").hidden, true,
      "остальные секции скрыты");

    await pageLoad(stateFor("gallery"));
    assert.strictEqual(run("activeTab"), "gallery",
      "библиотека B открывает свою собственную вкладку (галерея)");
    await settle(20);
    assert.strictEqual(run("galleryRestored"), true,
      "возврат на вкладку галереи сразу восстанавливает галерею");

    await pageLoad(stateFor("jobs"));
    assert.strictEqual(run("activeTab"), "jobs",
      "повторный возврат в A не наследует вкладку B");

    // L2: нет сохранённого состояния, старого состояния без поля,
    //     неизвестное и неверное значение вкладки — дефолтная вкладка.
    await pageLoad(null);
    assert.strictEqual(run("activeTab"), "volumes",
      "нет сохранённого состояния — вкладка по умолчанию");

    const legacy = stateFor("jobs");
    delete legacy.active_tab;
    await pageLoad(legacy);
    assert.strictEqual(run("activeTab"), "volumes",
      "старое состояние без поля active_tab — вкладка по умолчанию");

    await pageLoad(stateFor("bogus"));
    assert.strictEqual(run("activeTab"), "volumes",
      "неизвестное значение вкладки — вкладка по умолчанию");

    await pageLoad(Object.assign(stateFor("jobs"), { active_tab: 42 }));
    assert.strictEqual(run("activeTab"), "volumes",
      "нестроковое значение вкладки — вкладка по умолчанию");

    // L3: payload несёт active_tab только после восстановления или явного
    //     переключения вкладки; дефолт при загрузке не затирает сохранённое.
    apiCalls = [];
    run("activeTab = 'volumes'; galleryTabTouched = false; galleryRestored = false;" +
        " G.volumeId = 'vol-1';");
    assert.strictEqual("active_tab" in context.galleryPayload(), false,
      "до восстановления payload не содержит вкладку");

    // Пользователь явно переключил вкладку — значение попадает в payload.
    const jobsBtn = navTabButtons.find(b => b.dataset.tab === "jobs");
    await jobsBtn.onclick();
    await settle();
    assert.strictEqual(run("activeTab"), "jobs");
    assert.strictEqual(run("galleryTabTouched"), true,
      "явное переключение вкладки фиксируется");
    assert.strictEqual(context.galleryPayload().active_tab, "jobs",
      "после переключения payload несёт новую вкладку");

    // После завершённого восстановления вкладка попадает в payload всегда.
    run("galleryRestored = true;");
    assert.strictEqual(context.galleryPayload().active_tab, "jobs",
      "после восстановления payload всегда содержит вкладку");

    // Переключение библиотек блокирует смену вкладки.
    run("gallerySwitching = true;");
    const volumesBtn = navTabButtons.find(b => b.dataset.tab === "volumes");
    await volumesBtn.onclick();
    assert.strictEqual(run("activeTab"), "jobs",
      "переключение библиотек блокирует переключение вкладок");
    run("gallerySwitching = false;");

    // L4: явное переключение пользователя важнее сохранённой вкладки:
    //     восстановление, запущенное после клика, его не затирает.
    await pageLoad(stateFor("jobs"));
    const galleryBtn = navTabButtons.find(b => b.dataset.tab === "gallery");
    await galleryBtn.onclick();   // touched=true; клик запускает восстановление
    await settle(20);
    assert.strictEqual(run("activeTab"), "gallery",
      "клик пользователя переключает вкладку, и восстановление его уважает");
    assert.strictEqual(run("galleryRestored"), true,
      "галерея после клика восстановлена");

    // Восстанавливаем стабы.
    context.api = realApiL;
  }

  console.log("ALL WEB APP CHECKS PASSED");
}

main().catch(err => {
  console.error((err && err.stack) || err);
  process.exit(1);
});