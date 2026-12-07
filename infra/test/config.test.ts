import { App } from "aws-cdk-lib";
import { loadConfig, nonHomeGatewayRegions } from "../lib/config";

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

  describe("gatewayRegions and gatewayRouting", () => {
    function loadTestConfig(contextOverrides: Record<string, unknown> = {}) {
      const app = new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
          ...contextOverrides,
        },
      });
      return loadConfig(app);
    }

    it("defaults to the home region plus eu-central-1", () => {
      expect(loadTestConfig().gatewayRegions).toEqual([
        "us-west-2",
        "eu-central-1",
      ]);
      expect(loadTestConfig().gatewayRouting).toBe("on");
    });

    it("accepts a comma-separated -c override", () => {
      expect(
        loadTestConfig({ gatewayRegions: "us-west-2,eu-west-1" })
          .gatewayRegions,
      ).toEqual(["us-west-2", "eu-west-1"]);
    });

    it("accepts a JSON array override (cdk.json's own shape) and returns it as given", () => {
      expect(
        loadTestConfig({ gatewayRegions: ["us-west-2", "eu-west-1"] })
          .gatewayRegions,
      ).toEqual(["us-west-2", "eu-west-1"]);
    });

    it("trims surrounding whitespace around array entries", () => {
      expect(
        loadTestConfig({ gatewayRegions: [" us-west-2 ", " eu-west-1 "] })
          .gatewayRegions,
      ).toEqual(["us-west-2", "eu-west-1"]);
    });

    it.each([
      ["", /must list at least one region/],
      [
        "eu-central-1,us-west-2",
        /first entry .* must be the home region us-west-2/,
      ],
      ["us-west-2,eu-central-1,eu-central-1", /duplicate/],
      ["us-west-2,EU-Central-1", /not a valid AWS region name/],
      ["us-west-2,a,b,c,d,e,f", /at most 6/],
    ])("rejects %p", (value, message) => {
      expect(() => loadTestConfig({ gatewayRegions: value })).toThrow(message);
    });

    // The array branch (cdk.json's native shape for gatewayRegions) had no
    // coverage at all before this -- every case above exercises only the
    // comma-separated string branch. Re-run the same kinds of rejection,
    // plus the type-safety cases that only an array can trigger, as arrays.
    it.each<[unknown, RegExp]>([
      [["us-west-2", "eu-central-1", "eu-central-1"], /duplicate/],
      [["us-west-2", "   "], /must not be empty or whitespace-only/],
      [["us-west-2", ""], /must not be empty or whitespace-only/],
      [["us-west-2", 5], /must be a string/],
      [["us-west-2", null], /must be a string/],
      [["us-west-2", ["eu-west-1"]], /must be a string/],
      [
        ["eu-central-1", "us-west-2"],
        /first entry .* must be the home region us-west-2/,
      ],
      [
        [
          "us-west-2",
          "eu-west-1",
          "eu-west-2",
          "eu-west-3",
          "ap-south-1",
          "ap-southeast-1",
          "sa-east-1",
        ],
        /at most 6/,
      ],
    ])("rejects array form %p", (value, message) => {
      expect(() => loadTestConfig({ gatewayRegions: value })).toThrow(message);
    });

    it("rejects an unknown gatewayRouting value", () => {
      expect(() => loadTestConfig({ gatewayRouting: "maybe" })).toThrow(
        /must be one of on, off/,
      );
    });

    it("nonHomeGatewayRegions drops the home region", () => {
      expect(nonHomeGatewayRegions(loadTestConfig())).toEqual(["eu-central-1"]);
    });
  });

  describe("rasterizer config", () => {
    function loadTestConfig(contextOverrides: Record<string, unknown> = {}) {
      const app = new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
          ...contextOverrides,
        },
      });
      return loadConfig(app);
    }

    it("defaults renderedRouting to off, the breaker to unset (no ceiling), at 1536 MB", () => {
      const config = loadTestConfig();
      expect(config.rasterizerImageTag).toBeUndefined();
      expect(config.renderedRouting).toBe("off");
      expect(config.rasterizerReservedConcurrency).toBeUndefined();
      expect(config.rasterizerMemoryMb).toBe(1536);
    });

    // C2 (final review): mirrors gatewayReservedConcurrency exactly -- the
    // account's Lambda concurrency quota is still 10, and a reservation
    // needs 10 unreserved, so the default must be "omitted", never a
    // number that would make every RasterizerStack deploy fail once
    // rasterizerImageTag is set.
    describe("rasterizerReservedConcurrency", () => {
      it("accepts 0 as an explicit kill switch", () => {
        expect(
          loadTestConfig({ rasterizerReservedConcurrency: 0 })
            .rasterizerReservedConcurrency,
        ).toBe(0);
      });

      it("accepts 0 passed as a string (the -c command-line form)", () => {
        expect(
          loadTestConfig({ rasterizerReservedConcurrency: "0" })
            .rasterizerReservedConcurrency,
        ).toBe(0);
      });

      it.each([["-1"], ["abc"], ["0.5"], [""], ["   "]])(
        "rejects rasterizerReservedConcurrency %p",
        (value) => {
          expect(() =>
            loadTestConfig({ rasterizerReservedConcurrency: value }),
          ).toThrow(/rasterizerReservedConcurrency/);
        },
      );
    });

    it("rejects an unknown renderedRouting value", () => {
      expect(() => loadTestConfig({ renderedRouting: "maybe" })).toThrow(
        /renderedRouting/,
      );
    });

    it("rejects a rasterizerImageTag that is not [A-Za-z0-9._-]{1,128}", () => {
      expect(() =>
        loadTestConfig({ rasterizerImageTag: "not a valid tag!" }),
      ).toThrow(/rasterizerImageTag/);
    });

    it("accepts a well-formed rasterizerImageTag", () => {
      expect(
        loadTestConfig({ rasterizerImageTag: "abc123" }).rasterizerImageTag,
      ).toBe("abc123");
    });

    it("treats an empty rasterizerImageTag as absent, not a validation error", () => {
      expect(
        loadTestConfig({ rasterizerImageTag: "" }).rasterizerImageTag,
      ).toBeUndefined();
    });

    it("honors overrides for rasterizerReservedConcurrency and rasterizerMemoryMb", () => {
      const config = loadTestConfig({
        rasterizerReservedConcurrency: 10,
        rasterizerMemoryMb: 2048,
      });
      expect(config.rasterizerReservedConcurrency).toBe(10);
      expect(config.rasterizerMemoryMb).toBe(2048);
    });

    it("rejects a rasterizerMemoryMb outside the Lambda range", () => {
      expect(() => loadTestConfig({ rasterizerMemoryMb: 64 })).toThrow(
        /rasterizerMemoryMb/,
      );
    });

    // Review round 1: renderedRouting=on with no rasterizerImageTag would
    // have CdnStack (Task 10) wire /rendered/* at a function that was
    // never deployed -- reject this combination here, pre-synth, rather
    // than letting it surface as a missing-origin failure downstream.
    it("rejects renderedRouting=on when rasterizerImageTag is unset", () => {
      expect(() => loadTestConfig({ renderedRouting: "on" })).toThrow(
        /renderedRouting.*rasterizerImageTag|rasterizerImageTag.*renderedRouting/,
      );
    });

    it("rejects renderedRouting=on when rasterizerImageTag is an empty string", () => {
      expect(() =>
        loadTestConfig({ renderedRouting: "on", rasterizerImageTag: "" }),
      ).toThrow(
        /renderedRouting.*rasterizerImageTag|rasterizerImageTag.*renderedRouting/,
      );
    });

    it("accepts renderedRouting=on when rasterizerImageTag is set", () => {
      const config = loadTestConfig({
        renderedRouting: "on",
        rasterizerImageTag: "abc123",
      });
      expect(config.renderedRouting).toBe("on");
      expect(config.rasterizerImageTag).toBe("abc123");
    });
  });

  describe("raster-data config", () => {
    function loadTestConfig(contextOverrides: Record<string, unknown> = {}) {
      const app = new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
          ...contextOverrides,
        },
      });
      return loadConfig(app);
    }

    it("defaults rasterRouting to off and leaves reserved concurrency unset", () => {
      const config = loadTestConfig();
      expect(config.rasterDataImageTag).toBeUndefined();
      expect(config.rasterRouting).toBe("off");
      expect(config.rasterDataReservedConcurrency).toBeUndefined();
      expect(config.rasterDataMemoryMb).toBe(1536);
    });

    it.each([["-1"], ["abc"], ["0.5"]])(
      "rejects rasterDataReservedConcurrency %p",
      (value) => {
        expect(() =>
          loadTestConfig({ rasterDataReservedConcurrency: value }),
        ).toThrow(/rasterDataReservedConcurrency/);
      },
    );

    it("rejects an unknown rasterRouting value", () => {
      expect(() => loadTestConfig({ rasterRouting: "maybe" })).toThrow(
        /rasterRouting/,
      );
    });

    it("rejects a rasterDataImageTag that is not [A-Za-z0-9._-]{1,128}", () => {
      expect(() =>
        loadTestConfig({ rasterDataImageTag: "not a valid tag!" }),
      ).toThrow(/rasterDataImageTag/);
    });

    it("rejects a rasterDataMemoryMb outside 512..10240", () => {
      expect(() => loadTestConfig({ rasterDataMemoryMb: 256 })).toThrow(
        /rasterDataMemoryMb/,
      );
      expect(() => loadTestConfig({ rasterDataMemoryMb: 20000 })).toThrow(
        /rasterDataMemoryMb/,
      );
    });

    it("treats an empty rasterDataImageTag as absent, not a validation error", () => {
      expect(
        loadTestConfig({ rasterDataImageTag: "" }).rasterDataImageTag,
      ).toBeUndefined();
    });

    it("honors overrides for rasterDataReservedConcurrency and rasterDataMemoryMb", () => {
      const config = loadTestConfig({
        rasterDataReservedConcurrency: 4,
        rasterDataMemoryMb: 3008,
      });
      expect(config.rasterDataReservedConcurrency).toBe(4);
      expect(config.rasterDataMemoryMb).toBe(3008);
    });

    // Task 13 polish (review): mirrors "rejects renderedRouting=on when
    // rasterizerImageTag is unset" exactly -- rasterRouting=on with no
    // rasterDataImageTag would have CdnStack (Task 12) wire /raster/* at a
    // function that was never deployed.
    it("rejects rasterRouting=on when rasterDataImageTag is unset", () => {
      expect(() => loadTestConfig({ rasterRouting: "on" })).toThrow(
        /rasterRouting.*rasterDataImageTag|rasterDataImageTag.*rasterRouting/,
      );
    });

    it("rejects rasterRouting=on when rasterDataImageTag is an empty string", () => {
      expect(() =>
        loadTestConfig({ rasterRouting: "on", rasterDataImageTag: "" }),
      ).toThrow(
        /rasterRouting.*rasterDataImageTag|rasterDataImageTag.*rasterRouting/,
      );
    });

    it("accepts rasterRouting=on when rasterDataImageTag is set", () => {
      const config = loadTestConfig({
        rasterRouting: "on",
        rasterDataImageTag: "abc123",
      });
      expect(config.rasterRouting).toBe("on");
      expect(config.rasterDataImageTag).toBe("abc123");
    });
  });
});
