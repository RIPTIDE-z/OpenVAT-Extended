"""安全边界、健壮性与高风险缺陷回归验证 - 在后台 Blender 中测试真实易踩坑场景

测试目的:
    1. 时间轴停在末帧时以 START_FRAME 烘焙, 静态代理必须严格冻结在第 1 帧且结束后恢复原帧
    2. 开启 rip_edges=True 烘焙平直着色硬边立方体, 拆边顶点数 (24) 与贴图宽度一致且不改动源模型
    3. 烘焙与异常清理绝不误删用户场景中 0 引用的孤立材质/网格/图像/节点组
    4. 含路径穿越与 Windows 非法字符的物体名被安全清洗, 输出严格限制在导出目录内
    5. 动画期间顶点数动态变化 (动态细分) 时抛出清晰错误并完整回滚
    6. 嵌套子集合合并烘焙时不破坏大纲层级、不把子集合重复链接到场景根部
    7. 带修改器的自定义代理按求值后顶点数正确配对
    8. 静止零位移网格 + 单帧范围 + 重复烘焙 + 源模型数据保护 (顶点组/形态键/顶点色)

运行方式 (仓库根目录):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_robustness.py
"""

import json
import shutil
import sys
from pathlib import Path

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness


def _load_exr(path):
    """读取磁盘 EXR 为 shape=(H, W, 4) float32 数组并释放临时 Image 数据块"""
    img = bpy.data.images.load(str(path), check_existing=False)
    img.use_half_precision = False
    try:
        w, h = img.size
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        return buf.reshape((h, w, 4))
    finally:
        bpy.data.images.remove(img)


def case_start_frame_proxy_when_timeline_on_last_frame():
    """时间轴停在第 10 帧时以 START_FRAME 烘焙, 基准代理必须冻结在第 1 帧且结束后恢复第 10 帧"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_start_frame")
    try:
        harness.create_animated_grid("FrameOrderGrid", cuts=3, frames=10)
        # 故意把时间轴停在末帧 (第 10 帧), 验证不会用 frame_current= 漏掉 depsgraph 刷新
        scene.frame_set(10)
        s.vat_output_directory = str(out_dir)
        s.proxy_method = "START_FRAME"
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = "NONE"
        s.image_format = "EXR32"
        s.no_remap = True
        s.export_mesh = False
        s.use_single_row = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("末帧起烘返回 FINISHED", res == {"FINISHED"})
        harness.check("烘焙结束后恢复用户原帧 (第 10 帧)", scene.frame_current == 10)

        pix = _load_exr(out_dir / "FrameOrderGrid_vat" / "FrameOrderGrid_vat.exr")
        # 第 1 帧在顶行 y=h-1, 相对起始帧位移必须全为 0; 末帧在底行 y=0, Z 位移应接近 1.0
        f1_err = float(np.abs(pix[-1, :, :3]).max())
        f10_z = float(pix[0, :, 2].mean())
        harness.check("第 1 帧位移全 0 (未错冻第 10 帧)", f1_err < 1e-5, f"f1_err={f1_err:.6f}")
        harness.check("第 10 帧 Z 位移约 +1.0", 0.9 < f10_z < 1.2, f"f10_z={f10_z:.4f}")
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_rip_edges_flat_cube_and_sharp_edges():
    """开启 rip_edges=True 烘焙平直着色立方体, 拆边顶点数与贴图宽度一致且不修改源网格"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_rip_edges")
    try:
        bpy.ops.mesh.primitive_cube_add(location=(0.0, 0.0, 0.0))
        cube = bpy.context.active_object
        cube.name = "HardCube"
        cube.keyframe_insert(data_path="location", frame=1)
        cube.location = (0.0, 0.0, 2.0)
        cube.keyframe_insert(data_path="location", frame=5)
        scene.frame_start = 1
        scene.frame_end = 5

        s.vat_output_directory = str(out_dir)
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = "SEPARATE"
        s.rip_edges = True
        s.image_format = "EXR32"
        s.export_mesh = True
        s.mesh_format = "FBX"
        s.use_single_row = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("rip_edges=True 烘焙硬边立方体返回 FINISHED", res == {"FINISHED"})
        harness.check("源立方体保持 8 顶点未被修改", len(cube.data.vertices) == 8)

        prev = bpy.data.objects.get("HardCube_vat")
        harness.check("预览拆边网格顶点数为 24", prev is not None and len(prev.data.vertices) == 24)

        pos_pix = _load_exr(out_dir / "HardCube_vat" / "HardCube_vat.exr")
        nrm_pix = _load_exr(out_dir / "HardCube_vat" / "HardCube_vnrm.exr")
        harness.check("拆边位置贴图尺寸为 24x5", pos_pix.shape[:2] == (5, 24), str(pos_pix.shape))
        harness.check("拆边法线贴图尺寸为 24x5", nrm_pix.shape[:2] == (5, 24), str(nrm_pix.shape))

        # 拆边后每个顶点法线应为严格坐标轴单位法线 (最大分量绝对值 == 1.0)
        nrm_vec = nrm_pix[-1, :, :3] * 2.0 - 1.0
        axis_align = float(np.abs(nrm_vec).max(axis=-1).min())
        harness.check(
            "拆边后硬边法线保持严格轴向锐利", axis_align > 0.9999, f"min_max={axis_align:.6f}"
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_orphan_user_assets_preserved():
    """烘焙成功与失败清理均不得误删用户场景中的 0 引用孤立数据块, 且不泄漏插件临时数据"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_orphans")
    try:
        # 预先建立 4 类 0 引用用户资产
        orphan_mat = bpy.data.materials.new("UserUnusedMat")
        orphan_mesh = bpy.data.meshes.new("UserUnusedMesh")
        orphan_img = bpy.data.images.new("UserUnusedImg", 4, 4)
        orphan_ng = bpy.data.node_groups.new("UserUnusedNG", "GeometryNodeTree")

        harness.create_animated_grid("OrphanSafeGrid", cuts=2, frames=3)
        meshes_before = len(bpy.data.meshes)
        s.vat_output_directory = str(out_dir)
        s.vat_normal_encoding = "NONE"
        s.image_format = "EXR16"
        s.export_mesh = False

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("烘焙完成", res == {"FINISHED"})
        harness.check("未误删用户孤立材质", orphan_mat.name in bpy.data.materials)
        harness.check("未误删用户孤立网格", orphan_mesh.name in bpy.data.meshes)
        harness.check("未误删用户孤立图像", orphan_img.name in bpy.data.images)
        harness.check("未误删用户孤立节点组", orphan_ng.name in bpy.data.node_groups)
        harness.check(
            "无任何临时 Mesh 数据块泄漏 (仅新增 1 个预览网格)",
            len(bpy.data.meshes) == meshes_before + 1,
            f"before={meshes_before}, after={len(bpy.data.meshes)}",
        )
        harness.check(
            "插件临时 _ovbake_group 已精准清理",
            not any(ng.name.endswith("_ovbake_group") for ng in bpy.data.node_groups),
        )
        harness.check(
            "插件临时 _ovbake 对象已精准清理",
            not any(o.name.endswith("_ovbake") for o in bpy.data.objects),
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_unsafe_object_name_sanitized():
    """含路径穿越与 Windows 非法字符的物体名被安全清洗, 输出严格落在指定目录内"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_unsafe_name")
    try:
        obj = harness.create_animated_grid('..\\../Glass:Shard*?"<>|', cuts=2, frames=3)
        s.vat_output_directory = str(out_dir)
        s.vat_normal_encoding = "NONE"
        s.image_format = "EXR16"
        s.mesh_format = "FBX"
        s.export_mesh = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("非法字符物体名清洗后正常烘焙", res == {"FINISHED"}, f"obj={obj.name}")

        created = list(out_dir.iterdir())
        harness.check(
            "仅在 out_dir 内生成 1 个导出子目录", len(created) == 1 and created[0].is_dir()
        )
        sub = created[0]
        harness.check("导出目录严格位于 out_dir 之内", out_dir.resolve() in sub.resolve().parents)
        harness.check("生成了合法 EXR/FBX/JSON", len(list(sub.glob("*"))) == 3)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_dynamic_topology_fails_cleanly():
    """动画期间顶点数发生动态变化时抛出明确异常并完整回滚, 无临时数据残留"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_dyn_topo")
    try:
        obj = harness.create_animated_grid("DynTopo", cuts=2, frames=4)
        mod = obj.modifiers.new("Subsurf", "SUBSURF")
        mod.levels = 0
        mod.keyframe_insert(data_path="levels", frame=1)
        mod.levels = 1
        mod.keyframe_insert(data_path="levels", frame=3)
        scene.frame_set(1)

        s.vat_output_directory = str(out_dir)
        s.vat_normal_encoding = "NONE"
        s.export_mesh = False

        caught = ""
        try:
            bpy.ops.object.calculate_vat_resolution()
        except RuntimeError as exc:
            caught = str(exc)

        harness.check("动态拓扑触发明确错误拦截", bool(caught), caught[:80])
        harness.check("失败后恢复原帧", scene.frame_current == 1)
        harness.check("失败后无 _ovbake 对象残留", bpy.data.objects.get("DynTopo_ovbake") is None)
        harness.check(
            "失败后无 _ovbake_group 残留",
            not any(ng.name.endswith("_ovbake_group") for ng in bpy.data.node_groups),
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_nested_collection_hierarchy_preserved():
    """目标集合位于嵌套子层级时, 烘焙不得将其重复链接到场景根集合下"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_nested_coll")
    try:
        parent_coll = bpy.data.collections.new("Props")
        child_coll = bpy.data.collections.new("GlassShards")
        scene.collection.children.link(parent_coll)
        parent_coll.children.link(child_coll)

        obj = harness.create_animated_grid("Shard1", cuts=2, frames=3)
        scene.collection.objects.unlink(obj)
        child_coll.objects.link(obj)

        s.vat_output_directory = str(out_dir)
        s.encode_target = "COLLECTION_COMBINE"
        s.vat_collection = child_coll
        s.vat_normal_encoding = "NONE"
        s.export_mesh = False

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("嵌套子集合烘焙成功", res == {"FINISHED"})
        harness.check(
            "子集合未被重复挂到场景根集合",
            child_coll not in set(scene.collection.children),
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_custom_proxy_with_modifier():
    """目标物体与自定义代理均带修改器时, 按求值后顶点数正确配对烘焙"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_mod_proxy")
    try:
        bpy.ops.mesh.primitive_cube_add(location=(0.0, 0.0, 0.0))
        target = bpy.context.active_object
        target.name = "ModTarget"
        t_mod = target.modifiers.new("Subsurf", "SUBSURF")
        t_mod.levels = 1
        target.keyframe_insert(data_path="location", frame=1)
        target.location.z = 1.0
        target.keyframe_insert(data_path="location", frame=4)

        bpy.ops.mesh.primitive_cube_add(location=(0.0, 0.0, 0.0))
        proxy = bpy.context.active_object
        proxy.name = "ModProxy"
        p_mod = proxy.modifiers.new("Subsurf", "SUBSURF")
        p_mod.levels = 1

        scene.frame_start = 1
        scene.frame_end = 4
        harness.select_only([target, proxy], active=target)
        s.vat_output_directory = str(out_dir)
        s.proxy_method = "SELECTED_OBJECT"
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = "NONE"
        s.image_format = "EXR16"
        s.use_single_row = True
        s.export_mesh = False

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("带修改器的自定义代理配对烘焙成功", res == {"FINISHED"})
        pix = _load_exr(out_dir / "ModTarget_vat" / "ModTarget_vat.exr")
        harness.check("贴图宽度等于细分后 26 顶点", pix.shape == (4, 26, 4), str(pix.shape))
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_single_frame_static_and_source_data_intact():
    """单帧零位移静止网格不产生 NaN, 重复烘焙不泄漏, 且 clean_mesh 不破坏源模型数据"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("rob_static_clean")
    try:
        bpy.ops.mesh.primitive_cube_add(location=(0.0, 0.0, 0.0))
        cube = bpy.context.active_object
        cube.name = "StaticCube"
        cube.vertex_groups.new(name="BoneA")
        cube.shape_key_add(name="Basis")
        cube.data.color_attributes.new(name="Col", type="FLOAT_COLOR", domain="POINT")

        scene.frame_start = 15
        scene.frame_end = 15
        scene.frame_set(15)
        s.vat_output_directory = str(out_dir)
        s.vat_transform = "ORIGINAL"
        s.vat_normal_encoding = "PACKED"
        s.image_format = "EXR16"
        s.mesh_format = "GLB"
        s.export_mesh = True
        s.clean_mesh = True
        s.use_single_row = True

        # 连续烘焙两次验证幂等性与无重复残留
        for attempt in (1, 2):
            harness.select_only([cube], active=cube)
            res = bpy.ops.object.calculate_vat_resolution()
            harness.check(f"第 {attempt} 次单帧静止烘焙返回 FINISHED", res == {"FINISHED"})

        pix = _load_exr(out_dir / "StaticCube_vat" / "StaticCube_vat.exr")
        harness.check("零位移单帧贴图无 NaN/Inf", bool(np.isfinite(pix).all()))
        harness.check("单帧 PACKED 尺寸为 8x2", pix.shape == (2, 8, 4), str(pix.shape))
        harness.check("生成 GLB 模型", (out_dir / "StaticCube_vat" / "StaticCube.glb").is_file())
        meta = json.loads(
            (out_dir / "StaticCube_vat" / "StaticCube-remap_info.json").read_text(encoding="utf-8")
        )
        harness.check("单帧 JSON Frames==1", meta["os-remap"]["Frames"] == 1)

        prev = bpy.data.objects.get("StaticCube_vat")
        harness.check(
            "预览网格已清理顶点组/形态键",
            len(prev.vertex_groups) == 0 and prev.data.shape_keys is None,
        )
        harness.check(
            "源模型顶点组与形态键完好",
            len(cube.vertex_groups) == 1 and cube.data.shape_keys is not None,
        )
        harness.check(
            "重复烘焙无 StaticCube_vat.001 泄漏", bpy.data.objects.get("StaticCube_vat.001") is None
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


harness.run_cases(
    (
        case_start_frame_proxy_when_timeline_on_last_frame,
        case_rip_edges_flat_cube_and_sharp_edges,
        case_orphan_user_assets_preserved,
        case_unsafe_object_name_sanitized,
        case_dynamic_topology_fails_cleanly,
        case_nested_collection_hierarchy_preserved,
        case_custom_proxy_with_modifier,
        case_single_frame_static_and_source_data_intact,
    )
)
