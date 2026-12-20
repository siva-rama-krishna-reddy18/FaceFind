/*
 * FaceFind face-scanning sidecar.
 *
 * Why this exists
 * ---------------
 * Guest selfies are embedded in the browser by @vladmandic/face-api. A photo that
 * arrives from Google Drive never touches a browser, so the server has to produce
 * descriptors that land in the SAME 128-dimension space - otherwise a guest's
 * selfie will not match the photos they are actually in.
 *
 * The only dependable way to guarantee that is to run the identical model with
 * identical pre-processing. So this sidecar loads the same package version, the
 * same three nets, and the same SsdMobilenetv1Options({ minConfidence: 0.5 }) that
 * static/face.js uses in the browser. A Python re-implementation (dlib, ONNX, ...)
 * would embed into a near-but-not-identical space, and at the 0.5 match threshold
 * "near" is the difference between finding a guest and not finding them.
 *
 * It runs on the WASM backend with @napi-rs/canvas: both ship prebuilt, so there
 * is no native compiler step (tfjs-node and node-canvas both need MSVC/GTK and
 * will not build on a stock Windows machine).
 *
 * Protocol:
 *   POST /scan   raw image bytes  -> { faces: [[128 floats], ...], ms, width, height }
 *   GET  /health                  -> { ok: true, ready: bool }
 */
"use strict";

const http = require("http");
const fs = require("fs");
const path = require("path");

const tf = require("@tensorflow/tfjs");
const wasmBackend = require("@tensorflow/tfjs-backend-wasm");
const faceapi = require("@vladmandic/face-api/dist/face-api.node-wasm.js");
const { Canvas, Image, ImageData, createCanvas, loadImage } = require("@napi-rs/canvas");

const PORT = Number(process.env.SCANNER_PORT || 5100);
const HOST = process.env.SCANNER_HOST || "127.0.0.1";
const MODEL_DIR = process.env.SCANNER_MODEL_DIR || path.join(__dirname, "models");
const MAX_BYTES = Number(process.env.SCANNER_MAX_BYTES || 40 * 1024 * 1024);

// Same package version the browser loads from the CDN, so the weights are identical.
const MODEL_CDN = "https://cdn.jsdelivr.net/npm/@vladmandic/face-api@1.7.15/model/";
const MODEL_FILES = [
  "ssd_mobilenetv1_model-weights_manifest.json",
  "ssd_mobilenetv1_model.bin",
  "face_landmark_68_model-weights_manifest.json",
  "face_landmark_68_model.bin",
  "face_recognition_model-weights_manifest.json",
  "face_recognition_model.bin",
];

// static/face.js downscales to a 1600px long edge before detecting. Match it, so the
// detector sees the same pixels the browser would have seen for the same photo.
const MAX_SIDE = Number(process.env.SCANNER_MAX_SIDE || 1600);

let ready = false;

async function ensureModels() {
  fs.mkdirSync(MODEL_DIR, { recursive: true });
  for (const name of MODEL_FILES) {
    const dest = path.join(MODEL_DIR, name);
    if (fs.existsSync(dest) && fs.statSync(dest).size > 0) continue;
    process.stdout.write(`scanner: fetching ${name} ... `);
    const res = await fetch(MODEL_CDN + name);
    if (!res.ok) throw new Error(`could not fetch ${name}: HTTP ${res.status}`);
    fs.writeFileSync(dest, Buffer.from(await res.arrayBuffer()));
    console.log("ok");
  }
}

async function boot() {
  wasmBackend.setWasmPaths(
    path.join(__dirname, "node_modules", "@tensorflow", "tfjs-backend-wasm", "dist") + path.sep
  );
  await tf.setBackend("wasm");
  await tf.ready();

  // face-api expects browser globals; hand it the napi-rs equivalents.
  faceapi.env.monkeyPatch({
    Canvas, Image, ImageData,
    createCanvasElement: () => createCanvas(1, 1),
    createImageElement: () => new Image(),
  });

  await ensureModels();
  await faceapi.nets.ssdMobilenetv1.loadFromDisk(MODEL_DIR);
  await faceapi.nets.faceLandmark68Net.loadFromDisk(MODEL_DIR);
  await faceapi.nets.faceRecognitionNet.loadFromDisk(MODEL_DIR);
  ready = true;
  console.log(`scanner: ready (backend=${tf.getBackend()}, tfjs=${tf.version.tfjs})`);
}

const detectorOptions = () => new faceapi.SsdMobilenetv1Options({ minConfidence: 0.5 });

async function describe(buffer) {
  const img = await loadImage(buffer);
  const scale = Math.min(1, MAX_SIDE / Math.max(img.width, img.height));
  const w = Math.max(1, Math.round(img.width * scale));
  const h = Math.max(1, Math.round(img.height * scale));
  const canvas = createCanvas(w, h);
  const ctx = canvas.getContext("2d");
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = process.env.SCANNER_SMOOTHING || "high";
  ctx.drawImage(img, 0, 0, w, h);

  const results = await faceapi
    .detectAllFaces(canvas, detectorOptions())
    .withFaceLandmarks()
    .withFaceDescriptors();

  return { faces: results.map(r => Array.from(r.descriptor)), width: w, height: h };
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on("data", c => {
      size += c.length;
      if (size > MAX_BYTES) { reject(new Error("image too large")); req.destroy(); return; }
      chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks)));
    req.on("error", reject);
  });
}

const send = (res, code, obj) => {
  const body = JSON.stringify(obj);
  res.writeHead(code, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) });
  res.end(body);
};

// Scans run one at a time: the WASM backend is single-threaded, and queueing keeps a
// burst of Drive photos from thrashing it.
let queue = Promise.resolve();

const server = http.createServer(async (req, res) => {
  if (req.method === "GET" && req.url === "/health") return send(res, 200, { ok: true, ready });
  if (req.method !== "POST" || req.url !== "/scan") return send(res, 404, { error: "not found" });
  if (!ready) return send(res, 503, { error: "models still loading" });

  let buf;
  try {
    buf = await readBody(req);
  } catch (err) {
    return send(res, 413, { error: String(err.message || err) });
  }
  if (!buf.length) return send(res, 400, { error: "empty body" });

  const job = queue.then(async () => {
    const t0 = Date.now();
    try {
      const out = await describe(buf);
      send(res, 200, { ...out, ms: Date.now() - t0 });
    } catch (err) {
      console.error("scanner: scan failed -", err.message);
      send(res, 500, { error: String(err.message || err) });
    }
  });
  queue = job.catch(() => {});
  await job;
});

boot()
  .then(() => server.listen(PORT, HOST, () => console.log(`scanner: listening on http://${HOST}:${PORT}`)))
  .catch(err => { console.error("scanner: failed to start -", err); process.exit(1); });
