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

const documentStub = {
  querySelector: sel => elFor(sel),
  querySelectorAll: () => [],
  createElement: tag => makeEl("created:" + tag),
  addEventListener() {},
  body: makeEl("body"),
};

const defaultResponses = url =>
  String(url).startsWith("/api/auth/status")
    ? { auth_required: false, authenticated: true }
    : { items: [], total: 0 };

const context = vm.createContext({
  document: documentStub,
  window: { addEventListener() {} },
  fetch: async url => ({
    ok: true, status: 200, statusText: "OK",
    json: async () => defaultResponses(url),
  }),
  setInterval: () => 0,
  clearInterval: () => {},
  alert: () => {},
  console,
  URLSearchParams,
  Intl,
  Blob: class Blob {},
  URL: { createObjectURL: () => "blob:stub", revokeObjectURL() {} },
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

  // ---------- D. concurrent searches keep independent state ----------

  let pending = [];
  context.api = (p) => new Promise((resolve, reject) => {
    pending.push({ path: String(p), resolve, reject });
  });

  // D1. OCR and semantic interleaved: the later semantic answer wins even
  // though OCR resolves first; the stale OCR render must not replace it.
  pending = [];
  $("#ocr-q").value = "invoice";
  $("#semantic-q").value = "cat";
  $("#semantic-limit").value = "10";

  const pOcr = context.runOCRSearch();
  const pSem = context.runSemanticSearch();
  await tick();
  assert.strictEqual(pending.length, 2);
  assert.strictEqual($("#ocr-search").disabled, true);
  assert.strictEqual($("#semantic-search").disabled, true);
  assert.strictEqual($("#search-export").disabled, true);

  const semReq = pending.find(x => x.path.startsWith("/api/semantic/search"));
  semReq.resolve({
    items: [{ image_id: "a1", filename: "a1.png", relative_path: "a/a1.png", score: 0.91, source_verified: true }],
    total: 1,
  });
  await pSem;
  assert.match($("#semantic-status").textContent, /Семантический поиск · результатов: 1/);
  assert.strictEqual($("#semantic-search").disabled, false,
    "finished search unlocks its own button");
  assert.strictEqual($("#ocr-search").disabled, true,
    "still-running OCR keeps its button locked");

  const ocrReq = pending.find(x => x.path.startsWith("/api/ocr/search"));
  ocrReq.resolve({
    items: [{ image_id: "o1", filename: "o1.png", relative_path: "o/o1.png", text_content: "invoice", engine: "tesseract", language: "rus", confidence: 0.8, source_verified: true }],
    total: 1,
  });
  await pOcr;
  assert.match($("#semantic-status").textContent, /Семантический поиск · результатов: 1/,
    "stale-by-arrival OCR response must not overwrite the newer result");
  assert.strictEqual($("#ocr-search").disabled, false,
    "OCR button unlocks when its request settles");
  assert.strictEqual($("#image-query-search").disabled, false);
  console.log("ok - stale search response is discarded, buttons unlock");

  // D2. Two runs of the same search: the newest answer wins, the stale one
  // neither renders nor leaves the button locked.
  pending = [];
  $("#semantic-q").value = "old";
  const p1 = context.runSemanticSearch();
  $("#semantic-q").value = "new";
  const p2 = context.runSemanticSearch();
  await tick();
  assert.strictEqual(pending.length, 2);

  pending[0].resolve({
    items: [
      { image_id: "x1", filename: "x1.png", relative_path: "x/x1.png", score: 0.5, source_verified: true },
      { image_id: "x2", filename: "x2.png", relative_path: "x/x2.png", score: 0.4, source_verified: true },
    ],
    total: 2,
  });
  await p1;
  assert.strictEqual($("#semantic-status").textContent, "Ищу по изображениям…",
    "stale run of the same search must not render");

  pending[1].resolve({
    items: [{ image_id: "y1", filename: "y1.png", relative_path: "y/y1.png", score: 0.7, source_verified: true }],
    total: 1,
  });
  await p2;
  assert.strictEqual($("#semantic-status").textContent, "Семантический поиск · результатов: 1",
    "newest run renders and reports its own count");
  assert.strictEqual($("#semantic-search").disabled, false);
  console.log("ok - two runs of the same search keep the newest result");

  // D3. Clearing the search cancels an in-flight request.
  pending = [];
  $("#semantic-q").value = "cancel-me";
  const p3 = context.runSemanticSearch();
  $("#semantic-clear").onclick();
  pending[0].resolve({
    items: [{ image_id: "z1", filename: "z1.png", relative_path: "z/z1.png", score: 0.6, source_verified: true }],
    total: 1,
  });
  await p3;
  assert.strictEqual($("#semantic-status").textContent, "",
    "response arriving after clear must not render");
  assert.strictEqual($("#semantic-search").disabled, false);
  assert.strictEqual($("#ocr-search").disabled, false);
  console.log("ok - clear cancels an in-flight search");

  // D4. By-image search and OCR search interleaved.
  pending = [];
  $("#image-query-file").files = [{ name: "q.png", type: "image/png" }];
  $("#ocr-q").value = "abc";
  const pImg = context.runUploadedImageSearch();
  const pOcr2 = context.runOCRSearch();
  await tick();
  assert.strictEqual(pending.length, 2);

  const ocrReq2 = pending.find(x => x.path.startsWith("/api/ocr/search"));
  ocrReq2.resolve({ items: [], total: 0 });
  await pOcr2;
  assert.strictEqual($("#semantic-status").textContent, "Поиск по OCR · результатов: 0");
  assert.strictEqual($("#ocr-search").disabled, false);
  assert.strictEqual($("#image-query-search").disabled, true);

  const imgReq = pending.find(x => x.path.startsWith("/api/semantic/by-image"));
  imgReq.resolve({ items: [], total: 0 });
  await pImg;
  assert.strictEqual($("#semantic-status").textContent, "Поиск по OCR · результатов: 0",
    "late by-image response must not overwrite the newer OCR result");
  assert.strictEqual($("#image-query-search").disabled, false);
  console.log("ok - by-image and OCR searches stay independent");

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
  const card = makeEl("card");
  card.dataset = { imageId: encodeURIComponent("a9") };
  const box = $("#semantic-results");
  box.querySelectorAll = sel => (sel === ".semantic-open" ? [card] : []);
  context.renderSearchResults(
    [{ image_id: "a9", filename: "a9.png", relative_path: "seven/deep/a9.png", score: 0.5, source_verified: true }],
    "semantic",
  );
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

  console.log("ALL WEB APP CHECKS PASSED");
}

main().catch(err => {
  console.error((err && err.stack) || err);
  process.exit(1);
});