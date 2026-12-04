import { expect, test } from "vitest";
import { decodeQuestionEvidence } from "../paths";

test.each([
  [
    "工单中的文档路径",
    "证据：document:business-scenarios/air/operating-analysis/profitability/%E8%BE%85%E8%90%A5%E6%80%BB%E5%88%A9%E6%B6%A6.md#chunk-8",
    "证据：document:business-scenarios/air/operating-analysis/profitability/辅营总利润.md#chunk-8",
  ],
  [
    "普通提问中的百分号和编码序列",
    "增长率是 20%，%E8%AE%A2%E5%8D%95 表示什么？",
    "增长率是 20%，%E8%AE%A2%E5%8D%95 表示什么？",
  ],
  [
    "普通提问中的 ref",
    "请解释 document:%E8%AE%A2%E5%8D%95.md",
    "请解释 document:%E8%AE%A2%E5%8D%95.md",
  ],
  [
    "证据行中未知的前缀",
    "证据：url:%E8%AE%A2%E5%8D%95.md",
    "证据：url:%E8%AE%A2%E5%8D%95.md",
  ],
  [
    "证据行中带说明的普通文本",
    "证据：document:%E8%AE%A2%E5%8D%95.md 是原始编码",
    "证据：document:%E8%AE%A2%E5%8D%95.md 是原始编码",
  ],
  [
    "非法百分号序列只保留所在段",
    "证据：document:%E8%AE%A2%E5%8D%95/%ZZ.md#chunk-8",
    "证据：document:订单/%ZZ.md#chunk-8",
  ],
  [
    "保留锚点中的百分号序列",
    "证据：document:%E8%AE%A2%E5%8D%95.md#chunk-%38",
    "证据：document:订单.md#chunk-%38",
  ],
  [
    "多条证据行保留空白和换行",
    "问题：增长率超过 20% 吗？\r\n证据： concept:%E8%AE%A2%E5%8D%95\t\r\n证据：metric:%E8%88%AA%E7%BA%BF",
    "问题：增长率超过 20% 吗？\r\n证据： concept:订单\t\r\n证据：metric:航线",
  ],
])("在问题中展示%s", (_name, input, expected) => {
  expect(decodeQuestionEvidence(input)).toBe(expected);
});

test.each([
  "concept",
  "document",
  "field",
  "lineage",
  "metric",
  "table",
  "task",
])("展示 %s 类型的证据 ref", (prefix) => {
  expect(decodeQuestionEvidence(`证据：${prefix}:%E8%AE%A2%E5%8D%95`)).toBe(
    `证据：${prefix}:订单`,
  );
});
