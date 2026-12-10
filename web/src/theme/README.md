# 主题层与自有组件

本目录按 `docs/specs/semantic-ontology-refactor.md` §8.6 提供分层登记簿（Stratified Registry）的视觉基础。组件只落库，不接页面；页面改造由 T17b 负责。

## Token 与字体

色板的唯一来源是 `workbench.css` 的 `:root` 变量；`tokens.ts` 把同一组值提供给 antd `ThemeConfig`，`theme.css` 再把它们暴露为 `--sda-*` CSS 变量供自有组件使用。`workbenchStyles.test.ts` 会校验两者一致。

接入 antd 6：

```tsx
import { ConfigProvider } from "antd";
import { antThemeConfig } from "./theme";

<ConfigProvider theme={antThemeConfig}>{children}</ConfigProvider>;
```

也可以直接用 `ThemeProvider`。现有 `App.tsx` 仍保留旧主题配置，T17b 再替换。暗色主题本票不做；后续要在暗底上重新校准状态色，不能直接复用亮色值。

字体加载沿用仓库已有的离线资产：`src/main.tsx` 已加载 `src/fonts` 下的 IBM Plex Sans、IBM Plex Mono、Noto Sans SC 和 Newsreader。本票不新增 npm 依赖，也不访问外网 CDN。

- 界面：`IBM Plex Sans SC` → `IBM Plex Sans`（拉丁）→ `Noto Sans SC`（中文）→ 系统无衬线。
- 数据：`IBM Plex Mono` → 系统等宽。字段名、表达式和 ref 用 mono。
- 阅读：`LXGW WenKai` → `LXGW WenKai Screen` → `Newsreader Variable` → `Noto Serif SC` → 系统中文衬线。LXGW 不随包分发；已安装时优先使用，否则走 Newsreader 与系统中文字体降级。

界面字号为 13px/1.5；阅读区为 16px/1.75、行宽不超过 68 字符。阅读容器使用 `.sda-reading`。

## 层脊（LayerSpine）

用于应用壳层的固定分层导航，一次只放一个。四层位置固定，当前层由 2px 主操作色竖条标出；无权限或冻结时传 `disabledLayers`，入口直接置灰。

```tsx
<LayerSpine
  activeLayer="L1"
  disabledLayers={["L2"]}
  onLayerChange={setActiveLayer}
/>
```

不要用它表达普通页签、筛选器或业务状态；它只表达 L0a/L0b/L1/L2 的结构位置。

## 来源刻度（ProvenanceTicks）

用于对象行和断言旁的来源追溯。三道刻度依次代表 L0a、L1、L2：有贡献为实心 `▪`，没有为空 `▫`。点击展开证据链。

```tsx
<ProvenanceTicks
  ticks={[true, true, false]}
  status="verified"
  evidence={<span>列级血缘与 L1 基线指纹</span>}
/>
```

何时用刻度：需要同时说明“哪些层贡献了知识”和“当前可信状态”。何时用印章：只需要一个离散权威状态。刻度不是进度条，也不要用它表达任意数量的步骤；三道刻度的含义固定为 L0a/L1/L2。

## 印章（Stamp）

状态方章用 1px 描边小矩形、文字和形状双重编码，避免只靠颜色区分。四态为可信、推导、过期、冲突；状态变化时重盖一次。

```tsx
<Stamp status="conflicted" />
<Stamp status="verified">已核验</Stamp>
```

何时用印章：对象、字段、断言或提案需要一个安静的最终状态标记。不要用它做普通标签、分类 chip 或按钮；不要把状态色用作层级美化。

## 键盘与动效

层脊和刻度触发器保留原生按钮语义，`:focus-visible` 显示 2px 主操作色焦点环。所有组件动效只用于回答状态变化；`prefers-reduced-motion: reduce` 下动画和过渡被压到近零时长。组件自身不注册全局键盘快捷键，`↑↓`、`Enter`、`/`、`Esc` 由页面壳层在 T17b 统一实现。
