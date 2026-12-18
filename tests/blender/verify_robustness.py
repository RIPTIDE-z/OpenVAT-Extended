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
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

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
        scene.frame_set(1, subframe=0.25)

        s.vat_output_directory = str(out_dir)
        s.vat_normal_encoding = "NONE"
        s.export_mesh = False

        caught = ""
        try:
            bpy.ops.object.calculate_vat_resolution()
        except RuntimeError as exc:
            caught = str(exc)

        harness.check(
            "动态拓扑触发明确错误拦截",
            "vertex count changed" in caught or "拓扑" in caught,
            caught[:120],
        )
        harness.check("失败后恢复原帧", scene.frame_current == 1 and scene.frame_subframe == 0.25)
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


def case_user_data_and_rollback():
    """同名用户数据、磁盘旧包、选区和子帧在失败与重复烘焙后均可追溯"""
    from source import pipeline
    from source.blender import mesh_io
    from source.blender.capture import CaptureTarget
    from source.core.contracts import BakeConfig

    scene = harness.reset_scene(protocol="openvat")
    obj = harness.create_animated_grid("Ownership", cuts=2, frames=4)
    other = bpy.data.objects.new("Ownership_vat", None)
    scene.collection.objects.link(other)
    image = bpy.data.images.new("Ownership_vat.exr", width=2, height=2)
    user_texture = bpy.data.textures.new("KeepImage", type="IMAGE")
    user_texture.image = image
    object_id, image_id = other.session_uid, image.session_uid
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE")
    with tempfile.TemporaryDirectory(dir=harness.TEMP_ROOT) as td:
        config = BakeConfig(Path(td), "Ownership", 1, 4, normal_mode="NONE")
        folder = pipeline.run_bake(bpy.context, config, target)
        marker = folder / "user.txt"
        marker.write_text("unrelated", encoding="utf-8")
        snapshot = {p.name: p.read_bytes() for p in folder.iterdir()}
        previews = bpy.data.collections["OpenVATPreview"].objects
        original_ids = {o.session_uid for o in previews}
        old_images = {i.session_uid for i in bpy.data.images}
        scene.frame_set(2, subframe=0.5)
        harness.select_only([other, obj], active=obj)
        with patch.object(mesh_io, "_export_static_mesh", return_value={"CANCELLED"}):
            try:
                pipeline.run_bake(bpy.context, config, target)
            except RuntimeError as exc:
                assert "CANCELLED" in str(exc)
            else:
                raise AssertionError("CANCELLED 被误判为导出成功")
        assert {p.name: p.read_bytes() for p in folder.iterdir()} == snapshot
        assert {o.session_uid for o in previews} == original_ids
        assert {i.session_uid for i in bpy.data.images} == old_images
        assert bpy.context.view_layer.objects.active == obj
        assert set(bpy.context.selected_objects) == {other, obj}
        assert scene.frame_current == 2 and scene.frame_subframe == 0.5
        _assert_publish_rollback(folder, snapshot, target, config)
        pipeline.run_bake(bpy.context, replace(config, export_mesh=False), target)
        assert not (folder / "Ownership.fbx").exists()
        assert marker.read_text(encoding="utf-8") == "unrelated"
        assert bpy.data.objects["Ownership_vat"].session_uid == object_id
        assert user_texture.image.session_uid == image_id
        assert len(previews) == 1
        assert len(list(Path(td).iterdir())) == 1
        # 明确归属的文件若被手动替换, 也不能随下一批次静默覆盖
        changed = folder / "Ownership_vat.exr"
        changed.write_bytes(b"external replacement")
        try:
            pipeline.run_bake(bpy.context, config, target)
        except FileExistsError as exc:
            assert "Ownership_vat.exr" in str(exc)
        else:
            raise AssertionError("未拒绝外部改写的产物")
        assert changed.read_bytes() == b"external replacement"
    harness.check("导出取消、发布中断及重复发布均保护用户对象和原图", True)


def _assert_publish_rollback(folder, snapshot, target, config):
    """模拟最后一步发布 JSON 时失败, 旧文件须逐字节恢复"""
    from source import pipeline

    original = Path.replace

    def fail_last(path, dest):
        if path.parent.name.startswith(".openvat-bake-") and path.suffix == ".json":
            raise OSError("simulated metadata failure")
        return original(path, dest)

    with patch.object(Path, "replace", fail_last):
        try:
            pipeline.run_bake(bpy.context, replace(config, frame_end=3), target)
        except OSError as exc:
            assert "simulated metadata failure" in str(exc)
        else:
            raise AssertionError("发布异常未中止烘焙")
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == snapshot


def case_headless_reference_and_limits():
    """脚本烘焙子区间与非米制场景使用实际起始帧, 超预算不得产生文件"""
    from source import pipeline
    from source.blender.capture import CaptureTarget
    from source.core.contracts import BakeConfig

    scene = harness.reset_scene()
    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.active_object
    for f, z in ((1, 0), (10, 5), (11, 7)):
        obj.location.z = z
        obj.keyframe_insert(data_path="location", frame=f)
    scene.frame_start = 1
    scene.frame_set(7, subframe=0.5)
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.scale_length = 0.01
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE")
    with tempfile.TemporaryDirectory(dir=harness.TEMP_ROOT) as td:
        cfg = BakeConfig(Path(td), "Sub.001", 10, 11, protocol="ue_vat3_sbd", export_mesh=False)
        folder = pipeline.run_bake(bpy.context, cfg, target)
        meta = json.loads((folder / "Sub_001.vat.json").read_text(encoding="utf-8"))
        assert meta["mesh"]["rest_frame"] == 10 and meta["mesh"]["file"] is None
        assert abs(meta["coordinate_system"]["unit_scale"] - 1) < 1e-5
        pixels = _load_exr(folder / meta["textures"]["position"]["file"])
        np.testing.assert_allclose(pixels[-1, :, :3], 0, atol=1e-5)
        np.testing.assert_allclose(pixels[0, :, 2], 2, atol=1e-5)
        assert scene.frame_current == 7 and scene.frame_subframe == 0.5
        try:
            pipeline._plan(replace(cfg, frame_end=1033, target_width=8192), 65536)
        except ValueError as exc:
            assert "MiB" in str(exc)
        else:
            raise AssertionError("超预算未被拦截")
    harness.check("无头参考时间、场景单位和预算预检", True)


def case_frozen_stack_and_topology():
    """多修改器只冻结一次, 同点数异拓扑和缺失属性均明确失败"""
    from source import pipeline
    from source.blender.capture import CaptureTarget
    from source.core.contracts import BakeConfig

    scene = harness.reset_scene()
    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.active_object
    obj.modifiers.new("Push", "DISPLACE").strength = 0.25
    obj.modifiers.new("Duplicate", "ARRAY").count = 2
    proxy = obj.copy()
    proxy.data = obj.data.copy()
    scene.collection.objects.link(proxy)
    target = CaptureTarget(source_obj=obj, proxy_method="SELECTED_OBJECT", custom_proxy_obj=proxy)
    with tempfile.TemporaryDirectory(dir=harness.TEMP_ROOT) as td:
        config = BakeConfig(Path(td), "Frozen", 1, 2, normal_mode="NONE", export_mesh=False)
        pipeline.run_bake(bpy.context, config, target)
        assert len(bpy.data.objects["Frozen_vat"].data.vertices) == 16
        assert len(proxy.modifiers) == 2 and len(proxy.data.vertices) == 8
        proxy.data.flip_normals()
        try:
            pipeline.run_bake(bpy.context, config, target)
        except ValueError as exc:
            assert "topology" in str(exc).lower()
        else:
            raise AssertionError("自定义代理同点数异拓扑未被拦截")
        missing = replace(
            config,
            output_name="Missing",
            encode_type="CUSTOM",
            custom_attrs=("lost", "NONE", "NONE"),
        )
        try:
            pipeline.run_bake(bpy.context, missing, CaptureTarget(source_obj=obj))
        except ValueError as exc:
            assert "lost" in str(exc) and "1" in str(exc)
        else:
            raise AssertionError("缺失属性被静默填零")
    harness.check("多修改器代理和等量异拓扑校验", True)


def case_stable_ids_and_uv0():
    """连接不变但稳定 ID 交换时也应中止, 活动 UV1 不得覆盖 UV0 切线"""
    from source.blender import capture

    harness.reset_scene()
    bpy.ops.mesh.primitive_plane_add()
    m = bpy.context.active_object.data
    ids = m.attributes.new("stable_id", "INT", "POINT")
    ids.data.foreach_set("value", np.arange(4, dtype=np.int32))
    topo = capture._Topology(m)
    ids.data.foreach_set("value", np.array([1, 0, 2, 3], np.int32))
    try:
        topo.check(m, 7)
    except ValueError as exc:
        assert "stable_id" in str(exc) and "7" in str(exc)
    else:
        raise AssertionError("稳定 ID 变化未被拦截")
    second = m.uv_layers.new(name="Other")
    for i, corner in enumerate(second.data):
        x, y = m.uv_layers[0].data[i].uv
        corner.uv = (y, -x)
    second.active = True
    co = np.asarray([v.co[:] for v in m.vertices], np.float32)
    actual = capture._compute_frame_tangents(m, co, len(co))
    m.calc_tangents(uvmap=m.uv_layers[0].name)
    try:
        for loop in m.loops:
            np.testing.assert_allclose(actual[loop.vertex_index], loop.tangent[:], atol=1e-6)
    finally:
        m.free_tangents()
    harness.check("稳定 ID 对应关系与显式 UV0 选择", True)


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
        case_user_data_and_rollback,
        case_frozen_stack_and_topology,
        case_stable_ids_and_uv0,
        case_headless_reference_and_limits,
    )
)
