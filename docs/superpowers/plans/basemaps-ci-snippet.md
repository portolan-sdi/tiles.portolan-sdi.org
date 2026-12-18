# Ready-to-paste CI job: `basemaps`

Not applied here -- `.github/workflows/ci.yml` is owned by other work in
progress. This is the snippet to paste in, plus the summary-job edits it
needs to actually gate anything.

Context: docs/superpowers/specs/2026-12-18-fonts-and-openlayers-handoff.md,
Part 3. There was never a `basemaps/` CI job (§3.1); one existed on the now-
shelved `fix/ol-safe-text-fields` branch (commit `67766e6`), entangled with
that branch's style transform. This snippet is the same job shape --
mirroring the `rasterizer` job's pnpm-install-then-`npm test` pattern --
**without** the transform, and with two steps the shelved branch didn't
have: `pnpm run check-fonts`, and the regenerate-and-diff step confirmed
against `build-styles.mjs`'s existing (unchanged) output-dir argument.

Action pins below match what's currently in `.github/workflows/ci.yml` for
the `rasterizer` job (`actions/checkout@3d3c42e5aac...` # v7.0.1,
`pnpm/action-setup@73e46992e0...` # v6.1.1, `actions/setup-node@949feb241...`
# v7.1.0) as of this writing -- re-check those pins against the live file
before pasting, in case they've moved on since.

## The job itself

Paste this as a new top-level job under `jobs:`, alongside `rasterizer:`:

```yaml
  basemaps:
    name: basemaps (node --test + style-spec validation + font coverage)
    if: github.event_name == 'pull_request' || github.event_name == 'push'
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      # basemaps/ is locked with its own pnpm-lock.yaml (same convention as
      # infra/ and engines/rasterizer/), so this installs with pnpm and then
      # runs the package's own `npm test` (plain `node --test`,
      # package-manager-agnostic) -- mirroring the rasterizer job above.
      - uses: pnpm/action-setup@73e46992e05b19abd31f2f3c20e0e7370d762115 # v6.1.1
        with:
          version: "12.26.0"
      - uses: actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1 # v7.1.0
        with:
          node-version: "22"
          cache: pnpm
          cache-dependency-path: basemaps/pnpm-lock.yaml
      - name: pnpm install
        working-directory: basemaps
        run: pnpm install --frozen-lockfile
      - name: npm test
        working-directory: basemaps
        run: npm test

      # The committed styles are what consumers actually fetch, and
      # maplibre-gl's own `Style._load` validates by default and refuses to
      # apply a document with an error-severity finding -- so a style that
      # fails here leaves a consumer's map blank forever, `style.load` never
      # fires, and this service's own basemap pages
      # (sync/src/portolan_tiles_sync/static/site.js) hang waiting for it.
      # A transform that is correct in isolation can still produce an
      # invalid document (a `to-string` wrapped around a top-level zoom
      # curve did exactly that, on the now-shelved fix/ol-safe-text-fields
      # branch) -- validate the output, not just the generator.
      - name: validate committed styles against the style spec
        working-directory: basemaps
        run: npm run validate

      # The style-spec validator only checks conformance, not whether a
      # referenced glyph actually exists -- a style can cite
      # ["Some Nonexistent Font"] and validate perfectly while rendering
      # nothing. This checks every text-font name against the edge's
      # aliasing (edge/viewer-request.js's fontFace, replicated in
      # basemaps/check-fonts.mjs) so a font this service can't actually
      # serve is caught here, not after it ships.
      - name: check every text-font name maps to a served glyph family
        working-directory: basemaps
        run: npm run check-fonts

      # The styles are generated, so the committed copies must be exactly
      # what the generator emits -- regenerate into a scratch directory and
      # diff, rather than trusting that whoever changed the generator
      # remembered to rebuild. build-styles.mjs already accepts an
      # output-dir argument (defaults to basemaps/styles/ unchanged), so
      # this needs no change to the generator itself.
      - name: committed styles match a fresh build
        working-directory: basemaps
        run: |
          set -euo pipefail
          node build-styles.mjs "$RUNNER_TEMP/styles"
          diff -ru styles "$RUNNER_TEMP/styles"
```

## The three summary-job edits this needs to actually gate anything

Per the handoff: the `basemaps` job above reports its own status regardless,
but branch protection watches the `summary` job, not the individual jobs --
so without these three edits the new job can go red and the PR still merges
clean.

1. **`needs:`** -- add `basemaps` to the summary job's dependency list:

   ```yaml
     summary:
       name: CI summary
       if: always() && (github.event_name == 'pull_request' || github.event_name == 'push')
       needs:
         [
           lint-workflows,
           edge,
           gateway,
           sync,
           infra,
           basemaps,
           rasterizer,
           rasterizer-image,
           raster-data,
           raster-data-package,
         ]
   ```

2. **Summary table** -- add a row:

   ```yaml
             echo "| basemaps | ${{ needs.basemaps.result }} |"
   ```

   right after the `infra` row and before the `rasterizer` row (matching the
   `needs:` ordering above).

3. **The result loop -- this is the one that actually fails the run:**

   ```yaml
             for result in "${{ needs.lint-workflows.result }}" "${{ needs.edge.result }}" "${{ needs.gateway.result }}" "${{ needs.sync.result }}" "${{ needs.infra.result }}" "${{ needs.basemaps.result }}" "${{ needs.rasterizer.result }}" "${{ needs.rasterizer-image.result }}" "${{ needs.raster-data.result }}" "${{ needs.raster-data-package.result }}"; do
   ```

   Omitting `${{ needs.basemaps.result }}` here is the mistake that would
   let `basemaps` fail red while `summary` still exits 0.

## Verified locally before writing this (see agent report for full output)

- `cd basemaps && pnpm install` -- clean install, `@maplibre/maplibre-gl-
  style-spec@26.11.0` resolved (exact pin; see package.json).
- `node --test` -- 13/13 passing (6 pre-existing `findForeignUrls` tests + 4
  new `check-fonts` tests + 3 new `validate-styles` invariant tests).
- `npm run validate` -- `10/10 styles valid, 0 error(s)`.
- `npm run check-fonts` -- `4 distinct font name(s) across 10 style(s), 0
  unmapped`.
- `node build-styles.mjs <scratch dir>` then `diff -ru styles <scratch dir>`
  -- byte-identical, confirming `build-styles.mjs` already accepts an
  output-dir argument and needs no change for this job to work.

## Pin notes for whoever applies this

- `@maplibre/maplibre-gl-style-spec` is pinned to an exact `26.11.0` in
  `basemaps/package.json` -- not `^26.11.0`, not `27.x`. `27.6.0` was
  published 2026-12-17 (one day before this was written) and pnpm 12's
  `minimumReleaseAge` policy rejects installing anything that fresh in CI
  (`ERR_PNPM_MINIMUM_RELEASE_AGE_VIOLATION`) even though it installs fine
  locally on an older pnpm. `26.11.0` (published 2026-11-26) is also the
  major `ol-mapbox-style` 13.11.0 itself resolves (`^26.4.1`), which matters
  if an OpenLayers demo page is added later and wants the test suite
  reasoning about the same coercion/validation semantics that renderer
  actually runs.
- If a future change bumps this pin, re-check the release date against
  whatever `minimumReleaseAge` CI is running at the time -- don't pin
  anything published in roughly the last day or two.
