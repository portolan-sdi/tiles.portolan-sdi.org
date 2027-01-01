import { Duration, RemovalPolicy, Stack, type StackProps } from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import type * as s3 from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";
import { siteBucketName } from "./data-stack";

export interface RasterDataStackProps extends StackProps {
  readonly config: AppConfig;
  /**
   * DataStack's site bucket (same region). The execution role's
   * `s3:GetObject` grant (below) is scoped to exactly `manifest/
   * raster.json` plus every `raster/{id}/mosaic.json` and
   * `raster/{id}/mosaic/{prefix}.json` key -- the document shapes
   * `app.py` reads directly via S3 (final review, C1/C3; #42's shards;
   * `docs/contracts.md` §18: "engine-internal documents are read via S3,
   * never through the public edge"). Both stay unreachable from the
   * public edge (`edge/viewer-request.js`'s own route allowlist, and
   * CloudFront's `DenyCloudFrontManifestAccess`-equivalent bucket-policy
   * posture) -- this grant is the ONLY path either document is ever read
   * through in production.
   */
  readonly siteBucket: s3.IBucket;
}

export const RASTER_DATA_FUNCTION_NAME = "portolan-raster-data";
export const RASTER_DATA_REPOSITORY_NAME = "portolan-raster-data";

/** Key the execution role may read for the manifest, and only that key. */
const MANIFEST_OBJECT_KEY = "manifest/raster.json";

/**
 * Every `cog-mosaic` record's own `mosaic.json`, at
 * `raster/{raster_id}/mosaic.json` (`sync`'s own `mosaics.documents_for`/
 * `documents.raster_mosaic_url`) -- an S3 key GLOB, not a literal key:
 * `raster_id` itself always contains at least one more `/` (contracts.md
 * §18's raster-ID shape), and S3 `Resource` wildcards match across `/`
 * boundaries, so this one pattern covers every mosaic regardless of how
 * many path segments its own id has.
 */
export const MOSAIC_OBJECT_KEY_PATTERN = "raster/*/mosaic.json";

/**
 * Every quadkey-prefix SHARD of a mosaic, at
 * `raster/{raster_id}/mosaic/{prefix}.json` (#42, issue #36 G5 --
 * `sync`'s own `mosaics.shard_document_key`, derived at request time by
 * `portolan_raster_data.mosaic.shard_url` from the root key above).
 * Needed as its own pattern: the root glob ends in the literal
 * `mosaic.json`, which a shard key never does, so without this line the
 * engine reads the root document and then gets `AccessDenied` on every
 * shard it tries -- i.e. every mosaic tile.
 *
 * Breadth, stated rather than implied: an IAM `*` matches across `/`, so
 * this grants `s3:GetObject` on ANY key under `raster/` that has a
 * `/mosaic/` segment somewhere and ends in `.json` -- strictly more than
 * the keys `sync` writes (whose prefix segment is 1-8 base-4 digits and
 * whose raster id has a bounded shape). The same is true of the root
 * pattern above, whose `*` likewise spans `/`. Narrowing it further
 * would mean enumerating one statement per prefix length, which buys
 * nothing real here: the grant is read-only, confined to the `raster/`
 * prefix of a bucket whose entire contents are documents this service
 * publishes, and every other document family the bucket holds lives
 * under a different top-level prefix. What matters -- and what the test
 * asserts -- is that it is never `grantRead`, never `s3:*` and never a
 * `"*"` resource.
 */
export const MOSAIC_SHARD_OBJECT_KEY_PATTERN = "raster/*/mosaic/*.json";

/**
 * Environment for the raster-data Lambda (docs/contracts.md §17/§18;
 * engines/raster-data/src/portolan_raster_data/config.py's own variable
 * list and defaults, which these values match exactly).
 *
 * `RASTER_DOCUMENTS_BUCKET` + `RASTER_MANIFEST_KEY` (final review, C1),
 * NOT `RASTER_MANIFEST_URL`: a plain HTTPS URL never worked here in
 * production -- `manifest/raster.json` is deliberately unreachable from
 * outside the account (the edge's own route allowlist and the site
 * bucket's deny-from-CloudFront posture both keep it closed), so
 * `fetch_url`'s bare `urllib.request.urlopen` had nothing it could ever
 * actually reach. `config.py`'s S3 access mode -- a plain `s3:GetObject`,
 * SigV4-signed by boto3's default credential chain, through the execution
 * role's own grant below -- is what actually works, for both the manifest
 * and (per C3) every mosaic document the SAME bucket holds.
 *
 * The `GDAL_*` entries are Lambda-process-level config, layered on top of
 * (not a substitute for) `gdalenv.py`'s own `GDAL_ENV`, which the app
 * applies in-process around every `rasterio.Env(**GDAL_ENV)` call.
 * `AWS_NO_SIGN_REQUEST` and `GDAL_HTTP_UNSAFESSL` are not in `GDAL_ENV`
 * itself (gdalenv.py never touches the S3/TLS-bypass knobs, because this
 * app never opens an `s3://` URL or disables TLS verification) -- setting
 * them here is a floor against any GDAL call this app ever makes outside
 * that wrapped scope, never relied upon as the only place these are set.
 * Deliberately excludes any `AWS_ACCESS_KEY*`/`AWS_PROFILE`: this
 * function's role has no credential of its own to leak into that
 * variable, and GDAL must never be handed one.
 *
 * KEEP IN STEP WITH `engines/raster-data/src/portolan_raster_data/gdalenv.py`:
 * `CPL_VSIL_CURL_ALLOWED_EXTENSIONS` below must match that module's
 * `GDAL_ENV["CPL_VSIL_CURL_ALLOWED_EXTENSIONS"]` exactly
 * (`.tif,.TIF,.tiff`, uppercase `.TIF` included). `rasterio.Env(**GDAL_ENV)`
 * shadows this process-level value for every wrapped open/read today, so a
 * mismatch is latent -- but any future GDAL call made outside that wrap
 * would see this value instead and silently miss uppercase-extension
 * COGs, so the two must never drift apart.
 */
function rasterDataEnvironment(
  domainName: string,
  documentsBucketName: string,
): Record<string, string> {
  return {
    PUBLIC_BASE: `https://${domainName}`,
    RASTER_DOCUMENTS_BUCKET: documentsBucketName,
    RASTER_MANIFEST_KEY: MANIFEST_OBJECT_KEY,
    // KEEP IN STEP with config.py's DEFAULT_DATASET_CACHE_SIZE, which
    // carries the full reasoning: a three-band group's tile opens up to
    // MAX_MOSAIC_ITEMS_PER_TILE (8) x 3 = 24 readers, so 8 thrashed the
    // cache to a 0% hit rate for band groups (review of #111).
    DATASET_CACHE_SIZE: "32",
    TILE_TIMEOUT_S: "25",
    MANIFEST_REFRESH_S: "60",
    MAX_IMAGE_BYTES: "4194304",
    AWS_NO_SIGN_REQUEST: "YES",
    GDAL_DISABLE_READDIR_ON_OPEN: "EMPTY_DIR",
    // Keep in step with gdalenv.py's GDAL_ENV -- see the KEEP IN STEP
    // comment above.
    CPL_VSIL_CURL_ALLOWED_EXTENSIONS: ".tif,.TIF,.tiff",
    GDAL_HTTP_UNSAFESSL: "NO",
  };
}

/**
 * ECR repository + (conditionally) the raster-data Lambda, its function
 * URL, and everything that watches it. Modeled directly on
 * RasterizerStack (Task 9) -- same two-switch dark-by-default shape, same
 * repo-only bootstrap, same CloudFront-only function-URL policy, same log
 * retention/removal choice (RETAIN; never recreate a log group CDK
 * already created under this fixed name, which is exactly the collision
 * that bit Phase 2's rollout the first time a repository-only deploy ran
 * again after the Lambda already existed).
 *
 *  - `config.rasterDataImageTag` is read *here*: unset/empty means this
 *    stack creates the ECR repository only -- no function, no function
 *    URL, no alarms -- so a plain `cdk deploy` of this stack is always
 *    safe to run before any image has ever been pushed.
 *  - `config.rasterRouting` is *not* read here at all; it exists purely
 *    so Task 12's CdnStack wiring has a switch to read once it exists
 *    (mirrors `renderedRouting`/`rasterizerImageTag`'s separation).
 *
 * Architecture is ARM_64 (Task 9's image: `engines/raster-data/Dockerfile`
 * builds for `linux/arm64`/Graviton) -- NOT RasterizerStack's own
 * X86_64 (that image targets Lambda's other architecture; the two engines
 * run on different ones). Timeout is 29s: `TILE_TIMEOUT_S` (25s, the
 * contract's binding ceiling, docs/contracts.md §17) plus a margin, but
 * kept at 1s under CloudFront's 30s default origin-response timeout --
 * so on a slow tile, this function's own 502 (contracts.md §17's table)
 * is what reaches the client, never a CloudFront 504 racing it.
 */
export class RasterDataStack extends Stack {
  public readonly repository: ecr.Repository;
  public readonly functionUrl?: lambda.IFunctionUrl;

  constructor(scope: Construct, id: string, props: RasterDataStackProps) {
    super(scope, id, props);
    const { config, siteBucket } = props;

    // Outlives any one Lambda deploy -- RETAIN, same convention as
    // RasterizerStack's own repository and DataStack's durable buckets.
    this.repository = new ecr.Repository(this, "RasterDataRepository", {
      repositoryName: RASTER_DATA_REPOSITORY_NAME,
      imageScanOnPush: true,
      removalPolicy: RemovalPolicy.RETAIN,
      lifecycleRules: [
        {
          description: "Keep the 10 most recently pushed images.",
          rulePriority: 1,
          tagStatus: ecr.TagStatus.ANY,
          maxImageCount: 10,
        },
      ],
    });

    if (!config.rasterDataImageTag) {
      return;
    }

    const role = new iam.Role(this, "RasterDataExecutionRole", {
      roleName: "portolan-raster-data-execution",
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      description:
        "portolan-raster-data: CloudWatch Logs plus s3:GetObject on manifest/raster.json, raster/*/mosaic.json and raster/*/mosaic/*.json (IAM globs span /, so broader than the keys sync writes) -- nothing else.",
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "service-role/AWSLambdaBasicExecutionRole",
        ),
      ],
    });

    // REVIEW FOCUS 1: scoped to these three object-key PATTERNS -- never
    // `grantRead` (which would also add `s3:List*` on the bucket ARN
    // itself), never `s3:*`, never a `"*"` resource. The two mosaic
    // globs (final review, C3; #42's shard twin) match across `/`, so
    // they are broader than the keys `sync` actually writes -- see
    // MOSAIC_SHARD_OBJECT_KEY_PATTERN's own comment -- but still a long
    // way from "every object in the bucket": read-only, under the
    // `raster/` prefix alone, and every other document family the site
    // bucket holds lives under a different top-level prefix.
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadRasterManifestAndMosaicObjects",
        actions: ["s3:GetObject"],
        resources: [
          siteBucket.arnForObjects(MANIFEST_OBJECT_KEY),
          siteBucket.arnForObjects(MOSAIC_OBJECT_KEY_PATTERN),
          siteBucket.arnForObjects(MOSAIC_SHARD_OBJECT_KEY_PATTERN),
        ],
      }),
    );

    const logGroup = new logs.LogGroup(this, "RasterDataLogGroup", {
      logGroupName: `/aws/lambda/${RASTER_DATA_FUNCTION_NAME}`,
      retention: logs.RetentionDays.TWO_WEEKS,
    });

    const rasterDataFunction = new lambda.DockerImageFunction(
      this,
      "RasterDataFunction",
      {
        functionName: RASTER_DATA_FUNCTION_NAME,
        description:
          "portolan-raster-data: serves /raster COG and Zarr tiles, TileJSON and info via titiler, behind Lambda Web Adapter.",
        code: lambda.DockerImageCode.fromEcr(this.repository, {
          tagOrDigest: config.rasterDataImageTag,
        }),
        architecture: lambda.Architecture.ARM_64,
        memorySize: config.rasterDataMemoryMb,
        timeout: Duration.seconds(29),
        role,
        logGroup,
        // Unset by default -- the account's Lambda concurrency quota is
        // still 10 (as of this writing), and any reservation needs 10
        // unreserved, so a default here would get this stack's deploy
        // rejected. Mirrors rasterizerReservedConcurrency exactly. Until
        // the quota is raised, the active controls against a runaway
        // raster-data Lambda are the errors/throttles/duration alarms
        // below (see infra/README.md).
        reservedConcurrentExecutions: config.rasterDataReservedConcurrency,
        environment: rasterDataEnvironment(
          config.domainName,
          siteBucketName(config.domainName),
        ),
      },
    );

    const functionUrl = rasterDataFunction.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.AWS_IAM,
      invokeMode: lambda.InvokeMode.BUFFERED,
    });
    this.functionUrl = functionUrl;

    // Same cycle-free, hand-built CloudFront permission pair as
    // RasterizerStack (see its own longer comment): CdnStack (Task 12)
    // will depend on this stack for `functionUrl`, so this stack must not
    // depend back on CdnStack just to scope `sourceArn` to the real
    // distribution ARN. The account holds exactly one CloudFront
    // distribution, so the wildcard resource plus the
    // cloudfront.amazonaws.com service principal is the cycle-free
    // equivalent of scoping to it.
    const sourceArn = `arn:aws:cloudfront::${config.account}:distribution/*`;
    new lambda.CfnPermission(this, "InvokeFunctionUrlFromCloudFront", {
      principal: "cloudfront.amazonaws.com",
      action: "lambda:InvokeFunctionUrl",
      functionName: functionUrl.functionArn,
      sourceArn,
    });
    new lambda.CfnPermission(this, "InvokeFunctionFromCloudFront", {
      principal: "cloudfront.amazonaws.com",
      action: "lambda:InvokeFunction",
      functionName: functionUrl.functionArn,
      sourceArn,
      invokedViaFunctionUrl: true,
    });

    // Self-contained circuit-breaker visibility, same as RasterizerStack:
    // no action/topic wired here.
    new cloudwatch.Alarm(this, "RasterDataErrorsAlarm", {
      alarmDescription:
        "portolan-raster-data is returning Lambda invocation errors.",
      metric: rasterDataFunction.metricErrors({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "RasterDataThrottlesAlarm", {
      alarmDescription: "portolan-raster-data invocations are being throttled.",
      metric: rasterDataFunction.metricThrottles({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    // Aligned to TILE_TIMEOUT_S (25s, the contract's binding latency
    // ceiling, docs/contracts.md §17) rather than this function's own
    // padded 29s Lambda timeout: approaching the contract's own ceiling
    // is the operationally meaningful signal, same reasoning as
    // RasterizerStack's own p99 alarm (there, 20s against a 25s timeout).
    new cloudwatch.Alarm(this, "RasterDataP99DurationAlarm", {
      alarmDescription:
        "portolan-raster-data p99 duration is approaching the 25s TILE_TIMEOUT_S budget.",
      metric: rasterDataFunction.metricDuration({
        period: Duration.minutes(5),
        statistic: "p99",
      }),
      threshold: Duration.seconds(25).toMilliseconds(),
      evaluationPeriods: 3,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
    });
  }
}
