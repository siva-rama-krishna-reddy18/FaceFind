// Shared face-detection helpers (runs in the browser, uses face-api.js).
const MODEL_URL = "https://cdn.jsdelivr.net/npm/@vladmandic/face-api@1.7.15/model/";
let modelsReady = null;

function loadFaceModels() {
  if (!modelsReady) {
    modelsReady = Promise.all([
      faceapi.nets.ssdMobilenetv1.loadFromUri(MODEL_URL),
      faceapi.nets.faceLandmark68Net.loadFromUri(MODEL_URL),
      faceapi.nets.faceRecognitionNet.loadFromUri(MODEL_URL),
    ]);
  }
  return modelsReady;
}

// Load an image File/Blob and draw it onto a canvas no larger than maxSide px.
// (Smaller image = much faster detection; face fingerprints don't depend on size.)
function fileToCanvas(file, maxSide = 1600) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const scale = Math.min(1, maxSide / Math.max(img.width, img.height));
      const c = document.createElement("canvas");
      c.width = Math.round(img.width * scale);
      c.height = Math.round(img.height * scale);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(url);
      resolve(c);
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("Could not read image")); };
    img.src = url;
  });
}

const detectorOptions = () => new faceapi.SsdMobilenetv1Options({ minConfidence: 0.5 });

// All faces in a photo -> array of 128-number arrays.
async function getAllDescriptors(source) {
  await loadFaceModels();
  const results = await faceapi
    .detectAllFaces(source, detectorOptions())
    .withFaceLandmarks()
    .withFaceDescriptors();
  return results.map(r => Array.from(r.descriptor));
}

// The biggest (closest) face in a selfie -> one 128-number array, or null.
async function getSelfieDescriptor(source) {
  await loadFaceModels();
  const results = await faceapi
    .detectAllFaces(source, detectorOptions())
    .withFaceLandmarks()
    .withFaceDescriptors();
  if (!results.length) return null;
  results.sort((a, b) => b.detection.box.area - a.detection.box.area);
  return Array.from(results[0].descriptor);
}
