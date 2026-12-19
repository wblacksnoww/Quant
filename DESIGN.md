---
name: Quant Terminal 设计系统
description: Kraken 的视觉语言 + Apple 的布局质感。米白画布上的白色细线卡片，唯一的品牌色是 Kraken 紫，实心主按钮、iOS 式分段开关、macOS 式磨砂侧栏，没有装饰渐变。
source:
  visual: VoltAgent/awesome-design-md 的 kraken 篇
  layout: VoltAgent/awesome-design-md 的 apple 篇
tokens: frontend/src/styles/tokens.css
colors:
  brand: "#7132f5"
  brand-dark: "#5741d8"
  brand-deep: "#5b1ecf"
  brand-soft: "rgba(133, 91, 251, 0.16)"
  accent: "#7132f5"
  accent-on-dark: "#a991ff"
  accent-soft: "rgba(113, 50, 245, 0.12)"
  accent-ring: "rgba(113, 50, 245, 0.22)"
  alt: "#a385ff"
  info: "#0071e3"
  canvas: "#f5f5f7"
  surface: "#ffffff"
  surface-2: "#fafafc"
  material: "rgba(246, 246, 248, 0.8)"
  fill: "rgba(120, 120, 128, 0.06)"
  fill-hi: "rgba(120, 120, 128, 0.10)"
  fill-btn: "rgba(120, 120, 128, 0.10)"
  text: "#101114"
  text-dim: "#484b5e"
  text-faint: "#686b82"
  hair: "rgba(0, 0, 0, 0.09)"
  hair-soft: "rgba(0, 0, 0, 0.055)"
  border: "rgba(0, 0, 0, 0.14)"
  up: "#d92d20"
  down: "#0c8047"
  success: "#026b3f"
  danger: "#d70015"
  warn: "#b45309"
  on-brand: "#ffffff"
typography:
  page-title:
    fontSize: 22px
    fontWeight: 600
    letterSpacing: -0.02em
    lineHeight: 1.2
  card-title:
    fontSize: 15px
    fontWeight: 600
    letterSpacing: -0.01em
  body:
    fontSize: 14px
    fontWeight: 400
    lineHeight: 1.5
  table:
    fontSize: 13px
  caption:
    fontSize: 12px
    color: "{colors.text-faint}"
  stat-value:
    fontSize: 28px
    fontWeight: 600
    letterSpacing: -0.02em
    fontVariantNumeric: tabular-nums
rounded:
  xs: 7px
  sm: 9px
  md: 12px
  card: 16px
  lg: 20px
  pill: 9999px
spacing:
  xs: 4px
  sm: 8px
  md: 12px
  lg: 16px
  xl: 24px
  xxl: 32px
---

# 设计系统：Kraken 紫 × Apple 布局

唯一事实来源是 `frontend/src/styles/tokens.css`。要改配色或尺寸，先改令牌，再同步本文件；组件样式里不写死色值。

## 1. 视觉主题

- **Kraken 管视觉**：白底、近黑正文、冷灰次要文字，唯一的品牌色是 Kraken 紫 `#7132f5`。
- **Apple 管布局**：米白画布 `#f5f5f7` 上放纯白卡片，细线描边、大圆角、不带阴影；留白足、标题大；侧栏和顶栏是磨砂材质。
- **默认浅色**，深色是可选的一套。两份参考设计都以白底为准。
- 层次靠表面换色（画布 → 卡片 → 填充块）表达，不靠投影。只有弹窗、下拉、通知这些浮层才有阴影。

## 2. 色彩与角色

| 角色 | 取值 | 用在哪 |
|------|------|--------|
| 品牌紫 | `#7132f5` | 主按钮、品牌标记、图表主线 |
| 强调色 | `#7132f5`（深色下 `#a991ff`） | 链接、选中项的文字和图标、焦点环 |
| 着色底 | 品牌紫 12%~16% | 选中的导航项、信息提示条、强调徽标 |
| 辅助线色 | `#a385ff` | 图表第二条线 |
| 系统状态 | `#0071e3` | 「实时 / 在线」徽标，不与涨跌红绿混淆 |
| 涨 / 跌 | `#d92d20` / `#0c8047` | A 股口径：涨红跌绿，独立于品牌色 |
| 成功 / 危险 / 警告 | `#026b3f` / `#d70015` / `#b45309` | 状态徽标、提示条 |

没有第二个品牌色，也没有装饰渐变。紫色只出现在「可以点」和「你在这里」两种地方。

## 3. 字体

- 字体栈：`-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Inter', 'PingFang SC', …`。macOS / iOS 上是 SF Pro，其他平台回落到自托管的 Inter。
- 标题 600 字重 + 负字距；正文 400；全站只用 400 / 500 / 600 三档。
- 数字一律 `tabular-nums` 的正文字体。等宽字体只用于代码、标的代码、ID、JSON。
- 中文标签用正文字体 + 次级文字色，不用等宽、字距或全大写。

## 4. 布局

- 侧栏 236px，磨砂材质（画布同色 80% + `blur(20px)`），导航项是 34px 高的着色圆角行，分组标题 11px。
- 顶栏是吸顶的磨砂条：22px 页面大标题 + 13px 副标题，右侧放全局状态与操作。
- 内容区左右留白 28px，上 24px，最大宽度 1440px。
- 卡片间距 24px，卡片内边距 20px，表单栅格间距 12px。
- 卡片是白色 + 1px 细线（9% 黑）+ 16px 圆角。

## 5. 组件

**按钮**（Kraken）
- 主按钮：实心 `#7132f5`、白字、600 字重，一屏只出现一次。
- 次要按钮：浅灰实心（中性色 10%），正文色文字。
- 幽灵按钮：无底色，工具条、卡片头、行内操作用。
- 危险按钮：透明底 + 红色描边。
- 高度 36px（小号 30px），圆角 12px（小号 9px）。**不要胶囊形**，12px 是上限。
- 按下 `scale(0.96)`，悬停不位移。

**分段开关**（iOS）
- 一条浅灰的槽，选中的那项是一颗带轻投影的白色滑块。
- 所有「互斥选择」（市场、周期、模式、分类）都用它。**不要拿主按钮当选中态。**

**输入框**
- 白底 + 14% 黑的描边 + 12px 圆角，与按钮同高同圆角。
- 聚焦时描边变品牌紫，外加 4px 的 22% 紫色光环。

**卡片与指标块**
- 卡片：白色、细线、16px 圆角、无阴影。卡片头是 15px 标题 + 13px 说明。
- 指标块：中性色 6% 的浅灰填充、12px 圆角，不描边；数值 28px / 600。

**表格**
- 表头 12px / 600 次级文字色；单元格 13px；行高约 38px；行间 5.5% 黑的细线。

**徽标**（Kraken）
- 语义色 12%~16% 的浅底 + 同色系深一档的文字，7px 圆角，不描边。

**提示条 / 弹窗 / 通知**
- 提示条：浅色填充块 + 左侧 3px 语义色细条，12px 圆角。
- 弹窗：磨砂遮罩（30% 黑 + `blur(20px)`）+ 20px 圆角的白色面板。
- 通知：半透明磨砂小面板，右下角出现。

## 6. 该做与不该做

**该做**
- 一屏只放一个实心主按钮；其余用次要或幽灵按钮。
- 用表面换色区分层次：画布 → 卡片 → 填充块。
- 让留白和字号建立层级，而不是加边框、加阴影。
- 数字用等宽数字，保证纵向对齐。
- 过渡只动 `transform` / `opacity`；悬停换底色用 `::after` 叠层的透明度，不直接过渡颜色。
- 手写源码里不用破折号（em / en dash）：占位写 `-`，范围写 `~`，注释用中文标点。

**不该做**
- 不要加装饰渐变、光晕或背景网格。
- 不要给卡片、按钮、文字加阴影。
- 不要用胶囊形按钮。
- 不要引入第二个品牌色；涨跌红绿是语义色，不算品牌色。
- 不要在正文里用 700 字重。

## 7. 深色模式

按 Apple 深色模式的分组列表：近黑画布 `#0e0e10`、卡片 `#1c1c1e`、再分层 `#232325`。细线换成 6%~10% 的白，文字换成 `#f5f5f7` 及其 72% / 55% 两档。品牌紫的实心块不变，强调色文字换成更亮的 `#a991ff` 以保证对比度。

## 8. 给代理的提示

- 改样式前先读 `frontend/src/styles/tokens.css` 的文件头，那里写着全部约定。
- 新组件只用已有的令牌，不写新的十六进制色值。
- 新的「互斥选择」用 `Segmented` 组件（`components/ui.tsx`），不要用一排按钮加 `active` 类。
- 图表颜色走 `Charts.tsx` 的 `palette()`，它从 CSS 令牌读取；ECharts 画在 canvas 上，直接读不到 CSS 变量。
