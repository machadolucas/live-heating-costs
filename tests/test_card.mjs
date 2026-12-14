import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL(
  "../custom_components/live_heating_costs/frontend/live-heating-costs-card.js",
  import.meta.url,
), "utf8");
const now = Date.parse("2026-10-25T00:00:00Z");
const minute = 60_000;
const elements = new Map();

class FixedDate extends Date {
  constructor(...args) {
    super(...(args.length ? args : [now]));
  }

  static now() {
    return now;
  }
}

runInNewContext(source, {
  HTMLElement: class {},
  customElements: { get: (name) => elements.get(name), define: (name, cls) => elements.set(name, cls) },
  window: {},
  Date: FixedDate,
});

const Card = elements.get("live-heating-costs-card");

function makeCard() {
  const card = new Card();
  card.setConfig({});
  card._width = 210;
  return card;
}

function slot(from, to, { estimated = false, ...rest } = {}) {
  return {
    start: new Date(now + from * minute).toISOString(),
    end: new Date(now + to * minute).toISOString(),
    estimated,
    costs: { pump: 5 },
    cheapest: "pump",
    ...rest,
  };
}

function forecast(slots, names = { pump: "Heat pump" }) {
  return { attributes: { integration: "live_heating_costs", slots, names } };
}

test("draws isolated and final intervals, with a path break across a price gap", () => {
  const card = makeCard();
  const markup = card._forecastHtml(null, forecast([
    slot(0, 15),
    slot(30, 45),
    slot(45, 60, { estimated: true }),
  ]));

  assert.match(markup, /<path d="M30,18H75M120,18H165"[^>]+><\/path>/);
  assert.match(markup, /<path d="M165,18H210"[^>]+stroke-dasharray="3,2"/);
});

test("labels the plot when every visible price is estimated", () => {
  const markup = makeCard()._forecastHtml(null, forecast([slot(0, 15, { estimated: true })]));
  assert.match(markup, /class="approx-label">≈ estimate<\/text>/);
});

test("hover and pin update only the readout, and an interior gap has no price", () => {
  const card = makeCard();
  card._forecastHtml(null, forecast([slot(0, 15), slot(30, 45)]));
  const readout = { textContent: "" };
  card._content = { querySelector: () => readout };
  card._render = () => assert.fail("pointer activity redrew the card");
  const strip = { getBoundingClientRect: () => ({ left: 0, width: 210 }) };
  const event = (clientX) => ({
    clientX,
    target: { closest: (selector) => selector === "svg.strip" ? strip : null },
  });

  card._onPointerMove(event(60));
  assert.match(readout.textContent, /Heat pump: 5\.0 c/);
  card._onPointerMove(event(120));
  assert.equal(readout.textContent, "");
  card._onClick(event(120));
  assert.equal(card._pinned, false);

  card._onClick(event(60));
  assert.equal(card._pinned, true);
  const pinned = readout.textContent;
  card._onPointerMove(event(180));
  assert.equal(readout.textContent, pinned);
  card._onClick(event(60));
  assert.equal(card._pinned, false);
  card._onPointerMove(event(10));
  assert.equal(readout.textContent, "");
});

test("a refreshed pinned slot distinguishes unknown costs from known unavailable sources", () => {
  const card = makeCard();
  card._forecastHtml(null, forecast([slot(0, 15)]));
  card._tapped = card._chartState.shown[0];
  card._pinned = true;

  const fresh = slot(0, 15, {
    costs: { backup: 12, tooCold: null },
    cheapest: "backup",
    partial: true,
  });
  const markup = card._forecastHtml(null, forecast([fresh], {
    backup: "Electric <backup>",
    tooCold: "Heat pump B",
  }));

  assert.match(markup, /fill="var\(--divider-color, #888\)"/);
  assert.match(markup, /Electric &lt;backup&gt;: 12\.0 c/);
  assert.match(markup, /Heat pump B: unavailable/);
  assert.match(markup, /costs unknown \(no temperature forecast\)/);
  assert.equal(card._pinned, true);

  card._forecastHtml(null, forecast([]));
  assert.equal(card._tapped, null);
  assert.equal(card._pinned, false);
});

test("pairs renamed hub sensors in either direction and accepts legacy state attributes", () => {
  const card = makeCard();
  const state = (forecastId) => ({ attributes: {
    integration: "live_heating_costs", ranking: [], forecast_entity_id: forecastId,
  } });
  card._hass = { states: {
    "sensor.a_cheapest_source": state("sensor.a_cost_forecast"),
    "sensor.a_cost_forecast": forecast([]),
    "sensor.b_cheapest_source": state("sensor.renamed"),
    "sensor.renamed": forecast([]),
  } };

  card._config = { entity: "sensor.b_cheapest_source" };
  assert.equal(card._forecastEntityId(card._mainEntityId()), "sensor.renamed");
  card._config = { forecast_entity: "sensor.renamed" };
  assert.equal(card._mainEntityId(), "sensor.b_cheapest_source");

  delete card._hass.states["sensor.a_cheapest_source"].attributes.forecast_entity_id;
  card._config = { entity: "sensor.a_cheapest_source" };
  assert.equal(card._forecastEntityId(card._mainEntityId()), "sensor.a_cost_forecast");

  card._hass.states["sensor.b_cheapest_source"] = { state: "unavailable", attributes: {} };
  card._config = { entity: "sensor.b_cheapest_source" };
  assert.equal(card._forecastEntityId(card._mainEntityId()), null);
});

test("shows current heat delivery independently of activity and never highlights zero capacity", () => {
  const card = makeCard();
  const html = card._nowHtml({ attributes: { ranking: [
    { name: "Wood", capacity_kw: 0, active: true, heating: null },
    { name: "Heat pump", entity_id: "sensor.pump", capacity_kw: 3, active: true, heating: true },
  ] } });

  assert.equal((html.match(/Delivering heat now/g) || []).length, 1);
  assert.equal((html.match(/class="row cheapest"/g) || []).length, 1);
  assert.match(html, /class="row cheapest" role="button" tabindex="0" data-more-info="sensor.pump"/);
});

test("keeps hour labels aligned to local clock hours after a DST transition", () => {
  const zone = process.env.TZ;
  process.env.TZ = "Europe/Helsinki";
  try {
    const ticks = makeCard()._hourLabels(new Date(now - 60 * minute), new Date(now + 12 * 60 * minute), 3);
    assert.ok(ticks.length > 2);
    assert.ok(ticks.every((tick) => tick.getMinutes() === 0 && tick.getHours() % 3 === 0));
  } finally {
    if (zone === undefined) delete process.env.TZ;
    else process.env.TZ = zone;
  }
});

test("unrelated Home Assistant state updates keep the editor's schema and inputs", () => {
  const Editor = elements.get("live-heating-costs-card-editor");
  const editor = new Editor();
  editor.setConfig({ title: "Configured title" });
  const schema = [];
  const data = { title: "Unsaved edit" };
  editor._form = { schema, data };
  const hass = { states: { "sensor.unrelated": { state: "on" } } };

  editor.hass = hass;

  assert.equal(editor._form.hass, hass);
  assert.equal(editor._form.schema, schema);
  assert.equal(editor._form.data, data);
});
