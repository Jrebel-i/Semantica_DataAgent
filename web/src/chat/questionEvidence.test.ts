import { expect, test } from "vitest";
import { decodeQuestionEvidence } from "../paths";

const singleHeader =
  "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。";
const multipleHeader =
  "澄清选择：请只针对当前问题按以下所选口径继续回答，不要把它们作为全局规则。";
const singlePrompt = `${singleHeader}\n问题：订单指标怎么计算？\n选项：订单\n`;

test.each([
  [
    "工单中的文档路径",
    "证据：document:business-scenarios/air/operating-analysis/profitability/%E8%BE%85%E8%90%A5%E6%80%BB%E5%88%A9%E6%B6%A6.md#chunk-8",
    "证据：document:business-scenarios/air/operating-analysis/profitability/辅营总利润.md#chunk-8",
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
    "编码后的维度值",
    "证据：dimension_value:shop.orders.city.%E4%B8%8A%E6%B5%B7",
    "证据：dimension_value:shop.orders.city.上海",
  ],
])("在澄清应答中展示%s", (_name, input, expected) => {
  expect(decodeQuestionEvidence(`${singlePrompt}${input}`)).toBe(
    `${singlePrompt}${expected}`,
  );
});

test.each([
  "category",
  "concept",
  "document",
  "field",
  "lineage",
  "metric",
  "table",
  "task",
])("展示 %s 类型的证据 ref", (prefix) => {
  expect(
    decodeQuestionEvidence(`${singlePrompt}证据：${prefix}:%E8%AE%A2%E5%8D%95`),
  ).toBe(`${singlePrompt}证据：${prefix}:订单`);
});

test.each([
  "增长率是 20%，%E8%AE%A2%E5%8D%95 表示什么？",
  "请保留这段编码\n证据：document:%E8%AE%A2%E5%8D%95.md",
  "请解释这个示例\n问题：订单指标怎么计算？\n选项：订单\n证据：document:%E8%AE%A2%E5%8D%95.md",
  `${singleHeader}\n请保留这段编码\n选项：订单\n证据：document:%E8%AE%A2%E5%8D%95.md`,
  `${singleHeader}\n问题：请保留这段编码\n证据：document:%E8%AE%A2%E5%8D%95.md`,
])("原样展示普通提问 %j", (question) => {
  expect(decodeQuestionEvidence(question)).toBe(question);
});

test("多问题澄清只解码所选证据行并保留空白和换行", () => {
  const lines = [
    multipleHeader,
    "问题 1：请保留这段编码",
    "证据：document:%E8%AE%A2%E5%8D%95.md",
    "问题 2：这是问题正文中的行",
    "选项：订单",
    "证据：document:%E8%AE%A2%E5%8D%95.md",
    "问题 3：这是选项正文中的行",
    "证据： concept:%E8%AE%A2%E5%8D%95\t",
    "问题 2：航线的口径是什么？",
    "选项：国内航线",
    "证据：metric:%E8%88%AA%E7%BA%BF",
  ];
  expect(decodeQuestionEvidence(lines.join("\r\n"))).toBe(
    [
      multipleHeader,
      "问题 1：请保留这段编码",
      "证据：document:%E8%AE%A2%E5%8D%95.md",
      "问题 2：这是问题正文中的行",
      "选项：订单",
      "证据：document:%E8%AE%A2%E5%8D%95.md",
      "问题 3：这是选项正文中的行",
      "证据： concept:订单\t",
      "问题 2：航线的口径是什么？",
      "选项：国内航线",
      "证据：metric:航线",
    ].join("\r\n"),
  );
});
