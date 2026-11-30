import { expect, test } from "vitest";
import { formatQueryHistoryFrequency } from "./discoveryEvidence";
import { getMessages } from "./i18n";

const messages = getMessages("zh");

test("formats sample matches and size in the selected language", () => {
  const evidence = { query_history_sample: { matches: 18, size: 120 } };
  expect(formatQueryHistoryFrequency(evidence, messages)).toBe(
    "抽样 18/120 条",
  );
  expect(formatQueryHistoryFrequency(evidence, getMessages("en"))).toBe(
    "Sample: 18/120 queries",
  );
});

test.each([
  ["zero matches", { matches: 0, size: 120 }, "抽样 0/120 条"],
  ["all rows match", { matches: 120, size: 120 }, "抽样 120/120 条"],
])("formats a valid sample with %s", (_, sample, expected) => {
  expect(
    formatQueryHistoryFrequency({ query_history_sample: sample }, messages),
  ).toBe(expected);
});

test("prefers a valid sample over a legacy count", () => {
  expect(
    formatQueryHistoryFrequency(
      {
        query_history_sample: { matches: 18, size: 120 },
        query_history_frequency: 42,
      },
      messages,
    ),
  ).toBe("抽样 18/120 条");
});

test("falls back to a legacy count when the sample key is absent", () => {
  expect(
    formatQueryHistoryFrequency({ query_history_frequency: 18 }, messages),
  ).toBe("历史查询频次: 18");
  expect(
    formatQueryHistoryFrequency({ query_history_frequency: 0 }, messages),
  ).toBe("历史查询频次: 0");
});

test("returns null when both keys are absent", () => {
  expect(formatQueryHistoryFrequency({}, messages)).toBeNull();
});

test.each([
  ["null", null],
  ["a number", 18],
  ["a string", "18/120"],
  ["an array", [18, 120]],
  ["missing matches", { size: 120 }],
  ["missing size", { matches: 18 }],
  ["string matches", { matches: "18", size: 120 }],
  ["string size", { matches: 18, size: "120" }],
  ["NaN matches", { matches: NaN, size: 120 }],
  ["NaN size", { matches: 18, size: NaN }],
  ["infinite matches", { matches: Infinity, size: 120 }],
  ["infinite size", { matches: 18, size: Infinity }],
  ["negative matches", { matches: -1, size: 120 }],
  ["negative size", { matches: 0, size: -1 }],
  ["matches above size", { matches: 121, size: 120 }],
  ["zero size", { matches: 0, size: 0 }],
])("returns null for a sample with %s", (_, sample) => {
  expect(
    formatQueryHistoryFrequency({ query_history_sample: sample }, messages),
  ).toBeNull();
});

test("returns null when a damaged sample is present alongside a legacy count", () => {
  expect(
    formatQueryHistoryFrequency(
      { query_history_sample: null, query_history_frequency: 42 },
      messages,
    ),
  ).toBeNull();
});

test.each([null, "18", NaN, Infinity, -1])(
  "returns null for the damaged legacy count %s",
  (count) => {
    expect(
      formatQueryHistoryFrequency({ query_history_frequency: count }, messages),
    ).toBeNull();
  },
);
