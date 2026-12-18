# 经验沉淀与已知缺陷（Notice）

本文记录项目维护与跨引擎对接过程中定位的真实缺陷、版本兼容陷阱、校验边界与已落地的根治方案。

## 1. Blender 5.2+ 兼容性要点

- **Geometry Nodes 修改器输入存储变更**（Blender commit `1561c1ea4ab6`）：
  - Blender 5.2+ 禁止直接 `modifier["Socket_3"] = value`（抛出 `TypeError: bpy_struct[key] = val: id properties not supported for this type`），必须通过 `modifier.properties.inputs.<socket_id>.value` 或 `.attribute_name` 写入。
  - 修改器输入统一经 `source/blender/helpers.py` 中的 `set_modifier_input()` 写入。`is_attribute_name=True` 表示写入节点组的属性名。
- **扩展 ID 命名约束**：
  - `source/blender_manifest.toml` 中的 `id` 会直接映射为 Python 模块名（`bl_ext.user_default.<id>`），必须是合法 Python 标识符（只能含字母、数字与下划线，不能使用连字符 `-`），否则 `blender -c extension build` 直接报错。

## 2. 扩展冲突与替代安装经验

- 本仓库扩展 `id = "openvat_extended"` 安装于 `user_default` 仓库，但为了兼容既有 `.blend` 场景的 `Scene.vat_settings` / `vat_anim_data` 与脚本算子名，保留了与官方 `blender_org.openvat` 相同的 RNA 名称。
- 若本机同时启用官方原版 `bl_ext.blender_org.openvat` 与本扩展，启动时会出现类重复注册覆盖警告，退出时原版注销会抛出 `RuntimeError: missing bl_rna attribute`。**使用本扩展替代原版时，必须在 Blender 扩展管理中禁用原版 `OpenVAT`。**

## 3. UI 校验与运行期踩坑记录

- **未保存 `.blend` 的 `//` 相对路径陷阱**：
  - 当工程尚未保存（`bpy.data.filepath == ""`）且输出目录设为 `//` 时，`bpy.path.abspath("//")` 返回空字符串，`Path("")` 会误解析为 Blender 进程工作目录（`is_dir() == True`），导致尝试写入 Program Files 报错或打开错误目录。
  - 已在 `source/ui/validation.py` 的 `resolve_output_dir()` 中显式拦截未保存工程的 `//` 路径。
- **自定义代理（`SELECTED_OBJECT`）与修改器兼容**：
  - 不能在 `poll()` 中比较原始 `proxy.data.vertices` 与 `active.data.vertices`，否则会误拦截带修改器（如 Subsurf / Mirror / Geometry Nodes）且求值后顶点数一致的合法代理。
  - `poll()` 只检查选区，`capture.prepare_proxy_object()` 一次性冻结整个修改器栈并检查有序拓扑。不要循环冻结整个栈再逐个删修改器，否则后面的修改器会重复求值。
- **非物体模式调用限制**：
  - `source/blender/mesh_io.py` 的导出与对象选区切换需要物体模式；已在 `source/ui/validation.py` `validate_encode_state()` 中拦截 `context.mode != "OBJECT"` 并置灰按钮。
- **多行分辨率与折行上限**：
  - `source/core/layout.py` `calculate_pot_resolution()` 在小顶点数/短帧数下会将高度向上补齐至 `width // 2`，避免原版因 `2:1` 长宽比过滤误报超限；同时显式校验 `height <= 8192`。
  - `source/core/profiles/ue_vat3_sbd.py` `plan_layout()` 额外拦截 `num_wraps > 1980`（SideFXLabs VAT 3.0 百位编码上限），与 `validation.plan_settings_layout()` 共用提前报错。

## 4. M0 架构重构已根治的上游缺陷

1. **`rip_edges=True` 顶点数失配缺陷（已修复）**：
   - 原版在创建引用源对象的 `_ovbake` 修改器之后才对 `obj.data` 执行 BMesh 拆边，导致求值网格顶点数与贴图宽度失配。现已改在 `source/blender/capture.py` `_wire_hard_edge_split()` 中于几何节点树末端接入 `GeometryNodeSplitEdges`（按 `sharp_edge OR sharp_face` 逐帧动态拆边），使代理网格、贴图宽度与导出网格拓扑完全同步且不改动源网格。
2. **EEVEE 逐帧渲染、合成器与磁盘回读瓶颈（已彻底移除）**：
   - 原版依赖 EEVEE 逐帧渲染与 Blender 合成器拼图（`Map Range` / `AlphaOver`），现已完全替换为单遍 `depsgraph + eval_obj.data` 零深拷贝采集与纯 `numpy float32` 内存编码，6 档基准提速 **44× ~ 241×**。
3. **纯 Python 逐点极值统计与 UI 重绘开销（已修复）**：
   - 统一改为 `foreach_get` + `numpy` 向量化读取。`source/ui/panels.py` 的 `_collect_encoding_stats()` 在无启用修改器时直接读取网格计数，有修改器时从同一份求值结果读取顶点和面角数。
4. **`create_uv_map` 倒序索引与排布耦合（已通过 `UVLayout` 契约解耦）**：
   - `source/core/contracts.py` 中的 `UVLayout` 显式区分 `vertex_order`（`"reversed"` vs `"ascending"`）与 `row_layout`（`"wrap_major"` vs `"frame_major"`），UV 写入与画布排布共享唯一事实来源。

## 5. M1 / M2 UE4 VAT 3.0 实机对接踩坑沉淀

1. **多行 POT 必须使用 `frame_major` 帧交错行序与有效区 UV1 归一化**：
   - 实测 UE 4.26.1 `MF_VAT_SoftBodyDeformation` 节点图确认：着色器按 `SampleU = UV1.x * U_pad`、`SampleV = (UV1.y + frame / N_frames) * V_pad` 采样。
   - 多行贴图必须按 `y_ue = f * num_wraps + wrap`（帧交错）写入，且 `UV1` 须归一化到有效活动区 `active_w × (num_frames * num_wraps)` 而非整张 POT 尺寸；同时保证 `num_frames >= 2` 时所有真实顶点 `UV1.y < 0.5`，绝不会误触 UE4 的 `UV1.y >= 0.9` 隐藏 Bounds 三角形阈值。
2. **10-bit Lambert 压缩法线在精确南极 `(0, 0, -1)` 与圆边缘的防 NaN 处理**：
   - SideFXLabs 原始 `* 31 / 1023` 常量在 `float16` 往返后会造成 UE4 `sqrt(1 - dot/4)` 出现大量 NaN，且 `(0, 0, -1)` 处 `n_xy / sqrt(0)` 会翻转到北极 `(0, 0, +1)`。
   - `encode_lambert_10bit()` 在南极附近改用有效码字查找表，其余方向用 `31.5 / 1024.0` 的逆映射。PNG8 的 Alpha 不能存储这 10 位，直接拒绝此组合。
3. **UE4 `FBox`（`Origin - Extent`）的 `float32` 舍入跳整陷阱**：
   - UE4 `StaticMesh.get_bounding_box()` 以 `Origin ± Extent` 存储；当单轴跨度达 `3,000~4,000 cm` 时，`float32` 误差可达 `~0.0005 cm`。若 `u_pad`/`v_pad == 1.0` 时小数位仅扣 `1e-5`（`0.0001 cm`），`BMin` 会被向上舍入越过整数，导致 UE4 `ceil(BMin) - BMin` 跳成 `0.99995`（`u_pad ≈ 0`）。
   - 固定偏移 `2e-4` 在 4096 宽会造成串列。满幅时改为 `min(2e-4, 0.25 / 该轴像素数)`，分别校验原始和模拟 FBox 的每列、每个有效行与整数帧数。导入后还要检查实际包围盒，不能以固定百分比容差代替像素误差。
4. **HDR 内嵌 Bounds 下的 `Positive/NegativeBoundsExtension` 对齐原则**：
   - UE4 HLSL `Primitive.LocalObjectBoundsMin/Max` 包含 `Positive/NegativeBoundsExtension`。若写入非 `10 cm` 整数倍的任意扩展值，会直接覆盖打包在小数位中的 `U_pad`/`V_pad`/`num_rows`/`is_hdr`。
   - `scripts/ue_import_vat.py` 在 HDR + 内嵌 Bounds 模式下将正负扩展值向上对齐到 `10 cm` 整数倍。LDR 内嵌模式在烘焙时包住静态点、位移和实际动画点，导入时扩展为 `0`，不得切换到不同重映射范围的 Legacy 参数。
5. **UE 4.26 Python 实机 API 差异与 FBX 轴向对齐**：
   - UE 4.26 `MaterialEditingLibrary.get_*_parameter_names()` 返回 `unreal.Name` 对象列表，与 Python `str` 比较不相等，必须先 `{str(n) for n in ...}` 再做集合查找。
   - UE 4.26 无 `StaticMeshEditorSubsystem` 且 `UObject` 未暴露 `post_edit_change()`，导入脚本已做 UE4 (`EditorStaticMeshLibrary`) / UE5 双向兼容。
   - 导入 Blender 导出的 FBX 至 UE4 `StaticMesh` 时须设 `FbxStaticMeshImportData.convert_scene = False`，确保网格按精确 `(x, -y, z) * 100` 落入 UE 左手 Z-up 空间。
   - 默认沿用项目的 `_CustomSize` 定宽 1024 命名，不能据此推断其他项目允许任意尺寸。严格 POT 工程请显式选择 POT。

## 6. 发布与故障排查

- `Image.save_render()` 写 RGBA PNG 时，`(0.25, 0.375, 0.5, 0.5)` 曾变为约 `(0.5, 0.75, 1, 0.5)`。单改 `alpha_mode` 不能解决。数据型 RGBA PNG 直接量化并分块写出，验收比较独立通道，不把 Alpha 当透明度。
- 位移预览和模型导出共用同一个静态快照，但导出在挂预览解码器之前完成。OpenVAT 无重映射模式使用恒等映射；CUSTOM 保留 RGB 槽位信息，不驱动几何形变。
- 新产物先进入输出卷的独立暂存目录，先验证、后发布清单。旧清单 `_openvat` 记录来源和配套文件摘要。替换失败按相反顺序恢复；若操作系统中断或恢复本身失败，请先保留输出目录及 `.openvat-previous-*` 备份，核对后再手工恢复。
- 导入器的 `PASS` 只代表报告中列出的检查。`UNVERIFIED`、`FAIL` 都不能视为可发布，未保存的内存改动需在 UE 中显式处理。目标平台压缩、GPU 插值与 Sequencer 退出状态必须在目标项目确认。

## 7. OpenVAT 预览：跨帧采样与旧修改器兼容

- **不能直接对连续的 V 坐标做线性过滤。** `VAT_UV` 指向该顶点所在折行的首帧像素中心，末帧下面可能是另一批顶点、法线区或填充行。令 `t = (场景帧 - frame_start) % framecount`，按非负余数计算。整帧在 `V - floor(t) / resY` 最近邻取样；子帧另取 `(floor(t) + 1) % framecount` 对应的像素，再按 `t` 的小数部分插值。`resY` 是整张贴图的高度，包含打包法线和填充区。
- **测试时分开看量化与插值误差。** 整帧对照原动画的求值顶点；子帧对照两端已解码顶点的线性插值，不能直接拿源曲线的缓动值作标准。至少覆盖末帧到首帧、起始帧之前、多折行和单帧。
- **同名输入不代表同一插槽。** Blender 切换节点组时会按 `Socket_*` 标识符保留修改器输入。`_decoder_interface()` 按旧顺序建槽，临时占用已废弃的 5 和 8，移除占位后再调整显示顺序。日常绑定仍从实际接口获取标识符，统一经 `set_modifier_input()` 写入。
