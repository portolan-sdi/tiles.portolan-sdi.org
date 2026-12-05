#!/usr/bin/env node
// Stands in for the real "npx chiitiler" layer between `local.js`'s spawned
// child and the actual chiitiler process (Task 6 review round 1, Important
// finding 1): confirmed directly that `node_modules/.bin/chiitiler` only
// `exec`s `node` after npm's own `exec` machinery has already forked a
// layer, so the process `local.js` spawns is not necessarily the process
// doing the actual rendering. This wrapper reproduces that same shape --
// it SPAWNS (never `exec`s) its own argv as a grandchild, and deliberately
// never forwards any signal to it -- so a test can prove whether
// `local.js`'s shutdown reaches that grandchild, not just this layer.
//
// Env vars:
// - WRAPPER_PID_FILE (required to do anything; same no-op-if-unset
//   convention as chiitiler-stub.js, since `npm test`'s plain
//   `node --test` glob loads every file under test/, this one included):
//   written, synchronously, with the grandchild's pid right after
//   spawning it.

import { spawn } from 'node:child_process';
import { writeFileSync } from 'node:fs';

const pidFile = process.env.WRAPPER_PID_FILE;

if (pidFile) {
  const [, , ...grandchildArgs] = process.argv;
  const child = spawn(process.execPath, grandchildArgs, { stdio: 'inherit' });
  writeFileSync(pidFile, String(child.pid));
  // Exit when the grandchild does, but -- the whole point -- never signal
  // it on the way out ourselves.
  child.on('exit', (code) => process.exit(code ?? 0));
}
