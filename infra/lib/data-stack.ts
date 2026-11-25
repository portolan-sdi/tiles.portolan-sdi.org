import { Duration, RemovalPolicy, Stack, type StackProps } from 'aws-cdk-lib';
import * as s3 from 'aws-cdk-lib/aws-s3';
import type { Construct } from 'constructs';
import type { AppConfig } from './config';

export interface DataStackProps extends StackProps {
  readonly config: AppConfig;
}

/** Deterministic bucket name, so other stacks can reference it without a CloudFormation export/import. */
export function siteBucketName(domainName: string): string {
  return `${domainName.replace(/\./g, '-')}-site`;
}

export function logBucketName(domainName: string): string {
  return `${domainName.replace(/\./g, '-')}-logs`;
}

export class DataStack extends Stack {
  public readonly siteBucket: s3.Bucket;
  public readonly logBucket: s3.Bucket;

  constructor(scope: Construct, id: string, props: DataStackProps) {
    super(scope, id, props);
    const { config } = props;

    this.logBucket = new s3.Bucket(this, 'LogBucket', {
      bucketName: logBucketName(config.domainName),
      removalPolicy: RemovalPolicy.RETAIN,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      // CloudFront's standard access-logging delivery writes via a canned ACL grant,
      // which needs ACLs enabled on the bucket.
      objectOwnership: s3.ObjectOwnership.OBJECT_WRITER,
      accessControl: s3.BucketAccessControl.LOG_DELIVERY_WRITE,
      lifecycleRules: [
        {
          id: 'ExpireAccessLogs',
          enabled: true,
          expiration: Duration.days(90),
        },
      ],
    });

    this.siteBucket = new s3.Bucket(this, 'SiteBucket', {
      bucketName: siteBucketName(config.domainName),
      removalPolicy: RemovalPolicy.RETAIN,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      // Deliberately false: `enforceSSL: true` would make this bucket construct
      // create its own AWS::S3::BucketPolicy, and S3 allows only one bucket
      // policy per bucket. CdnStack owns the single policy for this bucket
      // (OAC allow + secure-transport deny + a manifest/* deny) because the
      // OAC grant has to live there anyway - see cdn-stack.ts. A second policy
      // defined here would make whichever stack deploys last silently replace
      // the other's. Review finding (round 1, Critical).
      enforceSSL: false,
      versioned: true,
      lifecycleRules: [
        {
          id: 'ExpireNonCurrentVersions',
          enabled: true,
          noncurrentVersionExpiration: Duration.days(30),
        },
      ],
    });
  }
}
