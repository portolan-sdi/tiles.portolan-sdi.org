// Process wiring for `src/bin/local.js` (Task 5): it spawns chiitiler,
// waits for chiitiler to be *listening* before starting the shim, exits
// non-zero if chiitiler exits on its own, and kills chiitiler on SIGINT.
// chiitiler itself is always stubbed here (`test/fixtures/chiitiler-stub.js`,
// via CHIITILER_CMD) -- no real chiitiler, no network, in this suite.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import http from 'node:http';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const RASTERIZER_DIR = path.resolve(TEST_DIR, '..');
const LOCAL_BIN = path.join(RASTERIZER_DIR, 'src', 'bin', 'local.js');
const STUB = path.join(TEST_DIR, 'fixtures', 'chiitiler-stub.js');
const WRAPPER = path.join(TEST_DIR, 'fixtures', 'chiitiler-wrapper.js');

/** True if `pid` names a live process (review round 1: used to confirm a
 * process-group signal reached a grandchild, not just local.js's
 * immediate child). `EPERM` means the process exists but this test can't
 * signal it -- still alive. Only `ESRCH` means it's actually gone. */
function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err.code !== 'ESRCH';
  }
}

/** An OS-assigned loopback port, freed again right away for a child to bind. */
function getFreePort() {
  return new Promise((resolve, reject) => {
    const probe = http.createServer();
    probe.on('error', reject);
    probe.listen(0, '127.0.0.1', () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

/** `OPTIONS` to the shim -- the one request every test can make without
 * depending on chiitiler actually rendering anything (route.js/server.js
 * answer it directly, 204, no fetch involved). Rejects on connection
 * refused so callers can poll. */
function probeShim(shimPort) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { host: '127.0.0.1', port: shimPort, method: 'OPTIONS', path: '/rendered/x/y/z/0/0/0.png', timeout: 500 },
      (res) => {
        res.resume();
        resolve(res.statusCode);
      },
    );
    req.on('error', reject);
    req.on('timeout', () => {
      req.destroy(new Error('probe timed out'));
    });
    req.end();
  });
}

async function pollUntil(fn, { timeoutMs = 5000, intervalMs = 25 } = {}) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    try {
      return await fn();
    } catch (err) {
      if (Date.now() >= deadline) throw err;
      await new Promise((resolve) => setTimeout(resolve, intervalMs));
    }
  }
}

function spawnLocal(env) {
  return spawn(process.execPath, [LOCAL_BIN], {
    env: {
      ...process.env,
      SHIM_HOST: '127.0.0.1',
      CHIITILER_READY_POLL_MS: '20',
      CHIITILER_READY_TIMEOUT_MS: '4000',
      ...env,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
}

function waitForExit(child) {
  return new Promise((resolve) => {
    child.once('exit', (code, signal) => resolve({ code, signal }));
  });
}

test('local.js starts the shim only after the stub chiitiler is listening', async () => {
  const chiitilerPort = await getFreePort();
  const shimPort = await getFreePort();
  const delayMs = 300;
  const startedAt = Date.now();

  const child = spawnLocal({
    CHIITILER_CMD: `${process.execPath} ${STUB}`,
    CHIITILER_BASE: `http://127.0.0.1:${chiitilerPort}`,
    CHIITILER_STUB_PORT: String(chiitilerPort),
    CHIITILER_STUB_DELAY_MS: String(delayMs),
    SHIM_PORT: String(shimPort),
  });

  try {
    // Immediately after spawn, chiitiler hasn't started listening yet
    // (its own startTimeout hasn't fired), so the shim must not be up
    // either -- local.js has to be waiting, not racing ahead of it.
    await assert.rejects(() => probeShim(shimPort));

    const status = await pollUntil(() => probeShim(shimPort), { timeoutMs: 4000 });
    const readyAfterMs = Date.now() - startedAt;

    assert.equal(status, 204);
    assert.ok(
      readyAfterMs >= delayMs,
      `shim answered after only ${readyAfterMs}ms, before the stub's ${delayMs}ms startup delay elapsed`,
    );
  } finally {
    // SIGTERM, not SIGKILL: local.js must get the chance to run its own
    // shutdown and take the stub chiitiler process down with it -- a
    // SIGKILL here would orphan the stub (it inherits local.js's stdio,
    // so the orphan keeps those pipes open and the test runner hangs
    // waiting for them to close).
    child.kill('SIGTERM');
    await waitForExit(child);
  }
});

test('local.js exits non-zero when chiitiler exits', async () => {
  const chiitilerPort = await getFreePort();
  const shimPort = await getFreePort();

  const child = spawnLocal({
    CHIITILER_CMD: `${process.execPath} ${STUB}`,
    CHIITILER_BASE: `http://127.0.0.1:${chiitilerPort}`,
    CHIITILER_STUB_PORT: String(chiitilerPort),
    CHIITILER_STUB_EXIT_CODE: '7',
    SHIM_PORT: String(shimPort),
  });

  const startedAt = Date.now();
  const { code } = await waitForExit(child);
  const exitedAfterMs = Date.now() - startedAt;

  assert.notEqual(code, 0);
  // Event-driven on the child's own 'exit', not a fallback to the (much
  // longer) readiness-poll timeout -- otherwise this is just a slow pass.
  assert.ok(
    exitedAfterMs < 2000,
    `local.js took ${exitedAfterMs}ms to exit after chiitiler exited -- looks like it fell through to the readiness timeout instead of reacting to the exit`,
  );
});

test('local.js kills chiitiler on an uncaught exception in the shim', async () => {
  const chiitilerPort = await getFreePort();
  const shimPort = await getFreePort();
  const dir = await mkdtemp(path.join(tmpdir(), 'local-bin-test-'));
  const exitFile = path.join(dir, 'chiitiler-stub-exit.log');

  const child = spawnLocal({
    CHIITILER_CMD: `${process.execPath} ${STUB}`,
    CHIITILER_BASE: `http://127.0.0.1:${chiitilerPort}`,
    CHIITILER_STUB_PORT: String(chiitilerPort),
    CHIITILER_STUB_EXIT_FILE: exitFile,
    SHIM_PORT: String(shimPort),
    // Test-only hook (see src/bin/local.js): throws inside local.js's own
    // process right after the shim starts listening, simulating a bug in
    // the shim's request handling (review round 1's reproduced failure
    // mode) without needing a real crash-prone bug in server.js, which
    // isn't this task's file to introduce one into.
    LOCAL_SIMULATE_CRASH: 'true',
  });

  try {
    // Bounded: without an uncaughtException handler, local.js would
    // crash but never run shutdown(), so chiitiler is never asked to
    // exit and this would hang forever waiting for 'exit'. A timeout
    // here turns that into a clear failure instead of a stuck test run.
    const result = await Promise.race([
      waitForExit(child),
      new Promise((_, reject) =>
        setTimeout(() => reject(new Error('local.js did not exit after the simulated crash')), 3000),
      ),
    ]);

    assert.notEqual(result.code, 0);

    const contents = await readFile(exitFile, 'utf8');
    assert.match(
      contents,
      /^killed:SIGTERM$/m,
      'chiitiler should have been killed on the uncaught exception, but the stub never saw SIGTERM',
    );
  } finally {
    if (child.exitCode === null && child.signalCode === null) {
      child.kill('SIGKILL');
    }
    await rm(dir, { recursive: true, force: true });
  }
});

test('local.js signals the whole chiitiler process group, not just its immediate child (review round 1)', async () => {
  const chiitilerPort = await getFreePort();
  const shimPort = await getFreePort();
  const dir = await mkdtemp(path.join(tmpdir(), 'local-bin-test-'));
  const pidFile = path.join(dir, 'wrapper-grandchild.pid');
  let grandchildPid;

  // CHIITILER_CMD here has the same shape as the real default (`npx
  // chiitiler`): a layer (the wrapper, standing in for npx) that SPAWNS
  // rather than execs the actual renderer (the stub, standing in for
  // chiitiler). local.js only ever sees the wrapper's pid as "the
  // child" -- this is exactly the multi-process chain review round 1
  // found untested.
  const child = spawnLocal({
    CHIITILER_CMD: `${process.execPath} ${WRAPPER} ${STUB}`,
    CHIITILER_BASE: `http://127.0.0.1:${chiitilerPort}`,
    CHIITILER_STUB_PORT: String(chiitilerPort),
    SHIM_PORT: String(shimPort),
    WRAPPER_PID_FILE: pidFile,
  });

  try {
    await pollUntil(() => probeShim(shimPort), { timeoutMs: 4000 });

    grandchildPid = Number((await readFile(pidFile, 'utf8')).trim());
    assert.ok(Number.isInteger(grandchildPid) && grandchildPid > 0);
    assert.ok(
      isAlive(grandchildPid),
      'expected the stub (standing in for the real chiitiler process) to be running before shutdown',
    );

    child.kill('SIGINT');
    await waitForExit(child);

    // Bounded poll, not an immediate check: even a correct kill is not
    // instantaneous.
    await pollUntil(
      () => {
        if (isAlive(grandchildPid)) throw new Error('still alive');
      },
      { timeoutMs: 2000 },
    );
  } finally {
    // Best-effort cleanup only, in case the assertions above failed
    // (i.e. the bug this test guards against is back): the test's own
    // verdict already came from the assertions, not from this.
    if (grandchildPid && isAlive(grandchildPid)) {
      try {
        process.kill(grandchildPid, 'SIGKILL');
      } catch {
        // already gone
      }
    }
    if (child.exitCode === null && child.signalCode === null) {
      child.kill('SIGKILL');
    }
    await rm(dir, { recursive: true, force: true });
  }
});

test('local.js kills chiitiler on SIGINT', async () => {
  const chiitilerPort = await getFreePort();
  const shimPort = await getFreePort();
  const dir = await mkdtemp(path.join(tmpdir(), 'local-bin-test-'));
  const exitFile = path.join(dir, 'chiitiler-stub-exit.log');

  const child = spawnLocal({
    CHIITILER_CMD: `${process.execPath} ${STUB}`,
    CHIITILER_BASE: `http://127.0.0.1:${chiitilerPort}`,
    CHIITILER_STUB_PORT: String(chiitilerPort),
    CHIITILER_STUB_EXIT_FILE: exitFile,
    SHIM_PORT: String(shimPort),
  });

  try {
    await pollUntil(() => probeShim(shimPort), { timeoutMs: 4000 });

    child.kill('SIGINT');
    const { code } = await waitForExit(child);

    const contents = await readFile(exitFile, 'utf8');
    assert.match(contents, /^killed:SIGTERM$/m);
    // A user-requested interrupt is a clean shutdown, not a failure.
    assert.equal(code, 0);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
