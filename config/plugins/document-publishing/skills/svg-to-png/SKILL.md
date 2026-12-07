---
name: svg-to-png
description: >-
  将单个 SVG、多个 SVG 或整个文件夹内的 SVG 批量转换为指定像素宽度的 PNG 位图，严格保持原始纵横比，默认输出至 SVG 同级目录。
  当用户需要将 SVG 图表、架构图或矢量插画导出为指定宽度尺寸的 PNG 图片时使用此技能。
---

# SVG to PNG

基于 Rust `resvg` (`resvg-py`) 引擎将矢量 `.svg` / `.svgz` 文件高质量栅格化为 `.png` 位图，零浏览器/GTK 依赖，自动加载 Windows 系统字体以正确渲染中文文本，并严格按照输入 SVG 的固有纵横比（`viewBox` 或 `width`/`height`）按目标像素宽度等比缩放。

## 前置依赖检查

运行脚本前需确保当前 Python 环境已安装 `resvg-py` 与 `Pillow`（若缺失可执行 `pip install resvg-py Pillow`）：

```powershell
python -c "import resvg_py, PIL; print('OK')"
```

## 标准用法

脚本位置：[svg_to_png.py](./scripts/svg_to_png.py)

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-png\scripts\svg_to_png.py" <inputs...> [-w WIDTH] [-o OUTPUT] [--bg COLOR] [--font-dir DIR] [-r] [--overwrite]
```

### 1. 单个 SVG 转指定宽度 PNG（默认输出至同级 `<name>.png`）

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-png\scripts\svg_to_png.py" "D:\docs\architecture.svg" -w 1600
# 默认输出: D:\docs\architecture.png（宽度 1600px，高度按原图纵横比自动计算）
```

### 2. 多个 SVG 批量转换并指定白色背景

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-png\scripts\svg_to_png.py" "D:\docs\s1.svg" "D:\docs\s2.svg" -w 2400 --bg "#ffffff" -o "D:\docs\png_out"
```

### 3. 文件夹内所有 SVG 批量转换（支持 `-r` 递归与 `--overwrite` 覆盖）

```powershell
python "C:\Users\Reaticle\.gemini\config\plugins\document-publishing\skills\svg-to-png\scripts\svg_to_png.py" "D:\docs\slides" -w 1920 --overwrite
```

## 参数说明与默认输出规则

| 参数 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `-w`, `--width` | 目标输出 PNG 像素宽度（高度严格等比缩放） | `1920` |
| `-o`, `--output` | 输出文件路径（仅限单文件输入）或输出目录 | 与各输入 SVG 同级 `<name>.png` |
| `--bg`, `--background` | 画布背景 CSS 颜色（如 `#ffffff`、`white`） | `transparent`（透明 RGBA） |
| `--font-dir` | 额外字体目录（可重复指定，系统字体默认自动加载） | `None` |
| `-r`, `--recursive` | 输入为目录时递归扫描子目录 | `False` |
| `--overwrite` | 允许覆盖已存在的同名 PNG 文件 | `False`（存在时保护报错） |
