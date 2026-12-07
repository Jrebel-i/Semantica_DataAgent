// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { LayerSpine, type OntologyLayerId } from "./LayerSpine";

afterEach(cleanup);

const expectedLayers = [
  { id: "L0a", title: "物理事实" },
  { id: "L0b", title: "算法推断" },
  { id: "L1", title: "人类权威" },
  { id: "L2", title: "LLM 推导" },
] as const;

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
    "$name renders the four layers in literal order",
    ({ activeLayer, disabledLayers }) => {
      const { container } = render(
        <LayerSpine
          activeLayer={activeLayer}
          disabledLayers={disabledLayers}
        />,
      );

      const buttons = Array.from(
        container.querySelectorAll(".sda-layer-spine__button"),
      );
      expect(buttons).toHaveLength(4);
      expect(
        buttons.map(
          (button) => button.querySelector(".sda-layer-spine__id")?.textContent,
        ),
      ).toEqual(["L0a", "L0b", "L1", "L2"]);
      expect(
        buttons.map(
          (button) =>
            button.querySelector(".sda-layer-spine__title")?.textContent,
        ),
      ).toEqual(["物理事实", "算法推断", "人类权威", "LLM 推导"]);

      for (const layer of expectedLayers) {
        const button = screen.getByRole("button", {
          name: new RegExp(layer.id),
        }) as HTMLButtonElement;
        const disabled = disabledLayers.includes(layer.id);
        const expectedState = disabled
          ? "disabled"
          : layer.id === activeLayer
            ? "active"
            : "inactive";

        expect(button.disabled).toBe(disabled);
        expect(button.getAttribute("aria-current")).toBe(
          layer.id === activeLayer ? "page" : null,
        );
        expect(button.getAttribute("data-state")).toBe(expectedState);
        expect(button.getAttribute("title")).toBe(`${layer.id} ${layer.title}`);
        expect(button.textContent).toBe(`${layer.id}${layer.title}`);
      }
    },
  );

  test("disabled buttons are truly inert while enabled layers fire once", () => {
    const onLayerChange = vi.fn();
    render(
      <LayerSpine
        activeLayer="L0a"
        disabledLayers={["L0b", "L2"]}
        onLayerChange={onLayerChange}
      />,
    );

    const disabledL0b = screen.getByRole("button", {
      name: /L0b/,
    }) as HTMLButtonElement;
    const disabledL2 = screen.getByRole("button", {
      name: /L2/,
    }) as HTMLButtonElement;
    expect(disabledL0b.disabled).toBe(true);
    expect(disabledL2.disabled).toBe(true);

    fireEvent.click(disabledL0b);
    fireEvent.click(disabledL2);
    expect(onLayerChange).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /L1/ }));
    expect(onLayerChange).toHaveBeenCalledWith("L1");
    expect(onLayerChange).toHaveBeenCalledTimes(1);
  });

  test("layer buttons are keyboard focusable", () => {
    render(<LayerSpine activeLayer="L0a" />);
    const button = screen.getByRole("button", { name: /L1/ });
    button.focus();
    expect(document.activeElement).toBe(button);
  });
});
