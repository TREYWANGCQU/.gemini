---
name: svg-to-pptx
description: >-
  将单个 SVG、多个 SVG 或整个文件夹内的 SVG 批量转换为原生可编辑的 PowerPoint (.pptx) 文件，默认输出至 SVG 同级目录。
  当用户需要将 SVG 图表或幻灯片导出、合并为 PPT/PPTX 演示文稿时使用此技能。
---

# SVG to PPTX

将矢量 SVG 文件（支持单文件、多文件列表或整个文件夹）转换为原生可编辑的 `.pptx` 演示文稿，保留矩形、圆角矩形、直线/虚线、圆形、多边形及中文文本框（含 `<tspan>` 与上下标）的可编辑属性。

## 前置依赖检查

运行脚本前需确保当前 Python 环境已安装 `python-pptx` 与 `lxml`（若缺失可提示用户安装 `pip install python-pptx lxml`）：

```powershell
python -c "import pptx, lxml; print('OK')"
```

## 标准用法

脚本位置：[svg_to_pptx.py](./scripts/svg_to_pptx.py)

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-pptx\scripts\svg_to_pptx.py" <inputs...> [-o OUTPUT] [--sort input|name|mtime] [--width PX] [--height PX]
```

### 1. 单个 SVG 转 PPTX（默认输出至同级 `<name>.pptx`）

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-pptx\scripts\svg_to_pptx.py" "D:\docs\architecture.svg"
# 默认输出: D:\docs\architecture.pptx
```

### 2. 多个 SVG 合并为一个 PPTX（默认输出至首个 SVG 同级 `<first>_merged.pptx`）

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-pptx\scripts\svg_to_pptx.py" "D:\docs\s1.svg" "D:\docs\s2.svg" "D:\docs\s3.svg"
# 默认输出: D:\docs\s1_merged.pptx
```

### 3. 文件夹内所有 SVG 合并为一个 PPTX（按自然文件名排序，输出至该文件夹内 `<folder>.pptx`）

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-pptx\scripts\svg_to_pptx.py" "D:\docs\slides"
# 默认输出: D:\docs\slides\slides.pptx
```

### 4. 自定义输出路径或画布尺寸

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-pptx\scripts\svg_to_pptx.py" "D:\docs\slides" -o "D:\docs\report.pptx" --width 1280 --height 720
```

## 默认输出路径规则

| 输入模式 | 默认输出路径（未指定 `-o`） |
| :--- | :--- |
| 单个 SVG (`a.svg`) | `<a.svg所在目录>/a.pptx` |
| 多个 SVG (`a.svg b.svg`) | `<a.svg所在目录>/a_merged.pptx` |
| 单个文件夹 (`slides/`) | `slides/slides.pptx`（与文件夹内 SVG 同级） |
| 混合输入 (`cover.svg slides/`) | `<首个输入项同级目录>/presentation.pptx` |

## 能力边界与注意事项

- **原生支持元素**：`<rect>`（含 `rx` 圆角、`fill-opacity`/`opacity`、`stroke-dasharray`）、`<line>`、`<circle>`、`<polygon>`、`<text>`（含 `text-anchor`、`<tspan>`、`baseline-shift="super|sub"`）以及 `<g>` 分组（含 `translate(dx, dy)` 坐标偏移）。
- **画布尺寸推导**：自动读取首个 SVG 的 `viewBox`（或 `width`/`height`）作为 PPTX 页面尺寸（`px * 0.75 = pt`），未声明时默认 `1280x720`（16:9）；多张 SVG 尺寸不一致时自动等比居中适配。
- **暂不支持的 SVG 特性**：复杂 `<path>` 贝塞尔曲线、渐变填充（`<linearGradient>`/`<radialGradient>`）、滤镜（`<filter>`）、阴影、`clipPath` 与嵌入 `<image>`。若待转换 SVG 重度依赖上述特性，应提前告知用户可能出现元素缺失，或建议先经由其他工具光栅化/简化。
