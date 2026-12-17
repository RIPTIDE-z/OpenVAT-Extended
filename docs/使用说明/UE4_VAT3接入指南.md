# UE4 / UE5 VAT 3.0（Soft Body Deformation）接入指南

本插件内置 `UE4/UE5 VAT 3.0 (Soft Body)`（协议标识 `ue_vat3_sbd`），直接对齐当前项目 UE4 母材质 `M_SBD_VAT`、全部上线 `M_SBD_VAT_*` 实例与 SideFX Houdini VAT 3.0 `MF_VAT_SoftBodyDeformation` 规范，配套零 GPL 耦合的参数化导入脚本 `scripts/ue_import_vat.py`。

---

## 1. 当前默认参数总览与设计意义（开箱即用）

安装插件后，**所有默认参数均已按项目上线资产与母材质规范预设完毕**，常规资产只需选中源网格、设置帧范围与输出目录即可直接烘焙：

| 面板参数 | 默认值 | 参数作用 | 为何采用该默认值（项目实测依据） |
| --- | --- | --- | --- |
| **编码协议** (`vat_protocol`) | `UE4/UE5 VAT 3.0（软体/形变）` | 决定坐标系、UV 排布、像素格式与清单格式 | 直接输出 UE 左手厘米 `(x, -y, z) * unit_scale`、正序 `ascending` + 帧交错 `frame_major`、固定 `UV1` 与 `*.vat.json`，零转换接入 UE4/UE5 |
| **UE 法线模式** (`ue_normal_mode`) | `四元数旋转贴图（双张贴图）` | 输出 `*_pos` + `*_rot`（RGBA 单位四元数），还是把 10-bit 压缩法线塞入 `Position.A` | 对齐项目母材质 `M_SBD_VAT` 默认开关（`Use Compressed Normals = False`、`Compressed Normals Are in Position Alpha = False`、`Support Surface Normal Maps = True`）以及线上 `Lottery024_Cloth` 双图资产，完整保留 TBN 旋转与表面法线贴图支持；若追求极限单贴图省显存可切为 `压缩法线写入 Alpha` |
| **UE 贴图排布** (`ue_layout_mode`) | `定宽 CustomSize（推荐，1024）` | 控制贴图宽高计算与折行方式 | 对齐项目全部 8 张上线 VAT 贴图（`1024×122/183/244/366`）：宽度上限固定 1024、高度精确等于 `帧数 × 折行数`（`v_pad = 1.0`，**相比 2 的幂 POT 可节省 30%~50% 显存**），并在贴图名自动附加 `_CustomSize` 标记以豁免项目 UE `AssetCheck` 的 POT 检查；若其他项目未配置 `CustomSize` 豁免，可切至 `2 的幂（POT 多行折行）` |
| **最大贴图宽度** (`ue_target_width`) | `1024` | `CustomSize` 模式下每行最多容纳的顶点数 | 与项目上线 Houdini VAT 3.0 资产的 `target_texture_size = 1024` 保持一致，在显存局部性与折行数间最均衡 |
| **帧间插值** (`ue_interframe_interpolation`) | **开启（`True`）** | 控制写入 `*.vat.json` 的材质静态开关 `Interframe Interpolation` | 项目全部 15 个上线 `M_SBD_VAT_*` 实例均显式开启了帧间插值，允许以 `20~30 FPS` 烘焙大幅缩减贴图高度，同时在 60/120 FPS 引擎帧率下保持丝滑过渡；逐帧硬切特效可手动关闭 |
| **网格内嵌 Bounds 三角形** (`ue_embed_bounds_geo`) | **开启（`True`）** | 在静态网格末尾追加 2 个极小角点三角形（Blender `VAT_UV=(0, 0)` → UE `UV1.y=1.0 >= 0.9` 自动塌缩隐藏） | 对齐母材质与全部上线实例的 `Support Legacy Parameters and Instancing = False`，让静态网格自带 `LocalObjectBounds` 元数据（帧数、折行数、HDR 标志与 U/V 占比），无需在材质实例中手工维护 6 个 Legacy Bounds 标量，且原生兼容 GPU Instancing |
| **UE 单位缩放** (`ue_unit_scale`) | `100.0` | Blender 米制到 Unreal 厘米制的位移缩放倍率 | Blender 默认 `1 单位 = 1 米`，UE 为 `1 单位 = 1 厘米`，`100.0` 与 FBX 导出单位完全一致（内嵌 Bounds 自动按 `100.0 * scene.unit_settings.scale_length` 同步缩放） |
| **贴图格式** (`image_format`) | `EXR16` | 输出贴图位深与压缩 | 输出 16 位半浮点 ZIP 压缩 OpenEXR，对应 UE `TC_HDR`，无需 `[0, 1]` 重映射且无整数台阶；全部上线项目资产均为 `EXR16` `TC_HDR`。移动端无浮点贴图需求时可切 `PNG16`（自动走 LDR 重映射） |
| **模型格式** (`mesh_format`) | `FBX (.fbx)` | 静态参考模型文件格式 | UE4/UE5 静态网格管线标准格式，完整保留 `UV0`、`UV1 (VAT_UV)` 与自定义拆分法线 |
| **静态参考形态** (`proxy_method`) | `起始帧` | 位移贴图零点基准姿态 | 第 1 帧位移全为 `0`，静态预览姿态与动画起手帧一致，最符合破碎/布料资产制作习惯 |
| **坐标空间** (`vat_transform`) | `物体局部` | 是否把物体级世界位移/旋转一并烘入贴图 | 默认仅编码骨骼/形变局部动画，便于关卡设计师在 UE 场景中自由摆放、旋转和复用同一资产；若动画由物体自身位置/旋转关键帧驱动，切为 `世界空间` |
| **清理多余网格数据** (`clean_mesh`) | **开启（`True`）** | 导出前剔除静态代理网格的骨骼顶点组、形态键与顶点色 | 静态 VAT 模型在 UE 中不再需要蒙皮权重与形态键，剔除后可显著减小 FBX 体积（源模型不受影响） |
| **按硬边拆点保法线** (`rip_edges`) | **关闭（`False`）** | 按 `sharp_edge OR sharp_face` 逐帧实时拆边 | 默认关闭避免无谓增加布料/有机网格顶点数；**硬表面或破碎碎片资产请开启**以保留锐利切面法线 |
| **自动播放** (`Auto Playback`) | 未添片段时 **`True`** | 写入 `*.vat.json` 的播放模式开关 | 未在 **动画片段** 面板添加条目时默认 `True`（与 `M_SBD_VAT` 及全部循环飘带/布料实例一致）；若为一次性破碎动画，可在动画片段中取消勾选 `循环播放`，清单会自动改为 `False` 并通过 `Display Frame` 控制停帧 |

---

## 2. 导出产物清单（`<名称>_vat/`）

以目标物体 `RibbonA`、默认参数为例：

- `RibbonA.fbx`：静态参考模型（`UV0` 为原始材质 UV，`UV1` 固定为 `VAT_UV`，末尾内嵌 2 个自动隐藏的 Bounds 角点三角形）
- `RibbonA_CustomSize_pos.exr`：位置位移贴图（宽 `<= 1024`、高 `= 帧数 × 折行数`、`v_pad = 1.0`；压缩法线模式下为 RGBA，Alpha 存 10-bit Lambert 法线）
- `RibbonA_CustomSize_rot.exr`：仅四元数模式生成，RGBA 存绝对局部 TBN 单位四元数 `(qx, qy, qz, qw)`
- `RibbonA.vat.json`：自描述元数据清单，记录坐标系、贴图分辨率、`num_rows`、`u_pad`/`v_pad`、正负 Bounds 扩展、动画片段、UE 预设开关与离线首/中/尾帧半精度仿真误差

> 若将 **UE 贴图排布** 切为 `2 的幂（POT 多行折行）` 或 `单行排布`，贴图名不附加 `_CustomSize`（输出 `<名称>_pos.exr` / `<名称>_rot.exr`）。

---

## 3. 在 UE4 / UE5 中一键导入与验收

`scripts/ue_import_vat.py` 是**完全独立**的 Unreal Python 脚本（不引用 `source/` 与 `bpy`，仅消费 `*.vat.json`，不含任何硬编码项目路径或母材质路径）。

在 Unreal 编辑器 Python 控制台或自动化脚本中执行：

```python
import sys
sys.path.insert(0, r"F:/Blender/openvat/scripts")
import ue_import_vat

report = ue_import_vat.import_vat_asset(
    vat_json_path=r"F:/Exports/RibbonA_vat/RibbonA.vat.json",
    dest_content_folder="/Game/VFX/VAT/RibbonA",
    parent_material_path="/Game/ArtResourceHD/MaterialLibrary/Effect/Master/M_SBD_VAT",
)

print("ALL PASS:", report["passed"])
for check in report["checks"]:
    print(f"[{'PASS' if check['passed'] else 'FAIL'}] {check['name']}: {check['detail']}")
```

### 导入脚本自动完成的动作

1. **静态网格（`SM_<名称>`）**
   - 关闭 `Convert Scene`（确保 Blender 导出的 FBX 按精确 `(x, -y, z) * 100` 坐标导入，不发生 Y/Z 轴交换）
   - 启用全精度 UV / 高精度切线基，关闭 `Generate Lightmap UVs`、`Remove Degenerates`、`Recompute Normals/Tangents`
   - 自动设置正负 Bounds 扩展：在 **HDR + 内嵌 Bounds** 模式下向上对齐到 `10 cm` 整数倍，既防视锥剔除又绝不破坏 `LocalObjectBounds` 小数位元数据；**LDR + 内嵌 Bounds** 模式下保持 `0` 以避免改变重映射跨度
2. **贴图（`T_<贴图文件名>`）**
   - 强制 `sRGB = False`、`Filter = TF_NEAREST`、`MipGen = TMGS_NO_MIPMAPS`、`AddressX/Y = TA_Clamp`、`NeverStream = True`、`CompressionNoAlpha = False`
   - HDR 设为 `TC_HDR`，LDR 设为 `TC_VECTOR_DISPLACEMENTMAP`
3. **材质实例（`MI_<名称>`）**
   - 基于调用方传入的 `parent_material_path` 创建/更新 `MaterialInstanceConstant`（**绝不修改父材质**）
   - 自动绑定 `Position Texture` / `Rotation Texture`、写入 `Houdini FPS` / `Display Frame` / 6 轴 Legacy Bounds 与静态开关，并赋给静态网格 0 号材质槽
4. **编辑器内自动验收**
   - 校验贴图设置、静态网格 UV 通道数（`>= 2`）、材质实例贴图绑定与静态网格材质槽赋值
   - 读取 UE4/UE5 实际生成的 `StaticMesh.get_bounding_box()`，运行与 `MF_VAT_SoftBodyDeformation` 完全一致的公式，核对还原出的 `is_hdr`、`num_rows`、`num_frames`、`u_pad`、`v_pad` 与清单完全匹配

---

## 4. 常见注意事项

- **一次性破碎 vs 循环动画**：未在 **动画片段** 面板添加条目时，`*.vat.json` 默认 `Auto Playback = True`；若添加动画片段且取消勾选 `循环播放`，清单自动将 `Auto Playback` 设为 `False`；也可在调用 `import_vat_asset(..., auto_playback=True/False)` 时显式覆写。
- **含 N-gon 网格与表面法线贴图**：在 `QUATERNION` 模式下，若网格包含 5 边以上 N-gon，采集层会自动回退到拓扑边向量构造切线（零崩溃且满足刚体碎片旋转）；如需在 UE 中精准叠加基于 UV0 的表面法线贴图，建议导出前对模型做三角化处理以获得 MikkTSpace 切线。
- **安全与路径约束**：`scripts/ue_import_vat.py` 会强制校验 `*.vat.json` 中引用的模型/贴图文件必须严格位于清单同目录之内（拦截 `..` 路径穿越），且 `dest_content_folder` 必须位于 `/Game/` 之下。
- **母材质表面法线混用提示**：若目标母材质（例如未修改的 `M_SBD_VAT`）将未连接的表面法线贴图与世界法线直接输入 `BlendAngleCorrectedNormals`，该问题属于引擎母材质连线逻辑，需要在材质侧单独排查，导入脚本不会改动母材质。
