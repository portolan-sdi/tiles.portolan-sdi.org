import { Match, Template } from "aws-cdk-lib/assertions";
import { RASTER_DATA_FUNCTION_NAME } from "../lib/raster-data-stack";
import { RASTERIZER_FUNCTION_NAME } from "../lib/rasterizer-stack";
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

  // review C1c: volume, not rate, so a flood of 4xx responses the 403->404
  // remap hides from the 5xx alarm is still caught.
  it("alarms on 4xx response VOLUME over 3,000 per 5-minute period for 2 consecutive periods", () => {
    const alarms = Object.values(
      template.findResources("AWS::CloudWatch::Alarm"),
    ).map(
      (alarm) =>
        (
          alarm as {
            Properties: {
              Metrics?: Array<{
                Id: string;
                Expression?: string;
                MetricStat?: {
                  Metric: { MetricName: string; Namespace: string };
                  Period: number;
                  Stat: string;
                };
                ReturnData?: boolean;
              }>;
              Threshold: number;
              EvaluationPeriods: number;
              ComparisonOperator: string;
              TreatMissingData: string;
            };
          }
        ).Properties,
    );

    const volumeAlarm = alarms.find((a) =>
      a.Metrics?.some((m) => m.Expression === "requests * rate / 100"),
    );
    expect(volumeAlarm).toBeDefined();
    expect(volumeAlarm?.Threshold).toBe(3000);
    expect(volumeAlarm?.EvaluationPeriods).toBe(2);
    expect(volumeAlarm?.ComparisonOperator).toBe("GreaterThanThreshold");
    expect(volumeAlarm?.TreatMissingData).toBe("notBreaching");

    const metrics = volumeAlarm?.Metrics ?? [];
    const requests = metrics.find(
      (m) => m.MetricStat?.Metric.MetricName === "Requests",
    );
    expect(requests?.MetricStat?.Stat).toBe("Sum");
    expect(requests?.MetricStat?.Period).toBe(300);

    const rate = metrics.find(
      (m) => m.MetricStat?.Metric.MetricName === "4xxErrorRate",
    );
    expect(rate?.MetricStat?.Stat).toBe("Average");
    expect(rate?.MetricStat?.Period).toBe(300);
  });

  describe("rasterizer alarms (Task 10)", () => {
    it("alarms when the rasterizer exceeds 20000 invocations in an hour", () => {
      const alarms = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ) as Array<{
        Properties: {
          MetricName?: string;
          Namespace?: string;
          Dimensions?: Array<{ Name: string; Value: string }>;
          Threshold: number;
          Period?: number;
          ComparisonOperator: string;
        };
      }>;
      const invocationAlarm = alarms.find(
        (a) =>
          a.Properties.MetricName === "Invocations" &&
          a.Properties.Namespace === "AWS/Lambda" &&
          a.Properties.Dimensions?.some(
            (d) =>
              d.Name === "FunctionName" && d.Value === RASTERIZER_FUNCTION_NAME,
          ),
      );
      expect(invocationAlarm).toBeDefined();
      expect(invocationAlarm?.Properties.Threshold).toBe(20000);
      expect(invocationAlarm?.Properties.Period).toBe(3600);
      expect(invocationAlarm?.Properties.ComparisonOperator).toBe(
        "GreaterThanThreshold",
      );
    });

    it("alarms on rasterizer throttling, with the SNS action", () => {
      const alarmsJson = template.toJSON().Resources as Record<
        string,
        {
          Type: string;
          Properties: {
            MetricName?: string;
            Namespace?: string;
            Dimensions?: Array<{ Name: string; Value: string }>;
            AlarmActions?: unknown[];
          };
        }
      >;
      const throttleAlarm = Object.values(alarmsJson).find(
        (r) =>
          r.Type === "AWS::CloudWatch::Alarm" &&
          r.Properties.MetricName === "Throttles" &&
          r.Properties.Namespace === "AWS/Lambda" &&
          r.Properties.Dimensions?.some(
            (d) =>
              d.Name === "FunctionName" && d.Value === RASTERIZER_FUNCTION_NAME,
          ),
      );
      expect(throttleAlarm).toBeDefined();
      expect(throttleAlarm?.Properties.AlarmActions).toBeDefined();
      expect(throttleAlarm?.Properties.AlarmActions?.length).toBeGreaterThan(0);
    });

    it("does not add a cross-stack dependency on RasterizerStack", () => {
      // RASTERIZER_FUNCTION_NAME is a string constant import, not a stack
      // reference -- OpsStack must not depend on RasterizerStack at all.
      const { ops, rasterizer } = buildStacks();
      expect(ops.dependencies).not.toContain(rasterizer);
    });
  });

  describe("raster-data alarms (Task 12)", () => {
    // Half the rasterizer's 20,000/hour, same reasoning as the WAF rule in
    // edge-stack.ts: a COG/Zarr tile costs more than a rendered one.
    it("alarms when raster-data exceeds 10000 invocations in an hour", () => {
      const alarms = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ) as Array<{
        Properties: {
          MetricName?: string;
          Namespace?: string;
          Dimensions?: Array<{ Name: string; Value: string }>;
          Threshold: number;
          Period?: number;
          ComparisonOperator: string;
        };
      }>;
      const invocationAlarm = alarms.find(
        (a) =>
          a.Properties.MetricName === "Invocations" &&
          a.Properties.Namespace === "AWS/Lambda" &&
          a.Properties.Dimensions?.some(
            (d) =>
              d.Name === "FunctionName" &&
              d.Value === RASTER_DATA_FUNCTION_NAME,
          ),
      );
      expect(invocationAlarm).toBeDefined();
      expect(invocationAlarm?.Properties.Threshold).toBe(10000);
      expect(invocationAlarm?.Properties.Period).toBe(3600);
      expect(invocationAlarm?.Properties.ComparisonOperator).toBe(
        "GreaterThanThreshold",
      );
    });

    it("alarms on raster-data throttling, with the SNS action", () => {
      const alarmsJson = template.toJSON().Resources as Record<
        string,
        {
          Type: string;
          Properties: {
            MetricName?: string;
            Namespace?: string;
            Dimensions?: Array<{ Name: string; Value: string }>;
            AlarmActions?: unknown[];
          };
        }
      >;
      const throttleAlarm = Object.values(alarmsJson).find(
        (r) =>
          r.Type === "AWS::CloudWatch::Alarm" &&
          r.Properties.MetricName === "Throttles" &&
          r.Properties.Namespace === "AWS/Lambda" &&
          r.Properties.Dimensions?.some(
            (d) =>
              d.Name === "FunctionName" &&
              d.Value === RASTER_DATA_FUNCTION_NAME,
          ),
      );
      expect(throttleAlarm).toBeDefined();
      expect(throttleAlarm?.Properties.AlarmActions).toBeDefined();
      expect(throttleAlarm?.Properties.AlarmActions?.length).toBeGreaterThan(0);
    });

    // Latency honesty (contracts.md §17): the slowest measured real tile
    // (22.5s) is within TILE_TIMEOUT_S (25s) by under 3s -- a thin margin,
    // so this ops-level alarm (with an SNS action, unlike RasterDataStack's
    // own self-contained p99 alarm) pages before that margin is eaten.
    it("alarms on raster-data p99 duration over 20s, with the SNS action", () => {
      const alarmsJson = template.toJSON().Resources as Record<
        string,
        {
          Type: string;
          Properties: {
            MetricName?: string;
            Namespace?: string;
            Dimensions?: Array<{ Name: string; Value: string }>;
            ExtendedStatistic?: string;
            Threshold?: number;
            ComparisonOperator?: string;
            AlarmActions?: unknown[];
          };
        }
      >;
      const durationAlarm = Object.values(alarmsJson).find(
        (r) =>
          r.Type === "AWS::CloudWatch::Alarm" &&
          r.Properties.MetricName === "Duration" &&
          r.Properties.Namespace === "AWS/Lambda" &&
          r.Properties.ExtendedStatistic === "p99" &&
          r.Properties.Dimensions?.some(
            (d) =>
              d.Name === "FunctionName" &&
              d.Value === RASTER_DATA_FUNCTION_NAME,
          ),
      );
      expect(durationAlarm).toBeDefined();
      expect(durationAlarm?.Properties.Threshold).toBe(20000);
      expect(durationAlarm?.Properties.ComparisonOperator).toBe(
        "GreaterThanThreshold",
      );
      expect(durationAlarm?.Properties.AlarmActions).toBeDefined();
      expect(durationAlarm?.Properties.AlarmActions?.length).toBeGreaterThan(0);
    });

    it("does not add a cross-stack dependency on RasterDataStack", () => {
      // RASTER_DATA_FUNCTION_NAME is a string constant import, not a stack
      // reference -- OpsStack must not depend on RasterDataStack at all.
      const { ops, rasterData } = buildStacks();
      expect(ops.dependencies).not.toContain(rasterData);
    });
  });
});
