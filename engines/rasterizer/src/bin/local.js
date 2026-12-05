#!/usr/bin/env node
// Local dev/demo launcher (Task 5, the first point Phase 2 is visible: a
// real tile of a real published style, rendered on this machine, no AWS
// and no Docker).
//
// Spawns chiitiler on loopback (CHIITILER_CMD, default `npx chiitiler` --
// see the README for why that's the command and not `chiitiler serve`),
// waits until it is actually accepting connections, and only then starts
// the shim (`createServer` from `../server.js`, configured by
// `loadConfig` from `../config.js`) on `SHIM_HOST:SHIM_PORT` (default
// `127.0.0.1:8080`). The shim is never started against a chiitiler that
// isn't there yet, so its first real request doesn't race chiitiler's own
// startup.
//
// If chiitiler exits on its own (crash, bad config, anything), there is
// nothing left to render with: the shim is torn down and this process
// exits non-zero. On SIGINT/SIGTERM, both are torn down and this process
// exits 0 -- a user-requested stop is not a failure. Either way this is a
// local launcher, not a service that has to drain in-flight traffic, so
// shutdown calls `process.exit` directly rather than waiting for the
// event loop to empty itself (which a kept-alive HTTP socket could stall
// indefinitely).

import { spawn } from 'node:child_process';
import net from 'node:net';
import { pathToFileURL } from 'node:url';
import { loadConfig } from '../config.js';
import { createServer } from '../server.js';

const SHIM_HOST = process.env.SHIM_HOST ?? '127.0.0.1';
const SHIM_PORT = Number(process.env.SHIM_PORT ?? 8080);
const READY_POLL_MS = Number(process.env.CHIITILER_READY_POLL_MS ?? 200);
const READY_TIMEOUT_MS = Number(process.env.CHIITILER_READY_TIMEOUT_MS ?? 30000);
const SHUTDOWN_GRACE_MS = Number(process.env.LOCAL_SHUTDOWN_GRACE_MS ?? 250);

function splitCommand(raw) {
  const parts = raw.split(' ').filter((part) => part.length > 0);
  if (parts.length === 0) throw new RangeError('CHIITILER_CMD must not be empty');
  return parts;
}

// Polls a bare TCP connect (not an HTTP request -- chiitiler's protocol
// doesn't matter here, only whether something is listening yet) until it
// succeeds, `isStopped()` turns true, or `timeoutMs` elapses.
function waitForPort(host, port, { timeoutMs, intervalMs, isStopped }) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + timeoutMs;
    const attempt = () => {
      if (isStopped()) {
        reject(new Error('stopped while waiting for chiitiler'));
        return;
      }
      const socket = net.createConnection({ host, port });
      socket.once('connect', () => {
        socket.end();
        resolve();
      });
      socket.once('error', () => {
        socket.destroy();
        if (isStopped()) {
          reject(new Error('stopped while waiting for chiitiler'));
        } else if (Date.now() >= deadline) {
          reject(new Error(`timed out waiting for chiitiler at ${host}:${port}`));
        } else {
          setTimeout(attempt, intervalMs);
        }
      });
    };
    attempt();
  });
}

/**
 * Runs the launcher: spawns chiitiler, waits for it, starts the shim, and
 * wires up teardown. Never resolves/settles in the normal case -- it runs
 * until `shutdown` calls `process.exit`. Exported for a test that wants to
 * call it in-process; this suite instead spawns this file as a real child
 * process, closer to how it's actually used.
 * @param {Record<string, string | undefined>} env
 */
export async function main(env = process.env) {
  const config = loadConfig(env);
  const chiitilerUrl = new URL(config.chiitilerBase);
  const chiitilerHost = chiitilerUrl.hostname;
  const chiitilerPort = Number(chiitilerUrl.port || 80);

  // review round 1: the default `CHIITILER_CMD` (`npx chiitiler`) is not
  // the chiitiler process itself -- confirmed directly that
  // `node_modules/.bin/chiitiler` only `exec`s `node` after npm's own
  // `exec` machinery has already forked a layer, so `child` below is
  // that layer, not necessarily the real renderer. `detached: true`
  // makes `child` the leader of its own new process group; any further
  // descendant it spawns (rather than `exec`s) inherits that same
  // group unless it deliberately detaches itself again. Signalling the
  // group (`process.kill(-child.pid, sig)`) in `killChild` below, not
  // just `child` itself, reaches that whole chain regardless of how
  // many layers of fork/exec sit between `child` and the actual
  // chiitiler process.
  const [cmd, ...args] = splitCommand(env.CHIITILER_CMD ?? 'npx chiitiler');
  const child = spawn(cmd, args, { stdio: 'inherit', env, detached: true });

  // Signals chiitiler's whole process group, not just `child` itself
  // (see the comment above `child`'s own `spawn`). `process.kill` with a
  // negative pid is a group signal on POSIX; `-child.pid` is correct
  // exactly because `detached: true` made `child` its own group leader.
  // Falls back to signalling `child` directly if the group itself is
  // already gone (`ESRCH` -- e.g. a race with the child's own exit).
  function killChild(sig) {
    try {
      process.kill(-child.pid, sig);
    } catch (err) {
      if (err?.code !== 'ESRCH') throw err;
      try {
        child.kill(sig);
      } catch {
        // already gone -- nothing left to signal.
      }
    }
  }

  let stopped = false;
  let shimServer;

  function shutdown(exitCode) {
    if (stopped) return;
    stopped = true;
    if (shimServer) {
      shimServer.closeAllConnections();
      shimServer.close();
    }
    if (child.exitCode === null && child.signalCode === null) {
      killChild('SIGTERM');
    }
    // Not `.unref()`'d: it must itself keep the event loop alive for the
    // grace period, otherwise Node can drain the loop and exit with its
    // own default code (0) the moment nothing else is pending -- racing
    // past this timer and silently discarding `exitCode`.
    setTimeout(() => process.exit(exitCode), SHUTDOWN_GRACE_MS);
  }

  child.on('exit', (code, signal) => {
    if (stopped) return;
    // chiitiler went away on its own -- nothing left to render with.
    console.error(`local: chiitiler exited unexpectedly (code=${code}, signal=${signal})`);
    shutdown(code && code !== 0 ? code : 1);
  });

  for (const signal of ['SIGINT', 'SIGTERM']) {
    process.once(signal, () => {
      console.error(`local: ${signal} received, shutting down`);
      shutdown(0);
    });
  }

  // review round 1: without these, a bug in the shim's own request
  // handling (e.g. a thrown error, or a rejected promise nothing awaits)
  // crashes this process via Node's default uncaughtException/
  // unhandledRejection behaviour -- which skips `shutdown()` entirely and
  // orphans the chiitiler child (reparented to PID 1, still listening on
  // loopback; reproduced directly in review). These two handlers make
  // that the same shutdown(1) path as every other failure here.
  process.on('uncaughtException', (err) => {
    console.error(`local: uncaught exception, shutting down: ${err?.stack ?? err}`);
    shutdown(1);
  });
  process.on('unhandledRejection', (reason) => {
    console.error(`local: unhandled rejection, shutting down: ${reason?.stack ?? reason}`);
    shutdown(1);
  });

  try {
    await waitForPort(chiitilerHost, chiitilerPort, {
      timeoutMs: READY_TIMEOUT_MS,
      intervalMs: READY_POLL_MS,
      isStopped: () => stopped,
    });
  } catch (err) {
    if (!stopped) {
      console.error(`local: ${err.message}`);
      shutdown(1);
    }
    return;
  }

  if (stopped) return;

  shimServer = createServer({ config });
  await new Promise((resolve, reject) => {
    shimServer.once('error', reject);
    shimServer.listen(SHIM_PORT, SHIM_HOST, resolve);
  });
  console.error(`local: shim listening on http://${SHIM_HOST}:${SHIM_PORT}`);
  console.error(`local: chiitiler listening on ${config.chiitilerBase}`);

  if (env.LOCAL_SIMULATE_CRASH === 'true') {
    // Test-only (test/local-bin.test.js, "kills chiitiler on an uncaught
    // exception in the shim"): deliberately throws here to exercise the
    // uncaughtException handler above against a real crash, without
    // needing a real crash-prone bug in server.js's request handling --
    // not this task's file to introduce one into. Never set outside that
    // test.
    setImmediate(() => {
      throw new Error('local: LOCAL_SIMULATE_CRASH=true, simulating a shim crash');
    });
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  main();
}
