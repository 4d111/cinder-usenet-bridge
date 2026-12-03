const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const script = fs.readFileSync(path.join(__dirname, "../extension/usenet-bridge.js"), "utf8");

function load(responder) {
  const calls = [];
  const context = {
    setTimeout: (fn) => fn(),
    Date,
    cinder: {
      store: { get: async (id) => id === "bridge_url" ? "http://192.168.1.20:8787" : id === "acknowledge_download" ? "true" : null },
      secureStore: { get: async () => "secret" },
      fetch: async (url, options) => { calls.push({ url, options }); return responder(url, options); }
    }
  };
  vm.createContext(context);
  vm.runInContext(script, context);
  return { source: context.__cinderExport, calls };
}

const release = {
  id: "a".repeat(40), title: "Example Book", url: "/v1/releases/" + "a".repeat(40) + "/download",
  contentType: "ebook", source: "Example Indexer", size: 1024
};

test("search keeps secrets out of results and maps direct relative download URLs", async () => {
  const h = load(async () => ({ status: 200, data: JSON.stringify([release]) }));
  const results = await h.source.search("book", 1);
  assert.equal(results[0].id, release.id);
  assert.equal(results[0].url, release.url);
  assert.equal(results[0].format, "ebook");
  assert.equal(results[0].formatLabel, "EBOOK");
  assert.equal(h.source._item({ ...release, format: "epub" }).format, "epub");
  assert.equal(h.source._item({ ...release, format: "pdf" }).formatLabel, "PDF");
  assert.equal(h.calls[0].options.headers.Authorization, "Bearer secret");
  assert.doesNotMatch(JSON.stringify(results), /secret|apikey/i);
});

test("combined searches interleave audiobooks before applying the result limit", async () => {
  const items = Array.from({ length: 12 }, (_, index) => ({ ...release, id: String(index).padStart(40, "0") }));
  items.splice(2, 0, { ...release, id: "b".repeat(40), contentType: "audiobook" });
  const h = load(async () => ({ status: 200, data: items }));
  const results = await h.source.search("book", 1);
  assert.equal(results[0].contentType, "ebook");
  assert.equal(results[1].contentType, "audiobook");
  assert.equal(results.length, 13);
  assert.equal(h.source.downloadResults.limit, 40);
  assert.ok(h.source.getSettings().some(item => item.id === "result_limit"));
});

test("rejects unrelated, torrent, or malformed bridge results", async () => {
  const h = load(async () => ({ status: 200, data: { hits: [] } }));
  for (const patch of [{ id: "bad" }, { url: "https://unrelated.example/file" }, { contentType: "movie" }]) {
    assert.equal(h.source._item({ ...release, ...patch }), null);
  }
  await assert.rejects(h.source.search("book"), /unsupported result list/);
});

test("completed ebook resolves to direct bridge URL with no debrid fields", async () => {
  const h = load(async () => ({ status: 200, data: {
    id: "b".repeat(32), status: "ready", url: "/v1/file/" + "t".repeat(43), fileName: "Book.epub", fileSize: 123
  } }));
  const result = await h.source.resolve({ id: release.id });
  assert.equal(result.url, "http://192.168.1.20:8787/v1/file/" + "t".repeat(43));
  assert.equal(result.fileName, "Book.epub");
  assert.equal(result.debridLink, undefined);
  assert.equal(h.calls.filter(call => call.url.endsWith("/acknowledge")).length, 1);
  const acknowledgment = h.calls.find(call => call.url.endsWith("/acknowledge"));
  assert.equal(acknowledgment.options.method, "POST");
  assert.equal(acknowledgment.url, "http://192.168.1.20:8787/v1/jobs/" + "b".repeat(32) + "/acknowledge");
});

test("audiobooks preserve ordered tracks", async () => {
  const h = load(async () => ({ status: 200, data: { id: "b".repeat(32), status: "ready", audioFiles: [
    { url: "/v1/file/" + "a".repeat(43), name: "01.mp3" },
    { url: "/v1/file/" + "b".repeat(43), name: "02.mp3" }
  ] } }));
  const result = await h.source.resolve({ id: release.id });
  assert.deepEqual(JSON.parse(JSON.stringify(result.audioFiles.map(file => file.name))), ["01.mp3", "02.mp3"]);
  assert.equal(result.audioFiles[1].url, "http://192.168.1.20:8787/v1/file/" + "b".repeat(43));
});

test("failed service errors surface and localhost is rejected", async () => {
  let h = load(async () => ({ status: 409, data: { error: "SABnzbd failed" } }));
  await assert.rejects(h.source.resolve({ id: release.id }), /SABnzbd failed/);
  const context = { cinder: { store: { get: async () => "http://localhost:8787" }, secureStore: { get: async () => "secret" } } };
  vm.createContext(context); vm.runInContext(script, context);
  await assert.rejects(context.__cinderExport.search("book"), /LAN IP/);
});
