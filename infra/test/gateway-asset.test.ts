import * as os from 'node:os';
import * as path from 'node:path';
import { AssetCode } from 'aws-cdk-lib/aws-lambda';
import { resolveGatewayAssetCode } from '../lib/gateway-asset';

describe('resolveGatewayAssetCode', () => {
  it('uses the same stable placeholder path every call, not a fresh mkdtemp directory each time', () => {
    const missingPath = 'does/not/exist/bootstrap.zip';
    const infraRoot = os.tmpdir(); // irrelevant to this branch; the path is missing either way

    const first = resolveGatewayAssetCode(missingPath, infraRoot) as AssetCode;
    const second = resolveGatewayAssetCode(missingPath, infraRoot) as AssetCode;

    expect(first.path).toBe(second.path);
    // A stable, descriptive location, not a randomized mkdtemp-xxxxxx suffix.
    expect(path.basename(first.path)).not.toMatch(/-[A-Za-z0-9]{6}$/);
  });
});
