import { describe, expect, it } from "vitest";
import type { DeviceDescriptor, DeviceLive, HomeAssistant } from "../src/types";
import {
  accountTemperature,
  canStart,
  clampTemperature,
  customShowerData,
  defaultStage,
  pausedStage,
  setStagedTemperature,
  toggleStagedOutlet,
} from "../src/util/staging";

const device = (zones: number[]): DeviceDescriptor => ({
  id: "dev1",
  entry_id: "e",
  kind: "valve",
  name: "Shower",
  area: null,
  model: "K-28212",
  model_name: null,
  units: { temperature: "°F", volume: "gal" },
  zones: zones.map((zone) => ({
    zone,
    outlets: [1, 2, 3].map((position) => ({ position, code: 11, name: `O${position}`, variant: null })),
  })),
  capabilities: {},
  roles: { "temperature:1": "number.t1", "temperature:2": "number.t2" },
  disabled_roles: {},
  untested: [],
  untested_device: false,
});

const fahrenheit = { unit_of_measurement: "°F" };
const hass = {
  states: {
    "number.t1": { state: "100", attributes: fahrenheit },
    "number.t2": { state: "98", attributes: fahrenheit },
  },
} as unknown as HomeAssistant;

const live: DeviceLive = {
  device_id: "dev1",
  stream_connected: true,
  cloud_connected: true,
  last_update: null,
  default_shower: { zones: [{ zone: 1, outlets: [1], temperature: 106 }], refused_because: null },
  staging_bounds: [
    { zone: 1, min: 59, max: 113 },
    { zone: 2, min: 59, max: 113 },
  ],
};

describe("staging a shower", () => {
  it("starts from the valve's default shower", () => {
    const stage = defaultStage(device([1, 2]), live, hass);
    expect(stage).toEqual([
      { zone: 1, outlets: [1], temperature: 106 },
      { zone: 2, outlets: [], temperature: 98 },
    ]);
  });

  it("never borrows a temperature Home Assistant shows in another unit", () => {
    const metric = {
      states: { "number.t1": { state: "37", attributes: { unit_of_measurement: "°C" } } },
    } as unknown as HomeAssistant;
    const stage = defaultStage(device([1]), { ...live, default_shower: undefined }, metric);
    expect(stage[0].temperature).toBeNull();
  });

  it("toggles outlets per zone, kept in order", () => {
    let stage = defaultStage(device([1, 2]), live, hass);
    stage = toggleStagedOutlet(stage, 1, 3);
    stage = toggleStagedOutlet(stage, 2, 2);
    stage = toggleStagedOutlet(stage, 1, 1);
    expect(stage.map((z) => z.outlets)).toEqual([[3], [2]]);
  });

  it("clamps a staged temperature to the scald limit and never offers Cold", () => {
    expect(clampTemperature(120, { min: 59, max: 113 })).toBe(113);
    expect(clampTemperature(58, { min: 59, max: 113 })).toBe(59);
    const stage = setStagedTemperature(defaultStage(device([1]), live, hass), 1, 130, live);
    expect(stage[0].temperature).toBe(113);
  });

  it("builds one custom_shower call with the device and every staged outlet", () => {
    let stage = defaultStage(device([1, 2]), live, hass);
    stage = toggleStagedOutlet(stage, 2, 3);
    expect(customShowerData("dev1", stage, { zone1: 80, zone2: 60 })).toEqual({
      device_id: "dev1",
      zone1_temperature: 106,
      zone1_outlet_1: true,
      zone2_temperature: 98,
      zone2_outlet_3: true,
      flow: 80,
      zone2_flow: 60,
    });
  });

  it("leaves flow out when no Flow control is enabled", () => {
    const data = customShowerData("dev1", defaultStage(device([1]), live, hass), { zone1: null });
    expect(data).not.toHaveProperty("flow");
    expect(data).not.toHaveProperty("zone2_flow");
  });

  it("needs an outlet and zone 1's temperature before Start", () => {
    const empty = toggleStagedOutlet(defaultStage(device([1]), live, hass), 1, 1);
    expect(canStart(empty)).toBe(false);
    expect(canStart(defaultStage(device([1]), live, hass))).toBe(true);
    expect(canStart([{ zone: 1, outlets: [1], temperature: null }])).toBe(false);
  });
});

describe("resuming a paused shower", () => {
  const paused = (temperature: string, unit: string) =>
    ({
      states: {
        "number.t1": { state: temperature, attributes: { unit_of_measurement: unit } },
        "switch.o1": { state: "off", attributes: { assigned: false } },
        "switch.o2": { state: "off", attributes: { assigned: true } },
        "switch.o3": { state: "off", attributes: { assigned: true } },
      },
    }) as unknown as HomeAssistant;
  const valve = {
    ...device([1]),
    roles: { "temperature:1": "number.t1", "outlet:1:1": "switch.o1", "outlet:1:2": "switch.o2", "outlet:1:3": "switch.o3" },
  };

  it("takes the outlets the valve still holds, though their switches read off", () => {
    expect(pausedStage(valve, live, paused("104", "°F"))).toEqual([{ zone: 1, outlets: [2, 3], temperature: 104 }]);
  });

  it("sends the temperature in the account's unit, whatever Home Assistant shows", () => {
    expect(pausedStage(valve, live, paused("40", "°C"))[0].temperature).toBe(104);
    expect(pausedStage({ ...valve, units: { temperature: "°C", volume: "L" } }, undefined, paused("102", "°F"))[0].temperature).toBe(39);
  });

  it("converts to the whole degree, and only between units it knows", () => {
    expect(accountTemperature(38.9, "°C", "°F")).toBe(102);
    expect(accountTemperature(101.5, "°F", "°F")).toBe(101.5);
    expect(accountTemperature(310, "K", "°F")).toBeNull();
    expect(accountTemperature(null, "°C", "°F")).toBeNull();
  });
});
