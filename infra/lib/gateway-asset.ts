import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { Code } from "aws-cdk-lib/aws-lambda";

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
/**
 * Fixed, non-random location for the placeholder package. `Code.fromAsset`
 * hashes a directory's contents, not its path, so a fresh `mkdtempSync`
 * directory on every call did not actually change the deployed asset hash
 * (verified: two successive `cdk synth` runs produced the same S3 key) - but
 * it did mean every synth left behind a new, never-cleaned-up temp directory.
 * A stable path avoids that and is easier to find while debugging. Review
 * finding (round 1, item 7).
 */
const PLACEHOLDER_DIR = path.join(
  os.tmpdir(),
  "portolan-tiles-infra-pmtiles-gateway-placeholder",
);

export function resolveGatewayAssetCode(
  gatewayAssetPath: string,
  infraRoot: string,
): Code {
  const resolved = path.resolve(infraRoot, gatewayAssetPath);
  if (fs.existsSync(resolved)) {
    // A path ending in .zip is used as-is; CDK does not re-zip it.
    return Code.fromAsset(resolved);
  }

  console.warn(
    `[infra] pmtiles-gateway asset not found at "${resolved}". ` +
      "Using a placeholder Lambda package so synth works without a Rust build. Do not deploy this stack as-is.",
  );
  fs.mkdirSync(PLACEHOLDER_DIR, { recursive: true });
  fs.writeFileSync(
    path.join(PLACEHOLDER_DIR, "bootstrap"),
    '#!/bin/sh\necho "placeholder pmtiles-gateway - not a real build, do not deploy" >&2\nexit 1\n',
    { mode: 0o755 },
  );
  return Code.fromAsset(PLACEHOLDER_DIR);
}
