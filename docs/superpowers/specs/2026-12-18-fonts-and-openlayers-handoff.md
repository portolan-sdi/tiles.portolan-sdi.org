# Handoff: typefaces, and what OpenLayers actually does with these styles

Written 2026-12-18 for whoever picks up the font work. Two intertwined
topics: (1) why OpenLayers broke, why PR #67 was shelved, and what a
cross-renderer test has to do to be meaningful; (2) what it takes to put
a real typeface on the basemap labels.

**Provenance.** Findings are marked:

- **[verified]** — I ran the command and read the output, or the quoted
  code is from the file at the stated line.
- **[agent]** — found by a delegated agent that quoted source and pasted
  output. Reliable, but I did not re-run it. Where I independently
  confirmed an [agent] claim I say so.
- **[inference]** — reasoned from code, not observed. Treat as a lead.

Two claims in here correct things I previously got wrong; they are
called out, because the wrong versions may be in the conversation
history you were handed.

---

## Part 1 — OpenLayers

### 1.1 The headline: upstream already fixed it

**`ol` ≥ 10.5.0 does not have this bug.** `Executor.js:1049-1052`:

```js
if (Array.isArray(text)) {
  //FIXME Add support for rich text along lines
  text = text.reduce(richTextToPlainText, '');
}
```

Bisected: absent in 10.2.1, 10.3.1, 10.4.0; present in 10.5.0 and
10.11.0. **[agent]**

So on a current `ol`, rich text along a line degrades to concatenated
plain text — per-section fonts are lost, nothing crashes. Only
`ol ≤ 10.4.x` goes blank. This is the single most important fact here
and it reframes everything below.

### 1.2 The real failure mechanism

Verified against downloaded source: `ol-mapbox-style` 13.11.0,
`@maplibre/maplibre-gl-style-spec` 26.4.1, `ol` 7.5.2 → 10.11.0.
**[agent]**

A **multi-section `format`** expression →
`ol-mapbox-style/stylefunction.js:1612-1643` builds an OpenLayers
**rich-text array** of alternating text/font entries → `setText` at
`:1712-1717` → for `symbol-placement: line`, `TextBuilder.drawText`
takes the `DRAW_CHARS` branch → `Executor.js` calls
`measureAndCacheTextWidth(font, text, cache)`, which does
`text.split('\n')`. An array has no `.split`. Minified that reads
`function Bh(t,e,i){…e.split("\n")…}` — `e.split is not a function`,
the error as reported.

Every other `symbol-placement` goes through `createLabel`, which has
handled arrays since at least 9.2.4. **That is why only line-placement
layers break.**

Affected layers in this repo's styles, measured on `main`:
`roads_labels_major`, `roads_labels_minor`, `water_waterway_label` — all
`symbol-placement: line` with genuinely multi-section `format` branches.
308 multi-section evaluations across 10 layers. **[agent]**

### 1.3 PR #67's stated cause was wrong — don't inherit it

`basemaps/build-styles.mjs:37`, `basemaps/README.md:31-45` and the
docstring at `sync/tests/test_basemaps_styles.py:280` all say the crash
comes from `roads_shields`/`address_label` carrying *numeric* tile
properties, and that "a Formatted object has no `.split`". **Both halves
are false.** **[agent]**

- Numbers cannot produce a non-string label. The spec wraps the
  expression in a `Coercion` when the expected kind is `formatted`
  (`parsing_context.ts:144-153`); `coercion.ts:171-174` does
  `Formatted.fromString(valueToString(…))`; `values.ts:160-165` does
  `String(value)`; `formatted.ts:39-40` yields exactly **one** section.
- No `Formatted` instance ever reaches `ol`. `ol-mapbox-style` converts
  first: `label = textField.toString()` at `stylefunction.js:1610` when
  `sections.length === 1`.
- `address_label` is `symbol-placement: point` and was never on the
  crashing path at all.

If you keep any of #67's prose, fix this first.

### 1.4 Why #67 is shelved, and what it got right

#67 collapses every label to a single Formatted section by wrapping
`text-field` in `["to-string", …]`. The *mechanism* is sound — one
section is exactly what the line renderer needs. It was shelved because:

1. The downstream consumer (ftw) fixed this on its own custom styles, so
   the need went away.
2. `ol ≥ 10.5.0` doesn't crash anyway (§1.1).
3. **It is in the way of the font work.** It flattens the per-section
   `text-font` arms (§2.6). Today that is lossless, because everything
   aliases to Noto anyway. The moment a non-Noto `regular` token is set
   it stops being lossless: it would force every script onto a typeface
   with no glyphs for Arabic, Devanagari, Thai or CJK.

Even on its own terms the trade was poor: it would have discarded the
per-section arms **for every renderer, permanently, in the published
styles**, to work around a bug upstream has fixed and a consumer can fix
by upgrading.

### 1.5 The bug #67 introduced, and the fix that works

Worth knowing because the fonts work touches the same transform.

Wrapping `text-field` broke `places_region`, whose root is a top-level
`["step", ["zoom"], …]`. The spec permits `["zoom"]` **only** as the
direct input of a top-level `step`/`interpolate`. Result, which I
reproduced myself: **[verified]**

```
layers[68].layout.text-field: "zoom" expression may only be used as
input to a top-level "step" or "interpolate" expression.
10/10 styles invalid
```

The same styles from `main` validate clean, so it was a regression, not
pre-existing. **[verified]**

This matters more than "a warning": maplibre-gl's `Style._load` does
`if (options.validate && validateStyleAndEmit(this, nextState)) return;`
with `validate: true` by default. An error-severity finding means the
style is **never applied** — blank map, `style.load` never fires, and
this service's own basemap pages hang, because `site.js` waits on
`style.load` for `ensureEoxImagery`.

**The fix, tested and shelved on `fix/ol-safe-text-fields`:** recurse
into the zoom curve's *output* positions and wrap each branch, leaving
the curve at the top level. Output positions are index 2, 4, 6… for
`step`; 4, 6, 8… for `interpolate`. Detect **by shape** — root op in
`{step, interpolate, interpolate-hcl, interpolate-lab}` *and* the input
slot literally `["zoom"]` — never by layer id, since any layer could
gain a zoom curve. Recursion makes the idempotence guard fall out for
free. Measured: `10/10 styles valid`, `kind: "composite"` preserved,
624 evaluations with 0 producing more than one section, still steps at
zoom 6. **[agent]**

### 1.6 Three test traps that let #67 ship green

All three will bite the fonts work in the same way.

1. **Wrong argument slot.** The real signature, in both v26.11.0 and
   v27.6.0, is `createExpression(expression, rootKey, propertySpec?,
   globalState?)`. #67's test passed the property spec in slot 2, so it
   landed in `rootKey` and `propertySpec` was `undefined` — which skips
   **both** the `formatted` coercion and the zoom-curve check, i.e.
   exactly the check that would have caught the breakage. Use
   `createPropertyExpression(expr, "layers[x].layout.text-field",
   v8.layout_symbol["text-field"])`. **[agent]**
2. **`Array.isArray` trap.** `field[0] !== "to-string"` silently indexes
   a *string's* first character when a text-field is a plain string —
   `"name"[0]` is `"n"`. `build-styles.mjs:60` guards this; the test
   didn't.
3. **Asserting spelling, not invariants.** The Python assertion at
   `sync/tests/test_basemaps_styles.py:303` checked
   `field[0] == "to-string"` — it tests how the expression is spelled,
   so it would *reject* a correct fix. Assert invariants instead: every
   text-producing branch collapses to one section; `["zoom"]` appears
   nowhere but a top-level curve's input.

### 1.7 If you build an OpenLayers demo page / CI gate

- **Pin `ol` explicitly.** `ol-mapbox-style` declares
  `peerDependencies: {"ol": "*"}` and pins nothing, and there is no `ol`
  pin anywhere in this repo (`sync/src/portolan_tiles_sync/pages.py:534`
  only emits an `import { apply } from 'ol-mapbox-style'` snippet). An
  unpinned gate will silently test a version where the bug cannot
  reproduce. **[agent]** Consider testing **two** pins — one ≤10.4.x and
  one current — if you want the gate to describe both worlds.
- High zoom is the right place to look: the crash needs
  `symbol-placement: line` labels, which appear at road-label zooms
  (`roads_labels_major` is minzoom 11).
- Rendering "without throwing" is a weak assertion on `ol ≥ 10.5.0`,
  since it degrades silently. If you care about per-section fonts
  surviving, assert on them directly rather than on absence of errors.

---

## Part 2 — Typefaces

### 2.1 Red Hat was never built

Not lost, not regressed — never present. **[agent]**

```
$ grep -rniI "red hat\|redhat\|RedHat" --exclude-dir=node_modules --exclude-dir=.git .
$ git log --all --oneline -S"Red Hat"
$ git log --all --oneline --grep="Red Hat" -i
```

All three empty: nothing in the working tree, in any blob in any
branch's history, or in any commit message. No spec or plan under
`docs/` either.

**The PR being remembered is `9d7a549`** ("set place labels in mixed
case, not all caps", part of PR #62). Its entire font change is
`build-styles.mjs:79-88`: drop `text-transform: uppercase`, and bump
`places_region` from Noto Sans Regular to **Medium**. Same typeface. The
observation that the styles "look the same except for the upper case" is
an exactly accurate description of that commit.

There is also a recorded deferral at
`basemaps/portolan-flavors.mjs:12-16` (added in `c287e54`, PR #61):

> the service serves exactly three glyph families (Noto Sans
> Regular/Medium/Italic) and `edge/viewer-request.js`'s `fontFace()`
> aliases every requested stack onto one of them, so these flavors
> deliberately do not set `regular`/`bold`/`italic` — a different
> typeface is an edge-code and glyph-asset change, not a style change.

So the constraint was known and written down before the Portolan flavors
shipped.

### 2.2 The edge aliasing is total — and it is deliberate

`edge/viewer-request.js:86-115`:

```js
function fontFace(decodedStack) {
  var first = decodedStack.split(',')[0].trim().toLowerCase();
  if (first.indexOf('italic') !== -1 || first.indexOf('oblique') !== -1) return 'Noto Sans Italic';
  if (first.indexOf('bold') !== -1 || first.indexOf('medium') !== -1 ||
      first.indexOf('semibold') !== -1 || first.indexOf('black') !== -1 ||
      first.indexOf('heavy') !== -1) {
    return 'Noto Sans Medium';
  }
  return 'Noto Sans Regular';
}
```

No allowlist, no passthrough: the family name is discarded and only the
weight/style keyword survives. `docs/contracts.md` §5 pins this as the
contract.

My own live proof — SHA-256 of the bytes returned for `0-255.pbf`:
**[verified]**

```
Noto Sans Regular        76044 bytes  sha=62c6d49b…
Red Hat Text Regular     76044 bytes  sha=62c6d49b…   identical
Totally Fake Font        76044 bytes  sha=62c6d49b…   identical
Red Hat Display Medium   77628 bytes  sha=ba2f0118…
Noto Sans Medium         77628 bytes  sha=ba2f0118…   identical
Noto Sans Italic                      sha=43edfca9…
Nonsense Italic                       sha=43edfca9…   identical
```

A font name I invented returns 200 with real Noto Sans glyphs. **A 200
from this endpoint tells you nothing about whether a typeface exists.**
The agent corroborated with identical ETags.

**Do not "fix" the aliasing away.** The rationale is recorded at
`docs/plan.md:127`: a missing glyph endpoint **kills the server-side
render worker** (per `portolan-thumbnails/scripts/buildstyle.py`), so
the function guarantees every fontstack resolves to something real. It
dates to `5e38c0e`, the original approved-plan commit. **[agent]** Any
change must keep an unknown family falling back to a real Noto object.

Range validation does work, so it is not a blanket 200: **[agent]**

```
768-1023      200  77034   (Greek — real glyphs)
880-1135      404  21      (start not a multiple of 256)
0-100         404  21
65536-65791   404  21
```

**Scope is catalog-wide, not basemap-only:**
`sync/src/portolan_tiles_sync/styles.py:624` rewrites *every published
collection style's* `glyphs` to this same URL. A typeface change affects
every published style, not just the ten basemaps.

### 2.3 Correction: the styles *do* request a per-script font

I previously said there were no per-script stacks anywhere. **That was
wrong.** I had counted only top-level `layout["text-font"]`; the arms
live nested inside `format` expressions in `text-field`.

Verified on the live styles: `Noto Sans Devanagari Regular v1` appears
**140 times** in each of `portolan-positron` and `protomaps-dark`.
**[verified]** Example, from `water_waterway_label`:

```json
{"text-font": ["case", ["==", ["get","script"], "Devanagari"],
  ["literal", ["Noto Sans Devanagari Regular v1"]], …
```

### 2.4 The style-side change is one line per flavor

`@protomaps/basemaps` 5.7.2 exposes `regular` / `bold` / `italic` on the
`Flavor` interface (`src/flavors.ts:82-84`) and threads them through
every symbol layer — `base_layers.ts:1451`
`"text-font": [t.regular || "Noto Sans Regular"]`, `:1572` and `:2011`
`[t.bold || "Noto Sans Medium"]`, `:1393`
`[t.italic || "Noto Sans Italic"]`. **[agent]**

So per flavor in `basemaps/portolan-flavors.mjs`:

```js
regular: "Red Hat Text Regular",
bold:    "Red Hat Text Medium",
italic:  "Red Hat Text Italic",
```

**One extra fix:** `build-styles.mjs:85` hardcodes
`layout["text-font"] = ["Noto Sans Medium"]` for `places_region` (from
`9d7a549`). It must read the flavor's `bold` token, or that one layer
stays in Noto while everything else changes.

### 2.5 The edge rule is the hard gate — and the budget is tight

Without this, everything else is invisible. Minimal change is a family
prefix:

```js
var fam = first.indexOf('red hat') === 0 ? 'Red Hat Text ' : 'Noto Sans ';
```

with the three returns becoming `fam + 'Italic'` / `fam + 'Medium'` /
`fam + 'Regular'`.

Measured against the real budget: **[agent]**

```
GENERATED_BYTES 9486   LIMIT 10240   HEADROOM 754
compact()'d fontFace:  current 437 → with passthrough 501 → delta +64
```

That fits the hard 10,240-byte CloudFront limit with ~690 to spare, but
leaves only **54 bytes above the 700-byte `MIN_HEADROOM_BYTES` floor** in
`infra/test/edge-code-generated.test.ts`. That floor has already been
walked down 1024 → 896 → 700; the reasoning is in that file's preamble
(lines 17-46). So you need ~10 bytes trimmed elsewhere, or a deliberate
decision to lower the floor again.

Note this cost is for **one** extra family. A general allowlist of
several families costs more; price it before promising a font set.

I have previously found real headroom in this function by sharing
helpers — `routeCatalogs`/`routeBasemaps` both needed the same
directory-page rewrite, and factoring `dirPage()` plus dropping two
guards that `SEG_RE` already made unreachable bought back enough to go
from 530 to 765 bytes of headroom. There may be more of that kind left.

### 2.6 Per-script fallback comes free — and is why #67 had to go

`@protomaps/basemaps/src/language.ts:18-25`, `get_name_block`:
**[agent]**

```js
"text-font": [
  "case",
  ["==", ["get", script], "Devanagari"],
  ["literal", ["Noto Sans Devanagari Regular v1"]],
  ["literal", [regular || "Noto Sans Regular"]],
]
```

Set `regular: "Red Hat Text Regular"` and the non-Devanagari arm becomes
Red Hat while the Devanagari arm stays pinned to the Noto script font.
That is the per-script fallback you want, generated for you.

**This is the direct conflict with #67**, which flattens exactly these
arms. See §1.4.

### 2.7 Coverage: what Red Hat alone would regress

Red Hat Text/Display cover **Latin, Greek, Cyrillic**. Measured coverage
of what the service serves today for `Noto Sans Regular` (byte length;
29 bytes = a structurally valid but **empty** glyph stack): **[agent]**

```
256-511      127726  Latin Ext        ok
768-1023      77034  Greek            ok
1024-1279    125320  Cyrillic         ok
1536-1791    110716  Arabic           ok
2304-2559     99704  Devanagari       ok
3584-3839     57363  Thai             ok
12288-12543    6939  CJK punctuation  partial
12544-12799      29  Katakana         EMPTY
19968-20223      29  CJK ideographs   EMPTY
22528-22783      29  CJK              EMPTY
26112-26367      29  CJK              EMPTY
```

So switching `regular` to Red Hat without preserving the per-script arms
would **regress Arabic, Devanagari and Thai**, which plain Noto Sans
renders today.

**A live gap worth chasing independently of fonts:** Tokyo
(`z10/909/403`) carries `{"script": "Han", "name": "東京都",
"name:en": "Tokyo"}`. `script != "Devanagari"`, so the style picks Noto
Sans Regular, which has **zero** CJK ideograph glyphs. The second label
line likely renders as nothing or tofu. **[inference]** — confirm
visually at Tokyo or Beijing before acting.

### 2.8 The Devanagari arm is dead twice over

Context, not a blocker: **[agent]**

- At the edge, by the aliasing.
- At `lang: "en"`. The Delhi tile's `places` layer carries
  `pgf:name:hi`, `pgf:name:mr`, `pgf:name:ne` — *language-suffixed* —
  and no bare `pgf:name` and no `script` key. The style is generated
  with `lang: "en"` (`build-styles.mjs:26`), whose expressions read bare
  `pgf:name`/`script`. So the arm never fires. **[inference]**, but
  well-supported.
- The Devanagari font differs from Noto Sans Regular in exactly **4 of
  256 ranges** (the PUA block, 62720–63743); every other range is a
  symlink, dereferenced by `fetch-assets.sh:32-35` with `cp -L`. Those
  four ranges return 29 bytes (empty) on this service under either name.

Upshot: nothing here ever rendered PUA Devanagari. Don't treat
preserving it as a regression risk — treat preserving the *arm
structure* as the thing that matters, for the typeface you add next.

### 2.9 Glyph generation is genuinely new work

`basemaps/fetch-assets.sh` only extracts from the pinned upstream
archive `protomaps/basemaps-assets` @
`028c18f713baecad011301ff7a69acc39bcc2ae7` (`basemaps/README.md:11`),
which ships exactly four families. **There is no fontnik/font-maker step
anywhere in the repo.** **[agent]**

What is needed per family: SDF range PBFs via fontnik
(`font-maker` / `build-glyphs`), 256 ranges per face, ~768 files for
three faces, roughly 20–40 MB.

Licensing is clean: Red Hat Text/Display are SIL OFL 1.1, the same class
as the bundled Noto set, so `fetch-assets.sh`'s licence plumbing
(`LICENSES.txt`, `OFL.txt` kept outside the site tree) extends.

Hosting needs no shape change: `publish.py:90` already lists
`basemaps/fonts/` under `NEVER_DELETE_PREFIXES`, and
`fetch-assets.sh:124`'s member filter
`fonts/[^/]+/[0-9]+-[0-9]+\.pbf` is a generic family wildcard. Only the
source of the bytes is missing.

---

## Part 3 — CI

### 3.1 There is no `basemaps/` CI job

`.github/workflows/ci.yml` has `lint-workflows`, `edge`, `gateway`,
`sync`, `infra`, `rasterizer`, `rasterizer-image`, `raster-data`,
`raster-data-package`, `phase-check` — and nothing that installs
`basemaps/` or runs its tests. #67's 110 lines of Node tests never ran
on a pull request. **[agent]**

A working job exists on `fix/ol-safe-text-fields` (CI run 50281849633,
all green including the new job). It mirrors the rasterizer job:
pnpm/action-setup, `pnpm install --frozen-lockfile`, `npm test`, then
two more steps worth keeping:

- **style-spec validation** over the committed `basemaps/styles/*.json`
- **regenerate-and-diff**: `node build-styles.mjs "$RUNNER_TEMP/styles"`
  then `diff -ru styles "$RUNNER_TEMP/styles"`

The second is arguably the most valuable and is independent of #67 — it
catches "changed the generator, forgot to rebuild", which the fonts work
will do constantly.

**Three edits beyond the job itself, or it gates nothing** (the
`summary` job is what branch protection watches): add `basemaps` to
`summary:`'s `needs:`, to the summary table, and — the one that actually
fails the run — to the `for result in …` loop.

### 3.2 The validator

`basemaps/validate-styles.mjs` on that branch, wired as
`"validate": "node validate-styles.mjs"`. ~40 lines around
`validateStyleMin` from `@maplibre/maplibre-gl-style-spec`, taking an
optional directory argument so it can also check a scratch build. The
package ships a `gl-style-validate` binary, but it gives no per-
directory summary or clean exit contract.

It demonstrably catches the real thing: `0/10 styles valid, 10 error(s)`
at #67's head, `3/3` on `main`. **[verified — I reproduced both.]**

**Limitation that matters for fonts:** it validates `text-font` against
the *spec*, but cannot know which glyphs the edge actually serves. A
style referencing `["Red Hat Display Medium"]` will validate perfectly
and render nothing if that fontstack isn't on the glyph route. **Add a
separate check that every `text-font` literal in the committed styles is
one the edge maps to a family that exists.** That check is the real
safety net for this work.

### 3.3 pnpm release-age gate

CI's `pnpm install --frozen-lockfile` rejected a freshly published pin
outright: **[agent]**

```
ERR_PNPM_MINIMUM_RELEASE_AGE_VIOLATION
  @maplibre/maplibre-gl-style-spec@27.6.0 was published at
  2026-12-17T12:51:29.000Z, within the minimumReleaseAge cutoff
```

pnpm 12 in CI refuses anything published in the last ~24h; local pnpm 10
installs it happily, so this only shows up on CI. **Anything the fonts
work adds must be a release at least a day or two old.**

Also note `basemaps/package.json` pins exactly
(`"@protomaps/basemaps": "5.7.2"`) — follow that convention, and be
aware `ol-mapbox-style` 13.11.0 wants style-spec `^26.4.1` while v27
changed `createExpression`'s signature.

---

## Part 4 — State of things

### Branches

- **`fix/ol-safe-text-fields` (PR #67) — shelved, left as is.** Tip
  `cc84369`; original head was `3af9932`. Two commits were pushed before
  the hold landed: the zoom-curve recursion fix plus 10 regenerated
  styles, and a style-spec version pin. The PR's title and body were
  also edited on GitHub. CI is green on `cc84369`, so it is a clean
  state to leave. **Not merged.** The CI job and validator live in
  commit `67766e6`, entangled with the shelved transform — the YAML and
  script apply cleanly to a fresh branch on their own, but need
  `@maplibre/maplibre-gl-style-spec` added as a `basemaps/`
  devDependency, which only exists there because #67 added it.
- **`feat/basemaps-compare`** — in progress, separate agent: compact
  single-line style chips with a Portolan/Protomaps group selector, a
  Single/Swipe/Side-by-side compare control, and EOX imagery under
  `portolan-hybrid` on the index. Touches
  `sync/src/portolan_tiles_sync/pages.py`,
  `templates/basemaps_index.html`, `static/site.css`, `static/site.js`.
  **Expect conflicts there** if the font work or an OpenLayers demo page
  touches the same files.
- `main` at `aaf7460`; `/basemaps/` and all ten style pages are live.

### Hard constraints that bit me, in brief

- Strict per-page CSP, no inline script, data via `data-*` attributes.
- Jinja2 `autoescape=True`; all HTML generated.
- The edge function has a hard 10,240-byte generated-code limit and a
  700-byte headroom floor. Run `cd infra && pnpm test` — not just the
  edge tests — before claiming anything passes. I shipped a red CI once
  by skipping it.
- Local preview: pages carry absolute `https://tiles.portolan-sdi.org`
  style URLs and the real CSP is `connect-src 'self'`, so from localhost
  every style fetch is blocked. Widen `connect-src`/`img-src` in the
  **served copy only**, never in the templates.
