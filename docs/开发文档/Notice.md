# 经验沉淀与已知缺陷（Notice）

本文记录项目维护过程中定位的已知缺陷、版本兼容陷阱、校验边界与后续重构要点。

## 1. Blender 5.2+ 兼容性要点

- **Geometry Nodes 修改器输入存储变更**（Blender commit `1561c1ea4ab6`）：
  - Blender 5.2+ 禁止直接 `modifier["Socket_3"] = value`（抛出 `TypeError: bpy_struct[key] = val: id properties not supported for this type`），必须通过 `modifier.properties.inputs.<socket_id>.value` 或 `.attribute_name` 写入。
  - 当前所有修改器输入均统一经 `source/utils.py` 中的 `set_modifier_input()` 写入；后续新增自定义节点组且使用 `is_attribute_name=True` 时，需留意显式开启 `socket.use_attribute = True`。
- **合成器 API 变更**（Blender 5.0+）：
  - `scene.node_tree` 已移除，改用 `scene.compositing_node_group` 与 `NodeGroupOutput` + 接口定义；`AlphaOver` 节点使用 `Straight Alpha` 输入口替代旧版 `use_premultiply`。相关适配封装在 `source/core.py` 的 `get_scene_compositor_tree()`、`get_compositor_output_socket()` 与 `setup_alpha_over_node()`。
- **扩展 ID 命名约束**：
  - `source/blender_manifest.toml` 中的 `id` 会直接映射为 Python 模块名（`bl_ext.user_default.<id>`），必须是合法 Python 标识符（只能含字母、数字与下划线，不能使用连字符 `-`），否则 `blender -c extension build` 直接报错。

## 2. 扩展冲突与替代安装经验

- 本仓库扩展 `id = "openvat_extended"` 安装于 `user_default` 仓库，但为了兼容既有 `.blend` 场景的 `Scene.vat_settings` / `vat_anim_data` 与脚本算子名，保留了与官方 `blender_org.openvat` 相同的 RNA 名称。
- 若本机同时启用官方原版 `bl_ext.blender_org.openvat` 与本扩展，启动时会出现类重复注册覆盖警告，退出时原版注销会抛出 `RuntimeError: missing bl_rna attribute`。**使用本扩展替代原版时，必须在 Blender 扩展管理中禁用原版 `OpenVAT`。**

## 3. UI 校验与运行期踩坑记录

- **未保存 `.blend` 的 `//` 相对路径陷阱**：
  - 当工程尚未保存（`bpy.data.filepath == ""`）且输出目录设为 `//` 时，`bpy.path.abspath("//")` 返回空字符串，`Path("")` 会误解析为 Blender 进程工作目录（`is_dir() == True`），导致尝试写入 Program Files 报错或打开错误目录。
  - 已在 `source/operators.py` 的 `_resolve_output_dir()` 中显式拦截未保存工程的 `//` 路径。
- **自定义代理（`SELECTED_OBJECT`）与修改器兼容**：
  - 不能在 `poll()` 中比较原始 `proxy.data.vertices` 与 `active.data.vertices`，否则会误拦截带修改器（如 Subsurf / Mirror / Geometry Nodes）且求值后顶点数一致的合法代理。
  - 现行方案为 `poll()` 仅做 O(1) 的双网格选中校验，在 `execute()` 求值生成 `_ovbake` 后再比对真实顶点数，不匹配时报错并自动回滚清理临时对象与临时场景。
- **非物体模式调用崩溃**：
  - `core.create_geo_nodes_bake()` 调用了仅在物体模式下可用的复制/合并算子；已在 `validate_encode_state()` 中增加 `context.mode != "OBJECT"` 拦截并置灰按钮。
- **多行分辨率超限返回 `None`**：
  - 当顶点数与帧数乘积超出 `8192×8192` 多行约束时，`calculate_optimal_vat_resolution()` / `calculate_packed_vat_resolution()` 会返回 `None`；现已通过 `compute_vat_resolution()` 统一接管并给出明确 UI 报错。

## 4. 上游遗留缺陷与性能优化备忘（待下一阶段架构重构解决）

1. **`rip_edges=True` 顶点数失配缺陷（已修复）**：
   - 原版在创建引用源对象的 `_ovbake` 修改器之后才对 `obj.data` 执行 BMesh 拆边，导致求值网格顶点数与贴图宽度失配。现已改在 `_ovbake` 几何节点树末端接入 `GeometryNodeSplitEdges`（按 `sharp_edge OR sharp_face` 逐帧动态拆边），使代理网格、贴图宽度与导出网格拓扑完全同步且不改动源网格。
2. **EEVEE 逐帧渲染与磁盘回读瓶颈（已修复）**：
   - 现已替换为单遍 `depsgraph + eval_obj.data` 零深拷贝采集与全程 `float32` 原地编码写图，6 档基准提速 **44× ~ 241×**。
3. **纯 Python 逐点极值统计与 UI 重绘开销（已修复）**：
   - 现已统一改为 `foreach_get` + `numpy` 向量化读取，且无修改器时 `get_virtual_ripped_vertex_count()` 直接 O(1) 读取 `len(obj.data.loops)`。
4. **`create_uv_map` 倒序索引耦合（已通过 `UVLayout` 契约解耦）**：
   - `source/core/contracts.py` 中的 `UVLayout.vertex_order` 显式区分 `"reversed"`（OpenVAT 原版解码节点）与 `"ascending"`（未来 UE4 VAT 3.0 等标准引擎协议），UV 写入与画布排布共享同一份契约。
