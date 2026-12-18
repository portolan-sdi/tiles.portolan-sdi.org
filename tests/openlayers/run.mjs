#!/usr/bin/env node
// Headless-browser check that every basemap style this service publishes
// actually renders in OpenLayers through ol-mapbox-style.
//
// Why this exists, in one paragraph: ol <= 10.4.x throws
// "e.split is not a function" when a symbol-placement:line layer carries a
// multi-section `format` text-field -- which this repo's roads_labels_major,
// roads_labels_minor and water_waterway_label all do. ol >= 10.5.0 fixed it
// upstream (Executor.js reduces a rich-text array to plain text instead of
// crashing), so the versions pinned in package.json are the ones a reader
// should be on. ol-mapbox-style declares `peerDependencies: {"ol": "*"}` and
// pins nothing, so an unpinned check would silently test a version where the
// bug cannot reproduce; the pins in package.json are the point of this test,
// not an incidental detail.
//
// It builds nothing. It serves a directory of style JSONs (default
// ../../basemaps/styles) plus a minimal harness page over loopback, loads each
// style in headless Chromium at a city view (zoom >= 12, so line-placement
// labels exist), and asserts three things per style:
//
//   1. no uncaught page error,
//   2. no console error matching /split is not a function|Uncaught/,
//   3. the map canvas has painted pixels (not a blank fill).
//
// The styles reference live https://tiles.portolan-sdi.org tiles, glyphs and
// sprites, so this needs network access.
//
// Usage:
//   node run.mjs [styles-dir] [--style name]... [--zoom 13] [--keep-open]
//   node run.mjs --help

import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { readFile, readdir } from "node:fs/promises";
import { inflateSync } from "node:zlib";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));

//: The browser builds and the version numbers are read straight out of this
//: directory's own ``node_modules``, not through ``require.resolve``: neither
//: package exports its ``dist/`` bundle or its ``package.json`` in the
//: ``exports`` map, so ``require.resolve("ol-mapbox-style/dist/olms.js")``
//: raises ERR_PACKAGE_PATH_NOT_EXPORTED. pnpm's symlinked layout resolves
//: these paths fine.
const modulePath = (...parts) => path.join(HERE, "node_modules", ...parts);
const moduleVersion = (name) =>
  JSON.parse(readFileSync(modulePath(name, "package.json"), "utf8")).version;

const DEFAULT_STYLES_DIR = path.resolve(HERE, "..", "..", "basemaps", "styles");

//: Where each style is looked at. Zoom 13 over central London puts
//: roads_labels_major/minor and water_waterway_label -- every
//: symbol-placement:line layer in these styles, i.e. the only ones that could
//: ever have hit the ol <= 10.4.x crash -- on screen at once, with water, a
//: waterway (the Thames), buildings, POIs and place labels for company.
const DEFAULT_VIEW = { lon: -0.1246, lat: 51.5007, zoom: 13 };

//: How long one style gets to load its tiles, glyphs and sprite from the live
//: service and reach its first rendercomplete. Generous on purpose: this is a
//: network-bound check on a shared CI runner, and a flaky timeout here reads
//: as "OpenLayers broke" to whoever sees it fail.
const RENDER_TIMEOUT_MS = 60_000;

//: After the first rendercomplete, how long the page is left alone before the
//: screenshot. Labels along lines are laid out during rendering, and a late
//: tile can arrive just after the first complete frame; this is cheap
//: insurance against screenshotting a half-drawn map.
const SETTLE_MS = 2_000;

//: Console-error text that means the specific OpenLayers failure this guards
//: against, or any uncaught exception at all.
const FATAL_CONSOLE_RE = /split is not a function|Uncaught/;

//: A rendered map must have at least this many distinct RGB values, and at
//: least this fraction of its pixels must differ from its single most common
//: colour. A blank map -- the ol <= 10.4.x failure mode, and also what a
//: style whose sources 404 looks like -- is one flat colour, so it fails both.
//: The fraction is set for the weakest real case, portolan-hybrid, which draws
//: only lines and labels over the page's own backdrop.
const MIN_DISTINCT_COLOURS = 16;
const MIN_NON_MODAL_FRACTION = 0.01;

const VENDOR = {
  "/vendor/ol.js": { file: modulePath("ol", "dist", "ol.js"), type: "text/javascript" },
  "/vendor/ol.css": { file: modulePath("ol", "ol.css"), type: "text/css" },
  "/vendor/olms.js": {
    file: modulePath("ol-mapbox-style", "dist", "olms.js"),
    type: "text/javascript",
  },
};

function parseArgs(argv) {
  const options = { stylesDir: null, only: [], ...DEFAULT_VIEW, keepOpen: false };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--help" || arg === "-h") {
      options.help = true;
    } else if (arg === "--style") {
      options.only.push(argv[(i += 1)]);
    } else if (arg === "--zoom") {
      options.zoom = Number(argv[(i += 1)]);
    } else if (arg === "--lon") {
      options.lon = Number(argv[(i += 1)]);
    } else if (arg === "--lat") {
      options.lat = Number(argv[(i += 1)]);
    } else if (arg === "--keep-open") {
      options.keepOpen = true;
    } else if (arg.startsWith("-")) {
      throw new Error(`unknown option ${arg}`);
    } else if (options.stylesDir === null) {
      options.stylesDir = path.resolve(arg);
    } else {
      throw new Error(`unexpected argument ${arg}`);
    }
  }
  if (options.stylesDir === null) {
    options.stylesDir = DEFAULT_STYLES_DIR;
  }
  return options;
}

const USAGE = `node run.mjs [styles-dir] [options]

  styles-dir        directory of MapLibre style JSONs
                    (default: ${DEFAULT_STYLES_DIR})
  --style NAME      check only this style (repeatable, name without .json)
  --zoom N          view zoom (default ${DEFAULT_VIEW.zoom}; keep it >= 12 or
                    the line-placement label layers are not drawn at all)
  --lon N --lat N   view centre (default central London)
  --keep-open       leave the browser open for a few seconds at the end
`;

// --- the local server -------------------------------------------------

async function startServer(stylesDir) {
  const harnessHtml = await readFile(path.join(HERE, "harness", "index.html"));
  const harnessJs = await readFile(path.join(HERE, "harness", "harness.js"));

  const server = createServer((request, response) => {
    const url = new URL(request.url, "http://127.0.0.1");
    const send = (status, type, body) => {
      response.writeHead(status, { "content-type": type, "cache-control": "no-store" });
      response.end(body);
    };
    if (url.pathname === "/" || url.pathname === "/index.html") {
      return send(200, "text/html; charset=utf-8", harnessHtml);
    }
    if (url.pathname === "/harness.js") {
      return send(200, "text/javascript; charset=utf-8", harnessJs);
    }
    const vendor = VENDOR[url.pathname];
    if (vendor) {
      return readFile(vendor.file).then(
        (body) => send(200, vendor.type, body),
        () => send(500, "text/plain", "vendor file missing"),
      );
    }
    // /styles/<name>.json, resolved inside stylesDir and nowhere else: the
    // name comes from this script's own listing, but the server is a server.
    const styleMatch = /^\/styles\/([A-Za-z0-9._~-]+\.json)$/.exec(url.pathname);
    if (styleMatch && !styleMatch[1].includes("..")) {
      const file = path.join(stylesDir, styleMatch[1]);
      if (path.dirname(path.resolve(file)) === path.resolve(stylesDir)) {
        return readFile(file).then(
          (body) => send(200, "application/json", body),
          () => send(404, "text/plain", "no such style"),
        );
      }
    }
    return send(404, "text/plain", "not found");
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  return { server, origin: `http://127.0.0.1:${port}` };
}

// --- just enough PNG to count pixels ----------------------------------
//
// Playwright hands back a PNG buffer; decoding it here rather than reading the
// canvas back in the page is deliberate. ol-mapbox-style loads the style's
// sprite as a cross-origin <img>, which taints the canvas, and getImageData on
// a tainted canvas throws SecurityError -- so an in-page pixel count would
// fail on exactly the styles that have a sprite, i.e. all of them.

function decodePng(buffer) {
  if (buffer.readUInt32BE(0) !== 0x89504e47) {
    throw new Error("not a PNG");
  }
  let offset = 8;
  let header = null;
  const idat = [];
  while (offset < buffer.length) {
    const length = buffer.readUInt32BE(offset);
    const type = buffer.toString("ascii", offset + 4, offset + 8);
    const data = buffer.subarray(offset + 8, offset + 8 + length);
    if (type === "IHDR") {
      header = {
        width: data.readUInt32BE(0),
        height: data.readUInt32BE(4),
        depth: data[8],
        colourType: data[9],
        interlace: data[12],
      };
    } else if (type === "IDAT") {
      idat.push(data);
    } else if (type === "IEND") {
      break;
    }
    offset += length + 12;
  }
  if (!header) {
    throw new Error("PNG has no IHDR");
  }
  if (header.depth !== 8 || header.interlace !== 0) {
    throw new Error(`unsupported PNG (depth ${header.depth}, interlace ${header.interlace})`);
  }
  const channels = { 0: 1, 2: 3, 4: 2, 6: 4 }[header.colourType];
  if (!channels) {
    throw new Error(`unsupported PNG colour type ${header.colourType}`);
  }
  const raw = inflateSync(Buffer.concat(idat));
  const stride = header.width * channels;
  const pixels = Buffer.alloc(header.height * stride);
  let previous = Buffer.alloc(stride);
  for (let y = 0; y < header.height; y += 1) {
    const filter = raw[y * (stride + 1)];
    const line = raw.subarray(y * (stride + 1) + 1, (y + 1) * (stride + 1));
    const out = pixels.subarray(y * stride, (y + 1) * stride);
    for (let x = 0; x < stride; x += 1) {
      const a = x >= channels ? out[x - channels] : 0;
      const b = previous[x];
      const c = x >= channels ? previous[x - channels] : 0;
      let value = line[x];
      if (filter === 1) value += a;
      else if (filter === 2) value += b;
      else if (filter === 3) value += (a + b) >> 1;
      else if (filter === 4) {
        const p = a + b - c;
        const pa = Math.abs(p - a);
        const pb = Math.abs(p - b);
        const pc = Math.abs(p - c);
        value += pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
      } else if (filter !== 0) {
        throw new Error(`unsupported PNG filter ${filter}`);
      }
      out[x] = value & 0xff;
    }
    previous = out;
  }
  return { ...header, channels, stride, pixels };
}

function pixelStats(png) {
  const counts = new Map();
  const { pixels, channels, width, height, stride } = png;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const i = y * stride + x * channels;
      const key =
        channels >= 3
          ? (pixels[i] << 16) | (pixels[i + 1] << 8) | pixels[i + 2]
          : pixels[i];
      counts.set(key, (counts.get(key) || 0) + 1);
    }
  }
  let modal = 0;
  for (const count of counts.values()) {
    if (count > modal) modal = count;
  }
  const total = width * height;
  return {
    pixels: total,
    distinctColours: counts.size,
    nonModalFraction: total ? (total - modal) / total : 0,
  };
}

// --- one style --------------------------------------------------------

async function checkStyle(browser, origin, name, view) {
  const page = await browser.newPage({ viewport: { width: 1000, height: 700 } });
  const consoleErrors = [];
  const pageErrors = [];
  const failedRequests = [];

  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    }
  });
  page.on("pageerror", (error) => pageErrors.push(error.stack || String(error)));
  page.on("requestfailed", (request) =>
    failedRequests.push(`${request.url()} (${request.failure()?.errorText})`),
  );

  const url =
    `${origin}/?style=/styles/${encodeURIComponent(name)}.json` +
    `&lon=${view.lon}&lat=${view.lat}&zoom=${view.zoom}`;

  const problems = [];
  let stats = null;
  let harness = null;
  try {
    await page.goto(url, { waitUntil: "load" });
    await page
      .waitForFunction(
        () => window.__harness && window.__harness.state !== "loading",
        null,
        { timeout: RENDER_TIMEOUT_MS },
      )
      .catch(() => {});
    harness = await page.evaluate(() => window.__harness || null);
    if (!harness) {
      problems.push("the harness page never initialised");
    } else if (harness.state === "error") {
      problems.push(`apply() failed: ${harness.message}`);
    } else if (harness.state !== "rendered") {
      problems.push(`no rendercomplete within ${RENDER_TIMEOUT_MS}ms`);
    } else {
      await page.waitForTimeout(SETTLE_MS);
      const shot = await page.locator("#map").screenshot({ type: "png" });
      stats = pixelStats(decodePng(shot));
      if (stats.distinctColours < MIN_DISTINCT_COLOURS) {
        problems.push(
          `only ${stats.distinctColours} distinct colours on the canvas ` +
            `(expected at least ${MIN_DISTINCT_COLOURS}) -- the map looks blank`,
        );
      }
      if (stats.nonModalFraction < MIN_NON_MODAL_FRACTION) {
        problems.push(
          `only ${(stats.nonModalFraction * 100).toFixed(3)}% of pixels differ from the ` +
            `most common colour (expected at least ${MIN_NON_MODAL_FRACTION * 100}%) -- ` +
            "the map looks blank",
        );
      }
    }
  } catch (error) {
    problems.push(`harness threw: ${error.message}`);
  }

  for (const error of pageErrors) {
    problems.push(`uncaught page error: ${error.split("\n")[0]}`);
  }
  for (const text of consoleErrors) {
    if (FATAL_CONSOLE_RE.test(text)) {
      problems.push(`fatal console error: ${text.split("\n")[0]}`);
    }
  }

  await page.close();
  return { name, problems, stats, harness, consoleErrors, failedRequests };
}

// --- main -------------------------------------------------------------

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.help) {
    process.stdout.write(USAGE);
    return 0;
  }

  let names = (await readdir(options.stylesDir))
    .filter((file) => file.endsWith(".json"))
    .map((file) => file.slice(0, -".json".length))
    .sort();
  if (options.only.length) {
    const missing = options.only.filter((name) => !names.includes(name));
    if (missing.length) {
      throw new Error(`no such style in ${options.stylesDir}: ${missing.join(", ")}`);
    }
    names = options.only;
  }
  if (!names.length) {
    throw new Error(`no style JSONs in ${options.stylesDir}`);
  }

  const { chromium } = await import("playwright");
  const { server, origin } = await startServer(options.stylesDir);
  const browser = await chromium.launch();

  console.log(
    `ol ${moduleVersion("ol")}, ` +
      `ol-mapbox-style ${moduleVersion("ol-mapbox-style")}, ` +
      `playwright ${moduleVersion("playwright")}`,
  );
  console.log(
    `${names.length} style(s) from ${options.stylesDir} at ` +
      `${options.lon},${options.lat} zoom ${options.zoom}\n`,
  );

  const results = [];
  try {
    for (const name of names) {
      const result = await checkStyle(browser, origin, name, options);
      results.push(result);
      const stats = result.stats;
      const detail = stats
        ? `${stats.distinctColours} colours, ` +
          `${(stats.nonModalFraction * 100).toFixed(1)}% non-modal pixels`
        : "not rendered";
      if (result.problems.length) {
        console.log(`FAIL  ${name}  (${detail})`);
        for (const problem of result.problems) {
          console.log(`        ${problem}`);
        }
        for (const request of result.failedRequests.slice(0, 5)) {
          console.log(`        failed request: ${request}`);
        }
      } else {
        console.log(`ok    ${name}  (${detail})`);
      }
    }
    if (options.keepOpen) {
      await new Promise((resolve) => setTimeout(resolve, 5000));
    }
  } finally {
    await browser.close();
    server.close();
  }

  const failed = results.filter((result) => result.problems.length);
  console.log(`\n${results.length - failed.length}/${results.length} styles render in OpenLayers`);
  if (failed.length) {
    console.log(`failed: ${failed.map((result) => result.name).join(", ")}`);
  }
  return failed.length ? 1 : 0;
}

main().then(
  (code) => process.exit(code),
  (error) => {
    console.error(error);
    process.exit(2);
  },
);
