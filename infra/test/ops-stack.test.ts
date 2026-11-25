import { Match, Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

describe("OpsStack", () => {
  const { ops } = buildStacks();
  const template = Template.fromStack(ops);

  it("subscribes the alert email to the SNS topic", () => {
    template.hasResourceProperties("AWS::SNS::Subscription", {
      Protocol: "email",
      Endpoint: "alerts@example.com",
    });
  });

  it("is account-wide: no cost-allocation-tag filter (those are opt-in and not retroactive)", () => {
    const budgets = Object.values(
      template.findResources("AWS::Budgets::Budget"),
    ) as Array<{
      Properties: { Budget: { CostFilters?: unknown } };
    }>;
    expect(budgets).toHaveLength(1);
    expect(budgets[0].Properties.Budget.CostFilters).toBeUndefined();
  });

  it("sets the monthly budget to the configured amount with 50/80/100% actual and 100% forecast alerts", () => {
    template.hasResourceProperties(
      "AWS::Budgets::Budget",
      Match.objectLike({
        Budget: Match.objectLike({
          BudgetType: "COST",
          TimeUnit: "MONTHLY",
          BudgetLimit: { Amount: 300, Unit: "USD" },
        }),
        NotificationsWithSubscribers: Match.arrayWith([
          Match.objectLike({
            Notification: Match.objectLike({
              NotificationType: "ACTUAL",
              Threshold: 50,
            }),
          }),
          Match.objectLike({
            Notification: Match.objectLike({
              NotificationType: "ACTUAL",
              Threshold: 80,
            }),
          }),
          Match.objectLike({
            Notification: Match.objectLike({
              NotificationType: "ACTUAL",
              Threshold: 100,
            }),
          }),
          Match.objectLike({
            Notification: Match.objectLike({
              NotificationType: "FORECASTED",
              Threshold: 100,
            }),
          }),
        ]),
      }),
    );
  });

  it("respects a monthlyBudgetUsd context override", () => {
    const { ops: overriddenOps } = buildStacks({ monthlyBudgetUsd: 500 });
    const overriddenTemplate = Template.fromStack(overriddenOps);
    overriddenTemplate.hasResourceProperties(
      "AWS::Budgets::Budget",
      Match.objectLike({
        Budget: Match.objectLike({ BudgetLimit: { Amount: 500, Unit: "USD" } }),
      }),
    );
  });

  it("alarms on 5xxErrorRate > 1%, hourly Requests > 2,000,000 and hourly BytesDownloaded > 100 GB", () => {
    const alarms = Object.values(
      template.findResources("AWS::CloudWatch::Alarm"),
    ).map(
      (alarm) =>
        (
          alarm as {
            Properties: {
              MetricName: string;
              Threshold: number;
              ComparisonOperator: string;
            };
          }
        ).Properties,
    );

    const errorRate = alarms.find((a) => a.MetricName === "5xxErrorRate");
    expect(errorRate?.Threshold).toBe(1);
    expect(errorRate?.ComparisonOperator).toBe("GreaterThanThreshold");

    const requests = alarms.find((a) => a.MetricName === "Requests");
    expect(requests?.Threshold).toBe(2_000_000);

    const bytesDownloaded = alarms.find(
      (a) => a.MetricName === "BytesDownloaded",
    );
    expect(bytesDownloaded?.Threshold).toBe(100 * 1000 * 1000 * 1000);
  });
});
