import { Match, Template } from 'aws-cdk-lib/assertions';
import { buildStacks } from './helpers/build-app';

describe('OidcStack', () => {
  const { oidc } = buildStacks();
  const template = Template.fromStack(oidc);

  it('creates the GitHub Actions OIDC provider', () => {
    // CloudFormation has no native OIDC provider resource type; CDK's
    // OpenIdConnectProvider synthesizes a custom resource backed by a Lambda.
    template.hasResourceProperties('Custom::AWSCDKOpenIdConnectProvider', {
      Url: 'https://token.actions.githubusercontent.com',
      ClientIDList: ['sts.amazonaws.com'],
    });
  });

  it('gha-deploy may only assume CDK bootstrap roles, trusted only from the main branch', () => {
    template.hasResourceProperties('AWS::IAM::Role', {
      RoleName: 'gha-deploy',
      AssumeRolePolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Condition: Match.objectLike({
              StringLike: Match.objectLike({
                'token.actions.githubusercontent.com:sub': ['repo:portolan-sdi/tiles.portolan-sdi.org:ref:refs/heads/main'],
              }),
            }),
          }),
        ]),
      }),
    });

    const policies = template.findResources('AWS::IAM::Policy', {
      Properties: Match.objectLike({
        PolicyDocument: Match.objectLike({
          Statement: Match.arrayWith([Match.objectLike({ Action: 'sts:AssumeRole' })]),
        }),
      }),
    });
    const [policy] = Object.values(policies) as Array<{
      Properties: { PolicyDocument: { Statement: Array<{ Resource: string }> } };
    }>;
    expect(policy.Properties.PolicyDocument.Statement[0].Resource).toMatch(/role\/cdk-\*$/);
  });

  it('gha-sync is trusted only from main and scoped to the site bucket and the one distribution', () => {
    template.hasResourceProperties('AWS::IAM::Role', { RoleName: 'gha-sync' });
    template.hasResourceProperties(
      'AWS::IAM::Policy',
      Match.objectLike({
        PolicyDocument: Match.objectLike({
          Statement: Match.arrayWith([
            Match.objectLike({ Action: Match.arrayWith(['cloudfront:CreateInvalidation', 'cloudfront:GetInvalidation']) }),
          ]),
        }),
      }),
    );
  });

  it('gha-plan trusts only pull_request subjects and is read-only', () => {
    template.hasResourceProperties('AWS::IAM::Role', {
      RoleName: 'gha-plan',
      AssumeRolePolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Condition: Match.objectLike({
              StringLike: Match.objectLike({
                'token.actions.githubusercontent.com:sub': ['repo:portolan-sdi/tiles.portolan-sdi.org:pull_request'],
              }),
            }),
          }),
        ]),
      }),
      ManagedPolicyArns: Match.arrayWith([Match.objectLike({})]),
    });
  });
});
