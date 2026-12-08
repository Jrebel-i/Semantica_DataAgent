/// <reference types="node" />
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync(new URL("./workbench.css", import.meta.url), "utf8");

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

test("the explicit dark theme redefines the tokens used by the new zones", () => {
  const dark = blockBody(':root[data-theme="dark"]');
  expect(dark).toContain("--panel: #202733;");
  expect(dark).toContain("--sub: #262f3c;");
  expect(dark).toContain("--line: #394557;");
  expect(dark).toContain("--green: #88d8b1;");
  expect(dark).toContain("--amber: #f1c980;");
  expect(dark).toContain("--accent: #a9bcff;");
});

test("new zone surfaces inherit theme tokens instead of fixed light colors", () => {
  expect(ruleBody(".effective-banner")).toContain("background: var(--panel);");
  expect(ruleBody(".zone-workspace")).toContain("background: var(--panel);");
  expect(ruleBody(".zone-inspector")).toContain("background: var(--sub);");
  expect(ruleBody(".zone-toolbar")).toContain("background: var(--panel);");
});

test("the layer spine keeps the active marker visible in dark mode", () => {
  expect(
    css.includes(
      ':root[data-theme="dark"] .rail-item--layer[aria-current="page"]::before',
    ),
  ).toBe(true);
  expect(
    css.includes(
      ':root[data-theme="dark"] .rail-item--merged[aria-current="page"]::before',
    ),
  ).toBe(true);
});
