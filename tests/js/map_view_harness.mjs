// Runs the page `zim_map` opens, with just enough of a browser around it.
//
// `openMap()` returns the page as a chat sees it: what it sends, and ways to
// answer it, to move the pointer over it, and to look at what it drew.

import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const html = readFileSync(process.env.MAP_VIEW_PAGE, "utf8");
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];
const tiles = JSON.parse(readFileSync(process.env.MAP_VIEW_TILES, "utf8"));

// What the page finds around it. Its script becomes a function of these, so that
// every test gets a page of its own.
const AROUND = [
  "window", "self", "parent", "document", "addEventListener", "requestAnimationFrame", "setTimeout",
  "clearTimeout", "performance", "matchMedia", "navigator", "ResizeObserver", "Path2D", "devicePixelRatio",
];
const folder = mkdtempSync(join(tmpdir(), "map-view-"));
const file = join(folder, "page.mjs");
writeFileSync(file, `export default function (${AROUND.join(", ")}) {${script}\n}\n`);
const { default: run } = await import(pathToFileURL(file));
rmSync(folder, { recursive: true });

const DOTS = 2;

class FakePath {
  constructor() {
    this.points = [];
  }
  moveTo(x, y) {
    this.points.push([x, y]);
  }
  lineTo(x, y) {
    this.points.push([x, y]);
  }
  closePath() {}
}

// Keeps track of where on the page things land, as a canvas does.
function fakeContext(drawn) {
  const state = { font: "", fillStyle: "", strokeStyle: "", lineWidth: 1 };
  let matrix = [1, 0, 0, 1, 0, 0];
  const saved = [];
  const times = ([a, b, c, d, e, f], [g, h, i, j, k, l]) => [
    a * g + c * h, b * g + d * h, a * i + c * j, b * i + d * j, a * k + c * l + e, b * k + d * l + f];
  const moves = {
    save: () => saved.push(matrix),
    restore: () => (matrix = saved.pop()),
    setTransform: (...all) => (matrix = all.map((n) => n / DOTS)),
    translate: (x, y) => (matrix = times(matrix, [1, 0, 0, 1, x, y])),
    scale: (x, y) => (matrix = times(matrix, [x, 0, 0, y, 0, 0])),
    rotate: (by) => (matrix = times(matrix, [Math.cos(by), Math.sin(by), -Math.sin(by), Math.cos(by), 0, 0])),
  };
  const onPage = ([x, y]) => [matrix[0] * x + matrix[2] * y + matrix[4], matrix[1] * x + matrix[3] * y + matrix[5]];
  return new Proxy(state, {
    get(target, name) {
      if (name in target) return target[name];
      if (name === "measureText") return (text) => ({ width: text.length * 6 });
      return (...args) => {
        moves[name]?.(...args);
        const points = (args[0]?.points ?? (name.endsWith("Text") ? [args.slice(1)] : [])).map(onPage);
        const slant = Math.atan2(matrix[1], matrix[0]);
        const wide = target.lineWidth * Math.hypot(matrix[0], matrix[1]);
        drawn.push({ call: name, args, points, slant, wide, fill: target.fillStyle, stroke: target.strokeStyle });
      };
    },
    set(target, name, value) {
      target[name] = value;
      return true;
    },
  });
}

function fakeElement(id, drawn, size) {
  const heard = {};
  return {
    id,
    hidden: html.includes(`id="${id}" hidden`) || new RegExp(`id="${id}"[^>]*hidden`).test(html),
    style: {},
    dataset: {},
    textContent: html.match(new RegExp(`id="${id}"[^>]*>([^<]*)`))?.[1] ?? "",
    title: "",
    attributes: {},
    get clientWidth() {
      return size.width;
    },
    get clientHeight() {
      return size.height;
    },
    // A line of text, or two when there is less room for it.
    get offsetHeight() {
      return size.width < 400 ? 100 : 60;
    },
    getContext: () => fakeContext(drawn),
    setAttribute(name, value) {
      this.attributes[name] = value;
    },
    setPointerCapture() {},
    addEventListener(type, listener) {
      heard[type] = listener;
    },
    hear(type, event) {
      const full = { preventDefault: () => (full.prevented = true), prevented: false, ...event };
      heard[type]?.(full);
      return full;
    },
  };
}

export const { rich, crowd, heavy } = tiles;

export const settle = async () => {
  for (let n = 0; n < 30; n++) await new Promise((done) => setImmediate(done));
};

export async function openMap({ context = {}, width = 760, serve, chat } = {}) {
  const size = { width, height: 420 };
  const drawn = [];
  const sent = [];
  const elements = {};
  const listeners = {};
  const resized = [];
  let frames = [];
  let timers = [];
  let now = 0;
  const parent = {
    postMessage(message, origin) {
      sent.push(JSON.parse(JSON.stringify(message)));
      setImmediate(() => answer(message));
    },
  };
  const page = {
    sent,
    size,
    say: (data, source = parent) => listeners.message.forEach((hear) => hear({ source, data })),
    element: (id) => (elements[id] ??= fakeElement(id, drawn, size)),
    asked: (method) => sent.filter((message) => message.method === method),
    tilesAsked: () =>
      page
        .asked("tools/call")
        .map(({ params: { arguments: a } }) => `${a.z}/${a.x}/${a.y}`),
    async rest() {
      for (let n = 0; n < 40; n++) {
        await settle();
        const due = frames;
        frames = [];
        if (due.length) drawn.length = 0;
        due.forEach((paint) => paint(now));
        if (!due.length && !frames.length) break;
      }
    },
    async wait(ms) {
      now += ms;
      const due = timers.filter((timer) => timer.at <= now);
      timers = timers.filter((timer) => timer.at > now);
      due.forEach((timer) => timer.run());
      await page.rest();
    },
    async show(places, line = []) {
      const structuredContent = { archive: "/zim/town.zim", places, line };
      page.say({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-result",
        params: { content: [{ type: "text", text: "An answer." }], structuredContent },
      });
      await page.rest();
    },
    async resize(change) {
      Object.assign(size, change);
      resized.forEach((hear) => hear());
      await page.rest();
    },
    // Lines of a tile, and areas, by their color, as points on the page.
    lines: (color) => drawn.filter((d) => d.call === "stroke" && d.points.length && d.stroke === color),
    areas: (color) => drawn.filter((d) => d.call === "fill" && d.points.length && d.fill === color),
    written: (text) => drawn.filter((d) => d.call === "fillText" && d.args[0] === text),
    texts: () => drawn.filter((d) => d.call === "fillText").map((d) => d.args[0]),
    calls: (name) => drawn.filter((d) => d.call === name),
    // Where the pins point, as they are drawn: each starts with an arc of this
    // radius. The one that was asked about is red.
    drawnPins: () =>
      drawn.flatMap(({ call, args }, n) => {
        if (call !== "arc" || args[2] !== 8) return [];
        const { fill } = drawn.slice(n).find((d) => d.call === "fill");
        return [{ at: [args[0], args[1] + 14], isMain: fill === "#d63b3b" }];
      }),
    // The same with that one first.
    pins: () => [...page.drawnPins()].sort((a, b) => b.isMain - a.isMain).map(({ at }) => at),
  };
  const fromMap = ({ z, x, y }) => ({
    content: [{ type: "text", text: tiles[`${z}/${x}/${y}`] ?? "" }],
  });
  function answer(message) {
    if (message.id === undefined || message.method === undefined) return;
    const { id, method, params } = message;
    const reply = chat?.(method, params);
    let result = reply;
    if (reply === undefined && method === "ui/initialize") {
      result = { protocolVersion: "2026-01-26", hostInfo: {}, hostCapabilities: {}, hostContext: context };
    } else if (reply === undefined && method === "tools/call") {
      result = (serve ?? fromMap)(params.arguments, fromMap);
    }
    if (result === null) return;
    if (result?.error) return page.say({ jsonrpc: "2.0", id, error: result.error });
    page.say({ jsonrpc: "2.0", id, result });
  }
  const world = {
    parent,
    document: { getElementById: page.element, documentElement: page.element("html") },
    addEventListener: (type, hear) => (listeners[type] ??= []).push(hear),
    requestAnimationFrame: (paint) => frames.push(paint),
    setTimeout: (run, ms) => timers.push({ run, at: now + ms }),
    clearTimeout: () => {},
    performance: { now: () => now },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    navigator: { platform: "MacIntel" },
    ResizeObserver: class {
      constructor(hear) {
        resized.push(hear);
      }
      observe() {}
    },
    Path2D: FakePath,
    devicePixelRatio: DOTS,
  };
  world.window = world.self = world;
  run(...AROUND.map((name) => world[name]));
  await page.rest();
  return page;
}
