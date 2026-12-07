// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import {
  LAYER_SPINE_ITEMS,
  LayerSpine,
  type OntologyLayerId,
} from "./LayerSpine";

afterEach(cleanup);

const layerCases: Array<{
  name: string;
  activeLayer: OntologyLayerId;
  disabledLayers: readonly OntologyLayerId[];
}> = [
  { name: "L0a active", activeLayer: "L0a", disabledLayers: [] },
  { name: "L0b active", activeLayer: "L0b", disabledLayers: [] },
  { name: "L1 active", activeLayer: "L1", disabledLayers: [] },
  {
    name: "L2 active with disabled L0b",
    activeLayer: "L2",
    disabledLayers: ["L0b"],
  },
];

describe("LayerSpine", () => {
  test.each(layerCases)(
    "$name keeps every layer in place and marks state",
    ({ activeLayer, disabledLayers }) => {
      render(
        <LayerSpine
          activeLayer={activeLayer}
          disabledLayers={disabledLayers}
        />,
      );

      for (const item of LAYER_SPINE_ITEMS) {
        const button = screen.getByRole("button", {
          name: new RegExp(item.id),
        }) as HTMLButtonElement;
        const disabled = disabledLayers.includes(item.id);
        const expectedState = disabled
          ? "disabled"
          : item.id === activeLayer
            ? "active"
            : "inactive";

        expect(button.disabled).toBe(disabled);
        expect(button.getAttribute("aria-current")).toBe(
          item.id === activeLayer ? "page" : null,
        );
        expect(button.getAttribute("data-state")).toBe(expectedState);
        expect(button.getAttribute("title")).toBe(`${item.id} ${item.title}`);
        expect(button.textContent).toBe(`${item.id}${item.title}`);
      }
    },
  );

  test("only enabled layers fire the switch callback", () => {
    const onLayerChange = vi.fn();
    render(
      <LayerSpine
        activeLayer="L1"
        disabledLayers={["L2"]}
        onLayerChange={onLayerChange}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /L0b/ }));
    expect(onLayerChange).toHaveBeenCalledWith("L0b");
    expect(onLayerChange).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /L2/ }));
    expect(onLayerChange).toHaveBeenCalledTimes(1);
  });

  test("layer buttons are keyboard focusable", () => {
    render(<LayerSpine activeLayer="L0a" />);
    const button = screen.getByRole("button", { name: /L1/ });
    button.focus();
    expect(document.activeElement).toBe(button);
  });
});
