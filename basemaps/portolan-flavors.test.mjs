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

// The browser draws every STAC footprint, child item and point in #4163cc.
const DATA_ACCENT = [0x41, 0x63, 0xcc];

// How near a token may come to the accent before a reader could mistake a
// basemap mark for data. The real margin today is 47 (pois.blue, #3670a0),
// so 32 leaves the flavor's own icon ramp alone while still catching a
// token that was nudged toward the accent rather than away from it.
const MIN_ACCENT_DISTANCE = 32;

//: Every colour literal in a flavor, as [r, g, b]. Covers #rgb, #rrggbb,
//: #rrggbbaa and rgb()/rgba(), because the hybrid's tokens are rgba and the
//: ground flavor's are hex -- a check that only understood one of the two
//: would silently pass the other flavor.
function colorsOf(flavor) {
  const text = JSON.stringify(flavor);
  const out = [];
  for (const [, hex] of text.matchAll(/#([0-9a-fA-F]{3,8})\b/g)) {
    if (hex.length === 3) {
      out.push([...hex].map((c) => parseInt(c + c, 16)));
    } else if (hex.length === 6 || hex.length === 8) {
      out.push([0, 2, 4].map((i) => parseInt(hex.slice(i, i + 2), 16)));
    }
  }
  for (const m of text.matchAll(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/g)) {
    out.push([Number(m[1]), Number(m[2]), Number(m[3])]);
  }
  return out;
}

test("neither paper flavor comes near the browser's data accent", () => {
  // An exact substring test for "#4163cc" is what this used to be, and it
  // passed for #4164cc -- it checked the literal, not the property. This
  // measures the distance instead, so a token cannot creep up on the accent
  // one digit at a time.
  for (const flavor of [PORTOLAN_PAPER, PORTOLAN_PAPER_HYBRID]) {
    for (const rgb of colorsOf(flavor)) {
      const d = Math.hypot(...rgb.map((c, i) => c - DATA_ACCENT[i]));
      assert.ok(
        d >= MIN_ACCENT_DISTANCE,
        `rgb(${rgb}) is ${d.toFixed(1)} from the data accent #4163cc`,
      );
    }
  }
});
