# region-probe

A small AWS Lambda function, deployed once per gateway region (including
the home region), that times short HTTPS range reads of archive URLs. The
sync job invokes every region's copy with the same batch of URLs and
compares the timings to decide which region reads a given storage group
(scheme + host + tenant segment) fastest -- the input to the multi-region
gateway's routing decision (see the multi-region gateway plan and
`docs/contracts.md` §10).

It is invocable only by the sync job's `gha-sync` IAM role
(`infra/lib/region-probe-stack.ts`).

## Dependencies

None, on purpose: `handler.py` is the *whole* Lambda deployment package
(`lambda.Code.fromAsset` zips this directory as-is, no build step). It
uses only the Python standard library (`http.client`, `socket`,
`ipaddress`, `urllib.parse`), so there is nothing to install, nothing to
vendor and no third-party supply chain to worry about for a function that
runs in every gateway region.

## Input

The Lambda event:

```json
{
  "urls": ["https://example.com/a.pmtiles"],
  "length": 16384,
  "timeout_ms": 5000,
  "attempts": 2,
  "deadline_ms": 20000
}
```

- `urls` (required): 1-64 `https://` URLs, default port only, no userinfo,
  each at most 2048 characters. The host must be an ASCII hostname (a
  punycode `xn--` label is fine) that is neither a literal IP address nor
  a legacy numeric encoding of one (`2130706433`, `127.1`, `0x7f.1`,
  `0177.0.0.1` are all refused) and has no trailing dot.
- `length` (optional, default 16384, clamped to 1-1,048,576): bytes
  requested per ranged read (`Range: bytes=0-<length-1>`) -- also the hard
  cap on how many response bytes are ever read, regardless of what the
  server sends.
- `timeout_ms` (optional, default 5000, clamped to 1-10,000): the
  per-request socket timeout.
- `attempts` (optional, default 2, clamped to 1-3): how many timed reads
  to make per URL, keeping the fastest that completes.
- `deadline_ms` (optional, default 20000, clamped to 1,000-25,000, below
  the function's 30s Lambda timeout): the overall wall-clock budget for
  the whole invocation, enforced *during* a read (a slow response is cut
  off mid-read, not only noticed on the next request) as well as between
  requests.

`length`, `timeout_ms`, `attempts` and `deadline_ms` are never rejected for
being out of range -- each is clamped into its bound instead. Any field
not listed above, a malformed `urls`, or a wrong-shaped value for any
field, is a `ValueError` for the whole invocation, raised before any
network access is attempted.

## Output

```json
{
  "region": "us-west-2",
  "results": [
    {"url": "https://example.com/a.pmtiles", "ms": 41.2, "status": 206},
    {"url": "https://unreachable.example/x", "error": "connect: ConnectionRefusedError"}
  ]
}
```

`results` is in input order. Each entry is either a successful timed read
(`ms`, the fastest attempt's elapsed milliseconds, and `status`, whatever
HTTP status code came back -- a probe never inspects or validates the
response body) or an `error` entry naming why that one URL failed. A
failing URL is recorded, never raised -- it never aborts the rest of the
batch.

An `error` value is built only from a fixed, short set of category tokens
(`invalid-url`, `dns`, `refused-address`, `connect`, `tls`, `timeout`,
`http-read`, `deadline`), optionally followed by `": " + <the failing
exception's class name>` -- never an exception's message text, and never
anything read from a response -- capped at 120 characters either way.
Nothing from a response is ever echoed back beyond its status code and
the timing. Nothing about one invocation is observable in the next:
every connection the probe opens is closed before it returns, on every
path, and nothing is cached between invocations.

## Running it locally

No AWS credentials or deployment needed -- it is ordinary Python hitting
the real internet:

```bash
python3 -c '
import importlib.util
spec = importlib.util.spec_from_file_location("region_probe", "handler.py")
region_probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(region_probe)
print(region_probe.handler({"urls": ["https://example.com/"]}, None))
'
```
