import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PanelContext } from "../src/context";
import { setLanguage } from "../src/i18n";
import type { DeviceDescriptor, DeviceLive, HassEntity, HomeAssistant } from "../src/types";
import type { KkpController } from "../src/views/controller";
import type { KkpShower } from "../src/views/shower";
import "../src/views/controller";
import "../src/views/shower";

setLanguage("en");

const STATUS = "sensor.shower_status";
const SHOWER = "switch.shower_on";
const TEMPERATURE = "number.shower_temperature";
const FLOW = "number.shower_flow";
const outlet = (position: number) => `switch.shower_outlet_${position}`;

type Call = [string, string, Record<string, unknown>];

function entity(entity_id: string, state: string, attributes: Record<string, unknown> = {}): HassEntity {
  return { entity_id, state, attributes, last_changed: "", last_updated: "" };
}

async function settle(element: { updateComplete: Promise<unknown> }) {
  await element.updateComplete;
  await new Promise((resolve) => setTimeout(resolve));
  await element.updateComplete;
}

function context(calls: Call[]): PanelContext {
  const send = async (domain: string, service: string, data: Record<string, unknown>) => {
    calls.push([domain, service, data]);
  };
  return {
    api: {
      service: send,
      queue: () => ({
        enqueue: (_key: string, run: () => Promise<unknown>) => run(),
        stop: (run: () => Promise<unknown>) => run(),
      }),
    },
    admin: true,
    wide: false,
    navigate: () => {},
    toast: vi.fn(),
    confirm: async () => true,
  } as unknown as PanelContext;
}

/** One zone of three outlets, on a °F account whose Home Assistant shows °C. */
async function valve() {
  const calls: Call[] = [];
  const states: Record<string, HassEntity> = {
    [STATUS]: entity(STATUS, "Idle"),
    [SHOWER]: entity(SHOWER, "off"),
    [TEMPERATURE]: entity(TEMPERATURE, "40", { unit_of_measurement: "°C", min: 14, max: 45, step: 1 }),
    [FLOW]: entity(FLOW, "80", { unit_of_measurement: "%", min: 25, max: 100 }),
  };
  for (const position of [1, 2, 3]) states[outlet(position)] = entity(outlet(position), "off", { assigned: false });
  const view = document.createElement("kkp-shower") as KkpShower;
  view.hass = { states } as unknown as HomeAssistant;
  view.device = {
    id: "dev_valve",
    entry_id: "entry",
    kind: "valve",
    name: "Shower",
    area: null,
    model: "K-28212",
    model_name: null,
    units: { temperature: "°F", volume: "gal" },
    zones: [{ zone: 1, outlets: [1, 2, 3].map((position) => ({ position, code: 11, name: `O${position}`, variant: null })) }],
    capabilities: {},
    roles: {
      status: STATUS,
      shower: SHOWER,
      "temperature:1": TEMPERATURE,
      "flow:1": FLOW,
      "outlet:1:1": outlet(1),
      "outlet:1:2": outlet(2),
      "outlet:1:3": outlet(3),
    },
    disabled_roles: {},
    untested: [],
    untested_device: false,
  } as DeviceDescriptor;
  const live: DeviceLive = {
    device_id: "dev_valve",
    stream_connected: true,
    cloud_connected: true,
    last_update: null,
    default_shower: { zones: [{ zone: 1, outlets: [1], temperature: 102 }], refused_because: null },
    staging_bounds: [{ zone: 1, min: 59, max: 113 }],
  };
  view.live = live;
  view.ctx = context(calls);
  document.body.append(view);
  await settle(view);
  const root = view.shadowRoot!;

  /** Change some states, as Home Assistant sends a new `hass` for each. */
  const update = async (changes: Record<string, [string, Record<string, unknown>?]>) => {
    const next = { ...view.hass.states };
    for (const [id, [state, attributes]] of Object.entries(changes)) {
      next[id] = entity(id, state, { ...next[id].attributes, ...attributes });
    }
    view.hass = { states: next } as unknown as HomeAssistant;
    await settle(view);
  };
  const start = async () => {
    root.querySelector<HTMLElement>(".start-bar .pill")!.click();
    await settle(view);
    return calls.at(-1);
  };
  const resume = async () => {
    root.querySelector("kkp-running")!.dispatchEvent(new CustomEvent("kkp-resume"));
    await settle(view);
    return calls.at(-1);
  };
  return { view, root, calls, update, start, resume };
}

beforeEach(() => document.body.replaceChildren());

describe("the valve's Resume", () => {
  it("resumes the outlets the valve paused, at its temperature in the account's unit", async () => {
    const { update, resume } = await valve();
    // Started elsewhere: the panel never sent this shower.
    await update({
      [STATUS]: ["Paused"],
      [outlet(2)]: ["off", { assigned: true }],
      [outlet(3)]: ["off", { assigned: true }],
    });
    expect(await resume()).toEqual([
      "kohler_konnect",
      "custom_shower",
      { device_id: "dev_valve", zone1_temperature: 104, zone1_outlet_2: true, zone1_outlet_3: true, flow: 80 },
    ]);
  });

  it("falls back on this screen's last start only within that shower", async () => {
    const { update, start, resume, view } = await valve();
    expect((await start())?.[2]).toMatchObject({ zone1_outlet_1: true });

    // The valve doesn't say what it holds: Resume restarts what Start sent.
    await update({ [STATUS]: ["Paused"] });
    expect((await resume())?.[2]).toEqual({ device_id: "dev_valve", zone1_temperature: 102, zone1_outlet_1: true, flow: 80 });

    // That shower ended. One started elsewhere is no business of the old one.
    await update({ [STATUS]: ["Idle"] });
    view.live = { ...view.live!, default_shower: { zones: [{ zone: 1, outlets: [3], temperature: 100 }], refused_because: null } };
    await update({ [STATUS]: ["Paused"] });
    expect((await resume())?.[2]).toEqual({ device_id: "dev_valve", zone1_temperature: 100, zone1_outlet_3: true, flow: 80 });
  });
});

describe("the valve's staged flow", () => {
  it("goes out with Start, and the next stage follows the Flow control again", async () => {
    const { root, update, start } = await valve();
    const flow = () => root.querySelector<HTMLElement & { value: number }>('kkp-slider[variant="flow"]')!;
    flow().dispatchEvent(new CustomEvent("change", { detail: 40 }));
    await update({});
    expect((await start())?.[2]).toMatchObject({ flow: 40 });

    await update({ [STATUS]: ["Water Running"] });
    await update({ [STATUS]: ["Idle"] });
    expect(flow().value).toBe(80);
    expect((await start())?.[2]).toMatchObject({ flow: 80 });
  });
});

describe("the controller's Simple Start and Stop", () => {
  async function controller(status: string, shower: string) {
    const calls: Call[] = [];
    const view = document.createElement("kkp-controller") as KkpController;
    view.hass = {
      states: { [STATUS]: entity(STATUS, status), [SHOWER]: entity(SHOWER, shower) },
    } as unknown as HomeAssistant;
    view.device = {
      id: "dev_hub",
      entry_id: "entry",
      kind: "controller",
      name: "Anthem Plus",
      area: null,
      model: null,
      model_name: null,
      units: { temperature: "°F", volume: "gal" },
      zones: [],
      capabilities: {},
      roles: { status: STATUS, shower: SHOWER },
      disabled_roles: {},
      untested: [],
      untested_device: false,
    } as DeviceDescriptor;
    view.ctx = context(calls);
    document.body.append(view);
    await settle(view);
    return { view, calls, root: view.shadowRoot! };
  }

  it("stops, however often Stop is pressed, though the Shower switch already reads off", async () => {
    const { view, calls, root } = await controller("Water Running", "off");
    for (let press = 0; press < 2; press++) {
      root.querySelector("kkp-running")!.dispatchEvent(new CustomEvent("kkp-stop"));
      await settle(view);
    }
    expect(calls).toEqual([
      ["switch", "turn_off", { entity_id: SHOWER }],
      ["switch", "turn_off", { entity_id: SHOWER }],
    ]);
  });

  it("starts, however often Simple Start is pressed, though the Shower switch already reads on", async () => {
    const { view, calls, root } = await controller("Idle", "on");
    for (let press = 0; press < 2; press++) {
      root.querySelector<HTMLElement>(".simple-start")!.click();
      await settle(view);
    }
    expect(calls).toEqual([
      ["switch", "turn_on", { entity_id: SHOWER }],
      ["switch", "turn_on", { entity_id: SHOWER }],
    ]);
  });
});
