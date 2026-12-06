# rasterizer

On-demand raster-tile rasterizer for tiles.portolan-sdi.org
(docs/contracts.md §14): the service behind `/rendered/*`, which turns a
published vector/raster MapLibre style into a PNG/WebP/JPEG tile.

**This directory holds no AWS credentials, and needs none.** Everything
here either runs entirely on loopback (chiitiler, the shim) or makes
read-only HTTPS `GET`/`HEAD` requests to the already-public
`https://tiles.portolan-sdi.org`.

## The shim, and why chiitiler never faces the internet

[chiitiler](https://github.com/Kanahiro/chiitiler) is the actual renderer:
point it at a style URL and a `{z}/{x}/{y}`, and it fetches that style (and
everything the style itself points at -- sources, sprites, glyphs) and
renders a tile. chiitiler's own README says this plainly: it **must not be
exposed to the internet**, because it fetches whatever the request tells it
to (`?url=`). A client that could reach chiitiler directly could make it
fetch `http://169.254.169.254/` (a cloud metadata endpoint) or any other
internal address -- an SSRF.

`src/` is the shim that sits in front of it, and is the only thing a real
viewer (or, in production, Lambda Web Adapter) ever talks to. For every
`/rendered/*` request it:

1. parses the request path itself (`route.js`) -- re-validating everything
   the edge is supposed to have already checked, rather than trusting it;
2. builds the one style URL that path can possibly mean (`styleurl.js`),
   always under `PUBLIC_BASE`, and re-checks that result by parsing it with
   `new URL()` (never by string prefix);
3. `HEAD`s that style URL to confirm it exists;
4. only then calls chiitiler, on loopback, with a chiitiler request it
   built itself from the parsed path -- **never** from anything the
   original request's query string, headers or body contained.

A crafted path or query string (`?url=http://169.254.169.254/`, say) can
*ask* for something else, but it can never change which style URL the shim
asks chiitiler to render -- see `test/local-bin.test.js` and
`scripts/local-render.sh`'s two "must fail" requests for this exercised
end to end.

**Known limitation of this local setup:** chiitiler 2.0.5's own CLI/env-var
configuration has no `CHIITILER_HOST` (or equivalent) to restrict which
interface it binds -- it always listens on every interface
(`CHIITILER_PORT`, default `3000`), not loopback only, confirmed directly
(`lsof` shows `*:3000`, not `127.0.0.1:3000`, right after `npx chiitiler`
starts with no configuration). It is still reached only over loopback by
the shim and by this demo, and nothing here is exposed past this machine,
but a host firewall -- not chiitiler's own bind address -- is what would
stop another process on this machine, or another machine on the same
network, from reaching it directly. Upstream's own README repeats the same
warning in stronger terms: do not expose chiitiler directly to the
internet.

`src/` itself (`route.js`, `styleurl.js`, `respond.js`,
`server.js`, `config.js`) uses only `node:` builtins; chiitiler is the one
dependency this package adds (see the justification comment next to it in
`package.json`), and it is only ever spawned as a separate process on
loopback, never imported into the shim's own.

## Running it locally

```
npm install
npm start      # chiitiler + the shim, until Ctrl-C
```

or, for the full read-only demo against the live service:

```
npm install
npm run demo     # bash scripts/local-render.sh
```

`npm start` runs `src/bin/local.js`, which:

1. spawns chiitiler (`CHIITILER_CMD`, default `npx chiitiler`) and waits
   until it is actually accepting connections on `CHIITILER_BASE`'s
   host/port;
2. only then starts the shim (`SHIM_HOST:SHIM_PORT`, default
   `127.0.0.1:8080`);
3. on `SIGINT`/`SIGTERM`, tears both down and exits `0`; if chiitiler exits
   on its own first, tears the shim down too and exits non-zero (there is
   nothing left to render with).

`npm run demo` (`scripts/local-render.sh`) does the same startup, then:

- renders four tiles of real published styles against the live
  `tiles.portolan-sdi.org` -- a basemap at 1x and 2x, a vector collection
  style, and a WebP collection style -- checking each one is over 1000
  bytes, has the right magic bytes (via Pillow, which reads the actual
  header, not the URL's extension), and is not a single uniform pixel
  value;
- checks two requests that must 404 instead (a disallowed extension, and a
  style-URL SSRF attempt against a style that doesn't exist), asserting
  both the 404 and that chiitiler's own log shows no render attempt;
- tears both processes down and exits non-zero if anything failed.

Run `scripts/local-render.sh <style-path> <z> <x> <y>` (four arguments) for
a single ad hoc render against a shim that's already running -- it does
not start or stop anything itself.

### Note on `CHIITILER_CMD`

The command is `npx chiitiler`, **not** `npx chiitiler serve`: chiitiler
2.x's CLI takes no subcommand but `generate-tile` (confirmed directly --
`npx chiitiler serve --help` prints `chiitiler takes no command-line
arguments but generate-tile` and exits without starting anything). With no
arguments it starts the HTTP server, configured entirely by `CHIITILER_*`
environment variables (`CHIITILER_PORT`, default `3000`, matching
`CHIITILER_BASE`'s default below). Once `chiitiler` is installed as a
pinned dependency here (`npm install`), `npx chiitiler` resolves to that
local install -- no network fetch, no version drift from whatever `npx`
would otherwise resolve on the day the command runs.

## Environment variables

Read by `src/config.js` (the shim itself):

| Variable | Default | |
| --- | --- | --- |
| `PUBLIC_BASE` | `https://tiles.portolan-sdi.org` | Must be `https`, except `http://127.0.0.1` / `http://localhost` for local dev. |
| `CHIITILER_BASE` | `http://127.0.0.1:3000` | Where the shim sends render requests. |
| `TILE_SIZE` | `256` | Pixels per tile side before the `@2x` multiplier. |
| `RENDER_TIMEOUT_MS` | `20000` | |
| `STYLE_FETCH_TIMEOUT_MS` | `4000` | |
| `MAX_IMAGE_BYTES` | `4194304` | |
| `RENDERER_VERSION` | `2.0.5` | Reported in the `X-Portolan-Renderer` response header. |

Read by `src/bin/local.js` (the local launcher only):

| Variable | Default | |
| --- | --- | --- |
| `CHIITILER_CMD` | `npx chiitiler` | Space-separated command; tests substitute a stub here. |
| `SHIM_HOST` | `127.0.0.1` | |
| `SHIM_PORT` | `8080` | |
| `CHIITILER_READY_POLL_MS` | `200` | How often to poll for chiitiler listening. |
| `CHIITILER_READY_TIMEOUT_MS` | `30000` | How long to wait before giving up. |
| `LOCAL_SHUTDOWN_GRACE_MS` | `250` | How long teardown waits before a hard `process.exit`. |

Read by `scripts/local-render.sh` (the demo script only):

| Variable | Default | |
| --- | --- | --- |
| `SHIM_HOST` | `127.0.0.1` | |
| `SHIM_PORT` | `8080` | |

chiitiler itself is configured by its own `CHIITILER_*` variables (`CHIITILER_PORT` is the
one that matters here); see its
[README](https://github.com/Kanahiro/chiitiler#configuration). None of
them are set by anything in this directory beyond the port chiitiler
already defaults to.

## Tests

```
npm test
```

`test/local-bin.test.js` exercises `src/bin/local.js`'s process wiring
(readiness ordering, exit propagation, SIGINT teardown) against a stub
chiitiler (`test/fixtures/chiitiler-stub.js`) -- no network, no real
chiitiler. Every other test in `npm test` is likewise network-free.
`scripts/local-render.sh` (`npm run demo`), by contrast, deliberately
makes real, read-only requests to the live service -- that is the point
of the demo.

`test/e2e.test.js` (`npm run e2e`) is a third kind: it matches
`node --test`'s own default discovery glob, so `npm test` loads it too,
but every test in it is skipped unless `E2E_BASE` is set (see the file's
own header comment) -- `npm test` makes no network call because of it,
the same guarantee the two paragraphs above describe for the rest of
this directory. It exists to run against a real built container, not a
bare `node src/bin/local.js`; see "Container image" below.

## Container image

`Dockerfile` builds the image Lambda actually runs: [Lambda Web
Adapter](https://github.com/awslabs/aws-lambda-web-adapter) as an
`/opt/extensions` layer, fronting `entrypoint.sh`, which sets
`SHIM_HOST=0.0.0.0` and `SHIM_PORT=$AWS_LWA_PORT` and then `exec`s
`src/bin/local.js` -- the same, already-tested process supervision
(`npm start` uses it too) that spawns chiitiler, waits for it, starts the
shim, and tears both down on a signal or a crash.

**Node base image:** `public.ecr.aws/docker/library/node:24-slim`, not
the `node:22-slim` an earlier draft of this task named. `chiitiler`'s own
`package.json` (`"engines": { "node": ">=24.22.1" }`) and
`@ml2drender/node`'s (`"engines": { "node": "^22.23.4 || ^24.22.1 ||
>=26.12.1" }` -- chiitiler's native renderer) only overlap from Node 24
onward; the image is pinned by digest to the `linux/amd64` manifest of
tag `24.22.1-slim`, the smallest published `-slim` patch that satisfies
both floors.

**Lambda Web Adapter:** pinned to `1.1.0` (by digest), the version the
adapter's own README currently recommends -- not the `0.9.1` an earlier
draft of this task named.

**`/healthz`:** `AWS_LWA_READINESS_CHECK_PATH=/healthz` (`http`,
`AWS_LWA_INVOKE_MODE=buffered`, `AWS_LWA_PORT=8080`) -- the adapter polls
this on the shim itself, which answers 503 until chiitiler responds on
loopback at all (to its own cheap `/crs` route -- no render, no style
fetch) and 200 once it does.

**Why `pnpm`, not `npm ci`:** this directory's dependency is locked with
`pnpm-lock.yaml` (Task 5, matching `basemaps/` and `infra/`'s own
convention for a real JS dependency), not a `package-lock.json` -- there
isn't one to run `npm ci` against. The image installs with
`corepack prepare pnpm@12.26.0 --activate && pnpm install --prod
--frozen-lockfile` instead, pinning the same pnpm version `infra/`'s own
CI job does.

**chiitiler never faces the internet here either.** The container binds
chiitiler the only way it can (every interface -- it has no
bind-address option, see "The shim" above) and the shim on
`0.0.0.0:$AWS_LWA_PORT`; what actually keeps chiitiler unreachable from
outside is that the Lambda execution environment's own network sandbox
exposes no inbound path to chiitiler's port at all, not either
process's bind address (docs/contracts.md §14).

CI (`.github/workflows/ci.yml`'s `rasterizer-image` job) builds this
image, runs it with `-p 8080:8080`, waits for `/healthz`, then runs
`npm run e2e` against it -- the one place this repo proves the image
actually resolved chiitiler's native renderer for `linux/amd64` and
renders real tiles end to end. That is deferred to CI: there is no
Docker on the machine this file was authored on.

## Production deployment

`.github/workflows/deploy.yml` builds this directory's image, pushes it
to the `portolan-rasterizer` ECR repository (tagged with the triggering
commit's SHA, and separately with `latest` for a human to `docker pull`),
and deploys it as the `portolan-rasterizer` Lambda behind Lambda Web
Adapter -- `infra/lib/rasterizer-stack.ts`. The route in front of it,
`/rendered/*`, and the production rollout/rollback/panic-switch
procedures live outside this directory:

- `infra/README.md`, "The rasterizer rollout" -- the two independent CDK
  context switches (`rasterizerImageTag`, `renderedRouting`) that keep
  the image dark until both are on, and the reserved-concurrency cost
  ceiling.
- `docs/runbook/operations.md`, "Pull the rasterizer breaker" and "Roll
  the rasterizer image back" -- what to do in an incident, and exactly
  what a viewer sees for each switch.
- `docs/contracts.md` §14 -- the HTTP contract this shim implements
  (status codes, headers, size/timeout limits) once it is live.

As of this writing `/rendered` is built and tested but **not yet routed
in production** -- see `README.md` (repository root), "Rendered tiles,
WMTS and OGC API - Tiles".
