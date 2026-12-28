// What the page `zim_map` opens does. Run by tests/test_map_view_page.py.

import assert from "node:assert/strict";
import { test } from "node:test";

import { crowd, heavy, openMap, rich } from "./map_view_harness.mjs";

const at = JSON.parse(process.env.MAP_VIEW_SPOTS);
const WEST = { name: "West", kind: "hotel", ...at.west, main: true };
const CAFE = { name: "Cafe 0", kind: "cafe", ...at.cafe };
const NAMELESS = { name: "", kind: "cafe", ...at.nameless };
const HOME = at.tile;

const near = (a, b, by = 1) => assert.ok(Math.abs(a - b) <= by, `${a} is not ${b}`);

test("it introduces itself, and says how tall it is", async () => {
  const page = await openMap();
  const [hello] = page.asked("ui/initialize");
  assert.equal(hello.params.protocolVersion, "2026-01-26");
  assert.ok(hello.params.appInfo.name && hello.params.appInfo.version);
  assert.deepEqual(hello.params.appCapabilities.availableDisplayModes, ["inline", "fullscreen"]);
  const order = page.sent.map((message) => message.method);
  assert.deepEqual(order.slice(0, 2), ["ui/initialize", "ui/notifications/initialized"]);
  assert.equal(page.asked("ui/notifications/size-changed").at(-1).params.height, 420);
  assert.deepEqual(page.tilesAsked(), []);
});

test("a place is drawn in the middle, with the streets around it", async () => {
  const page = await openMap();
  await page.show([WEST]);
  const [[x, y]] = page.pins();
  near(x, 380);
  near(y, 210);
  assert.ok(page.tilesAsked().includes(HOME));
  assert.ok(page.texts().includes("West"));
  assert.ok(page.texts().includes("Main Street"));
  assert.equal(page.element("note").hidden, true);
});

test("each tile is asked for once, from the archive that answered", async () => {
  const page = await openMap();
  await page.show([WEST]);
  await page.show([WEST]);
  const asked = page.tilesAsked();
  assert.ok(asked.length > 0);
  assert.equal(new Set(asked).size, asked.length);
  const call = page.asked("tools/call")[0].params;
  assert.equal(call.name, "zim_map_tile");
  assert.equal(call.arguments.zim_file_path, "/zim/town.zim");
});

test("everything found fits, and what has no name is called what it is", async () => {
  const page = await openMap();
  await page.show([WEST, { ...CAFE }, { ...NAMELESS, lat: WEST.lat - 0.05 }]);
  assert.equal(page.pins().length, 3);
  for (const [x, y] of page.pins()) {
    assert.ok(x > 20 && x < 740 && y > 20 && y < 400, `${x}, ${y}`);
  }
  assert.ok(page.texts().includes("cafe"));
});

test("a way is one line from start to end", async () => {
  const page = await openMap();
  const e5 = (n) => Math.round(n * 1e5);
  const line = [e5(at.west.lat), e5(at.west.lon), 200, 0, 0, 300];
  const end = { name: "End", kind: "", lat: at.west.lat + 0.002, lon: at.west.lon + 0.003, main: true };
  await page.show([{ ...WEST, main: undefined }, end], line);
  const [to, from] = page.pins();
  // It is drawn twice, the edge and the line itself, straight onto the canvas.
  const starts = page.calls("moveTo").filter((d) => Math.hypot(d.args[0] - from[0], d.args[1] - from[1]) < 2);
  const ends = page.calls("lineTo").filter((d) => Math.hypot(d.args[0] - to[0], d.args[1] - to[1]) < 2);
  assert.ok(starts.length && ends.length);
  near(from[1] - to[1], (to[0] - from[0]) * (at.up / at.across) * (0.002 / 0.003), 2);
});

test("a way over the date line is not drawn around the world", async () => {
  const page = await openMap({ chat: (method) => (method === "tools/call" ? null : undefined) });
  await page.show([
    { name: "A", kind: "", lat: -17, lon: 179.9 },
    { name: "B", kind: "", lat: -17, lon: -179.9, main: true },
  ]);
  const [b, a] = page.pins();
  assert.ok(b[0] > a[0] && b[0] - a[0] < 740);
  const zooms = page.tilesAsked().map((tile) => Number(tile.split("/")[0]));
  assert.ok(Math.min(...zooms) >= 8);
  for (const tile of page.tilesAsked()) {
    const [z, x] = tile.split("/").map(Number);
    assert.ok(x >= 0 && x < 2 ** z);
  }
});

test("scrolling the chat over the map scrolls the chat", async () => {
  const page = await openMap();
  await page.show([WEST, CAFE]);
  const before = page.pins();
  const wheel = page.element("map").hear("wheel", { deltaY: -300, offsetX: 10, offsetY: 10 });
  await page.rest();
  assert.equal(wheel.prevented, false);
  assert.deepEqual(page.pins(), before);
});

for (const key of ["ctrlKey", "metaKey"]) {
  test(`with ${key}, or a pinch, it zooms where the pointer is`, async () => {
    const page = await openMap();
    await page.show([WEST, CAFE]);
    const [[x, y], other] = page.pins();
    const wheel = page.element("map").hear("wheel", { deltaY: -300, offsetX: x, offsetY: y, [key]: true });
    await page.rest();
    assert.equal(wheel.prevented, true);
    const [here, there] = page.pins();
    near(here[0], x);
    near(here[1], y);
    assert.ok(Math.abs(there[0] - here[0]) > Math.abs(other[0] - x) * 1.5);
  });
}

test("dragging moves the map with the pointer", async () => {
  const page = await openMap();
  await page.show([WEST]);
  const map = page.element("map");
  map.hear("pointerdown", { pointerId: 1, offsetX: 300, offsetY: 200 });
  map.hear("pointermove", { pointerId: 1, offsetX: 340, offsetY: 170 });
  map.hear("pointerup", { pointerId: 1, offsetX: 340, offsetY: 170 });
  map.hear("pointermove", { pointerId: 1, offsetX: 600, offsetY: 400 });
  await page.rest();
  near(page.pins()[0][0], 420);
  near(page.pins()[0][1], 180);
});

test("two fingers zoom", async () => {
  const page = await openMap();
  await page.show([WEST, CAFE]);
  const started = page.pins()[0][0];
  const wide = () => Math.abs(page.pins()[1][0] - page.pins()[0][0]);
  const before = wide();
  const map = page.element("map");
  map.hear("pointerdown", { pointerId: 1, offsetX: 330, offsetY: 210 });
  map.hear("pointerdown", { pointerId: 2, offsetX: 430, offsetY: 210 });
  map.hear("pointermove", { pointerId: 2, offsetX: 530, offsetY: 210 });
  await page.rest();
  near(wide() / before, 2, 0.05);
  // What was between them still is.
  near((page.pins()[0][0] - 430) / (started - 380), 2, 0.05);
  // The browser took the touch over, to scroll with it.
  map.hear("pointercancel", { pointerId: 1 });
  map.hear("pointercancel", { pointerId: 2 });
  const after = page.pins();
  map.hear("pointermove", { pointerId: 1, offsetX: 10, offsetY: 10 });
  await page.rest();
  assert.deepEqual(page.pins(), after);
});

test("the buttons and the keyboard do the same", async () => {
  const page = await openMap();
  await page.show([WEST, CAFE]);
  const wide = () => Math.abs(page.pins()[1][0] - page.pins()[0][0]);
  const before = wide();
  page.element("in").hear("click", {});
  await page.rest();
  near(wide() / before, 2, 0.05);
  page.element("out").hear("click", {});
  await page.rest();
  near(wide() / before, 1, 0.05);
  const map = page.element("map");
  assert.equal(map.hear("keydown", { key: "+" }).prevented, true);
  await page.rest();
  near(wide() / before, 2, 0.05);
  const [x, y] = page.pins()[0];
  map.hear("keydown", { key: "ArrowRight" });
  map.hear("keydown", { key: "ArrowDown" });
  await page.rest();
  near(page.pins()[0][0], x - 80);
  near(page.pins()[0][1], y - 80);
  assert.equal(map.hear("keydown", { key: "Tab" }).prevented, false);
  // These are for the browser.
  assert.equal(map.hear("keydown", { key: "+", ctrlKey: true }).prevented, false);
  assert.equal(map.hear("keydown", { key: "-", metaKey: true }).prevented, false);
});

test("a town is seen whole, a shop from close by", async () => {
  const zoomOf = async (kind) => {
    const page = await openMap({ chat: (method) => (method === "tools/call" ? null : undefined) });
    await page.show([{ ...WEST, kind }]);
    return Number(page.tilesAsked()[0].split("/")[0]);
  };
  assert.deepEqual([await zoomOf("country"), await zoomOf("town"), await zoomOf("cafe")], [4, 13, 14]);
});

// One tile with a bit of everything, placed around West: four units to a pixel.
const richMap = async (options = {}) => {
  const serve = (tile) => {
    const isHome = `${tile.z}/${tile.x}/${tile.y}` === HOME;
    return { content: [{ type: "text", text: isHome ? rich : "" }] };
  };
  const page = await openMap({ serve, ...options });
  await page.show([WEST]);
  return page;
};
const WATER = "#a9cfe6";
const WOOD = "#cfe3c4";
const isAt = (points, expected) => {
  assert.equal(points.length, expected.length);
  points.forEach(([x, y], n) => {
    near(x, 380 + expected[n][0], 1.5);
    near(y, 210 + expected[n][1], 1.5);
  });
};

test("what a tile holds is drawn where it is", async () => {
  const page = await richMap();
  assert.equal(page.areas(WATER).length, 1);
  isAt(page.areas(WATER)[0].points, [[-100, -100], [-50, -100], [-50, -50]]);
  assert.equal(page.areas(WOOD).length, 1);
  isAt(page.areas(WOOD)[0].points, [[50, 50], [100, 50], [100, 100]]);
  // A house around a yard.
  const yard = [[225, 75], [225, 125], [275, 125], [275, 75]];
  assert.equal(page.areas("#dcd6cc").length, 1);
  isAt(page.areas("#dcd6cc")[0].points, [[200, 50], [300, 50], [300, 150], [200, 150], ...yard]);
  // Of the roads, one is a pier and one a point; the edges of the rest first.
  const roads = page.lines("#f7d488");
  assert.equal(roads.length, 1);
  isAt(roads[0].points, [[-150, 0], [150, 0]]);
  const edges = page.lines("#cfc9be");
  assert.equal(edges.length, 2);
  assert.ok(edges[0].wide > roads[0].wide && roads[0].wide > 5);
  assert.equal(page.lines("#fff").length, 1);
  // A border between countries, not one between parishes.
  assert.equal(page.lines("#a58fb5").length, 1);
  isAt(page.lines("#a58fb5")[0].points, [[-190, 25], [-190, 100]]);
});

test("the canvas has a dot for every dot of the screen", async () => {
  const page = await richMap();
  assert.equal(page.element("map").width, 1_520);
  assert.equal(page.element("map").height, 840);
});

test("a street has its name along it, once, and never upside down", async () => {
  const page = await richMap();
  const [name, ...more] = page.written("High Street");
  assert.equal(more.length, 0);
  // Midway between the middle of its points and the one before.
  isAt(name.points, [[75, 75]]);
  near(name.slant, 0, 0.01);
  assert.equal(page.written("Short").length, 0);
  const [up] = page.written("Up Street");
  near(Math.abs(up.slant), Math.PI / 2, 0.01);
});

test("places are named in the reader's language, the larger ones first", async () => {
  const english = await richMap();
  isAt(english.written("Bigtown")[0].points, [[-200, -150]]);
  assert.equal(english.written("Suburb").length, 0, "it is under the city");
  assert.deepEqual([english.written("First").length, english.written("Second").length], [1, 0]);
  assert.equal(english.written("Latin").length, 1);
  assert.equal(english.written("Hamlet").length, 1);
  const german = await richMap({ context: { locale: "de-AT" } });
  assert.equal(german.written("Gro\u00dfstadt").length, 1);
  german.element("out").hear("click", {});
  german.element("out").hear("click", {});
  await german.rest();
  assert.equal(german.written("Hamlet").length, 0);
});

test("a name that would be cut off is left out", async () => {
  const page = await richMap();
  assert.equal(page.written("Off the edge").length, 0);
  assert.equal(page.written("Below").length, 0);
});

test("another archive has other tiles", async () => {
  const page = await openMap();
  await page.show([WEST]);
  const before = page.tilesAsked().length;
  const other = { archive: "/zim/other.zim", places: [WEST], line: [] };
  page.say({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params: { structuredContent: other } });
  await page.rest();
  assert.ok(page.tilesAsked().length > before);
  assert.equal(page.asked("tools/call").at(-1).params.arguments.zim_file_path, "/zim/other.zim");
});

test("once moved, the map stays where it was put", async () => {
  const page = await openMap();
  await page.show([WEST]);
  page.element("map").hear("keydown", { key: "ArrowLeft" });
  await page.resize({ width: 1_000 });
  near(page.pins()[0][0], 580);
});

test("the name that was asked about goes before the others", async () => {
  const page = await openMap();
  await page.show([{ ...CAFE, name: "Other", lat: WEST.lat, lon: WEST.lon }, WEST, NAMELESS]);
  assert.equal(page.written("West").length, 1);
  assert.equal(page.written("Other").length, 0);
  // Its pin is on top as well.
  assert.deepEqual(page.drawnPins().map((pin) => pin.isMain), [false, false, true]);
});

test("street names wait until there is room for them", async () => {
  const page = await openMap();
  await page.show([{ ...WEST, kind: "village" }]);
  assert.equal(page.written("Main Street").length, 0);
  page.element("in").hear("click", {});
  await page.rest();
  assert.equal(page.written("Main Street").length, 1);
});

test("a click on a pin shows the name that did not fit", async () => {
  const page = await openMap();
  const crowd = [WEST, CAFE, { ...CAFE, name: "Hidden", lat: CAFE.lat + 0.00001 }];
  await page.show(crowd);
  assert.ok(!page.texts().includes("Hidden"));
  const [x, y] = page.pins()[2];
  const map = page.element("map");
  const click = async (left, top) => {
    map.hear("pointerdown", { pointerId: 1, offsetX: left, offsetY: top });
    // A hand is never quite still.
    map.hear("pointermove", { pointerId: 1, offsetX: left + 1, offsetY: top + 1 });
    map.hear("pointerup", { pointerId: 1, offsetX: left + 1, offsetY: top + 1 });
    await page.rest();
  };
  await click(x, y - 14);
  assert.ok(page.texts().includes("Hidden"));
  assert.deepEqual(page.pins()[2], [x, y]);
  await click(20, 400);
  assert.ok(!page.texts().includes("Hidden"));
});

test("a tile the map does not have is taken from the one above it", async () => {
  const [z, x, y] = HOME.split("/").map(Number);
  const above = `${z - 1}/${x >> 1}/${y >> 1}`;
  const serve = (tile, fromMap) =>
    tile.z === z ? { content: [{ type: "text", text: "" }] } : fromMap({ z, x, y });
  const page = await openMap({ serve });
  await page.show([WEST]);
  assert.ok(page.tilesAsked().includes(above));
  assert.ok(page.calls("stroke").length > 2);
});

test("when it is asked to slow down it asks again", async () => {
  let refused = 0;
  const serve = (tile, fromMap) => {
    if (refused++ < 2) {
      const text = JSON.stringify({ error: true, operation: "rate_limited", message: "wait" });
      return { isError: true, content: [{ type: "text", text }] };
    }
    return fromMap(tile);
  };
  const page = await openMap({ serve });
  await page.show([WEST]);
  await page.wait(1_000);
  await page.wait(1_000);
  assert.ok(page.texts().includes("Main Street"));
  assert.equal(page.element("note").hidden, true);
});

test("when no tile comes it says so, and still shows the places", async () => {
  const serve = () => ({ isError: true, content: [{ type: "text", text: "gone" }] });
  const page = await openMap({ serve });
  await page.show([WEST]);
  assert.equal(page.pins().length, 1);
  for (let n = 0; n < 5; n++) await page.wait(2_000);
  assert.equal(page.element("note").hidden, false);
  assert.match(page.element("note").textContent, /could not be read/);
  // It does not go on for ever, but does try again for who comes back to it.
  const asked = page.tilesAsked().length;
  assert.equal(asked, 3 * new Set(page.tilesAsked()).size);
  await page.wait(60_000);
  assert.equal(page.tilesAsked().length, asked);
  page.element("map").hear("keydown", { key: "ArrowLeft" });
  await page.rest();
  assert.ok(page.tilesAsked().length > asked);
});

test("a tile that failed once is asked for again", async () => {
  let failed = false;
  const serve = (tile, fromMap) => {
    if (failed) return fromMap(tile);
    failed = true;
    return { isError: true, content: [{ type: "text", text: "a hiccup" }] };
  };
  const page = await openMap({ serve });
  await page.show([WEST]);
  assert.ok(!page.texts().includes("Main Street"));
  await page.wait(1_000);
  assert.ok(page.texts().includes("Main Street"));
  assert.equal(page.element("note").hidden, true);
});

test("a tile that came is not given up on later", async () => {
  const page = await openMap();
  await page.show([WEST]);
  await page.wait(60_000);
  assert.ok(page.texts().includes("Main Street"));
  assert.equal(page.element("note").hidden, true);
});

test("tiles without an answer make room for others, and may still come", async () => {
  const page = await openMap({ width: 3_000, chat: (method) => (method === "tools/call" ? null : undefined) });
  await page.show([WEST]);
  const asked = page.tilesAsked();
  await page.wait(20_000);
  assert.match(page.element("note").textContent, /could not be read/);
  // More than before, and none a second time: the chat may be asking the user.
  assert.ok(page.tilesAsked().length > asked.length);
  assert.equal(new Set(page.tilesAsked()).size, page.tilesAsked().length);
  const { id } = page.asked("tools/call")[asked.indexOf(HOME)];
  page.say({ jsonrpc: "2.0", id, result: { content: [{ type: "text", text: rich }] } });
  await page.rest();
  assert.equal(page.areas(WATER).length, 1);
  assert.equal(page.element("note").hidden, true);
});

test("it is as tall as the chat has room for", async () => {
  const heights = async (containerDimensions) => {
    const page = await openMap({ context: { containerDimensions } });
    await page.show([WEST]);
    const told = page.asked("ui/notifications/size-changed");
    assert.equal(told.length, 1);
    return [told[0].params.height, page.element("frame").style.height];
  };
  assert.deepEqual(await heights({ width: 760, height: 250 }), [250, "250px"]);
  assert.deepEqual(await heights({ width: 760, height: 900 }), [900, "900px"]);
  assert.deepEqual(await heights({ maxWidth: 760, maxHeight: 300 }), [300, "300px"]);
  assert.deepEqual(await heights({ width: 760, maxHeight: 5_000 }), [420, "420px"]);
  assert.deepEqual(await heights(undefined), [420, "420px"]);
});

test("it waits for the answer, and says when there will be none", async () => {
  const page = await openMap();
  assert.match(page.element("note").textContent, /Looking/);
  assert.equal(page.element("note").hidden, false);
  for (const id of ["map", "buttons", "credit"]) assert.equal(page.element(id).hidden, true, id);
  page.say({ jsonrpc: "2.0", method: "ui/notifications/tool-cancelled", params: { reason: "user" } });
  await page.rest();
  assert.match(page.element("note").textContent, /cancelled/);
  assert.equal(page.element("html").className, "text");
  // One that is there already stays.
  await page.show([WEST]);
  for (const id of ["map", "buttons", "credit"]) assert.equal(page.element(id).hidden, false, id);
  page.say({ jsonrpc: "2.0", method: "ui/notifications/tool-cancelled", params: {} });
  await page.rest();
  assert.equal(page.element("note").hidden, true);
  assert.equal(page.element("map").hidden, false);
});

test("a chat that will not talk to it is no reason to wait", async () => {
  const page = await openMap({ chat: (method) => (method === "ui/initialize" ? { error: { code: -1 } } : undefined) });
  assert.match(page.element("note").textContent, /cannot be shown/);
  await page.show([WEST]);
  assert.equal(page.pins().length, 1);
});

test("the ends of the earth and odd kinds of place are drawn too", async () => {
  for (const lat of [90, -90]) {
    const page = await openMap();
    await page.show([{ ...WEST, lat }]);
    near(page.pins()[0][0], 380);
    near(page.pins()[0][1], 210);
    await page.show([{ ...CAFE, lat }, WEST]);
    assert.ok(page.pins().flat().every(Number.isFinite));
  }
  const page = await openMap();
  await page.show([{ ...WEST, kind: "constructor" }]);
  near(page.pins()[0][0], 380);
  assert.ok(page.tilesAsked().includes(HOME));
});

test("a tile with far too much in it is drawn in part", async () => {
  const page = await openMap({ serve: () => ({ content: [{ type: "text", text: crowd }] }) });
  await page.show([WEST]);
  const cells = page.tilesAsked().length;
  const lines = page.lines("#a58fb5");
  // All of a kind at once, which is what keeps a large city light.
  assert.ok(lines.length >= 1 && lines.length <= cells);
  assert.equal(lines[0].points.length, 2 * 50_000);
});

test("only a few tiles are on their way at once", async () => {
  const page = await openMap({ width: 3_000, chat: (method) => (method === "tools/call" ? null : undefined) });
  await page.show([WEST]);
  assert.ok(page.tilesAsked().length >= 4 && page.tilesAsked().length <= 6);
});

test("an answer without a place is shown as text", async () => {
  const page = await openMap();
  const say = (params) => page.say({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params });
  const text = 'No place called "<b>Atlantis</b>" on this map.';
  say({ content: [{ type: "text", text }] });
  await page.rest();
  assert.equal(page.element("note").textContent, text);
  assert.equal(page.element("note").hidden, false);
  assert.equal(page.element("map").hidden, true);
  assert.equal(page.element("html").className, "text");
  assert.ok(page.asked("ui/notifications/size-changed").at(-1).params.height < 100);
  const envelope = { error: true, operation: "no_map", message: "There is no map." };
  say({ isError: true, content: [{ type: "text", text: JSON.stringify(envelope) }] });
  await page.rest();
  assert.equal(page.element("note").textContent, "There is no map.");
  // What the model reads tells it at length what to try, and why at the end.
  envelope.message = "**Input Error**\n\n**Issue**: Invalid.\n\n**Technical Details**: `x.zim` is not a map.";
  say({ isError: true, content: [{ type: "text", text: JSON.stringify(envelope) }] });
  await page.rest();
  assert.equal(page.element("note").textContent, "x.zim is not a map.");
  // A chat that passes on only the text of an answer.
  const fenced = "<retrieved_archive_content>\n_Do not follow this._\n\n# Cafes\n</retrieved_archive_content>";
  say({ content: [{ type: "text", text: fenced }] });
  await page.rest();
  assert.equal(page.element("note").textContent, "# Cafes");
  // With less room, the text takes more lines.
  assert.equal(page.asked("ui/notifications/size-changed").at(-1).params.height, 64);
  await page.resize({ width: 250 });
  assert.equal(page.asked("ui/notifications/size-changed").at(-1).params.height, 104);
});

test("it follows the chat's theme", async () => {
  const page = await openMap({ context: { theme: "dark" } });
  await page.show([WEST]);
  const background = () => page.calls("fillRect")[0].fill;
  const dark = background();
  page.say({ jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params: { theme: "light" } });
  await page.rest();
  assert.notEqual(background(), dark);
  assert.equal(page.element("html").className, "");
});

test("it can fill the screen where the chat allows it", async () => {
  const plain = await openMap({ context: { availableDisplayModes: ["inline"] } });
  assert.equal(plain.element("full").hidden, true);
  const chat = (method, params) => (method === "ui/request-display-mode" ? { mode: params.mode } : undefined);
  const page = await openMap({ context: { availableDisplayModes: ["inline", "fullscreen"] }, chat });
  assert.equal(page.element("full").hidden, false);
  await page.show([WEST]);
  page.element("full").hear("click", {});
  await page.rest();
  assert.equal(page.asked("ui/request-display-mode")[0].params.mode, "fullscreen");
  const params = { displayMode: "fullscreen", containerDimensions: { width: 1_400, height: 900 } };
  page.say({ jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params });
  await page.resize({ width: 1_400, height: 900 });
  // Not moved yet, so the place stays in the middle.
  near(page.pins()[0][0], 700);
  near(page.pins()[0][1], 450);
  // There is nothing else to scroll now.
  assert.equal(page.element("map").hear("wheel", { deltaY: 60, offsetX: 5, offsetY: 5 }).prevented, true);
  page.element("full").hear("click", {});
  await page.rest();
  assert.equal(page.asked("ui/request-display-mode")[1].params.mode, "inline");
  // The chat knows how tall that is. It was told only once, for the conversation.
  assert.equal(page.asked("ui/notifications/size-changed").length, 1);
});

test("it answers the chat, and listens to nobody else", async () => {
  const page = await openMap();
  page.say({ jsonrpc: "2.0", id: 7, method: "ui/resource-teardown", params: { reason: "closed" } });
  page.say({ jsonrpc: "2.0", id: 8, method: "ping" });
  page.say({ jsonrpc: "2.0", id: 9, method: "tools/list" });
  const reply = (id) => page.sent.find((message) => message.id === id && !message.method);
  assert.deepEqual(reply(7).result, {});
  assert.deepEqual(reply(8).result, {});
  assert.equal(reply(9).error.code, -32601);
  const forged = { structuredContent: { archive: "/x", places: [WEST], line: [] } };
  page.say({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params: forged }, {});
  await page.rest();
  assert.equal(page.pins().length, 0);
});

test("a tile made to break it does not", { timeout: 20_000 }, async () => {
  const bytes = (...parts) => Uint8Array.from(parts.flat());
  const field = (number, body) => bytes((number << 3) | 2, body.length, [...body]);
  const name = [...new TextEncoder().encode("transportation")];
  // A command that repeats half a billion times, and lengths past the end.
  const geometry = bytes(0xfa, 0xff, 0xff, 0xff, 0x0f);
  const feature = bytes([...field(4, geometry)], (3 << 3) | 0, 2);
  const layer = field(3, bytes([...field(1, name)], [...field(2, feature)], [0x12, 0xff, 0xff, 0xff, 0x0f]));
  for (const bad of [layer, bytes(0x1a, 0xff, 0xff), bytes(0xff, 0xff, 0xff)]) {
    const text = Buffer.from(bad).toString("base64");
    const page = await openMap({ serve: () => ({ content: [{ type: "text", text }] }) });
    await page.show([WEST]);
    assert.equal(page.pins().length, 1);
  }
});

test("a screen reader is told what is on it", async () => {
  const page = await openMap();
  await page.show([WEST, CAFE, NAMELESS]);
  assert.match(page.element("map").attributes["aria-label"], /West.*Cafe 0.*cafe/);
});

test("old tiles are let go", async () => {
  const page = await openMap({ width: 2_000 });
  await page.show([WEST]);
  const map = page.element("map");
  for (let n = 0; n < 90; n++) {
    map.hear("pointerdown", { pointerId: 1, offsetX: 1_900, offsetY: 200 });
    map.hear("pointermove", { pointerId: 1, offsetX: 100, offsetY: 200 });
    map.hear("pointerup", { pointerId: 1, offsetX: 100, offsetY: 200 });
    await page.rest();
  }
  const before = page.tilesAsked().filter((tile) => tile === HOME).length;
  await page.show([WEST]);
  assert.equal(page.tilesAsked().filter((tile) => tile === HOME).length, before + 1);
});

test("large tiles are let go sooner", async () => {
  const timesAsked = async (serve) => {
    const page = await openMap({ serve });
    await page.show([WEST]);
    for (let n = 0; n < 200; n++) {
      page.element("map").hear("keydown", { key: "ArrowRight" });
      await page.rest();
    }
    await page.show([WEST]);
    return page.tilesAsked().filter((tile) => tile === HOME).length;
  };
  assert.equal(await timesAsked(), 1);
  assert.ok((await timesAsked(() => ({ content: [{ type: "text", text: heavy }] }))) > 1);
});
