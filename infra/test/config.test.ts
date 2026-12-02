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
    expect(config.githubRepo).toBe(
      "portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127",
    );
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

  // review C1a: the documented kill switch is 0; an empty string must
  // never silently become it (Number("") === 0).
  describe("gatewayReservedConcurrency", () => {
    function withContext(gatewayReservedConcurrency: unknown) {
      return new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
          gatewayReservedConcurrency,
        },
      });
    }

    it("accepts 0 as the explicit kill switch", () => {
      expect(loadConfig(withContext(0)).gatewayReservedConcurrency).toBe(0);
    });

    it("accepts 0 passed as a string (the -c command-line form)", () => {
      expect(loadConfig(withContext("0")).gatewayReservedConcurrency).toBe(0);
    });

    it("accepts an ordinary positive integer", () => {
      expect(loadConfig(withContext(50)).gatewayReservedConcurrency).toBe(50);
    });

    it("rejects an empty string rather than silently becoming 0", () => {
      expect(() => loadConfig(withContext(""))).toThrow(
        /gatewayReservedConcurrency/,
      );
    });

    it("rejects a whitespace-only string", () => {
      expect(() => loadConfig(withContext("   "))).toThrow(
        /gatewayReservedConcurrency/,
      );
    });

    it("rejects a negative value", () => {
      expect(() => loadConfig(withContext(-1))).toThrow(
        /gatewayReservedConcurrency/,
      );
    });

    it("rejects a fraction", () => {
      expect(() => loadConfig(withContext(1.5))).toThrow(
        /gatewayReservedConcurrency/,
      );
    });

    it("rejects a non-numeric string", () => {
      expect(() => loadConfig(withContext("fifty"))).toThrow(
        /gatewayReservedConcurrency/,
      );
    });
  });

  // GitHub mints the OIDC token's `sub` claim with the owner/name pair for
  // most repos, but with `owner@ownerId/name@repoId` for any repo (like
  // this one) that has immutable subject claims turned on -- see
  // `gh api repos/OWNER/REPO/actions/oidc/customization/sub`. This string is
  // interpolated straight into an IAM StringLike trust condition, so `*`
  // and `?` (wildcards there) and `:` (would shift which `sub` segment is
  // matched) must never be accepted.
  describe("githubRepo", () => {
    function withContext(githubRepo: unknown) {
      return new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
          githubRepo,
        },
      });
    }

    it("defaults to this repo's immutable-subject form", () => {
      const app = new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
        },
      });
      expect(loadConfig(app).githubRepo).toBe(
        "portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127",
      );
    });

    it("accepts plain owner/name", () => {
      expect(
        loadConfig(withContext("portolan-sdi/tiles.portolan-sdi.org"))
          .githubRepo,
      ).toBe("portolan-sdi/tiles.portolan-sdi.org");
    });

    it("accepts the immutable owner@ownerId/name@repoId form", () => {
      const repo = "portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127";
      expect(loadConfig(withContext(repo)).githubRepo).toBe(repo);
    });

    it("accepts owner/name segments with dots, dashes and underscores", () => {
      const repo = "my-org_1/My.Repo_Name-2";
      expect(loadConfig(withContext(repo)).githubRepo).toBe(repo);
    });

    it("rejects a value containing a colon", () => {
      expect(() =>
        loadConfig(withContext("portolan-sdi/tiles.portolan-sdi.org:extra")),
      ).toThrow(/githubRepo/);
    });

    it("rejects a value containing a wildcard asterisk", () => {
      expect(() => loadConfig(withContext("portolan-sdi/*"))).toThrow(
        /githubRepo/,
      );
    });

    it("rejects a value containing a wildcard question mark", () => {
      expect(() => loadConfig(withContext("portolan-sdi/tiles?"))).toThrow(
        /githubRepo/,
      );
    });

    it("rejects a value containing whitespace", () => {
      expect(() =>
        loadConfig(withContext("portolan-sdi/tiles portolan-sdi.org")),
      ).toThrow(/githubRepo/);
    });

    it("rejects an empty owner segment", () => {
      expect(() => loadConfig(withContext("/tiles.portolan-sdi.org"))).toThrow(
        /githubRepo/,
      );
    });

    it("rejects an empty name segment", () => {
      expect(() => loadConfig(withContext("portolan-sdi/"))).toThrow(
        /githubRepo/,
      );
    });

    it("rejects a value with no slash at all", () => {
      expect(() => loadConfig(withContext("not-a-repo"))).toThrow(/githubRepo/);
    });

    it("rejects mixing the immutable and plain forms", () => {
      expect(() =>
        loadConfig(
          withContext("portolan-sdi@247465468/tiles.portolan-sdi.org"),
        ),
      ).toThrow(/githubRepo/);
    });
  });
});
