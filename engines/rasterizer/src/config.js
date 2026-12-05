// Reads and validates the rasterizer shim's runtime configuration
// (docs/contracts.md §14, and this task's controller corrections).
//
// `PUBLIC_BASE` must be an absolute URL with no trailing slash (Task 3's
// `styleUrlFor` assumes none) and, outside of local loopback dev/test, must
// be `https`: accepting `http` for any other host would let a
// misconfigured deployment silently build http-only style URLs that
// `isOurStyleUrl` then rejects wholesale — fail closed at config load
// instead, naming the variable.

const DEFAULTS = {
  PUBLIC_BASE: 'https://tiles.portolan-sdi.org',
  CHIITILER_BASE: 'http://127.0.0.1:3000',
  TILE_SIZE: 256,
  RENDER_TIMEOUT_MS: 20000,
  STYLE_FETCH_TIMEOUT_MS: 4000,
  MAX_IMAGE_BYTES: 4194304,
  RENDERER_VERSION: '2.0.5',
};

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost']);

function normalizePublicBase(raw) {
  const trimmed = raw.endsWith('/') ? raw.slice(0, -1) : raw;

  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new RangeError('PUBLIC_BASE must be an absolute URL');
  }

  // new URL() requires an absolute URL already (it throws on relative
  // input), but double-check there is a real scheme/host rather than
  // relying on that alone.
  if (!parsed.protocol || !parsed.hostname) {
    throw new RangeError('PUBLIC_BASE must be an absolute URL');
  }

  const isHttps = parsed.protocol === 'https:';
  const isLoopbackHttp = parsed.protocol === 'http:' && LOOPBACK_HOSTS.has(parsed.hostname);
  if (!isHttps && !isLoopbackHttp) {
    throw new RangeError(
      'PUBLIC_BASE must be an absolute https URL (http allowed only for 127.0.0.1/localhost)',
    );
  }

  return trimmed;
}

function readPositiveInt(env, name, fallback) {
  const raw = env[name];
  if (raw === undefined || raw === '') return fallback;
  if (!/^[0-9]+$/.test(raw)) {
    throw new RangeError(`${name} must be a positive integer`);
  }
  const value = Number(raw);
  if (!Number.isSafeInteger(value) || value <= 0) {
    throw new RangeError(`${name} must be a positive integer`);
  }
  return value;
}

function readString(env, name, fallback) {
  const raw = env[name];
  return raw === undefined || raw === '' ? fallback : raw;
}

/**
 * @param {Record<string, string | undefined>} env
 */
export function loadConfig(env = {}) {
  const publicBase = normalizePublicBase(readString(env, 'PUBLIC_BASE', DEFAULTS.PUBLIC_BASE));

  return {
    publicBase,
    chiitilerBase: readString(env, 'CHIITILER_BASE', DEFAULTS.CHIITILER_BASE),
    tileSize: readPositiveInt(env, 'TILE_SIZE', DEFAULTS.TILE_SIZE),
    renderTimeoutMs: readPositiveInt(env, 'RENDER_TIMEOUT_MS', DEFAULTS.RENDER_TIMEOUT_MS),
    styleFetchTimeoutMs: readPositiveInt(
      env,
      'STYLE_FETCH_TIMEOUT_MS',
      DEFAULTS.STYLE_FETCH_TIMEOUT_MS,
    ),
    maxImageBytes: readPositiveInt(env, 'MAX_IMAGE_BYTES', DEFAULTS.MAX_IMAGE_BYTES),
    rendererVersion: readString(env, 'RENDERER_VERSION', DEFAULTS.RENDERER_VERSION),
  };
}
