// Stand-in for chiitiler in local-bin.test.js's process-wiring tests. Never
// touches the network or renders anything -- just a plain loopback TCP/HTTP
// listener whose startup delay, exit code and shutdown behaviour are all
// controlled by env vars, so `src/bin/local.js`'s own wiring (wait for
// chiitiler to be listening before starting the shim; exit non-zero if
// chiitiler exits on its own; forward SIGINT/SIGTERM to kill it) can be
// tested without spawning the real chiitiler binary.
//
// Env vars:
// - CHIITILER_STUB_PORT (required to do anything): port to listen on,
//   loopback only. Without it, this module does nothing at all -- `npm
//   test`'s plain `node --test` globs every file under `test/`, this one
//   included (same as test/helpers/fixtures.js), so loading it with no
//   env vars set must be a harmless no-op, not an exit(1).
// - CHIITILER_STUB_DELAY_MS (default 0): wait this long before listening.
// - CHIITILER_STUB_EXIT_CODE (optional): if set, exit with this code
//   immediately instead of ever listening (simulates chiitiler failing to
//   start).
// - CHIITILER_STUB_EXIT_FILE (optional): on SIGTERM/SIGINT, write a line
//   naming the signal to this file before exiting 0, so a test can confirm
//   this process really was asked to stop.

import http from 'node:http';
import { writeFileSync } from 'node:fs';

const port = Number(process.env.CHIITILER_STUB_PORT);

if (Number.isInteger(port)) {
  const delayMs = Number(process.env.CHIITILER_STUB_DELAY_MS ?? 0);
  const exitCode = process.env.CHIITILER_STUB_EXIT_CODE;
  const exitFile = process.env.CHIITILER_STUB_EXIT_FILE;

  if (exitCode !== undefined) {
    process.exit(Number(exitCode));
  } else {
    const server = http.createServer((req, res) => {
      res.writeHead(200, { 'Content-Type': 'text/plain' });
      res.end('chiitiler-stub');
    });

    const shutdown = (signal) => {
      if (exitFile) {
        writeFileSync(exitFile, `killed:${signal}\n`);
      }
      server.close(() => process.exit(0));
      // Don't let a stuck connection hang the test forever.
      setTimeout(() => process.exit(0), 1000);
    };

    process.once('SIGTERM', () => shutdown('SIGTERM'));
    process.once('SIGINT', () => shutdown('SIGINT'));

    setTimeout(() => {
      server.listen(port, '127.0.0.1');
    }, delayMs);
  }
}
