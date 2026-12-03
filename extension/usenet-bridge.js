// Prowlarr + SABnzbd through your authenticated local bridge. No debrid.
var UsenetBridge = {
  id: "usenet-bridge",
  name: "Usenet Bridge",
  version: "1.2.2",
  icon: "server-outline",
  language: "Multilingual",
  description: "Search Prowlarr indexers and download completed files from your SABnzbd server.",
  contentType: "books",
  contentTypes: ["ebook", "audiobook", "comic", "manga", "magazine"],
  excludeFromDefaultMetadataProviders: true,
  debridSupport: "none",
  debridDescription: "No debrid required. Uses your Prowlarr and SABnzbd bridge.",
  capabilities: {
    search: true,
    discover: true,
    download: false,
    resolve: true,
    resolveOnDownload: true,
    searchDownloads: true,
    bookChapters: false,
    manga: false,
    audioStreaming: false
  },
  downloadResults: { order: "source", limit: 40 },
  _sections: [
    { id: "ebook", title: "Latest Ebooks", icon: "book-outline" },
    { id: "audiobook", title: "Latest Audiobooks", icon: "headset-outline" },
    { id: "comic", title: "Latest Comics", icon: "albums-outline" },
    { id: "manga", title: "Latest Manga & Manhwa", icon: "images-outline" },
    { id: "magazine", title: "Latest Magazines", icon: "newspaper-outline" }
  ]
};

UsenetBridge._text = function(value) {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
};

UsenetBridge._setting = async function(id, secure) {
  var store = secure ? cinder.secureStore : cinder.store;
  if (!store || typeof store.get !== "function") return "";
  try { return this._text(await store.get(id)); } catch (_) { return ""; }
};

UsenetBridge._config = async function() {
  var base = (await this._setting("bridge_url", false)).replace(/\/+$/, "");
  var key = await this._setting("bridge_api_key", true);
  if (!base || !key) throw new Error("Set Bridge URL and Bridge API Key in the Usenet Bridge extension settings.");
  if (!/^https?:\/\/[a-z0-9.-]+(?::\d+)?(?:\/[a-z0-9._~!$&'()*+,;=:@%-]*)?$/i.test(base)) {
    throw new Error("Bridge URL must be a local HTTP or HTTPS address, for example http://192.168.1.20:8787");
  }
  if (base.indexOf("localhost") >= 0 || base.indexOf("127.0.0.1") >= 0) {
    throw new Error("Use your computer's LAN IP, not localhost. Cinder cannot reach the server inside its own device.");
  }
  return { base: base, key: key };
};

UsenetBridge._json = async function(path, options) {
  var config = await this._config();
  var response;
  try {
    response = await cinder.fetch(config.base + path, {
      method: (options && options.method) || "GET",
      headers: { Accept: "application/json", Authorization: "Bearer " + config.key },
      timeout: (options && options.timeout) || 20000,
      body: options && options.body
    });
  } catch (_) {
    throw new Error("Could not reach your Usenet bridge. Check the URL and that Docker is running.");
  }
  var data = response && response.data;
  if (data && typeof data === "object") {
    if (data.status && data.data !== undefined) data = data.data;
  }
  if (typeof data === "string") {
    try { data = JSON.parse(data); } catch (_) {
      var preview = data.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim().slice(0, 120);
      throw new Error("The bridge returned non-JSON content (HTTP " + (response ? response.status : 0) + ")" + (preview ? ": " + preview : "."));
    }
  }
  if (!response || response.status < 200 || response.status >= 300) {
    throw new Error((data && data.error) || "The bridge returned HTTP " + (response ? response.status : 0) + ".");
  }
  return data;
};

UsenetBridge._page = function(page) {
  var n = Number(page);
  return isFinite(n) && n > 1 ? Math.min(100, Math.floor(n)) : 1;
};

UsenetBridge._size = function(bytes) {
  if (!(bytes > 0)) return undefined;
  var units = ["B", "KB", "MB", "GB", "TB"], power = Math.min(4, Math.floor(Math.log(bytes) / Math.log(1024)));
  return (bytes / Math.pow(1024, power)).toFixed(power ? 1 : 0) + " " + units[power];
};

UsenetBridge._format = function(row) {
  var value = this._text(row.format).toLowerCase();
  var allowed = ["epub", "pdf", "mobi", "azw3", "cbz", "cbr", "m4b", "mp3", "m4a", "flac", "ogg", "opus", "aac", "wav", "zip", "rar"];
  if (allowed.indexOf(value) >= 0) return value;
  return row.contentType;
};

UsenetBridge._item = function(row) {
  if (!row || !/^[a-f0-9]{40}$/.test(String(row.id || "")) || !this._text(row.title)) return null;
  if (row.contentType !== "ebook" && row.contentType !== "audiobook" && row.contentType !== "comic" && row.contentType !== "manga" && row.contentType !== "magazine") return null;
  if (!/^(?:\/v1\/releases\/[a-f0-9]{40}\/download|usenet:[a-f0-9]{40})$/.test(String(row.url || ""))) return null;
  var result = {
    id: row.id,
    title: this._text(row.title).slice(0, 1000),
    url: row.url,
    source: this._text(row.source) || "Prowlarr",
    format: this._format(row),
    formatLabel: this._format(row).toUpperCase(),
    contentType: row.contentType,
    contentTypes: [row.contentType],
    date: row.date,
    availability: typeof row.availability === "number" ? row.availability : undefined,
    availabilityLabel: "Grabs",
    extra: { mediaKind: row.contentType, protocol: "usenet", debridRequired: false }
  };
  var bytes = row.size || row.extra && row.extra.sizeBytes;
  if (typeof bytes === "number" && bytes > 0) result.size = this._size(bytes);
  return result;
};

UsenetBridge._interleave = function(items, kind) {
  if (kind !== "all") return items;
  var groups = {};
  items.forEach(function(item) {
    if (!groups[item.contentType]) groups[item.contentType] = [];
    groups[item.contentType].push(item);
  });
  var types = Object.keys(groups), mixed = [], added = 0;
  while (added < items.length) {
    types.forEach(function(type) {
      if (groups[type].length) { mixed.push(groups[type].shift()); added++; }
    });
  }
  return mixed;
};

UsenetBridge._search = async function(query, page, kind) {
  var path = "/v1/search?query=" + encodeURIComponent(this._text(query).slice(0, 200)) + "&page=" + this._page(page) + "&kind=" + encodeURIComponent(kind);
  var data = await this._json(path, { timeout: 70000 });
  if (!Array.isArray(data)) throw new Error("The bridge returned an unsupported result list.");
  var results = [], seen = {};
  for (var i = 0; i < data.length; i++) {
    var item = this._item(data[i]);
    if (item && !seen[item.id]) { seen[item.id] = true; results.push(item); }
  }
  var limit = Math.max(5, Math.min(200, Number(await this._setting("result_limit", false)) || 40));
  return this._interleave(results, kind).slice(0, limit);
};

UsenetBridge.search = async function(query, page) {
  var kind = await this._setting("media_kind", false) || "all";
  return this._search(query, page, kind);
};

UsenetBridge.getDiscoverSections = async function() { return this._sections; };

UsenetBridge.getDiscoverItems = function(section, page) {
  return this._sections.some(function(item) { return item.id === section; }) ? this._search(section === "audiobook" ? "audiobook" : "", page, section) : Promise.resolve([]);
};

UsenetBridge.getBookDetails = async function(id) {
  var results = await this._search("", 1, "all");
  for (var i = 0; i < results.length; i++) if (results[i].id === id) return results[i];
  throw new Error("This release is no longer in the recent list. Search for it again.");
};

UsenetBridge._absolute = async function(url) {
  var config = await this._config();
  if (typeof url !== "string" || !/^\/v1\/file\/[A-Za-z0-9_-]{32,64}$/.test(url)) throw new Error("The bridge returned an invalid file link.");
  return config.base + url;
};

UsenetBridge._ready = async function(job) {
  if (job.status === "failed" || job.status === "expired") throw new Error(job.error || "SABnzbd could not complete this release.");
  if (job.status !== "ready") return null;
  if (Array.isArray(job.audioFiles) && job.audioFiles.length) {
    await this._acknowledge(job.id);
    var files = [];
    for (var i = 0; i < job.audioFiles.length; i++) {
      var file = job.audioFiles[i];
      files.push({ url: await this._absolute(file.url), name: this._text(file.name) || ("Track " + (i + 1)), title: this._text(file.title) || ("Track " + (i + 1)) });
    }
    return { audioFiles: files };
  }
  if (job.url) {
    var url = await this._absolute(job.url);
    await this._acknowledge(job.id);
    return { url: url, fileName: this._text(job.fileName) || "Download", fileSize: typeof job.fileSize === "number" ? job.fileSize : undefined };
  }
  if (job.files && job.files.length) {
    throw new Error("This release has multiple files. Choose File Index in extension settings: " + job.files.map(function(file) {
      return file.index + " = " + file.name + " (" + String(file.format).toUpperCase() + ")";
    }).join("; "));
  }
  throw new Error("The completed release contains no supported files.");
};

UsenetBridge._acknowledge = async function(jobId) {
  var enabled = await this._setting("acknowledge_download", false);
  if (enabled !== "true" && enabled !== true) return;
  try {
    await this._json("/v1/jobs/" + jobId + "/acknowledge", { method: "POST", timeout: 10000, body: {} });
  } catch (error) {
    if (cinder.warn) cinder.warn("Download acknowledgment failed:", String(error));
  }
};

UsenetBridge.resolve = async function(item) {
  if (!item || !/^[a-f0-9]{40}$/.test(String(item.id || ""))) throw new Error("Invalid release. Search again.");
  var deadline = Date.now() + 110000;
  var job;
  for (;;) {
    var fileIndex = await this._setting("file_index", false);
    var suffix = fileIndex ? "?file=" + encodeURIComponent(fileIndex) : "";
    job = await this._json("/v1/releases/" + item.id + "/download" + suffix, { timeout: 70000 });
    if (!job || !/^[a-f0-9]{32}$/.test(String(job.id || ""))) throw new Error("The bridge returned an invalid download job.");
    var ready = await this._ready(job);
    if (ready) return ready;
    if (Date.now() >= deadline) throw new Error("SABnzbd is still downloading this release. Select it again shortly to continue.");
    await new Promise(function(done) { setTimeout(done, Math.min(5000, deadline - Date.now())); });
  }
};

UsenetBridge.testConnection = async function() {
  var data = await this._json("/v1/ping", { timeout: 15000 });
  return !!(data && data.ok);
};

UsenetBridge.getSettings = function() {
  return [
    { id: "bridge_url", label: "Bridge URL", type: "text", placeholder: "http://192.168.1.20:8787", description: "Your computer's LAN IP, not localhost." },
    { id: "bridge_api_key", label: "Bridge API Key", type: "password", placeholder: "The BRIDGE_API_KEY from .env" },
    { id: "file_index", label: "File Index", type: "text", defaultValue: "", placeholder: "Blank = automatic; 0 = first file", description: "Optional for multi-file releases. The error after completion lists available file indexes." },
    { id: "result_limit", label: "Result Limit", type: "select", defaultValue: "40", options: [
      { label: "20 results", value: "20" }, { label: "40 results", value: "40" },
      { label: "60 results", value: "60" }, { label: "100 results", value: "100" }, { label: "200 results", value: "200" }
    ], subtitle: "Combined searches interleave media types so ebooks do not hide audiobooks." },
    { id: "acknowledge_download", label: "Acknowledge Download", type: "toggle", defaultValue: "false", subtitle: "Confirm a usable direct file/track list was returned. Required if the bridge's DELETE_AFTER_DOWNLOAD option is enabled." },
    { id: "media_kind", label: "Search Content", type: "select", defaultValue: "all", options: [
      { label: "All supported media", value: "all" }, { label: "Ebooks only", value: "ebook" },
      { label: "Audiobooks only", value: "audiobook" }, { label: "Comics only", value: "comic" },
      { label: "Manga / Manhwa only", value: "manga" }, { label: "Magazines only", value: "magazine" }
    ] },
    { id: "download_info", label: "No Debrid Required", type: "label", subtitle: "Prowlarr searches your Usenet indexers. SABnzbd downloads and extracts releases; the bridge serves completed files directly to Cinder." }
  ];
};

__cinderExport = UsenetBridge;
