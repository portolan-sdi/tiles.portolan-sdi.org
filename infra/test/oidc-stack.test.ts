import type { CfnElement } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

// This repository has GitHub's immutable subject claims turned on
// (`gh api repos/portolan-sdi/tiles.portolan-sdi.org/actions/oidc/customization/sub`),
// so the default `githubRepo` context -- and therefore every subject below
// -- uses the `owner@ownerId/name@repoId` form, not plain `owner/name`.
const IMMUTABLE_REPO =
  "portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127";

describe("OidcStack", () => {
  const { oidc, rasterData } = buildStacks();
  const template = Template.fromStack(oidc);

  it("creates the GitHub Actions OIDC provider", () => {
    // CloudFormation has no native OIDC provider resource type; CDK's
    // OpenIdConnectProvider synthesizes a custom resource backed by a Lambda.
    template.hasResourceProperties("Custom::AWSCDKOpenIdConnectProvider", {
      Url: "https://token.actions.githubusercontent.com",
      ClientIDList: ["sts.amazonaws.com"],
    });
  });

  it("gha-deploy may only assume CDK bootstrap roles, trusted only from the production environment", () => {
    // deploy.yml's job declares `environment: production`, which makes
    // GitHub mint the OIDC token with sub `repo:<repo>:environment:production`
    // instead of `repo:<repo>:ref:refs/heads/main` -- trusting the ref form
    // here would make this role impossible for that job to assume at all.
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: "gha-deploy",
      AssumeRolePolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Condition: Match.objectLike({
              StringLike: Match.objectLike({
                "token.actions.githubusercontent.com:sub": [
                  `repo:${IMMUTABLE_REPO}:environment:production`,
                ],
              }),
            }),
          }),
        ]),
      }),
    });

    const policies = template.findResources("AWS::IAM::Policy", {
      Properties: Match.objectLike({
        PolicyDocument: Match.objectLike({
          Statement: Match.arrayWith([
            Match.objectLike({ Action: "sts:AssumeRole" }),
          ]),
        }),
      }),
    });
    const [policy] = Object.values(policies) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<{ Resource: string }> };
      };
    }>;
    expect(policy.Properties.PolicyDocument.Statement[0].Resource).toMatch(
      /role\/cdk-\*$/,
    );
  });

  it("gha-sync is trusted only from main and has exactly the seven statements it needs", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: "gha-sync",
      AssumeRolePolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Condition: Match.objectLike({
              StringLike: Match.objectLike({
                "token.actions.githubusercontent.com:sub": [
                  `repo:${IMMUTABLE_REPO}:ref:refs/heads/main`,
                ],
              }),
            }),
          }),
        ]),
      }),
    });

    const [policy] = Object.values(
      template.findResources("AWS::IAM::Policy", {
        Properties: Match.objectLike({
          PolicyName: Match.stringLikeRegexp("GhaSyncRole"),
        }),
      }),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    const statements = policy.Properties.PolicyDocument.Statement;
    expect(statements).toHaveLength(7);

    const objectRw = statements.find(
      (s) =>
        Array.isArray(s.Action) &&
        (s.Action as string[]).includes("s3:PutObject"),
    );
    expect(objectRw).toMatchObject({
      Action: ["s3:PutObject", "s3:DeleteObject", "s3:GetObject"],
      Effect: "Allow",
    });
    expect(JSON.stringify(objectRw?.Resource)).toContain("/*");

    const listBucket = statements.find(
      (s) => s.Action === "s3:ListBucket" && s.Sid === "ListSiteBucket",
    );
    expect(listBucket).toMatchObject({
      Action: "s3:ListBucket",
      Effect: "Allow",
    });
    expect(JSON.stringify(listBucket?.Resource)).not.toContain("/*");

    // Usage stats: the sync job may READ the CloudFront access logs, and
    // nothing else about the log bucket -- no writes, no listing outside
    // the access-log prefix.
    const logRead = statements.find((s) => s.Sid === "ReadAccessLogObjects");
    expect(logRead).toMatchObject({
      Action: "s3:GetObject",
      Effect: "Allow",
    });
    expect(JSON.stringify(logRead?.Resource)).toContain(
      "cloudfront-access-logs/*",
    );

    const logList = statements.find((s) => s.Sid === "ListAccessLogPrefix");
    expect(logList).toMatchObject({
      Action: "s3:ListBucket",
      Effect: "Allow",
      Condition: {
        StringLike: { "s3:prefix": "cloudfront-access-logs/*" },
      },
    });
    expect(JSON.stringify(logList?.Resource)).not.toContain("/*");

    const logWrite = statements.filter(
      (s) =>
        JSON.stringify(s.Resource).includes("logs") &&
        JSON.stringify(s.Action).match(/Put|Delete/),
    );
    expect(logWrite).toHaveLength(0);

    const invalidate = statements.find(
      (s) =>
        Array.isArray(s.Action) &&
        (s.Action as string[]).includes("cloudfront:CreateInvalidation"),
    );
    expect(invalidate).toMatchObject({
      Action: ["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"],
      Effect: "Allow",
    });
  });

  it("lets the sync role read and write the routing key value store only", () => {
    const [policy] = Object.values(
      template.findResources("AWS::IAM::Policy", {
        Properties: Match.objectLike({
          PolicyName: Match.stringLikeRegexp("GhaSyncRole"),
        }),
      }),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    const statements = policy.Properties.PolicyDocument.Statement;

    const kvsStatement = statements.find(
      (s) =>
        Array.isArray(s.Action) &&
        (s.Action as string[]).includes("cloudfront-keyvaluestore:UpdateKeys"),
    );
    expect(kvsStatement).toMatchObject({
      Effect: "Allow",
      Action: [
        "cloudfront-keyvaluestore:DescribeKeyValueStore",
        "cloudfront-keyvaluestore:ListKeys",
        "cloudfront-keyvaluestore:GetKey",
        "cloudfront-keyvaluestore:PutKey",
        "cloudfront-keyvaluestore:DeleteKey",
        "cloudfront-keyvaluestore:UpdateKeys",
      ],
    });
    // Resolved from CdnStack.routingKeyValueStore's own ARN (Ref/Fn::GetAtt),
    // never a wildcard.
    expect(kvsStatement?.Resource).not.toBe("*");
    expect(JSON.stringify(kvsStatement?.Resource)).not.toBe('"*"');
  });

  it("lets the sync role invoke the region probes in any region", () => {
    const [policy] = Object.values(
      template.findResources("AWS::IAM::Policy", {
        Properties: Match.objectLike({
          PolicyName: Match.stringLikeRegexp("GhaSyncRole"),
        }),
      }),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    const statements = policy.Properties.PolicyDocument.Statement;

    const invokeStatement = statements.find(
      (s) => s.Action === "lambda:InvokeFunction",
    );
    expect(invokeStatement).toMatchObject({
      Effect: "Allow",
      Action: "lambda:InvokeFunction",
    });
    expect(invokeStatement?.Resource).toBe(
      "arn:aws:lambda:*:111111111111:function:portolan-region-probe",
    );
  });

  it("gha-plan trusts only pull_request subjects, has no managed policy, and no s3 action", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: "gha-plan",
      AssumeRolePolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Condition: Match.objectLike({
              StringLike: Match.objectLike({
                "token.actions.githubusercontent.com:sub": [
                  `repo:${IMMUTABLE_REPO}:pull_request`,
                ],
              }),
            }),
          }),
        ]),
      }),
    });
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: "gha-plan",
      ManagedPolicyArns: Match.absent(),
    });

    const [policy] = Object.values(
      template.findResources("AWS::IAM::Policy", {
        Properties: Match.objectLike({
          PolicyName: Match.stringLikeRegexp("GhaPlanRole"),
        }),
      }),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    const statements = policy.Properties.PolicyDocument.Statement;

    const allActions = statements.flatMap((s) =>
      Array.isArray(s.Action) ? s.Action : [s.Action],
    );
    expect(allActions).toEqual(
      expect.arrayContaining([
        "cloudformation:DescribeStacks",
        "cloudformation:GetTemplate",
        "cloudformation:DescribeStackResources",
        "cloudformation:ListStacks",
        "cloudformation:DescribeChangeSet",
        "cloudformation:ListStackResources",
        "ssm:GetParameter",
        "sts:GetCallerIdentity",
        "sts:AssumeRole",
      ]),
    );
    expect(
      allActions.some((a) => typeof a === "string" && a.startsWith("s3:")),
    ).toBe(false);

    const assumeRoleStatement = statements.find(
      (s) => s.Action === "sts:AssumeRole",
    );
    expect(JSON.stringify(assumeRoleStatement?.Resource)).toContain(
      "lookup-role",
    );

    const ssmStatement = statements.find(
      (s) => s.Action === "ssm:GetParameter",
    );
    expect(JSON.stringify(ssmStatement?.Resource)).toContain(
      "parameter/cdk-bootstrap/",
    );
  });

  it("grants ECR push on the rasterizer and raster-data repositories only", () => {
    // Task 11: gha-deploy builds and pushes the rasterizer image before
    // deploying RasterizerStack, so it needs ECR push -- scoped to the
    // one portolan-rasterizer repository, never "*" -- plus
    // ecr:GetAuthorizationToken on "*" (the ECR API itself has no
    // narrower resource to scope that action to: `aws ecr
    // get-login-password` always calls it unscoped).
    const [policy] = Object.values(
      template.findResources("AWS::IAM::Policy", {
        Properties: Match.objectLike({
          PolicyName: Match.stringLikeRegexp("GhaDeployRole"),
        }),
      }),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    const statements = policy.Properties.PolicyDocument.Statement;

    const pushStatements = statements.filter(
      (s) => s.Action === "ecr:*" || JSON.stringify(s.Action) === '"ecr:*"',
    );
    // Task 11: one push statement per repository -- rasterizer and
    // raster-data -- each scoped to its own repository ARN, never "*",
    // and never the same resource as the other.
    expect(pushStatements).toHaveLength(2);
    for (const pushStatement of pushStatements) {
      expect(pushStatement).toMatchObject({
        Effect: "Allow",
        Action: "ecr:*",
      });
      expect(pushStatement.Resource).not.toBe("*");
      expect(JSON.stringify(pushStatement.Resource)).not.toBe('"*"');
    }
    expect(pushStatements[0]?.Resource).not.toEqual(
      pushStatements[1]?.Resource,
    );

    const tokenStatement = statements.find(
      (s) => s.Action === "ecr:GetAuthorizationToken",
    );
    expect(tokenStatement).toMatchObject({
      Effect: "Allow",
      Action: "ecr:GetAuthorizationToken",
      Resource: "*",
    });

    // Exactly the AssumeCdkBootstrapRolesOnly statement from before, plus
    // these three new ones (one GetAuthorizationToken, two scoped pushes)
    // -- no other new resource.
    expect(statements).toHaveLength(4);
    const assumeStatement = statements.find(
      (s) => s.Action === "sts:AssumeRole",
    );
    expect(assumeStatement).toBeDefined();

    // No other ECR action anywhere -- the grant is exactly these two
    // actions, nothing broader.
    const ecrActions = statements
      .flatMap((s) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a) => typeof a === "string" && a.startsWith("ecr:"));
    expect(new Set(ecrActions)).toEqual(
      new Set(["ecr:*", "ecr:GetAuthorizationToken"]),
    );
  });

  it("grants publish rights on the raster-data artifact only", () => {
    // Task 13: a dedicated, Sid-scoped check on top of the "ECR push on
    // the rasterizer and raster-data repositories only" test above (that
    // one asserts the SHAPE of the grant generically -- exactly two
    // scoped push statements, neither "*" -- this one asserts the
    // raster-data statement BY NAME and that its resource is exactly
    // `rasterData.repository.repositoryArn`, nothing broader and nothing
    // shared with the rasterizer's own statement).
    const [policy] = Object.values(
      template.findResources("AWS::IAM::Policy", {
        Properties: Match.objectLike({
          PolicyName: Match.stringLikeRegexp("GhaDeployRole"),
        }),
      }),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    const statements = policy.Properties.PolicyDocument.Statement;

    const rasterDataPush = statements.find(
      (s) => s.Sid === "PushRasterDataImage",
    );
    expect(rasterDataPush).toBeDefined();
    expect(rasterDataPush).toMatchObject({
      Effect: "Allow",
      Action: "ecr:*",
    });
    expect(rasterDataPush?.Resource).not.toBe("*");
    expect(JSON.stringify(rasterDataPush?.Resource)).not.toBe('"*"');

    // Task 13 polish (review): pin the statement's resource to the ACTUAL
    // expected cross-stack import, not just negatives. Same-region
    // (both COMPUTE_REGION) same-account references like this one
    // synthesize as a plain `Fn::ImportValue` naming a CloudFormation
    // Export that RasterDataStack's own template carries -- found here by
    // locating that Export (its Value is the ECR repository's own
    // `Fn::GetAtt ... Arn`, the resource `rasterData.repository` is) and
    // reading its `Export.Name`, rather than hand-computing CDK's export
    // naming hash.
    const rasterDataTemplateJson = Template.fromStack(rasterData).toJSON();
    const rasterDataOutputs = rasterDataTemplateJson.Outputs as Record<
      string,
      { Value: Record<string, unknown>; Export: { Name: string } }
    >;
    const repositoryLogicalId = rasterData.getLogicalId(
      rasterData.repository.node.defaultChild as CfnElement,
    );
    const rasterDataRepositoryExport = Object.values(rasterDataOutputs).find(
      (output) =>
        JSON.stringify(output.Value) ===
        JSON.stringify({ "Fn::GetAtt": [repositoryLogicalId, "Arn"] }),
    );
    expect(rasterDataRepositoryExport).toBeDefined();
    expect(rasterDataPush?.Resource).toEqual({
      "Fn::ImportValue": rasterDataRepositoryExport?.Export.Name,
    });

    const rasterizerPush = statements.find(
      (s) => s.Sid === "PushRasterizerImage",
    );
    expect(rasterizerPush).toBeDefined();
    // The raster-data grant is scoped to a DIFFERENT resource than the
    // rasterizer's own grant -- gha-deploy can publish to
    // portolan-raster-data without that access also reaching
    // portolan-rasterizer, or vice versa.
    expect(rasterDataPush?.Resource).not.toEqual(rasterizerPush?.Resource);

    // No other statement in this policy mentions the raster-data
    // resource -- the grant is exactly this one Sid, nothing duplicated
    // or widened elsewhere (e.g. a stray "*" statement that would also
    // cover it).
    const otherStatementsWithSameResource = statements.filter(
      (s) =>
        s.Sid !== "PushRasterDataImage" &&
        JSON.stringify(s.Resource) === JSON.stringify(rasterDataPush?.Resource),
    );
    expect(otherStatementsWithSameResource).toHaveLength(0);
  });

  it("still accepts an explicit owner/name githubRepo override (a repository without immutable subject claims)", () => {
    const { oidc: plainOidc } = buildStacks({
      githubRepo: "portolan-sdi/tiles.portolan-sdi.org",
    });
    const plainTemplate = Template.fromStack(plainOidc);

    plainTemplate.hasResourceProperties("AWS::IAM::Role", {
      RoleName: "gha-sync",
      AssumeRolePolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Condition: Match.objectLike({
              StringLike: Match.objectLike({
                "token.actions.githubusercontent.com:sub": [
                  "repo:portolan-sdi/tiles.portolan-sdi.org:ref:refs/heads/main",
                ],
              }),
            }),
          }),
        ]),
      }),
    });
  });
});
