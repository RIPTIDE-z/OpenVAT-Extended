# 开发与构建说明

## 目录结构

| 路径 | 职责 | 说明 |
| --- | --- | --- |
| `source/` | Blender 扩展主体源码 | 包含 `blender_manifest.toml`、插件 Python 模块与 `vat_node_groups.blend`，直接作为 `extension build` 的 `--source-dir` |
| `scripts/` | 开发辅助脚本 | 包含安装验证脚本 `install_verify.py` 及独立工具脚本，不打包进插件 |
| `docs/` | 仓库正式文档 | 按中文主题子目录组织 |
| `install.bat` | 打包、安装与验证入口 | 统一调用指定版本 Blender 完成构建与核验 |
| `pyproject.toml` | Python 工程配置 | 管理 `uv`、`ruff`、`pytest` 与 `blender-python-stubs` |

本地 `Reference/`、`Analysis/`、`analysis/`、`Temp/` 及根目录生成的 `/*.zip` 均由 `.gitignore` 忽略，不纳入版本控制。所有临时脚本与临时文件统一放进 `Temp/`，不再使用时及时清理。

## 环境准备

开发环境以 Python 3.13 + `uv` 为基准，在仓库根目录同步开发依赖：

```powershell
uv sync --python 3.13
```

## 代码检查

新增或修改 Python 代码后，按以下顺序执行检查：

```powershell
uv run ruff format .
uv run ruff check --fix .
uv run ruff check .
uv run ruff format .
```

本机 `uv run` 若遇 trampoline 异常，可改用虚拟环境解释器 `.\.venv\Scripts\ruff.exe`。

## 打包与安装

在仓库根目录执行（替换为本机 Blender 路径）：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' /nopause
```

也可先设置环境变量 `$env:BLENDER` 后省略路径参数；省略 `/nopause` 时脚本结束会暂停等待按键。

仅构建扩展包而不安装（ZIP 输出到仓库根目录）：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' -package /nopause
```

`install.bat` 内部执行三个步骤：

1. 使用 `blender -c extension build --source-dir=./source` 构建扩展包到临时目录；
2. 使用 `blender -c extension install-file -r user_default -e` 安装并启用扩展；
3. 在后台运行 `scripts/install_verify.py`，逐字节核对安装文件与包内内容一致、无残留旧文件（`__pycache__` 除外），并确认扩展已启用且成功注册。

由于 `extension install-file` 出错时退出码仍可能为 0，安装是否成功以输出 `INSTALL SUCCEEDED` 且退出码为 0 为准。如需在不影响本机 Blender 配置的前提下做验证，可将 `BLENDER_USER_CONFIG`、`BLENDER_USER_EXTENSIONS`、`BLENDER_USER_SCRIPTS` 与 `BLENDER_USER_DATAFILES` 指向 `Temp/output_tmp` 下的临时目录，并在验证完成后及时清理。
