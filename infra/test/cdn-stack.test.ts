import * as fs from 'node:fs';
import * as path from 'node:path';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { buildStacks } from './helpers/build-app';

const CACHING_OPTIMIZED_POLICY_ID = '658327ea-f89d-4fab-a63d-7e88639e58f6';
const SIMPLE_CORS_POLICY_ID = '60669652-455b-4ae9-85a4-c4c02393f86c';

describe('CdnStack', () => {
  const { compute, cdn } = buildStacks();
  const template = Template.fromStack(cdn);

  it('sets the gateway function URL to AuthType AWS_IAM, invoke mode BUFFERED', () => {
    // The AWS::Lambda::Url resource itself is defined in ComputeStack (see its
    // module comment on why that does not create a cross-stack OAC cycle);
    // CdnStack only imports the resulting FunctionUrl to build the origin.
    Template.fromStack(compute).hasResourceProperties('AWS::Lambda::Url', {
      AuthType: 'AWS_IAM',
      InvokeMode: 'BUFFERED',
    });
  });

  it('grants CloudFront both lambda:InvokeFunctionUrl and lambda:InvokeFunction, scoped to the distribution', () => {
    const permissions = Object.values(template.findResources('AWS::Lambda::Permission')).map(
      (p) => (p as { Properties: Record<string, unknown> }).Properties,
    );

    const invokeUrlPermission = permissions.find((p) => p.Action === 'lambda:InvokeFunctionUrl');
    const invokeFunctionPermission = permissions.find((p) => p.Action === 'lambda:InvokeFunction');

    expect(invokeUrlPermission).toBeDefined();
    expect(invokeFunctionPermission).toBeDefined();

    for (const permission of [invokeUrlPermission, invokeFunctionPermission]) {
      expect(permission?.Principal).toBe('cloudfront.amazonaws.com');
      // Scoped to *this* distribution, not "*" - the SourceArn is built from
      // a same-stack Ref to the Distribution resource, never a literal "*".
      expect(JSON.stringify(permission?.SourceArn)).not.toBe('"*"');
      expect(JSON.stringify(permission?.SourceArn)).toContain('Distribution');
    }
  });

  it('never forwards query strings, cookies or headers on any behavior (managed CachingOptimized everywhere)', () => {
    template.hasResourceProperties(
      'AWS::CloudFront::Distribution',
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          DefaultCacheBehavior: Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
          CacheBehaviors: Match.arrayWith([
            Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
            Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
            Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
          ]),
        }),
      }),
    );
  });

  it('orders behaviors *.json, /vector/*, /basemaps/tiles/*, with default falling through to the site bucket', () => {
    const distributions = template.findResources('AWS::CloudFront::Distribution');
    const [distribution] = Object.values(distributions) as Array<{
      Properties: { DistributionConfig: { CacheBehaviors: Array<{ PathPattern: string }> } };
    }>;
    const pathPatterns = distribution.Properties.DistributionConfig.CacheBehaviors.map((b) => b.PathPattern);
    expect(pathPatterns).toEqual(['*.json', '/vector/*', '/basemaps/tiles/*']);
  });

  it('puts the managed SimpleCORS response headers policy on the two site-bucket behaviors only', () => {
    const distributions = template.findResources('AWS::CloudFront::Distribution');
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: {
          DefaultCacheBehavior: { ResponseHeadersPolicyId?: string };
          CacheBehaviors: Array<{ PathPattern: string; ResponseHeadersPolicyId?: string }>;
        };
      };
    }>;
    const { DefaultCacheBehavior, CacheBehaviors } = distribution.Properties.DistributionConfig;

    expect(DefaultCacheBehavior.ResponseHeadersPolicyId).toBe(SIMPLE_CORS_POLICY_ID);

    const byPattern = Object.fromEntries(CacheBehaviors.map((b) => [b.PathPattern, b.ResponseHeadersPolicyId]));
    expect(byPattern['*.json']).toBe(SIMPLE_CORS_POLICY_ID);
    expect(byPattern['/vector/*']).toBeUndefined();
    expect(byPattern['/basemaps/tiles/*']).toBeUndefined();
  });

  it('allows GET/HEAD/OPTIONS and caches OPTIONS on every behavior', () => {
    const distributions = template.findResources('AWS::CloudFront::Distribution');
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: {
          DefaultCacheBehavior: { AllowedMethods: string[]; CachedMethods: string[] };
          CacheBehaviors: Array<{ AllowedMethods: string[]; CachedMethods: string[] }>;
        };
      };
    }>;
    const behaviors = [
      distribution.Properties.DistributionConfig.DefaultCacheBehavior,
      ...distribution.Properties.DistributionConfig.CacheBehaviors,
    ];
    for (const behavior of behaviors) {
      expect(behavior.AllowedMethods.slice().sort()).toEqual(['GET', 'HEAD', 'OPTIONS']);
      expect(behavior.CachedMethods.slice().sort()).toEqual(['GET', 'HEAD', 'OPTIONS']);
    }
  });

  it('redirects to HTTPS, serves HTTP/2+3, IPv6 and price class All', () => {
    template.hasResourceProperties(
      'AWS::CloudFront::Distribution',
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          DefaultCacheBehavior: Match.objectLike({ ViewerProtocolPolicy: 'redirect-to-https' }),
          HttpVersion: 'http2and3',
          IPV6Enabled: true,
          PriceClass: 'PriceClass_All',
        }),
      }),
    );
  });

  it('applies a 5s error-caching TTL to the 5xx family', () => {
    template.hasResourceProperties(
      'AWS::CloudFront::Distribution',
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          CustomErrorResponses: Match.arrayWith(
            [500, 502, 503, 504].map((code) =>
              Match.objectLike({ ErrorCode: code, ErrorCachingMinTTL: 5 }),
            ),
          ),
        }),
      }),
    );
  });

  it('sets a 10s origin response (read) timeout for the gateway origin', () => {
    template.hasResourceProperties(
      'AWS::CloudFront::Distribution',
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          Origins: Match.arrayWith([
            Match.objectLike({
              CustomOriginConfig: Match.objectLike({ OriginReadTimeout: 10 }),
            }),
          ]),
        }),
      }),
    );
  });

  it('logs to the log bucket', () => {
    template.hasResourceProperties(
      'AWS::CloudFront::Distribution',
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          Logging: Match.objectLike({ Prefix: 'cloudfront-access-logs/' }),
        }),
      }),
    );
  });

  it('uses the certificate and WAF web ACL from EdgeStack', () => {
    template.hasResourceProperties(
      'AWS::CloudFront::Distribution',
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          ViewerCertificate: Match.objectLike({ AcmCertificateArn: Match.anyValue() }),
          WebACLId: Match.anyValue(),
        }),
      }),
    );
  });

  it('attaches the viewer-request CloudFront Function (runtime 2.0) to every behavior', () => {
    const distributions = template.findResources('AWS::CloudFront::Distribution');
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: {
          DefaultCacheBehavior: { FunctionAssociations: Array<{ EventType: string }> };
          CacheBehaviors: Array<{ FunctionAssociations: Array<{ EventType: string }> }>;
        };
      };
    }>;
    const behaviors = [
      distribution.Properties.DistributionConfig.DefaultCacheBehavior,
      ...distribution.Properties.DistributionConfig.CacheBehaviors,
    ];
    for (const behavior of behaviors) {
      expect(behavior.FunctionAssociations).toHaveLength(1);
      expect(behavior.FunctionAssociations[0].EventType).toBe('viewer-request');
    }

    template.hasResourceProperties('AWS::CloudFront::Function', {
      FunctionConfig: Match.objectLike({ Runtime: 'cloudfront-js-2.0' }),
    });
  });

  it('the CloudFront Function code equals edge/viewer-request.js verbatim', () => {
    const expectedSource = fs.readFileSync(
      path.join(__dirname, '..', '..', 'edge', 'viewer-request.js'),
      'utf8',
    );
    template.hasResourceProperties('AWS::CloudFront::Function', {
      FunctionCode: expectedSource,
    });
  });

  it('creates the A and AAAA alias records here (not in DnsStack)', () => {
    template.resourceCountIs('AWS::Route53::RecordSet', 2);
    template.hasResourceProperties('AWS::Route53::RecordSet', { Type: 'A' });
    template.hasResourceProperties('AWS::Route53::RecordSet', { Type: 'AAAA' });
  });

  it('grants CloudFront read access to the site bucket, scoped to this distribution', () => {
    template.hasResourceProperties(
      'AWS::S3::BucketPolicy',
      Match.objectLike({
        PolicyDocument: Match.objectLike({
          Statement: Match.arrayWith([
            Match.objectLike({
              Effect: 'Allow',
              Action: 's3:GetObject',
              Principal: { Service: 'cloudfront.amazonaws.com' },
              Condition: Match.objectLike({
                StringEquals: Match.objectLike({ 'AWS:SourceArn': Match.anyValue() }),
              }),
            }),
          ]),
        }),
      }),
    );
  });
});
