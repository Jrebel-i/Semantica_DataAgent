import { expect, test } from "vitest";
import { modelSectionForPath } from "./routes";

test("/model 默认进入概念映射图", () => {
  expect(modelSectionForPath("/model")).toBe("graph");
});
