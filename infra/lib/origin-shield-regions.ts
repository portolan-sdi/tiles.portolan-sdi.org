/**
 * AWS regions where CloudFront Origin Shield can be enabled -- from AWS's
 * documentation page "Choose the AWS Region for Origin Shield"
 * (`AmazonCloudFront/latest/DeveloperGuide/origin-shield.html`), fetched
 * 2026-12-02 (see `.superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md`,
 * answer A4). AWS's own page lists this as the direct-support set; a region
 * outside it (e.g. `af-south-1`, whose nearest supported alternative per
 * that same page's redirect table is `eu-west-1`, not itself) gets NO
 * Origin Shield at all when it becomes a gateway region -- never a synth
 * error, and never a shield placed in some other region on its behalf
 * (controller ruling 1 on this task).
 */
export const ORIGIN_SHIELD_REGIONS: ReadonlySet<string> = new Set([
  "us-east-2",
  "us-east-1",
  "us-west-2",
  "ap-south-1",
  "ap-northeast-2",
  "ap-southeast-1",
  "ap-southeast-2",
  "ap-northeast-1",
  "eu-central-1",
  "eu-west-1",
  "eu-west-2",
  "eu-west-3",
  "sa-east-1",
  "me-central-1",
]);

/** Whether Origin Shield is available in `region` per `ORIGIN_SHIELD_REGIONS`. */
export function supportsOriginShield(region: string): boolean {
  return ORIGIN_SHIELD_REGIONS.has(region);
}
