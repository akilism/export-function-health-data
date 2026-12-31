// Function Health in-browser exporter (zero external dependencies, zero Playwright).
// Inspect this script, then run it in Chrome DevTools Console while signed into
// https://my.functionhealth.com. Useful when your account uses "Continue with Google"
// (which blocks automated Playwright browsers) or when you prefer not to install Playwright.
//
// Security & limits:
// - Runs only on https://my.functionhealth.com (exact origin check)
// - Calls only the 4 official Function Health API routes on member-app-mid.functionhealth.com
//   with redirect: "error"; your session token is sent only as Authorization to those endpoints
//   and is never written into the ZIP bundle
// - Enforces shared archive limits matching import_bundle.py (max 1,000 ZIP entries / 996 PDFs,
//   512 MiB total uncompressed size) before writing
// - Produces an UNENCRYPTED, sensitive local ZIP (`function-health-raw-export.zip`) containing
//   your full Function Health API payloads and lab PDFs; store and delete it carefully.

(async () => {
  const APP_ORIGIN = "https://my.functionhealth.com";
  const API_BASE = "https://member-app-mid.functionhealth.com/api/v1";
  const BUNDLE_FORMAT = "function-health-raw-bundle-v1";
  const MAX_ZIP_ENTRIES = 1000;
  const RESERVED_ENTRIES = 4; // 3 raw JSON files + bundle_meta.json
  const MAX_DOCUMENTS = MAX_ZIP_ENTRIES - RESERVED_ENTRIES;
  const MAX_TOTAL_BYTES = 512 * 1024 * 1024; // 512 MiB
  const REQUEST_TIMEOUT_MS = 120000;

  if (window.location.origin !== APP_ORIGIN) {
    throw new Error(`Open ${APP_ORIGIN} first (current origin: ${window.location.origin}).`);
  }

  const readToken = () => {
    try {
      const raw = localStorage.getItem("userData");
      return raw ? JSON.parse(raw).idToken || null : null;
    } catch {
      return null;
    }
  };

  if (!readToken()) {
    throw new Error("No Function Health session token found in localStorage. Sign in on my.functionhealth.com first.");
  }

  const enc = new TextEncoder();

  // Standard CRC-32 table for valid ZIP (STORE method 0, deterministic 1980-01-01 timestamp)
  const crcTable = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    crcTable[i] = c >>> 0;
  }
  const crc32 = (bytes) => {
    let c = 0xffffffff;
    for (let i = 0; i < bytes.length; i++) c = crcTable[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  };

  const buildZipBlob = (entries) => {
    if (entries.length > MAX_ZIP_ENTRIES) {
      throw new Error(`Archive exceeds maximum entry limit (${MAX_ZIP_ENTRIES}).`);
    }
    const seenNames = new Set();
    let totalPayloadBytes = 0;
    for (const { name, bytes } of entries) {
      if (seenNames.has(name)) {
        throw new Error(`Duplicate ZIP entry name: ${name}`);
      }
      seenNames.add(name);
      totalPayloadBytes += bytes.length;
      if (totalPayloadBytes > MAX_TOTAL_BYTES) {
        throw new Error(`Archive exceeds maximum size limit (${MAX_TOTAL_BYTES} bytes).`);
      }
    }

    const DOS_TIME = 0x0000; // 00:00:00
    const DOS_DATE = 0x0021; // 1980-01-01 (valid ZIP epoch date)
    const localParts = [];
    const centralParts = [];
    let offset = 0;

    for (const { name, bytes } of entries) {
      const nameBytes = enc.encode(name);
      const crc = crc32(bytes);
      const size = bytes.length;

      const lh = new ArrayBuffer(30);
      const lv = new DataView(lh);
      lv.setUint32(0, 0x04034b50, true);
      lv.setUint16(4, 20, true);
      lv.setUint16(6, 0x0800, true); // UTF-8 filename flag
      lv.setUint16(8, 0, true);      // STORE (no compression)
      lv.setUint16(10, DOS_TIME, true);
      lv.setUint16(12, DOS_DATE, true);
      lv.setUint32(14, crc, true);
      lv.setUint32(18, size, true);
      lv.setUint32(22, size, true);
      lv.setUint16(26, nameBytes.length, true);
      localParts.push(new Uint8Array(lh), nameBytes, bytes);

      const ch = new ArrayBuffer(46);
      const cv = new DataView(ch);
      cv.setUint32(0, 0x02014b50, true);
      cv.setUint16(4, 20, true);
      cv.setUint16(6, 20, true);
      cv.setUint16(8, 0x0800, true);
      cv.setUint16(10, 0, true);
      cv.setUint16(12, DOS_TIME, true);
      cv.setUint16(14, DOS_DATE, true);
      cv.setUint32(16, crc, true);
      cv.setUint32(20, size, true);
      cv.setUint32(24, size, true);
      cv.setUint16(28, nameBytes.length, true);
      cv.setUint32(42, offset, true);
      centralParts.push(new Uint8Array(ch), nameBytes);

      offset += 30 + nameBytes.length + size;
    }

    let centralSize = 0;
    for (const p of centralParts) centralSize += p.length;

    const eocd = new ArrayBuffer(22);
    const ev = new DataView(eocd);
    ev.setUint32(0, 0x06054b50, true);
    ev.setUint16(8, entries.length, true);
    ev.setUint16(10, entries.length, true);
    ev.setUint32(12, centralSize, true);
    ev.setUint32(16, offset, true);

    return new Blob([...localParts, ...centralParts, new Uint8Array(eocd)], {
      type: "application/zip",
    });
  };

  // Note: Cross-origin CORS can expose compressed Content-Length while hiding Content-Encoding,
  // so we rely on Fetch's complete arrayBuffer() stream + strict HTTP 200 rather than comparing
  // decoded byte length against Content-Length.
  const fetchApi = async (route, { method = "GET", body = null } = {}) => {
    for (let attempt = 0; attempt < 3; attempt++) {
      const token = readToken();
      if (!token) throw new Error(`Session expired while requesting ${route}`);
      const headers = { Authorization: `Bearer ${token}` };
      const init = {
        method,
        credentials: "include",
        redirect: "error",
        headers,
      };
      if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
        init.signal = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
      }
      if (body !== null) {
        headers["Content-Type"] = "application/json";
        init.body = JSON.stringify(body);
      }
      const r = await fetch(`${API_BASE}${route}`, init);
      if ((r.status === 429 || r.status >= 500) && attempt < 2) {
        await new Promise((res) => setTimeout(res, 1000 * (2 ** attempt)));
        continue;
      }
      // Require complete HTTP 200 (reject HTTP 206 Partial Content and other non-200 codes)
      if (r.status !== 200) {
        throw new Error(`${route} -> HTTP ${r.status}`);
      }
      const buf = await r.arrayBuffer();
      return {
        status: r.status,
        contentType: r.headers.get("content-type") || "",
        bytes: new Uint8Array(buf),
      };
    }
    throw new Error(`${route} -> failed after retries`);
  };

  const isPlainObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

  const dec = new TextDecoder("utf-8", { fatal: true });
  const entries = [];
  let runningBytes = 0;

  const pushEntry = (name, bytes) => {
    if (entries.length + 1 > MAX_ZIP_ENTRIES) {
      throw new Error(`Archive exceeds maximum entry limit (${MAX_ZIP_ENTRIES}).`);
    }
    runningBytes += bytes.length;
    if (runningBytes > MAX_TOTAL_BYTES) {
      throw new Error(`Archive exceeds maximum size limit (${MAX_TOTAL_BYTES} bytes).`);
    }
    entries.push({ name, bytes });
  };

  console.log("[FH Export] Fetching biomarkers (/results-report)...");
  const reportRes = await fetchApi("/results-report");
  JSON.parse(dec.decode(reportRes.bytes));
  pushEntry("raw/results-report.json", reportRes.bytes);

  console.log("[FH Export] Fetching clinician notes (/notes)...");
  const notesRes = await fetchApi("/notes");
  JSON.parse(dec.decode(notesRes.bytes));
  pushEntry("raw/notes.json", notesRes.bytes);

  console.log("[FH Export] Fetching lab report index (/results)...");
  const resultsRes = await fetchApi("/results");
  const resultsParsed = JSON.parse(dec.decode(resultsRes.bytes));
  pushEntry("raw/results.json", resultsRes.bytes);

  const resultList = Array.isArray(resultsParsed)
    ? resultsParsed
    : (isPlainObject(resultsParsed) && Array.isArray(resultsParsed.data) ? resultsParsed.data : null);
  if (resultList === null) {
    throw new Error("Unexpected /results response structure.");
  }

  // Mirror export_reports.inspect_results(): skip non-object records/documents while
  // preserving exact original (recIdx, docIdx) indices and truthy string location fallback.
  const queue = [];
  let malformedDocuments = 0;
  for (let recIdx = 0; recIdx < resultList.length; recIdx++) {
    const rec = resultList[recIdx];
    if (!isPlainObject(rec)) {
      malformedDocuments++;
      continue;
    }
    const urls = rec.urls;
    if (urls === null || urls === undefined) {
      continue;
    }
    if (!Array.isArray(urls)) {
      malformedDocuments++;
      continue;
    }
    for (let docIdx = 0; docIdx < urls.length; docIdx++) {
      const doc = urls[docIdx];
      if (!isPlainObject(doc)) {
        malformedDocuments++;
        continue;
      }
      const urlVal = typeof doc.url === "string" ? doc.url : "";
      const locVal = typeof doc.location === "string" ? doc.location : "";
      queue.push({
        recIdx,
        docIdx,
        location: urlVal || locVal,
      });
    }
  }

  if (queue.length > MAX_DOCUMENTS) {
    throw new Error(
      `Account lists ${queue.length} lab documents, exceeding the ${MAX_DOCUMENTS}-document archive limit.`
    );
  }

  console.log(`[FH Export] Downloading ${queue.length} lab report document(s)...`);
  const downloadsMeta = [];
  let okCount = 0;
  let failCount = 0;

  for (let i = 0; i < queue.length; i++) {
    const item = queue[i];
    if (!item.location) {
      failCount++;
      downloadsMeta.push({
        index: i,
        recIdx: item.recIdx,
        docIdx: item.docIdx,
        location: "",
        ok: false,
        error: "missing_location",
      });
      continue;
    }

    const bundlePath = `pdfs/doc_${String(i).padStart(4, "0")}.bin`;
    let dl;
    try {
      dl = await fetchApi("/result", { method: "POST", body: { location: item.location } });
      if (dl.bytes.length === 0) {
        throw new Error("empty document response (0 bytes)");
      }
    } catch (err) {
      failCount++;
      downloadsMeta.push({
        index: i,
        recIdx: item.recIdx,
        docIdx: item.docIdx,
        location: item.location,
        ok: false,
        error: String(err?.message || "download_failed"),
      });
      console.error(`[FH Export] [${i + 1}/${queue.length}] FAILED (${String(err?.message || "error")})`);
      continue;
    }

    pushEntry(bundlePath, dl.bytes);
    okCount++;
    downloadsMeta.push({
      index: i,
      recIdx: item.recIdx,
      docIdx: item.docIdx,
      location: item.location,
      bundlePath,
      httpStatus: dl.status,
      contentType: dl.contentType,
      bytes: dl.bytes.length,
      ok: true,
    });
    console.log(`[FH Export] [${i + 1}/${queue.length}] OK (${dl.bytes.length.toLocaleString()} bytes)`);
  }

  const bundleMeta = {
    format: BUNDLE_FORMAT,
    exportedAtUtc: new Date().toISOString(),
    origin: APP_ORIGIN,
    apiBase: API_BASE,
    maxZipEntries: MAX_ZIP_ENTRIES,
    maxTotalBytes: MAX_TOTAL_BYTES,
    expectedDocuments: queue.length,
    downloadedDocuments: okCount,
    failedDocuments: failCount,
    malformedDocuments,
    downloads: downloadsMeta,
  };
  pushEntry("bundle_meta.json", enc.encode(JSON.stringify(bundleMeta, null, 2) + "\n"));

  const zipBlob = buildZipBlob(entries);
  const url = URL.createObjectURL(zipBlob);
  const filename = "function-health-raw-export.zip";

  if (typeof window.__cleanupFunctionHealthZip === "function") {
    try { window.__cleanupFunctionHealthZip(); } catch {}
  }

  const triggerDownload = () => {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  };
  const cleanup = () => {
    URL.revokeObjectURL(url);
    delete window.__downloadFunctionHealthZip;
    delete window.__cleanupFunctionHealthZip;
  };

  window.__downloadFunctionHealthZip = triggerDownload;
  window.__cleanupFunctionHealthZip = cleanup;
  triggerDownload();
  console.log(
    `[FH Export] Initiated download of ${filename} (${zipBlob.size.toLocaleString()} bytes; ${okCount}/${queue.length} PDFs` +
    (failCount ? `, ${failCount} failed` : "") +
    (malformedDocuments ? `, ${malformedDocuments} malformed` : "") +
    `). If your browser did not save it, run window.__downloadFunctionHealthZip(); when saved, run window.__cleanupFunctionHealthZip() to release memory.`
  );
})();
