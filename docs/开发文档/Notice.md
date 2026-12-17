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

1. **`rip_edges=True` 顶点数失配缺陷**：
   - `operators.py` 在创建引用源对象的 `_ovbake` 修改器之后才对 `obj.data` 执行 `utils.rip_hard_edges(obj)`；求值网格仍保持源对象拆边前顶点数，但贴图宽度按拆边后顶点数计算，造成网格与贴图失配。当前建议先对源网格手动 `Edge Split` 再关闭此选项烘焙。
2. **EEVEE 逐帧渲染与磁盘回读瓶颈**：
   - `core.py` 每帧执行 `bpy.ops.render.render(write_still=True)` + 写盘 + `img.reload()` + 合成器 `AlphaOver`，120 帧 `SEPARATE` 模式需渲染写盘 240+ 次（耗时约 27 秒）。后续切至 `depsgraph + numpy` 内存直接采集写图后可压至 1 秒以内并消除半精度往返损失。
3. **纯 Python 逐点极值统计与 UI 重绘开销**：
   - `utils.py` 中 `get_geometry_nodes_data()` 逐点构造 Python 列表并全帧缓存在字典中；`panels.py` 展开“预估分辨率与顶点数”时每次重绘均调用 `eval_obj.to_mesh()`。改用 `foreach_get` + `numpy` 流式归约与按需缓存即可消除这两处瓶颈。
4. **`create_uv_map` 倒序索引耦合**：
   - `core.py` 的 `create_uv_map()` 按原始顶点索引倒序写 `VAT_UV`，仅用于匹配 `vat_node_groups.blend` 中的 `ov_calculate-position-vs`；切换到自研采集管线时须统一改为正序并确保拓扑同源。
