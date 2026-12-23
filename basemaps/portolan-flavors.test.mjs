import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { PORTOLAN_PAPER, PORTOLAN_PAPER_HYBRID } from "./portolan-flavors.mjs";

const TRANSPARENT = "rgba(0, 0, 0, 0)";

test("the hybrid keeps its three trap tokens visible", () => {
  // These look like area tokens and are not. The generator spends `earth` as
  // the text halo of places_country and of pois, `pier` colours the
  // roads_pier line, and `water` colours the river and stream lines and the
  // water label halo. The shipped portolan-hybrid had all three transparent
  // before review caught it, which silently deleted those marks.
  assert.notEqual(PORTOLAN_PAPER_HYBRID.earth, TRANSPARENT);
  assert.notEqual(PORTOLAN_PAPER_HYBRID.pier, TRANSPARENT);
  assert.notEqual(PORTOLAN_PAPER_HYBRID.water, TRANSPARENT);
});

test("the hybrid drops every opaque area mark", () => {
  const style = JSON.parse(
    readFileSync(new URL("./styles/portolan-paper-hybrid.json", import.meta.url)),
  );
  const areas = style.layers.filter(
    (layer) => layer.type === "fill" || layer.type === "background",
  );
  assert.deepEqual(areas, []);
  assert.ok(style.layers.length > 0, "an empty overlay draws nothing");
});

test("both paper flavors set the three Inter cuts", () => {
  for (const flavor of [PORTOLAN_PAPER, PORTOLAN_PAPER_HYBRID]) {
    assert.equal(flavor.regular, "Inter Regular");
    assert.equal(flavor.bold, "Inter Medium");
    assert.equal(flavor.italic, "Inter Italic");
  }
});

test("neither paper flavor uses the browser's data accent", () => {
  // The browser draws every STAC footprint, child item and point in #4163cc.
  // A basemap token at that colour would read as data.
  for (const flavor of [PORTOLAN_PAPER, PORTOLAN_PAPER_HYBRID]) {
    const used = JSON.stringify(flavor).toLowerCase();
    assert.ok(!used.includes("#4163cc"), "a token holds the data accent");
  }
});
