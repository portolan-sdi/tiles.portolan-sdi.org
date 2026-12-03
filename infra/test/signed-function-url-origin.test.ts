import { App, Duration, Stack } from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { SignedFunctionUrlOrigin } from "../lib/signed-function-url-origin";

function throwawayFunctionUrl(stack: Stack): lambda.IFunctionUrl {
  const fn = new lambda.Function(stack, "Fn", {
    runtime: lambda.Runtime.NODEJS_22_X,
    handler: "index.handler",
    code: lambda.Code.fromInline("exports.handler = async () => ({});"),
  });
  return fn.addFunctionUrl({ authType: lambda.FunctionUrlAuthType.AWS_IAM });
}

describe("SignedFunctionUrlOrigin", () => {
  it("renders id, domain name derived from the Function URL, OAC id, Origin Shield and timeouts", () => {
    const app = new App();
    const stack = new Stack(app, "Throwaway", {
      env: { account: "111111111111", region: "eu-central-1" },
    });
    const functionUrl = throwawayFunctionUrl(stack);

    const origin = new SignedFunctionUrlOrigin(functionUrl, {
      originId: "gateway-eu-central-1",
      originAccessControlId: "OAC123EXAMPLE",
      readTimeout: Duration.seconds(10),
      keepaliveTimeout: Duration.seconds(60),
      originShieldRegion: "eu-central-1",
    });

    const bound = origin.bind(stack, { originId: "gateway-eu-central-1" });
    const resolved = stack.resolve(bound.originProperty) as Record<
      string,
      unknown
    >;

    expect(resolved.id).toBe("gateway-eu-central-1");
    expect(resolved.originAccessControlId).toBe("OAC123EXAMPLE");
    expect(resolved.originShield).toEqual({
      enabled: true,
      originShieldRegion: "eu-central-1",
    });
    expect(resolved.customOriginConfig).toMatchObject({
      originProtocolPolicy: "https-only",
      originSslProtocols: ["TLSv1.2"],
      originReadTimeout: 10,
      originKeepaliveTimeout: 60,
    });
    // Domain name is Fn::Select(2, Fn::Split("/", <the Function URL's own
    // attribute reference>)) -- mirrors aws-cloudfront-origins'
    // FunctionUrlOrigin exactly (see module comment).
    expect(resolved.domainName).toEqual({
      "Fn::Select": [
        2,
        {
          "Fn::Split": [
            "/",
            {
              "Fn::GetAtt": [
                expect.stringContaining("FnFunctionUrl"),
                "FunctionUrl",
              ],
            },
          ],
        },
      ],
    });
  });

  it("omits Origin Shield entirely when originShieldRegion is not supplied", () => {
    const app = new App();
    const stack = new Stack(app, "Throwaway", {
      env: { account: "111111111111", region: "eu-central-1" },
    });
    const functionUrl = throwawayFunctionUrl(stack);

    const origin = new SignedFunctionUrlOrigin(functionUrl, {
      originId: "gateway-af-south-1",
      originAccessControlId: "OAC123EXAMPLE",
      readTimeout: Duration.seconds(10),
      keepaliveTimeout: Duration.seconds(60),
    });

    const bound = origin.bind(stack, { originId: "gateway-af-south-1" });
    const resolved = stack.resolve(bound.originProperty) as Record<
      string,
      unknown
    >;
    expect(resolved.originShield).toBeUndefined();
  });

  it("creates no AWS::Lambda::Permission of its own", () => {
    const app = new App();
    const stack = new Stack(app, "Throwaway", {
      env: { account: "111111111111", region: "eu-central-1" },
    });
    const functionUrl = throwawayFunctionUrl(stack);

    const origin = new SignedFunctionUrlOrigin(functionUrl, {
      originId: "gateway-eu-central-1",
      originAccessControlId: "OAC123EXAMPLE",
      readTimeout: Duration.seconds(10),
      keepaliveTimeout: Duration.seconds(60),
      originShieldRegion: "eu-central-1",
    });
    origin.bind(stack, { originId: "gateway-eu-central-1" });

    Template.fromStack(stack).resourceCountIs("AWS::Lambda::Permission", 0);
  });
});
