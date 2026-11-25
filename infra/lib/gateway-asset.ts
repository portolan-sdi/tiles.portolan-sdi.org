import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { Code } from 'aws-cdk-lib/aws-lambda';

/**
 * Resolves the pmtiles-gateway Lambda deployment package.
 *
 * `gatewayAssetPath` is owned by a different task (the Rust build); it will
 * not exist until that task runs `cargo lambda build`. When it is missing,
 * this generates a tiny placeholder deployment package (a directory holding
 * a non-functional `bootstrap` script) so `cdk synth` and this package's
 * tests can run without the Rust toolchain or a prior build. CDK zips a
 * directory asset itself, in-process, so this needs no `zip` binary.
 */
export function resolveGatewayAssetCode(gatewayAssetPath: string, infraRoot: string): Code {
  const resolved = path.resolve(infraRoot, gatewayAssetPath);
  if (fs.existsSync(resolved)) {
    // A path ending in .zip is used as-is; CDK does not re-zip it.
    return Code.fromAsset(resolved);
  }

  // eslint-disable-next-line no-console
  console.warn(
    `[infra] pmtiles-gateway asset not found at "${resolved}". ` +
      'Using a placeholder Lambda package so synth works without a Rust build. Do not deploy this stack as-is.',
  );
  const placeholderDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pmtiles-gateway-placeholder-'));
  fs.writeFileSync(
    path.join(placeholderDir, 'bootstrap'),
    '#!/bin/sh\necho "placeholder pmtiles-gateway - not a real build, do not deploy" >&2\nexit 1\n',
    { mode: 0o755 },
  );
  return Code.fromAsset(placeholderDir);
}
