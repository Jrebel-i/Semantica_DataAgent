/// <reference types="node" />
import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

const css = readFileSync(new URL("../workbench.css", import.meta.url), "utf8");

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

describe("document reader content styles", () => {
  test("the reading container is not capped or forced into a mono font", () => {
    const body = ruleBody(".doc-content");
    expect(body).not.toContain("max-height");
    expect(body).not.toContain("320px");
    expect(body).not.toContain("font-family: var(--font-mono)");
    expect(body).not.toMatch(/(^|\s)font:\s*[^;]*var\(--font-mono\)/);
  });

  test("long-form reading uses the sans body at 1.7 with a centered 72ch measure", () => {
    const reader = ruleBody(".doc-content--reader");
    expect(reader).toContain("font-family: var(--font-sans);");
    expect(reader).toContain("line-height: 1.7;");
    expect(reader).toContain("max-width: 72ch;");
    expect(reader).toContain("margin-inline: auto;");
    expect(reader).toContain("overflow: visible;");
  });

  test("code blocks keep the mono font inside the reader", () => {
    expect(ruleBody(".doc-content pre")).toContain("var(--font-mono)");
  });
});
