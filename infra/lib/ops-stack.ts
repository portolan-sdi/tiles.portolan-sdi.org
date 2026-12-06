import { Duration, Stack, type StackProps } from "aws-cdk-lib";
import * as budgets from "aws-cdk-lib/aws-budgets";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as cwActions from "aws-cdk-lib/aws-cloudwatch-actions";
import type * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as sns from "aws-cdk-lib/aws-sns";
import * as subscriptions from "aws-cdk-lib/aws-sns-subscriptions";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";
import { RASTERIZER_FUNCTION_NAME } from "./rasterizer-stack";

export interface OpsStackProps extends StackProps {
  readonly config: AppConfig;
  /**
   * From CdnStack (same region): read-only, for the distribution-level
   * alarms. Typed as the concrete `Distribution`, not `IDistribution`,
   * because the `metric*` convenience methods used below are only on the
   * concrete class.
   */
  readonly distribution: cloudfront.Distribution;
}

const ONE_GIGABYTE_BYTES = 1000 * 1000 * 1000;

/**
 * Spend and health guardrails: the alerts topic, the AWS Budget, and
 * CloudWatch alarms on the distribution. A sink stack - nothing else depends
 * on it, so it can freely depend on CdnStack without risking a cycle.
 */
export class OpsStack extends Stack {
  public readonly alertsTopic: sns.Topic;

  constructor(scope: Construct, id: string, props: OpsStackProps) {
    super(scope, id, props);
    const { config, distribution } = props;

    this.alertsTopic = new sns.Topic(this, "AlertsTopic", {
      topicName: "tiles-portolan-sdi-org-alerts",
      displayName: "tiles.portolan-sdi.org alerts",
    });
    this.alertsTopic.addSubscription(
      new subscriptions.EmailSubscription(config.alertEmail),
    );

    new budgets.CfnBudget(this, "MonthlyBudget", {
      budget: {
        budgetName: "tiles-portolan-sdi-org-monthly",
        budgetType: "COST",
        timeUnit: "MONTHLY",
        budgetLimit: {
          amount: config.monthlyBudgetUsd,
          unit: "USD",
        },
        // Account-wide, deliberately: this is a dedicated account, and cost
        // allocation tags are opt-in and not retroactive, so filtering by
        // `project` here could leave untagged spend (or spend from before the
        // tag was activated in Billing) outside the budget entirely - a
        // silently dead $300 ceiling. Review finding (round 1).
      },
      notificationsWithSubscribers: [
        ...[50, 80, 100].map((thresholdPct) => ({
          notification: {
            notificationType: "ACTUAL",
            comparisonOperator: "GREATER_THAN",
            threshold: thresholdPct,
            thresholdType: "PERCENTAGE",
          },
          subscribers: [
            { subscriptionType: "EMAIL", address: config.alertEmail },
          ],
        })),
        {
          notification: {
            notificationType: "FORECASTED",
            comparisonOperator: "GREATER_THAN",
            threshold: 100,
            thresholdType: "PERCENTAGE",
          },
          subscribers: [
            { subscriptionType: "EMAIL", address: config.alertEmail },
          ],
        },
      ],
    });

    const fiveXxErrorRateAlarm = new cloudwatch.Alarm(
      this,
      "FiveXxErrorRateAlarm",
      {
        alarmDescription: `${config.domainName}: distribution 5xx error rate above 1% for 10 minutes.`,
        metric: distribution.metric5xxErrorRate({
          period: Duration.minutes(10),
          statistic: "Average",
        }),
        threshold: 1,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      },
    );
    fiveXxErrorRateAlarm.addAlarmAction(
      new cwActions.SnsAction(this.alertsTopic),
    );

    // review C1c: cdn-stack.ts remaps every origin 403 (OAC/WAF) to a
    // cached 404, which hides them from the 5xx alarm above -- so a flood
    // of unknown-key 404s (a scanner, or a WAF block once rateLimitAction
    // is "block") is otherwise invisible. Volume, not rate (4xxErrorRate
    // alone), so scanner noise on a quiet site -- a handful of 404s out
    // of a handful of requests, a high rate but a low absolute count --
    // does not alarm; the math (Requests Sum * 4xxErrorRate Average / 100)
    // turns the percentage back into a request count.
    const requestVolume4xxAlarm = new cloudwatch.Alarm(
      this,
      "RequestVolume4xxAlarm",
      {
        alarmDescription: `${config.domainName}: more than 3,000 4xx responses in a 5-minute period, for 2 consecutive periods.`,
        metric: new cloudwatch.MathExpression({
          expression: "requests * rate / 100",
          usingMetrics: {
            requests: distribution.metricRequests({
              period: Duration.minutes(5),
              statistic: "Sum",
            }),
            rate: distribution.metric4xxErrorRate({
              period: Duration.minutes(5),
              statistic: "Average",
            }),
          },
          period: Duration.minutes(5),
          label: "4xx response volume",
        }),
        threshold: 3000,
        evaluationPeriods: 2,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    requestVolume4xxAlarm.addAlarmAction(
      new cwActions.SnsAction(this.alertsTopic),
    );

    const hourlyRequestsAlarm = new cloudwatch.Alarm(
      this,
      "HourlyRequestsAlarm",
      {
        alarmDescription: `${config.domainName}: more than 2,000,000 requests in an hour.`,
        metric: distribution.metricRequests({
          period: Duration.hours(1),
          statistic: "Sum",
        }),
        threshold: 2_000_000,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      },
    );
    hourlyRequestsAlarm.addAlarmAction(
      new cwActions.SnsAction(this.alertsTopic),
    );

    const hourlyBytesDownloadedAlarm = new cloudwatch.Alarm(
      this,
      "HourlyBytesDownloadedAlarm",
      {
        alarmDescription: `${config.domainName}: more than 100 GB downloaded in an hour.`,
        metric: distribution.metricBytesDownloaded({
          period: Duration.hours(1),
          statistic: "Sum",
        }),
        threshold: 100 * ONE_GIGABYTE_BYTES,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      },
    );
    hourlyBytesDownloadedAlarm.addAlarmAction(
      new cwActions.SnsAction(this.alertsTopic),
    );

    // Task 10: a spend guardrail on the rasterizer, not a health check
    // (RasterizerStack's own RasterizerErrorsAlarm/RasterizerThrottlesAlarm/
    // RasterizerP99DurationAlarm already cover that, self-contained, no
    // SNS action -- see that file's module comment). `RASTERIZER_FUNCTION_NAME`
    // is a plain string constant import, not a stack reference: OpsStack
    // must not gain a new cross-stack dependency on RasterizerStack to
    // watch it, since nothing else here depends on that stack at all.
    const rasterizerInvocationsMetric = new cloudwatch.Metric({
      namespace: "AWS/Lambda",
      metricName: "Invocations",
      dimensionsMap: { FunctionName: RASTERIZER_FUNCTION_NAME },
      period: Duration.hours(1),
      statistic: "Sum",
    });
    const hourlyRasterizerInvocationsAlarm = new cloudwatch.Alarm(
      this,
      "HourlyRasterizerInvocationsAlarm",
      {
        alarmDescription:
          "portolan-rasterizer: more than 20,000 invocations in an hour.",
        metric: rasterizerInvocationsMetric,
        threshold: 20000,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      },
    );
    hourlyRasterizerInvocationsAlarm.addAlarmAction(
      new cwActions.SnsAction(this.alertsTopic),
    );

    const rasterizerThrottlesMetric = new cloudwatch.Metric({
      namespace: "AWS/Lambda",
      metricName: "Throttles",
      dimensionsMap: { FunctionName: RASTERIZER_FUNCTION_NAME },
      period: Duration.minutes(5),
      statistic: "Sum",
    });
    const rasterizerThrottlesAlarm = new cloudwatch.Alarm(
      this,
      "RasterizerThrottlesSpendAlarm",
      {
        alarmDescription:
          "portolan-rasterizer invocations are being throttled.",
        metric: rasterizerThrottlesMetric,
        threshold: 1,
        evaluationPeriods: 3,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      },
    );
    rasterizerThrottlesAlarm.addAlarmAction(
      new cwActions.SnsAction(this.alertsTopic),
    );
  }
}
