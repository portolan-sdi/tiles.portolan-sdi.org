// Test-only helpers: loopback HTTP fixture servers and request/response
// doubles, shared by respond.test.js and server.test.js. Never used by
// production code.

import http from 'node:http';

/**
 * Starts a plain `node:http` server on loopback with an OS-assigned port.
 * @param {(req: import('node:http').IncomingMessage, res: import('node:http').ServerResponse) => void} onRequest
 * @returns {Promise<{ port: number, close: () => Promise<void> }>}
 */
export function startFixture(onRequest) {
  return new Promise((resolve, reject) => {
    const server = http.createServer(onRequest);
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        port,
        close: () =>
          new Promise((closeResolve) => {
            // Force-close any lingering keep-alive sockets (e.g. from a
            // client that aborted mid-stream) rather than waiting out
            // Node's default keep-alive idle timeout during teardown.
            server.closeAllConnections();
            server.close(() => closeResolve());
          }),
      });
    });
  });
}

/**
 * Builds a `fetchImpl` that reroutes any request whose URL starts with
 * `publicBase` to the loopback style-fixture port (preserving path and
 * query), and passes every other request straight through to the real
 * global `fetch` (used only for requests already targeting a loopback
 * `chiitilerBase` set up by the test — never real network).
 *
 * @param {{ publicBase: string, stylePort: number }} opts
 */
export function makeFetchImpl({ publicBase, stylePort }) {
  return async function fetchImpl(url, init) {
    const target = new URL(url);
    if (target.href.startsWith(publicBase)) {
      const rerouted = new URL(`http://127.0.0.1:${stylePort}${target.pathname}${target.search}`);
      return fetch(rerouted, init);
    }
    return fetch(target, init);
  };
}

/** A minimal `node:http`-shaped ServerResponse double that records what the
 * handler wrote, resolving `response.done` once `end()` is called. */
export function fakeResponse() {
  let doneResolve;
  const done = new Promise((resolve) => {
    doneResolve = resolve;
  });
  const headers = {};
  const response = {
    statusCode: undefined,
    setHeader(name, value) {
      headers[name] = value;
    },
    getHeader(name) {
      return headers[name];
    },
    headers,
    body: undefined,
    end(chunk) {
      this.body = chunk === undefined ? '' : chunk;
      doneResolve();
    },
    done,
  };
  return response;
}

/** A minimal `node:http`-shaped IncomingMessage double. */
export function fakeRequest({ method, url, headers = {} }) {
  return { method, url, headers };
}
