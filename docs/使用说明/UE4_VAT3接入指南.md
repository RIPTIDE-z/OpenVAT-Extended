# UE4 / UE5 VAT 3.0（Soft Body Deformation）接入指南

本插件内置 `UE4/UE5 VAT 3.0 (Soft Body)`（协议标识 `ue_vat3_sbd`），面向 Unreal Engine 4/5 中对齐 SideFX Houdini VAT 3.0 `MF_VAT_SoftBodyDeformation` 的着色器管线，配套独立参数化导入脚本 `scripts/ue_import_vat.py`。

---

## 1. 在 Blender 中烘焙 UE VAT 3.0 资产

插件默认参数已直接对齐当前项目母材质 `M_SBD_VAT` 与 UE 资产规范（开箱即用，无需手动切换）：

| 面板参数 | 默认值 | 说明 |
| --- | --- | --- |
| 编码协议 | `UE4/UE5 VAT 3.0（软体/形变）` | 自动将 Blender 右手米制转换为 UE 左手厘米 `(x, -y, z) * unit_scale`，并将 `VAT_UV` 固定写入 `UV1`（`TexCoord[1]`） |
| UE 法线模式 | `四元数旋转贴图（双张贴图）` | 对齐 `M_SBD_VAT` 默认开关（`Use Compressed Normals = False`、`Support Surface Normal Maps = True`）；也可按需切换为单张 RGBA `压缩法线写入 Alpha` |
| UE 单位缩放 | `100.0` | 默认米转厘米；若源资产本身按厘米建模，可按需调整 |
| 网格内嵌 Bounds 三角形 | **开启** | 对齐 `M_SBD_VAT` 默认 `Support Legacy Parameters and Instancing = False`，在静态网格末尾追加 2 个自动隐藏的角点三角形承载 `LocalObjectBounds` |
| 单行排布 (`Use Single Row`) | **关闭** | 默认输出 2 的幂（POT）多行贴图（如 `512×512`），直接通过 UE 资产规范的 POT / 4 的倍数检查 |
| 贴图格式 | `EXR16` | 走 HDR 无重映射高精度流程（`TC_HDR`）；如需移动端 LDR 可切为 `PNG16` |
| 按硬边拆点保法线 | 关闭（破碎模型建议开启） | 在几何节点求值末端实时按硬边拆点，确保每帧顶点数恒定 |

### 导出产物清单（`<名称>_vat/`）

- `<名称>.fbx`：静态参考模型（`UV0` 为原始材质 UV，`UV1` 固定为 `VAT_UV`，若勾选内嵌 Bounds 则包含 2 个隐藏角点三角形）
- `<名称>_pos.exr`（或 `.png`）：位置位移贴图（压缩法线模式下为 RGBA，Alpha 为 10-bit Lambert 法线）
- `<名称>_rot.exr`（或 `.png`）：仅在四元数模式下生成，RGBA 存储绝对局部 TBN 四元数 `(qx, qy, qz, qw)`
- `<名称>.vat.json`：自描述元数据清单，记录坐标系、贴图分辨率、`num_rows`、`u_pad`/`v_pad`、正负 Bounds 扩展、动画片段与离线首/中/尾帧解码自检误差

---

## 2. 在 UE4 / UE5 中一键导入与验收

`scripts/ue_import_vat.py` 是**完全独立**的 Unreal Python 脚本（不引用 `source/` 与 `bpy`，仅消费 `*.vat.json`，不含任何硬编码项目路径或母材质路径）。

在 Unreal 编辑器 Python 控制台或自动化脚本中执行：

```python
import sys
sys.path.insert(0, r"F:/Blender/openvat/scripts")
import ue_import_vat

report = ue_import_vat.import_vat_asset(
    vat_json_path=r"F:/Exports/GardenerGlass_vat/GardenerGlass.vat.json",
    dest_content_folder="/Game/VFX/VAT/GardenerGlass",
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
2. **贴图（`T_<名称>_pos` / `T_<名称>_rot`）**
   - 强制 `sRGB = False`、`Filter = TF_NEAREST`、`MipGen = TMGS_NO_MIPMAPS`、`AddressX/Y = TA_Clamp`、`NeverStream = True`、`CompressionNoAlpha = False`
   - HDR 设为 `TC_HDR`，LDR 设为 `TC_VECTOR_DISPLACEMENTMAP`
3. **材质实例（`MI_<名称>`）**
   - 基于调用方传入的 `parent_material_path` 创建/更新 `MaterialInstanceConstant`（**绝不修改父材质**）
   - 自动绑定 `Position Texture` / `Rotation Texture`、写入 `Houdini FPS` / `Display Frame` / 6 轴 Legacy Bounds 与对应 Static Switch，并赋给静态网格 0 号材质槽
4. **编辑器内自动验收**
   - 校验贴图设置、静态网格 UV 通道数（`>= 2`）、材质实例贴图绑定
   - 读取 UE4/UE5 实际生成的 `StaticMesh.get_bounding_box()`，运行与 `MF_VAT_SoftBodyDeformation` 完全一致的公式，核对还原出的 `is_hdr`、`num_rows`、`num_frames` 与清单完全匹配

---

## 3. 常见注意事项

- **一次性破碎 vs 循环动画**：若在 Blender **动画片段** 面板取消勾选 `循环播放`，导出清单会自动将 `Auto Playback` 设为 `False`，导入后在蓝图/材质实例中驱动 `Display Frame` 即可停帧与单次播放；也可在调用 `import_vat_asset(..., auto_playback=True/False)` 时显式覆写。
- **UE 资产规范（POT / 4 的倍数）**：部分项目的 UE `AssetCheck` 会拦截非 2 的幂或非 4 倍数尺寸的贴图，建议导出 UE 资产时关闭 **单行排布**，使用 2 的幂多行排布。
- **母材质表面法线混用提示**：若目标母材质（例如未修改的 `M_SBD_VAT`）将未连接的表面法线贴图与世界法线直接输入 `BlendAngleCorrectedNormals`，该问题属于引擎母材质连线逻辑，需要在材质侧单独排查，导入脚本不会改动母材质。
