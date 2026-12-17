# OpenVAT Extended

基于 [sharpen3d/openvat](https://github.com/sharpen3d/openvat)（v1.1.2，原作者 Luke Stilson，GPL-3.0-or-later）派生的 Blender 顶点动画贴图（VAT）插件开发仓库
本项目进行 重构与扩展，面向跨引擎 VAT 管线兼容与工程化维护，沿用 `GPL-3.0-or-later` 协议（详见 [LICENSE.md](LICENSE.md)）

## 目录结构

```text
openvat/
├── source/          # Blender 扩展源码（core/ 纯领域层 + blender/ 适配层 + pipeline.py + ui/ 交互层）
├── scripts/         # 开发与安装校验脚本（不打包进扩展）
├── docs/            # 仓库文档
├── install.bat      # 一键打包 / 安装 / 验证脚本
├── pyproject.toml   # uv / ruff / pytest 配置
├── AGENTS.md        # 仓库工程规范与开发约定
└── LICENSE.md       # GPL-3.0 协议
```

## 打包与安装

在仓库根目录运行（替换为本机 Blender 可执行文件路径）：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.3\blender.exe'
```

- 默认执行：**打包 → 安装到 `user_default` 并启用 → 运行 `scripts/install_verify.py` 逐字节与注册校验**
- 仅打包不安装（ZIP 输出到仓库根目录）：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.3\blender.exe' -package /nopause
```

更多环境配置、代码检查与隔离验证方式见 [开发与构建说明](docs/开发文档/Developer.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [快速上手](docs/使用说明/快速上手.md) | 安装入口、标准烘焙流程、输出文件结构与置灰提示排查 |
| [参数与模式详解](docs/使用说明/参数与模式详解.md) | 全部面板参数含义、贴图与模型格式选型、动画片段与 NLA 辅助脚本 |
| [UE4/UE5 VAT 3.0 接入指南](docs/使用说明/UE4_VAT3接入指南.md) | `ue_vat3_sbd` 协议导出配置、`scripts/ue_import_vat.py` 一键导入与 UE 验收 |
| [开发与构建说明](docs/开发文档/Developer.md) | Python 3.13 / uv 环境、ruff 代码检查、打包安装与隔离验证 |
| [经验沉淀与已知缺陷](docs/开发文档/Notice.md) | Blender 5.2+ 兼容要点、校验边界、遗留缺陷与性能优化备忘 |
