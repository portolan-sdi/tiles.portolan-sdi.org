import { App } from "aws-cdk-lib";
import { loadConfig } from "../lib/config";

describe("loadConfig", () => {
  it("throws a clear error when account context is missing entirely", () => {
    const app = new App({ context: { domainName: "tiles.portolan-sdi.org" } });
    expect(() => loadConfig(app)).toThrow(/account/i);
  });

  it("throws when account is still the cdk.json placeholder", () => {
    const app = new App({
      context: {
        account: "REPLACE_WITH_AWS_ACCOUNT_ID",
        domainName: "tiles.portolan-sdi.org",
      },
    });
    expect(() => loadConfig(app)).toThrow(/account/i);
  });

  it("throws when account is not a 12-digit id", () => {
    const app = new App({
      context: {
        account: "not-an-account-id",
        domainName: "tiles.portolan-sdi.org",
      },
    });
    expect(() => loadConfig(app)).toThrow(/12-digit/);
  });

  it("throws a clear error when alertEmail context is missing entirely", () => {
    const app = new App({
      context: {
        account: "111111111111",
        domainName: "tiles.portolan-sdi.org",
      },
    });
    expect(() => loadConfig(app)).toThrow(/alertEmail/i);
  });

  it("throws when alertEmail is still the cdk.json placeholder", () => {
    const app = new App({
      context: {
        account: "111111111111",
        domainName: "tiles.portolan-sdi.org",
        alertEmail: "REPLACE_WITH_ALERT_EMAIL@example.invalid",
      },
    });
    expect(() => loadConfig(app)).toThrow(/alertEmail/i);
  });

  it("accepts a real-looking account and alertEmail, and applies defaults for everything else", () => {
    const app = new App({
      context: {
        account: "111111111111",
        domainName: "tiles.portolan-sdi.org",
        alertEmail: "alerts@example.com",
      },
    });
    const config = loadConfig(app);
    expect(config.account).toBe("111111111111");
    expect(config.domainName).toBe("tiles.portolan-sdi.org");
    expect(config.monthlyBudgetUsd).toBe(300);
    expect(config.githubRepo).toBe("portolan-sdi/tiles.portolan-sdi.org");
    expect(config.alertEmail).toBe("alerts@example.com");
    expect(config.gatewayReservedConcurrency).toBeUndefined();
  });

  it("honors context overrides", () => {
    const app = new App({
      context: {
        account: "222222222222",
        domainName: "tiles.portolan-sdi.org",
        alertEmail: "ops@example.com",
        monthlyBudgetUsd: 500,
        gatewayReservedConcurrency: 5,
      },
    });
    const config = loadConfig(app);
    expect(config.alertEmail).toBe("ops@example.com");
    expect(config.monthlyBudgetUsd).toBe(500);
    expect(config.gatewayReservedConcurrency).toBe(5);
  });
});
