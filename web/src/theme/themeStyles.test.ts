/// <reference types="node" />
import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";
import { palette } from "./tokens";

const css = readFileSync(new URL("./theme.css", import.meta.url), "utf8");

function ruleBody(selector: string): string {
  const rulePattern = /([^{}]+)\{([^{}]*)\}/g;
  let match = rulePattern.exec(css);
  while (match) {
    const selectors = match[1].split(",").map((part) => part.trim());
    if (selectors.includes(selector)) return match[2];
    match = rulePattern.exec(css);
  }
  return "";
}

function blockBody(header: string): string {
  const start = css.indexOf(header);
  if (start === -1) return "";
  const open = css.indexOf("{", start + header.length);
  if (open === -1) return "";
  let depth = 0;
  for (let index = open; index < css.length; index += 1) {
    if (css[index] === "{") depth += 1;
    if (css[index] === "}") {
      depth -= 1;
      if (depth === 0) return css.slice(open + 1, index);
    }
  }
  return "";
}

const focusCases = [
  ".sda-layer-spine__button:focus-visible",
  ".sda-provenance__trigger:focus-visible",
];

describe("focus ring", () => {
  test.each(focusCases)(
    "%s declares its own visible outline inside the focus rule",
    (selector) => {
      const body = ruleBody(selector);
      expect(body).not.toBe("");
      expect(body).toContain("outline: 2px solid var(--sda-color-primary);");
      expect(body).toContain("outline-offset: -2px;");
    },
  );
});

test("stamps are square-cornered outlines rather than filled pills", () => {
  const face = ruleBody(".sda-stamp__face");
  expect(face).not.toBe("");
  expect(face).toContain("border: 1px solid currentColor;");
  expect(face).toContain("border-radius: 2px;");
  expect(face).toContain("background: transparent;");
  expect(face).not.toContain("999");
});

describe("reduced motion", () => {
  const reducedMotion = blockBody("@media (prefers-reduced-motion: reduce)");

  test("the media query block exists", () => {
    expect(reducedMotion).not.toBe("");
  });

  test("the stamp participates in the reduced-motion block", () => {
    const stampRule =
      /\.sda-stamp \*\s*\{([^}]*)\}/.exec(reducedMotion)?.[1] ?? "";
    expect(stampRule).not.toBe("");
    expect(stampRule).toContain("animation-duration: 0.01ms !important;");
    expect(stampRule).toContain("transition-duration: 0.01ms !important;");
  });

  test("animation and transitions are neutralised inside the media query", () => {
    expect(reducedMotion).toContain("animation-duration: 0.01ms !important;");
    expect(reducedMotion).toContain("transition-duration: 0.01ms !important;");
  });
});

const statusColorCases = [
  ["verified", "--sda-color-verified", palette.verified],
  ["inferred", "--sda-color-inferred", palette.inferred],
  ["stale", "--sda-color-stale", palette.stale],
  ["conflicted", "--sda-color-conflicted", palette.conflicted],
] as const;

describe("status colours", () => {
  test.each(statusColorCases)(
    "%s maps %s to the token palette value",
    (status, variable, color) => {
      const root = ruleBody(":root").toLowerCase();
      expect(root).toContain(`${variable}: ${color.toLowerCase()};`);

      const stampRule = ruleBody(`.sda-stamp[data-status="${status}"]`);
      expect(stampRule).toContain(`--sda-stamp-color: var(${variable});`);

      const provenanceRule = ruleBody(
        `.sda-provenance[data-status="${status}"]`,
      );
      expect(provenanceRule).toContain(
        `--sda-provenance-color: var(${variable});`,
      );
    },
  );
});
