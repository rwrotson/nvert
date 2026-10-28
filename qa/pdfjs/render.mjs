import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { getDocument } from "pdfjs-dist/legacy/build/pdf.mjs";

const [source, pageValue, dpiValue, imagePath, metadataPath] = process.argv.slice(2);
const pageNumber = Number(pageValue);
const dpi = Number(dpiValue);
if (
  !source || !imagePath || !metadataPath ||
  !Number.isSafeInteger(pageNumber) || pageNumber < 1 ||
  !Number.isSafeInteger(dpi) || dpi < 1
) {
  throw new Error("source, one-based page, DPI, image path, and metadata path are required");
}

const data = new Uint8Array(fs.readFileSync(source));
// CCITT, JBIG2, and JPX images and ICC profiles decode only through the bundled WebAssembly.
const wasmUrl = fileURLToPath(new URL("./node_modules/pdfjs-dist/wasm/", import.meta.url));
const loadingTask = getDocument({ data, useSystemFonts: true, wasmUrl });
try {
  const document = await loadingTask.promise;
  const page = await document.getPage(pageNumber);
  const viewport = page.getViewport({ scale: dpi / 72 });
  const { canvas, context } = document.canvasFactory.create(
    Math.ceil(viewport.width),
    Math.ceil(viewport.height),
  );
  await page.render({
    canvasContext: context,
    viewport,
    background: "rgba(0, 0, 0, 0)",
  }).promise;
  fs.writeFileSync(imagePath, canvas.toBuffer("image/png"));
  const packageVersion = (name) => JSON.parse(fs.readFileSync(
    new URL(`./node_modules/${name}/package.json`, import.meta.url),
    "utf8",
  )).version;
  fs.writeFileSync(metadataPath, JSON.stringify({
    pageCount: document.numPages,
    width: viewport.width,
    height: viewport.height,
    pdfjsVersion: packageVersion("pdfjs-dist"),
    canvasVersion: packageVersion("@napi-rs/canvas"),
    nodeVersion: process.version,
  }));
  page.cleanup();
} finally {
  await loadingTask.destroy();
}
