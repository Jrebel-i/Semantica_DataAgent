/// <reference types="node" />
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync(new URL("./theme.css", import.meta.url), "utf8");

function declarations(selector: string) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return (
    new RegExp(`(?:^|\\n)${escaped}\\s*\\{([^}]*)\\}`).exec(css)?.[1] ?? ""
  );
}

const focusCases = [
  ".sda-layer-spine__button:focus-visible",
  ".sda-provenance__trigger:focus-visible",
];

test.each(focusCases)("%s uses a visible keyboard ring", (selector) => {
  expect(css).toContain(selector);
  expect(css).toContain("outline: 2px solid var(--sda-color-primary);");
  expect(css).toContain("outline-offset: -2px;");
});

test("stamps are square-cornered outlines rather than filled pills", () => {
  const face = declarations(".sda-stamp__face");
  expect(face).toContain("border: 1px solid currentColor;");
  expect(face).toContain("border-radius: 2px;");
  expect(face).toContain("background: transparent;");
  expect(face).not.toContain("999");
});

test("reduced motion disables component animation and transitions", () => {
  expect(css).toContain("@media (prefers-reduced-motion: reduce)");
  expect(css).toContain("animation-duration: 0.01ms !important;");
  expect(css).toContain("transition-duration: 0.01ms !important;");
});
