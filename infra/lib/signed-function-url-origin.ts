import { Duration, Fn } from "aws-cdk-lib";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import type * as lambda from "aws-cdk-lib/aws-lambda";

export interface SignedFunctionUrlOriginProps {
  /** Unique id for this origin on the distribution, e.g. `gateway-eu-central-1`. */
  readonly originId: string;
  /** Id of a caller-supplied OriginAccessControl -- this class creates none of its own. */
  readonly originAccessControlId: string;
  readonly readTimeout: Duration;
  readonly keepaliveTimeout: Duration;
  /** Omit entirely to leave Origin Shield off for this origin. */
  readonly originShieldRegion?: string;
}

/**
 * A Lambda Function URL origin, signed by a caller-supplied Origin Access
 * Control, that adds **no** `AWS::Lambda::Permission` of its own.
 *
 * Why not `aws-cloudfront-origins`' `FunctionUrlOrigin.withOriginAccessControl()`:
 * that helper's `addInvokePermission()` creates both
 * `lambda:InvokeFunctionUrl` and `lambda:InvokeFunction` `AWS::Lambda::Permission`
 * resources in the *scope passed to `bind()`* -- which is always the
 * Distribution's own stack (confirmed by reading
 * `aws-cloudfront-origins/lib/function-url-origin.js` in the installed
 * `aws-cdk-lib@2.278.0`). For a regional gateway's Function URL, that
 * function lives in a *different region's* stack
 * (`RegionalGatewayStack`, Task 4); a `AWS::Lambda::Permission` naming a
 * function in another region cannot be declared from this stack (the
 * distribution's, `CdnStack`, in `COMPUTE_REGION`). `RegionalGatewayStack`
 * already grants `cloudfront.amazonaws.com` the equivalent permissions
 * itself, in the function's own region (see its module comment and spike
 * answer A1) -- so this class exists purely to attach a caller-supplied
 * OAC and the custom-origin shape to a Function URL, without creating any
 * Lambda permission.
 *
 * Subclasses `cloudfront.OriginBase` directly -- the same base class
 * `aws-cloudfront-origins`' plain `FunctionUrlOrigin` subclasses -- rather
 * than `FunctionUrlOrigin` itself, to stay independent of that class's
 * unrelated default-OAC-creation code path. No `bind()` override is
 * needed: in the installed `aws-cdk-lib@2.278.0`, `OriginBase`'s own
 * constructor already accepts `originAccessControlId` (via its
 * `OriginOptions` props) and unconditionally renders it into the
 * synthesized `originProperty` -- confirmed by reading
 * `aws-cloudfront/lib/origin.js`'s `OriginBase` constructor and `bind()`.
 */
export class SignedFunctionUrlOrigin extends cloudfront.OriginBase {
  private readonly readTimeout: Duration;
  private readonly keepaliveTimeout: Duration;

  constructor(
    functionUrl: lambda.IFunctionUrl,
    props: SignedFunctionUrlOriginProps,
  ) {
    const domainName = Fn.select(2, Fn.split("/", functionUrl.url));
    super(domainName, {
      originId: props.originId,
      originAccessControlId: props.originAccessControlId,
      originShieldRegion: props.originShieldRegion,
    });
    this.readTimeout = props.readTimeout;
    this.keepaliveTimeout = props.keepaliveTimeout;
  }

  protected renderCustomOriginConfig():
    cloudfront.CfnDistribution.CustomOriginConfigProperty | undefined {
    return {
      originSslProtocols: [cloudfront.OriginSslPolicy.TLS_V1_2],
      originProtocolPolicy: cloudfront.OriginProtocolPolicy.HTTPS_ONLY,
      originReadTimeout: this.readTimeout.toSeconds(),
      originKeepaliveTimeout: this.keepaliveTimeout.toSeconds(),
    };
  }
}
