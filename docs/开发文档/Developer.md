# 开发与构建说明

## 目录结构

| 路径 | 职责 | 说明 |
| --- | --- | --- |
| `source/core/` | 纯 Python + `numpy` 领域核心 | 契约（`contracts.py`）、跨引擎坐标与四元数（`coords.py`）、排布（`layout.py`）、翻译加载（`localization.py`）与可插拔协议（`profiles/openvat.py`、`profiles/ue_vat3_sbd.py`），**严禁**导入 `bpy`/`bmesh`/`ui` |
| `source/blender/` | Blender 采集与 I/O 适配层 | `capture.py`、`helpers.py`、`image_io.py`、`mesh_io.py`，只依赖 `bpy` + `core/`，**严禁**导入 `ui/` |
| `source/pipeline.py` | 无头线性编排层 | 串联 `Capture -> Profile.encode -> Write -> Preview/Export`，**严禁**导入 `ui/` |
| `source/ui/` & `source/locales/` | 交互与译文层 | 属性（`props.py`）、校验（`validation.py`）、算子（`operators.py`）、面板（`panels.py`）、翻译注册（`translate.py`）与 `zh_HANS.json` |
| `scripts/` | 开发与引擎辅助脚本（不打包进插件） | 包含 `install_verify.py`、`run_tests.py`、`bench_pipeline.py`、`PopulateVATAnimDataFromNLA.py` 及零 GPL 耦合的 UE4/UE5 独立导入脚本 `ue_import_vat.py` |
| `tests/` | 自动化测试套件 | `tests/unit/` 为脱离 Blender 的 `pytest` 单元测试；`tests/blender/` 为真实 Blender 后台端到端集成验证 |
| `docs/` | 仓库正式文档 | 按中文主题子目录组织（`使用说明/`、`开发文档/`） |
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
uv run ruff format source scripts tests
uv run ruff check --fix source scripts tests
uv run ruff check source scripts tests
uv run ruff format --check source scripts tests
```

本机 `uv run` 若遇 trampoline 异常，可改用 `uvx ruff ...` 或虚拟环境解释器 `.\.venv\Scripts\ruff.exe`。

## 自动化测试

在仓库根目录运行测试总入口，依次执行全部纯 Python 单元测试与 Blender 后台集成验证（任一项失败退出码为 1）：

```powershell
$blender = 'C:\Program Files\Blender Foundation\Blender 5.3\blender.exe'
uv run python scripts/run_tests.py $blender
```

可选参数 `--skip-unit` 跳过单元测试，仅跑 Blender 后台验证。当前完整测试矩阵覆盖如下：

| 测试 | 运行方式 | 覆盖内容 |
| --- | --- | --- |
| `tests/unit/test_locales.py` | `pytest`，脱离 Blender | `localization` 容错加载、JSON 无重复键与占位符一致、源码 UI 文案与悬停提示覆盖率及类写法规范 |
| `tests/unit/test_core.py` | `pytest`，脱离 Blender | 四层模块导入红线 AST 守卫、单行/多行 POT 分辨率与正倒序 UV/画布对齐、OpenVAT 协议各类模式编码精度 |
| `tests/unit/test_ue_vat3.py` | `pytest`，脱离 Blender | Blender ↔ UE 坐标往返、20,000 球面法线 + 6 极点 `float16` 零 NaN 压测、10 组单行/多行/百位 HDR/LDR Bounds 往返、1,980 行上限拦截、TBN 四元数正交与帧间半球对齐、单行/多行 POT 全顶点全帧 UE4 着色器仿真 |
| `tests/unit/test_ue_importer.py` | `pytest`，脱离 Blender | `scripts/ue_import_vat.py` 零 `source/` 与 `bpy` 解耦 AST 守卫、Bounds 解码一致性、`*.vat.json` 校验与路径穿越/非法 `/Game/` 目标目录拦截 |
| `tests/blender/verify_ui_poll.py` | 后台 Blender（`--factory-startup`） | `zh_HANS` 实时译文、全部算子 `poll()` 置灰状态机、未保存 `//` 拦截、自定义代理不匹配报错与异常回滚清理 |
| `tests/blender/verify_bake.py` | 后台 Blender（`--factory-startup`） | OpenVAT 协议标准 `PACKED`、独立法线 `SEPARATE` + 动画片段、集合合并 `COLLECTION_COMBINE`、自定义浮点属性 `CUSTOM` 的端到端烘焙与贴图/JSON 校验 |
| `tests/blender/verify_robustness.py` | 后台 Blender（`--factory-startup`） | 末帧起烘 `START_FRAME` 基准精度与帧号恢复、`rip_edges=True` 硬边拆点、用户孤立资产保护、非法文件名防穿越、动态拓扑报错回滚、嵌套子集合保持、带修改器自定义代理与单帧零位移边界 |
| `tests/blender/verify_ue_vat3.py` | 后台 Blender（`--factory-startup`） | UE VAT 3.0 `COMPRESSED_ALPHA` / `QUATERNION` / LDR `PNG16`、RGBA 落盘、隐藏 Bounds 三角形、0/1/2-UV 源网格固定写入 `UV1`、UI 算子多行 POT 回读磁盘 EXR 的 UE4 着色器全路径还原、以及开箱默认参数与 `M_SBD_VAT` 一致性 |

## 性能基准测速（Benchmark）

在后台 Blender 中先自动执行冷启动预热，再按预设矩阵（`small` / `medium` / `large` / `xlarge` / `custom` / `collection`）跑完真实烘焙并做产物尺寸与 JSON 完整性校验，拆分统计各阶段耗时、`other_s` 差值、Python 堆内存峰值 `py_peak_mb` 与单次 UI 重绘耗时 `ui_est_ms`：

```powershell
& $blender -b --factory-startup --python-exit-code 1 --python scripts\bench_pipeline.py -- --repeats 1 small medium large xlarge custom collection
```

- 传 `--repeats 3` 可多次重复取中位数并输出最小/最大极差；
- 传 `--trace-memory` 可额外在独立趟中用 `tracemalloc` 采样 Python 堆内存峰值 `py_peak_mb`（与计时隔离，不污染耗时）；
- 传 `--json Temp\bench_baseline.json` 可导出结构化 JSON 便于优化前后对比；
- 所有临时输出统一落盘在 `Temp/` 并在结束后自动清理。

## 打包与安装

在仓库根目录执行（替换为本机 Blender 路径）：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.3\blender.exe' /nopause
```

也可先设置环境变量 `$env:BLENDER` 后省略路径参数；省略 `/nopause` 时脚本结束会暂停等待按键。

仅构建扩展包而不安装（ZIP 输出到仓库根目录）：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.3\blender.exe' -package /nopause
```

`install.bat` 内部执行三个步骤：

1. 使用 `blender -c extension build --source-dir=./source` 构建扩展包到临时目录；
2. 使用 `blender -c extension install-file -r user_default -e` 安装并启用扩展；
3. 在后台运行 `scripts/install_verify.py`，逐字节核对安装文件与包内内容一致、无残留旧文件（`__pycache__` 除外），并确认扩展已启用且成功注册。

由于 `extension install-file` 出错时退出码仍可能为 0，安装是否成功以输出 `INSTALL SUCCEEDED` 且退出码为 0 为准。如需在不影响本机 Blender 配置的前提下做验证，可将 `BLENDER_USER_CONFIG`、`BLENDER_USER_EXTENSIONS`、`BLENDER_USER_SCRIPTS` 与 `BLENDER_USER_DATAFILES` 指向 `Temp/output_tmp` 下的临时目录，并在验证完成后及时清理。
