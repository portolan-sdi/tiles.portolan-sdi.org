# OpenLayers rendering check

A headless-browser check that every basemap style this service publishes
actually renders in **OpenLayers** through **ol-mapbox-style** — the thing
`/basemaps/openlayers/` claims on the live site.

```
cd tests/openlayers
pnpm install
pnpm exec playwright install --with-deps chromium   # once
node run.mjs                                        # or: npm test
```

It builds nothing. It serves `../../basemaps/styles/*.json` plus a minimal
harness page over loopback, loads each style in headless Chromium at central
London zoom 13, and asserts per style:

1. no uncaught page error,
2. no console error matching `/split is not a function|Uncaught/`,
3. the map canvas has painted pixels (not one flat colour).

The styles reference live `https://tiles.portolan-sdi.org` tiles, glyphs and
sprites, so **this needs network access**.

```
node run.mjs ../../basemaps/styles      # any directory of style JSONs
node run.mjs --style portolan-dark      # one style (repeatable)
node run.mjs --zoom 15 --lon 139.7 --lat 35.68
node run.mjs --help
```

## Why the versions are pinned exactly

`ol-mapbox-style` declares `peerDependencies: {"ol": "*"}` and pins nothing,
so without an explicit pin this check would silently test whatever OpenLayers
npm happened to resolve — including versions where the bug it guards against
cannot reproduce.

`ol <= 10.4.x` throws `TypeError: e.split is not a function` and renders a
**blank map** when a `symbol-placement: line` layer's `text-field` is a
multi-section `format` expression. Every style here has three such layers:
`roads_labels_major`, `roads_labels_minor`, `water_waterway_label`. `ol`
10.5.0 fixed it upstream (`render/canvas/Executor.js` reduces a rich-text
array to plain text instead of crashing).

Verified locally, 2026-12-18, with this exact harness:

```
$ node run.mjs                                  # ol 10.11.0 (the pin)
10/10 styles render in OpenLayers

$ node run.mjs --style portolan-dark             # same harness, ol 10.4.0
FAIL  portolan-dark  (not rendered)
        no rendercomplete within 60000ms
        uncaught page error: TypeError: e.split is not a function
```

So the gate is not vacuous: it fails on the version it is meant to fail on.

Three further notes:

- The **view matters as much as the version.** The crash needs
  line-placement labels, which first appear around zoom 11
  (`roads_labels_major` is minzoom 11). At a world view every style would
  pass on every version of OpenLayers.
- Even on a fixed `ol`, rich text **along a line** degrades to concatenated
  plain text, so a per-script `text-font` arm is lost for those labels.
  Nothing crashes and no text goes missing. This check does not assert on
  per-section fonts; if that ever matters, assert on them directly rather
  than on absence of errors.
- The harness page is **not** the built `/basemaps/openlayers/` page. That
  page carries absolute production style URLs under a strict CSP with
  `connect-src 'self'`, so from localhost every style fetch it makes is
  blocked. The harness is the smallest page that loads the same two
  libraries at the same pinned versions. Never widen the real templates' CSP
  to make a local check pass.

Pins must be npm releases at least a couple of days old: CI's pnpm enforces
`minimumReleaseAge` and `pnpm install --frozen-lockfile` fails outright on a
fresher one (`ERR_PNPM_MINIMUM_RELEASE_AGE_VIOLATION`). The current pins —
`ol` 10.11.0 (2026-10-04), `ol-mapbox-style` 13.11.0 (2026-12-07),
`playwright` 1.66.0 (2026-12-10) — all clear that.

## CI job (ready to paste, not yet wired)

This job is **not** in `.github/workflows/ci.yml`. Paste it in when you want
the gate, and remember the three edits in `summary:` without which it gates
nothing (the `summary` job is what branch protection watches): add
`openlayers` to `needs:`, to the summary table, and — the one that actually
fails the run — to the `for result in …` loop.

Action SHAs, pnpm and node versions below are the ones the rest of
`ci.yml` already uses; keep them in step with their neighbours rather than
floating this job's own.

```yaml
  openlayers:
    name: openlayers (every published style rendered in OpenLayers)
    if: github.event_name == 'pull_request' || github.event_name == 'push'
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      # tests/openlayers/ is locked with its own pnpm-lock.yaml (same
      # convention as basemaps/, infra/ and engines/rasterizer/). The `ol`
      # pin is the point of the job, not an incidental detail: see this
      # directory's README.
      - uses: pnpm/action-setup@73e46992e05b19abd31f2f3c20e0e7370d762115 # v6.1.1
        with:
          version: "12.26.0"
      - uses: actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1 # v7.1.0
        with:
          node-version: "22"
          cache: pnpm
          cache-dependency-path: tests/openlayers/pnpm-lock.yaml
      - name: pnpm install
        working-directory: tests/openlayers
        run: pnpm install --frozen-lockfile
      # Explicit, rather than a package postinstall: pnpm 10+ does not run
      # dependency lifecycle scripts by default, so a browser download that
      # "just happens" on npm does not happen here.
      - name: install Chromium
        working-directory: tests/openlayers
        run: pnpm exec playwright install --with-deps chromium
      - name: render every published style in OpenLayers
        working-directory: tests/openlayers
        run: node run.mjs
```

And in `summary:`, all three of:

```yaml
    needs:
      [ …, basemaps, openlayers, rasterizer, … ]
```

```yaml
            echo "| openlayers | ${{ needs.openlayers.result }} |"
```

```yaml
          for result in … "${{ needs.openlayers.result }}" …; do
```

Two things about that job worth knowing before you trust it:

- It reaches the **public internet** (`tiles.portolan-sdi.org`). On a fork PR
  that is fine — the styles and tiles are public and need no credentials —
  but it does mean the job can fail for a reason that is not this repo's
  fault. `RENDER_TIMEOUT_MS` in `run.mjs` is set generously for that reason.
- Chromium is installed by an explicit step rather than a package
  `postinstall`, because pnpm 10+ does not run dependency lifecycle scripts
  by default. Do not replace it with `puppeteer` on the assumption that its
  browser download "just happens".
