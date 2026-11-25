import { Match, Template } from 'aws-cdk-lib/assertions';
import { buildStacks } from './helpers/build-app';

describe('DataStack', () => {
  const { data } = buildStacks();
  const template = Template.fromStack(data);

  it('blocks public access on both buckets', () => {
    const buckets = template.findResources('AWS::S3::Bucket');
    const bucketList = Object.values(buckets);
    expect(bucketList.length).toBeGreaterThanOrEqual(2);
    for (const bucket of bucketList) {
      expect((bucket as { Properties: Record<string, unknown> }).Properties.PublicAccessBlockConfiguration).toEqual({
        BlockPublicAcls: true,
        BlockPublicPolicy: true,
        IgnorePublicAcls: true,
        RestrictPublicBuckets: true,
      });
    }
  });

  it('retains both buckets', () => {
    const buckets = template.findResources('AWS::S3::Bucket');
    for (const bucket of Object.values(buckets)) {
      expect((bucket as { DeletionPolicy: string }).DeletionPolicy).toBe('Retain');
    }
  });

  it('versions the site bucket and expires non-current versions after 30 days', () => {
    template.hasResourceProperties(
      'AWS::S3::Bucket',
      Match.objectLike({
        BucketName: 'tiles-portolan-sdi-org-site',
        VersioningConfiguration: { Status: 'Enabled' },
        LifecycleConfiguration: {
          Rules: Match.arrayWith([
            Match.objectLike({
              NoncurrentVersionExpiration: { NoncurrentDays: 30 },
            }),
          ]),
        },
      }),
    );
  });

  it('expires log bucket objects after 90 days', () => {
    template.hasResourceProperties(
      'AWS::S3::Bucket',
      Match.objectLike({
        BucketName: 'tiles-portolan-sdi-org-logs',
        LifecycleConfiguration: {
          Rules: Match.arrayWith([Match.objectLike({ ExpirationInDays: 90 })]),
        },
      }),
    );
  });
});
