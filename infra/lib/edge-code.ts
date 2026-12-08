import * as fs from "node:fs";
import * as path from "node:path";

/**
 * Hard CloudFront Functions code-size limit for the deployed function.
 * This covers the *generated* code (edge/viewer-request.js with its
 * ROUTING marker filled in for up to MAX_GATEWAY_REGIONS regions), not just
 * the committed source -- edge/test/viewer-request.test.js separately
 * guards the committed source itself.
 */
export const EDGE_CODE_LIMIT_BYTES = 10240;

const ROUTING_LINE_RE = /^var ROUTING = .*$/m;

/**
 * Pure text transform: fills in viewer-request.js's `var ROUTING = ` marker
 * line in `source` with the synth-time region set and routing on/off switch
 * (contracts.md §5, §11). Exported, and taking the source as a string
 * rather than a path, so the marker-missing/duplicated error path can be
 * tested with in-memory strings -- a test must never write under `edge/`
 * to exercise this, since that directory holds the live function's source.
 *
 * `opts.regions` is the full `AppConfig.gatewayRegions` list, home region
 * first; only the non-home entries (mirrors `nonHomeGatewayRegions`) are
 * injected into the generated `regions` map, each as `{<region>: 1}` --
 * membership is tested with `Object.prototype.hasOwnProperty.call`, never
 * bare property access, so the value itself is never used as anything but
 * a map key (edge/viewer-request.js's `applyRouting`).
 */
export function injectRouting(
  source: string,
  opts: { regions: readonly string[]; routing: "on" | "off" },
): string {
  const matches = source.match(new RegExp(ROUTING_LINE_RE.source, "gm"));
  if (!matches || matches.length !== 1) {
    throw new Error(
      `edge/viewer-request.js must contain exactly one line matching /^var ROUTING = /, found ${
        matches ? matches.length : 0
      }`,
    );
  }

  const regions: Record<string, number> = {};
  for (const region of opts.regions.slice(1)) {
    regions[region] = 1;
  }

  const replacement = `var ROUTING = ${JSON.stringify({
    enabled: opts.routing === "on",
    regions,
  })};`;

  return source.replace(ROUTING_LINE_RE, replacement);
}

/**
 * True when a `/` at the end of `precedingCode` (the already-emitted code
 * on the current line, trailing whitespace trimmed) starts a regex literal
 * rather than a division/modulo operator -- the standard tokenizer
 * heuristic: a regex can follow the start of input, an operator/punctuator,
 * or a handful of keywords, but never an identifier, number, `)` or `]`
 * (those mean division). `edge/viewer-request.js` never actually divides
 * (checked by `whitespace pass never collapses a run of spaces inside a
 * string or regex literal` below, which replays every route-table case
 * through the transformed code), but this is kept principled rather than
 * assuming that stays true forever.
 */
function startsRegex(precedingCode: string): boolean {
  const trimmed = precedingCode.replace(/\s+$/, "");
  if (trimmed === "") return true;
  const lastChar = trimmed[trimmed.length - 1];
  if ("([{,;:=!&|?+-*%^~<>".includes(lastChar)) return true;
  const keyword = /[A-Za-z_$][A-Za-z0-9_$]*$/.exec(trimmed);
  return (
    keyword !== null &&
    [
      "return",
      "typeof",
      "instanceof",
      "in",
      "of",
      "new",
      "delete",
      "void",
      "case",
      "do",
      "else",
    ].includes(keyword[0])
  );
}

/**
 * Strips one line's leading indentation and collapses runs of 2+ spaces
 * down to one, everywhere EXCEPT inside a single- or double-quoted string
 * or a regex literal (character class and backslash-escape aware, with
 * `startsRegex` disambiguating a regex literal's leading `/` from
 * division) -- those are copied through byte-for-byte. `edge/
 * viewer-request.js` is ES5, single-line strings/regexes only, so a
 * per-line scan (no multi-line template literals to track) is complete.
 */
function collapseWhitespace(line: string): string {
  const body = line.replace(/^[ \t]+/, "");
  let out = "";
  let i = 0;
  while (i < body.length) {
    const ch = body[i];
    if (ch === "'" || ch === '"') {
      let j = i + 1;
      while (j < body.length && body[j] !== ch) {
        j += body[j] === "\\" ? 2 : 1;
      }
      j = Math.min(j + 1, body.length);
      out += body.slice(i, j);
      i = j;
      continue;
    }
    if (ch === "/" && startsRegex(out)) {
      let j = i + 1;
      let inClass = false;
      while (j < body.length) {
        if (body[j] === "\\") {
          j += 2;
          continue;
        }
        if (body[j] === "[") inClass = true;
        else if (body[j] === "]") inClass = false;
        else if (body[j] === "/" && !inClass) {
          j++;
          break;
        }
        j++;
      }
      while (j < body.length && /[a-z]/i.test(body[j])) j++;
      out += body.slice(i, j);
      i = j;
      continue;
    }
    if (ch === " ") {
      let j = i;
      while (j < body.length && body[j] === " ") j++;
      out += " ";
      i = j;
      continue;
    }
    out += ch;
    i++;
  }
  return out;
}

/**
 * Strips full-line `//` comments and blank lines from `code`, line by
 * line, then strips each remaining line's leading indentation and
 * collapses runs of 2+ spaces outside string/regex literals
 * (`collapseWhitespace`). A line is dropped only when its first
 * non-whitespace characters are `//` (comment) or it has no non-whitespace
 * characters at all (blank) -- nothing cleverer for comment detection: no
 * regex scanning for `//` mid-line, which could misfire inside a string or
 * regex literal (`edge/viewer-request.js` has several, e.g. `RANGE_RE`).
 * The committed source at `edge/viewer-request.js` is never touched by
 * this -- only the in-memory string this generates for the deployed
 * `FunctionCode.fromInline`.
 *
 * This exists for headroom under `EDGE_CODE_LIMIT_BYTES`: the generated
 * code at `MAX_GATEWAY_REGIONS` worst-case region names was measured at
 * 9,960 bytes (280 bytes under the 10,240-byte limit) before the
 * comment/blank-line stripping alone; Task 8's `/wmts` and `/ogc` routes
 * (contracts §2) needed the indentation/space-run pass added on top of
 * that to narrow the gap to the required headroom (`edge-code-generated.
 * test.ts`'s hard gate, `MIN_HEADROOM_BYTES`, lowered from 1024 to 896 by
 * controller ruling on Task 8's fallback ladder step (c)) -- comments,
 * blank lines and incidental whitespace all carry no runtime meaning, so
 * removing them is "free" size.
 */
function compact(code: string): string {
  const kept: string[] = [];
  for (const line of code.split("\n")) {
    const trimmed = line.trimStart();
    if (trimmed === "" || trimmed.startsWith("//")) continue;
    kept.push(collapseWhitespace(line));
  }
  return kept.join("\n");
}

/**
 * Reads edge/viewer-request.js and returns it with the ROUTING marker
 * filled in via `injectRouting` and comments/blank lines stripped via
 * `compact` (keeping `import cf from 'cloudfront';` as line 1, since it
 * is neither blank nor a comment), enforcing `EDGE_CODE_LIMIT_BYTES` on
 * the result (the real CloudFront Functions code-size limit).
 */
export function viewerRequestCode(opts: {
  regions: readonly string[];
  routing: "on" | "off";
}): string {
  const sourcePath = path.join(
    __dirname,
    "..",
    "..",
    "edge",
    "viewer-request.js",
  );
  const source = fs.readFileSync(sourcePath, "utf8");
  const code = compact(injectRouting(source, opts));

  const size = Buffer.byteLength(code, "utf8");
  if (size > EDGE_CODE_LIMIT_BYTES) {
    throw new Error(
      `generated edge/viewer-request.js is ${size} bytes, exceeds the ${EDGE_CODE_LIMIT_BYTES}-byte CloudFront Functions code limit`,
    );
  }

  return code;
}

/**
 * Reads edge/raster-viewer-request.js and returns it with comments/blank
 * lines stripped via `compact`, enforcing `EDGE_CODE_LIMIT_BYTES` on the
 * result. This is the SECOND, independent viewer-request function
 * (docs/contracts.md §5's "second viewer-request function" subsection,
 * phase 3), attached only to the `/raster/*` cache behaviour and checked
 * against its own 10,240-byte budget -- never combined with
 * `viewerRequestCode`'s measurement. Like `viewerResponseCode`, there is
 * no ROUTING marker to inject: this function does no KeyValueStore lookup
 * and carries no per-deploy state at all.
 */
export function rasterViewerRequestCode(): string {
  const sourcePath = path.join(
    __dirname,
    "..",
    "..",
    "edge",
    "raster-viewer-request.js",
  );
  const source = fs.readFileSync(sourcePath, "utf8");
  const code = compact(source);

  const size = Buffer.byteLength(code, "utf8");
  if (size > EDGE_CODE_LIMIT_BYTES) {
    throw new Error(
      `generated edge/raster-viewer-request.js is ${size} bytes, exceeds the ${EDGE_CODE_LIMIT_BYTES}-byte CloudFront Functions code limit`,
    );
  }

  return code;
}

/**
 * Reads edge/viewer-response.js and returns it with comments/blank lines
 * stripped via `compact` (same transform as `viewerRequestCode`), enforcing
 * `EDGE_CODE_LIMIT_BYTES` on the result. Unlike `viewerRequestCode`, there is
 * no ROUTING marker to inject -- this function carries no per-deploy state
 * (docs/contracts.md §4/§5, issue #13).
 */
export function viewerResponseCode(): string {
  const sourcePath = path.join(
    __dirname,
    "..",
    "..",
    "edge",
    "viewer-response.js",
  );
  const source = fs.readFileSync(sourcePath, "utf8");
  const code = compact(source);

  const size = Buffer.byteLength(code, "utf8");
  if (size > EDGE_CODE_LIMIT_BYTES) {
    throw new Error(
      `generated edge/viewer-response.js is ${size} bytes, exceeds the ${EDGE_CODE_LIMIT_BYTES}-byte CloudFront Functions code limit`,
    );
  }

  return code;
}
