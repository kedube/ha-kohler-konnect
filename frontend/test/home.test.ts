import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PanelContext } from "../src/context";
import { setLanguage } from "../src/i18n";
import type { AccountOptions, DeviceDescriptor, DevicesMessage, HassEntity, HomeAssistant } from "../src/types";
import type { KkpAccount } from "../src/views/account";
import type { KkpHomeUsage } from "../src/views/home-usage";
import "../src/views/account";
import "../src/views/home-usage";

setLanguage("en");

function entity(entity_id: string, state: string, attributes: Record<string, unknown> = {}): HassEntity {
  return { entity_id, state, attributes, last_changed: "", last_updated: "" };
}

async function settle(element: { updateComplete: Promise<unknown> }) {
  await element.updateComplete;
  await new Promise((resolve) => setTimeout(resolve));
  await element.updateComplete;
}

beforeEach(() => document.body.replaceChildren());

describe("the household usage cards", () => {
  const MONTH = "sensor.shower_water_month";
  const TODAY = "sensor.shower_water_today";

  async function card(today: Record<string, unknown>) {
    const view = document.createElement("kkp-home-usage") as KkpHomeUsage;
    view.hass = {
      // A US account in a metric Home Assistant, which shows its water in litres.
      states: { [MONTH]: entity(MONTH, "475.3", { unit_of_measurement: "L" }), [TODAY]: entity(TODAY, "12.5", today) },
    } as unknown as HomeAssistant;
    view.data = {
      entries: [],
      devices: [
        {
          id: "dev_valve",
          kind: "valve",
          name: "Shower",
          units: { temperature: "°F", volume: "gal" },
          roles: { water_month: MONTH, water_today: TODAY },
        } as unknown as DeviceDescriptor,
      ],
    } as DevicesMessage;
    view.ctx = { navigate: () => {} } as unknown as PanelContext;
    document.body.append(view);
    await view.updateComplete;
    return [...view.shadowRoot!.querySelectorAll(".figure strong")].map((figure) => figure.textContent?.trim());
  }

  it("read in the unit Home Assistant shows each sensor in", async () => {
    expect(await card({ unit_of_measurement: "L" })).toEqual(["475 L", "12.5 L"]);
  });

  it("read in the account's unit when a sensor doesn't say", async () => {
    expect(await card({})).toEqual(["475 L", "12.5 gal"]);
  });
});

describe("saving the account's options", () => {
  const FIELDS: AccountOptions["fields"] = [
    { key: "max_run_minutes", kind: "minutes", min: 0, max: 60, reloads: false },
    { key: "sidebar_panel", kind: "toggle", reloads: false },
  ];

  async function account() {
    const saves: Record<string, unknown>[] = [];
    let finish: (values: Record<string, unknown>) => void = () => {};
    const view = document.createElement("kkp-account") as KkpAccount;
    view.data = {
      entries: [{ entry_id: "entry", title: "owner@example.com", sidebar_panel: true, stream_connected: true }],
      devices: [],
    };
    view.ctx = {
      api: {
        getOptions: async () => ({
          entry_id: "entry",
          title: "owner@example.com",
          values: { max_run_minutes: 10, sidebar_panel: true },
          fields: FIELDS,
        }),
        updateOptions: vi.fn((_entry: string, changes: Record<string, unknown>) => {
          saves.push(changes);
          return new Promise((resolve) => (finish = (values) => resolve({ reloads: false, values })));
        }),
      },
      admin: true,
      wide: false,
      navigate: () => {},
      toast: vi.fn(),
      confirm: async () => true,
    } as unknown as PanelContext;
    document.body.append(view);
    await settle(view);
    const root = view.shadowRoot!;
    const click = async (selector: string) => {
      root.querySelector<HTMLElement>(selector)!.click();
      await settle(view);
    };
    return {
      saves,
      finish: async (values: Record<string, unknown>) => {
        finish(values);
        await settle(view);
      },
      more: () => click(".stepper .round:last-child"),
      save: () => click(".save .pill"),
      hidePanel: async () => {
        root.querySelector("kkp-toggle")!.dispatchEvent(new CustomEvent("change", { detail: false }));
        await settle(view);
      },
      minutes: () => root.querySelector(".stepper strong")?.textContent?.trim(),
      saveShown: () => !!root.querySelector(".save .pill"),
    };
  }

  it("keeps what was changed while a save was on its way, for the next Save", async () => {
    const view = await account();
    await view.more();
    await view.save();
    expect(view.saves).toEqual([{ max_run_minutes: 11 }]);

    await view.more();
    await view.hidePanel();
    await view.finish({ max_run_minutes: 11, sidebar_panel: true });
    expect(view.minutes()).toBe("12 min");
    expect(view.saveShown()).toBe(true);

    await view.save();
    expect(view.saves.at(-1)).toEqual({ max_run_minutes: 12, sidebar_panel: false });
    await view.finish({ max_run_minutes: 12, sidebar_panel: false });
    expect(view.saveShown()).toBe(false);
  });
});
