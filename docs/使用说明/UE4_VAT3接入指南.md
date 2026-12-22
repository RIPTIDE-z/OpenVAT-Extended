# UE4 / UE5 VAT 3.0（Soft Body Deformation）接入指南

本指南以项目 UE4 的 `M_SBD_VAT` 为例。Blender 端选择 `ue_vat3_sbd`，用独立脚本 `scripts/ue_import_vat.py` 导入 FBX、位移图和可选的旋转图。UE5 有兼容分支，仍需在目标版本验证 FBX 导入、材质参数和渲染结果。

---

## 1. 当前默认参数总览与设计意义（开箱即用）

常规骨骼或形变动画选中源网格、设置帧范围和输出目录即可烘焙。如果动画来自物体本身的移动、旋转或缩放，请切换到“世界空间”。全部模式均要求动画期间顶点及其对应关系稳定。

| 面板参数 | 默认值 | 参数作用 | 为何采用该默认值（项目实测依据） |
| --- | --- | --- | --- |
| **编码协议** (`vat_protocol`) | `UE4/UE5 VAT 3.0（软体/形变）` | 决定坐标系、UV 排布、像素格式与清单格式 | 直接输出 UE 左手厘米 `(x, -y, z) * unit_scale`、正序 `ascending` + 帧交错 `frame_major`、固定 `UV1` 与 `*.vat.json`，零转换接入 UE4/UE5 |
| **UE 法线模式** (`ue_normal_mode`) | `四元数旋转贴图（双张贴图）` | 输出 `*_pos` + `*_rot`（RGBA 单位四元数），还是把 10-bit 压缩法线塞入 `Position.A` | 对齐项目母材质 `M_SBD_VAT` 默认开关（`Use Compressed Normals = False`、`Compressed Normals Are in Position Alpha = False`、`Support Surface Normal Maps = True`）以及线上 `Lottery024_Cloth` 双图资产，完整保留 TBN 旋转与表面法线贴图支持；若追求极限单贴图省显存可切为 `压缩法线写入 Alpha` |
| **UE 贴图排布** (`ue_layout_mode`) | `CustomSize` | 高度为帧数 × 每帧行数 | 没有高度填充，但末行可能有空列。1,025 点 × 100 帧时，1024×200 比自动 POT 的 256×512 多 56.25% 像素。要减少占用可选自动最少像素；项目要求 POT 时显式选 POT |
| **最大贴图宽度** (`ue_target_width`) | `1024` | 每行最多容纳的顶点数 | 与项目已有的飘带资产一致。实际宽度不超过顶点数 |
| **帧间插值** (`ue_interframe_interpolation`) | **开启** | 写入 `Interframe Interpolation` | 与已核对的飘带实例一致。材质在相邻样本之间过渡，增加采样成本；不会自动改变烘焙帧数。需要逐帧硬切时关闭 |
| **网格内嵌 Bounds 三角形** (`ue_embed_bounds_geo`) | **开启** | 末尾增加两个三角形，Blender `VAT_UV=(0,0)`，UE `UV1.y=1` | 项目材质隐藏这两个面，并从局部包围盒读取排布。实例化或改变 Bounds 时需要复测；不能直接改变 LDR 解码范围 |
| **UE 单位缩放** (`ue_unit_scale`) | `100.0` | 每米对应的 UE 位移单位 | 有单位制时乘场景 `scale_length`，无单位制时按米。厘米场景默认倍率为 1，不要再把 100 改成 1。手动改倍率只影响位移，不改变 FBX 几何尺寸 |
| **贴图格式** (`image_format`) | `EXR16` | 16 位半浮点 ZIP 压缩 OpenEXR | 对应 `TC_HDR`，无需位置重映射。位移分量超过 ±65504 cm 时拒绝写入。EXR32 文件精度不代表平台采样精度 |
| **模型格式** (`mesh_format`) | `FBX (.fbx)` | 静态参考模型文件格式 | UE4/UE5 静态网格管线标准格式，完整保留 `UV0`、`UV1 (VAT_UV)` 与自定义拆分法线 |
| **静态参考形态** (`proxy_method`) | `起始帧` | 位移贴图零点基准姿态 | 第 1 帧位移全为 `0`，静态预览姿态与动画起手帧一致，最符合破碎/布料资产制作习惯 |
| **坐标空间** (`vat_transform`) | `物体局部` | 是否把物体级世界位移/旋转一并烘入贴图 | 默认仅编码骨骼/形变局部动画，便于关卡设计师在 UE 场景中自由摆放、旋转和复用同一资产；若动画由物体自身位置/旋转关键帧驱动，切为 `世界空间` |
| **清理多余网格数据** (`clean_mesh`) | **开启（`True`）** | 导出前剔除静态代理网格的骨骼顶点组、形态键与顶点色 | 静态 VAT 模型在 UE 中不再需要蒙皮权重与形态键，剔除后可显著减小 FBX 体积（源模型不受影响） |
| **按硬边拆点保法线** (`rip_edges`) | **关闭（`False`）** | 按 `sharp_edge OR sharp_face` 逐帧实时拆边 | 默认关闭避免无谓增加布料/有机网格顶点数；**硬表面或破碎碎片资产请开启**以保留锐利切面法线 |
| **自动播放** (`Auto Playback`) | 无片段或全部循环时开启 | 控制整张贴图的播放模式 | 任一片段取消循环时默认手动驱动。清单中的片段是元数据，不会自动生成多条播放轨道 |

---

## 2. 导出产物清单（`<名称>_vat/`）

以目标物体 `RibbonA`、默认参数为例：

- `RibbonA.fbx`：静态参考模型（`UV0` 为原始材质 UV，`UV1` 固定为 `VAT_UV`，末尾内嵌 2 个自动隐藏的 Bounds 角点三角形）
- `RibbonA_CustomSize_pos.exr`：位置位移贴图（宽 `<= 1024`、高 `= 帧数 × 折行数`、`v_pad = 1.0`；压缩法线模式下为 RGBA，Alpha 存 10-bit Lambert 法线）
- `RibbonA_CustomSize_rot.exr`：仅四元数模式生成，RGBA 存绝对局部 TBN 单位四元数 `(qx, qy, qz, qw)`
- `RibbonA.vat.json`：记录实际起止帧、帧数、帧率、参考姿态、布局、Bounds、动画片段、预设及按文件位深仿真的抽检误差。`sampled_frames` 是从 1 开始的相对帧；`max_position_error_cm` 是抽检的最大分量误差，不是全动画误差上限。

> 若将 **UE 贴图排布** 切为 `2 的幂（POT 多行折行）` 或 `单行排布`，贴图名不附加 `_CustomSize`（输出 `<名称>_pos.exr` / `<名称>_rot.exr`）。

---

## 3. 在 UE4 / UE5 中一键导入与验收

`scripts/ue_import_vat.py` 是**完全独立**的 Unreal Python 脚本（不引用 `source/` 与 `bpy`，仅消费 `*.vat.json`，不含任何硬编码项目路径或母材质路径）。

图形入口：在 UE 的 **File → Execute Python Script** 运行该脚本。选择 `.vat.json` 和 `/Game` 下的目标目录。勾选创建材质实例后，在材质树中搜索并选择 `M_SBD_VAT`。不勾选时仅导入模型和贴图，不创建材质，也不将清单里的 Legacy 参数当成材质实测结果。弹窗支持按清单、自动循环或手动驱动。

窗口由编辑器 Python 自带的 Tk 在后台线程显示，不抢编辑器焦点，也不进入编辑器自己的消息循环。导入、读材质和原生文件框都排到 Slate 刷新结束之后再执行。引擎没有该回调时窗口不会打开，请改用下面的接口。执行这些操作期间，窗口会暂时不刷新。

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

写入 Content 前先检查清单、FBX 和贴图格式、尺寸、材质参数及重名资产。新包还会核对 `_openvat.files` 中的 SHA-256 摘要，避免意外混入其他批次。旧包没有摘要时只能验证文件头和元数据。请不要把只导出贴图的清单和之前生成的模型手动拼成一批。

1. **静态网格（`SM_<名称>`）**
   - 关闭 `Convert Scene`，沿用本项目 UE4 验证过的 FBX 轴向。模型以清单中的 `fbx_unit_scale` 换算。
   - 启用全精度 UV / 高精度切线基，关闭 `Generate Lightmap UVs`、`Remove Degenerates`、`Recompute Normals/Tangents`
   - 自动设置正负 Bounds 扩展：在 **HDR + 内嵌 Bounds** 模式下向上对齐到 `10 cm` 整数倍，既防视锥剔除又绝不破坏 `LocalObjectBounds` 小数位元数据；**LDR + 内嵌 Bounds** 模式下保持 `0` 以避免改变重映射跨度
2. **贴图（`T_<贴图文件名>`）**
   - 强制 `sRGB = False`、`Filter = TF_NEAREST`、`MipGen = TMGS_NO_MIPMAPS`、`AddressX/Y = TA_Clamp`、`NeverStream = True`、`CompressionNoAlpha = False`
   - HDR 采用 `TC_HDR`。PNG 的文件位深不能保证平台采样位深；尤其要避免将 10 位法线压缩为 8 位 Alpha。生产优先使用双 EXR16。
3. **材质实例（`MI_<名称>`）**
   - 基于调用方传入的 `parent_material_path` 创建/更新 `MaterialInstanceConstant`（**绝不修改父材质**）
   - 自动绑定 `Position Texture` / `Rotation Texture`，写入 `Houdini FPS`、`Display Frame`、`Playback Speed`、适用的 Bounds 与静态开关。默认给所有材质槽赋同一实例；多材质资产可用 `assign_material=False` 保留手工分配流程。
4. **编辑器内自动验收**
   - 校验贴图设置、静态网格 UV 通道数（`>= 2`）、材质实例贴图绑定与静态网格材质槽赋值
   - 从实际网格包围盒或材质的 Legacy 标量解码，核对帧数、行数及像素误差。无法读取必要属性时报告 `UNVERIFIED`，不能当作成功。只有验收通过才保存；检查 `save_status` 与 `save_results`。UE 的多资产保存不是原子操作，部分失败时先核对已保存和未保存的资产，不要直接再次覆盖。
   - 默认禁止无提示重导。脚本显式传 `overwrite=True` 或在弹窗确认后，只能覆盖同清单路径、同角色且已标记的资产。旧版无标记资产请导入新目录并核对后迁移。

---

## 4. 常见注意事项

- **循环播放**：选择自动模式后，`Playback Speed` 为倍率，`0.5` 是半速，`2` 是两倍速。`Houdini FPS` 取 Blender 的 `fps / fps_base`。
- **Level Sequence 调速、定格**：选择手动模式。将关卡中的网格组件绑定到序列，在材质参数轨上为 `Display Frame` 添加从 `1` 到 `frame_count` 的线性关键帧。150 帧、30 FPS 的原速末键在第 149 个帧间隔，播放区间终点须晚于末键。拉开键距即可减速；不要超过 150，避免回绕。将区段的 `When Finished` 设为 `Keep State`，关闭播放器强制恢复状态，检查退出序列及实际游戏播放。导入器不会修改现有关卡或自动创建序列。
- **含 N-gon 网格与表面法线贴图**：在 `QUATERNION` 模式下，若网格包含 5 边以上 N-gon，采集层会自动回退到拓扑边向量构造切线（零崩溃且满足刚体碎片旋转）；如需在 UE 中精准叠加基于 UV0 的表面法线贴图，建议导出前对模型做三角化处理以获得 MikkTSpace 切线。
- **安全与路径约束**：`scripts/ue_import_vat.py` 会强制校验 `*.vat.json` 中引用的模型/贴图文件必须严格位于清单同目录之内（拦截 `..` 路径穿越），且 `dest_content_folder` 必须位于 `/Game/` 之下。
- **母材质表面法线混用提示**：若目标母材质（例如未修改的 `M_SBD_VAT`）将未连接的表面法线贴图与世界法线直接输入 `BlendAngleCorrectedNormals`，该问题属于引擎母材质连线逻辑，需要在材质侧单独排查，导入脚本不会改动母材质。
