# 合成金标准集（T7 / #966）

本目录只用于证明**度量框架闭环**，不代表任何真实业务文档的质量结论。

## 文件

- `documents/*.md`：五份合成业务文档，覆盖 `data_dictionary`、`metric_list`、`policy`、`narrative`、`faq`。
- `*.golden.json`：与文档同名的标注，遵循 `schemas/v2/golden_doc.schema.json`。
- `expected/synthetic_report_shape.json`：端到端报告的稳定结构快照。

## 一条命令复跑

```sh
PYTHONPATH=backend/src backend/.venv/bin/python scripts/golden_eval.py synthetic
```

该命令用脚本化模型走真实上传抽取链，读取已放行提案，输出总错放率、总错拒率与按形态分组表到
`~/wt/sda/scratch/spec-auto-conversion/issue-966/synthetic/report.{json,md}`。

## 真实业务文档怎么加

1. 把文档放入可抽取的位置，按 `schemas/v2/golden_doc.schema.json` 写 `<name>.golden.json`：
   `doc_ref`、`shape`、期望概念、期望指标、期望陈述、`must_not_extract`。
2. 跑抽取，然后只评已放行集合：

   ```sh
   PYTHONPATH=backend/src backend/.venv/bin/python scripts/golden_eval.py score \
     --golden path/to/annotations --db data/app.db --project default \
     --json report.json --markdown report.md
   ```

3. 默认只算 `auto_applied`；想看包含人工批准的整体精度时加 `--include-approved`。

## 判读

- 错放率 = 多产出的条目 / 全部产出；错拒率 = 缺失的期望 / 全部期望。
- 归一化包含匹配标为「疑似」，单独列出且不进分子；疑似量大时先修标注命名，不要直接看两率。
- 建议目标：错放率 < 2% 再开全自动（`--false-positive-target` 可改）。这是设计稿的起点阈值，不是实测结论。
- 按形态分组用于判断叙述类是否要换更强生成模型；本仓库没有真实数据，无法给出该结论。
- 标注扩展只需新增 `*.golden.json` 与文档，脚本不需要改。
