import { expect, test } from "vitest";
import { getMessages } from "./i18n";

test("中英文消息键完全一致，且含概念检索与相关文档文案", () => {
  const zh = getMessages("zh");
  const en = getMessages("en");
  expect(Object.keys(zh).sort()).toEqual(Object.keys(en).sort());
  expect(zh).toMatchObject({
    sourceAlias: "别名",
    conceptMatch: "业务术语命中",
    conceptRelatedDocuments: "相关文档",
  });
  expect(en).toMatchObject({
    sourceAlias: "Alias",
    conceptMatch: "Matched business terms",
    conceptRelatedDocuments: "Related documents",
  });
});
