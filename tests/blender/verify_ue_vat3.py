# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""Blender 端到端集成测试: 验证 UE4/UE5 VAT 3.0 SBD 烘焙、RGBA 落盘、隐藏 Bounds 三角形与 UV1 槽位"""

import json
import sys
import tempfile
from pathlib import Path

import bpy
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from source import pipeline  # noqa: E402
from source.blender.capture import CaptureTarget  # noqa: E402
from source.core.contracts import AnimClip, BakeConfig  # noqa: E402
from source.core.coords import blender_to_ue_positions  # noqa: E402
from source.core.profiles import ue_vat3_sbd  # noqa: E402


def _make_animated_cube(name, *, uv_layers=1, frame_end=16):
    """创建带位移与旋转关键帧及指定 UV 层数量的测试网格"""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.mesh.primitive_cube_add(size=1.2, location=(0.0, 0.0, 0.6))
    obj = bpy.context.active_object
    obj.name = name

    mesh = obj.data
    while len(mesh.uv_layers) > uv_layers:
        mesh.uv_layers.remove(mesh.uv_layers[-1])
    while len(mesh.uv_layers) < uv_layers:
        mesh.uv_layers.new(name=f"UV_{len(mesh.uv_layers)}")

    scene = bpy.context.scene
    scene.frame_start = 1
    scene.frame_end = frame_end
    scene.render.fps = 30

    obj.location = (0.0, 0.0, 0.6)
    obj.rotation_euler = (0.0, 0.0, 0.0)
    obj.keyframe_insert(data_path="location", frame=1)
    obj.keyframe_insert(data_path="rotation_euler", frame=1)

    obj.location = (1.5, -0.8, 1.9)
    obj.rotation_euler = (0.7, 0.4, 1.2)
    obj.keyframe_insert(data_path="location", frame=frame_end)
    obj.keyframe_insert(data_path="rotation_euler", frame=frame_end)
    return obj


def _verify_image_rgba_non_trivial(image_path):
    """回读 Blender 写盘后的 EXR/PNG 并校验像素缓冲区为 RGBA 且 Alpha 非恒定"""
    img = bpy.data.images.load(str(image_path), check_existing=False)
    try:
        w, h = img.size
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        pixels = buf.reshape((h, w, 4))
        assert not np.any(np.isnan(pixels)), f"NaN found in {image_path}"
        alpha_span = float(pixels[..., 3].max() - pixels[..., 3].min())
        assert alpha_span > 1e-3, f"Alpha channel appears flat in {image_path}: span={alpha_span}"
        return pixels
    finally:
        bpy.data.images.remove(img)


def test_compressed_alpha_hdr_and_bounds_geo(tmp_dir):
    """测试 1: HDR EXR16 + Compressed Alpha + 隐藏 Bounds 三角形端到端解码"""
    obj = _make_animated_cube("UECube_Alpha", uv_layers=1, frame_end=16)
    cfg = BakeConfig(
        output_dir=tmp_dir,
        output_name="UECube_Alpha",
        frame_start=1,
        frame_end=16,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode="COMPRESSED_ALPHA",
        image_format="EXR16",
        use_single_row=True,
        mesh_format="FBX",
        export_mesh=True,
        unit_scale=100.0,
        embed_bounds_geo=True,
        animations=(
            AnimClip(name="Move", start_frame=1, end_frame=16, framerate=30, looping=False),
        ),
    )
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE", rip_edges=True)
    out_dir = pipeline.run_bake(bpy.context, cfg, target)

    pos_path = out_dir / "UECube_Alpha_pos.exr"
    json_path = out_dir / "UECube_Alpha.vat.json"
    fbx_path = out_dir / "UECube_Alpha.fbx"
    assert pos_path.is_file() and json_path.is_file() and fbx_path.is_file()

    _verify_image_rgba_non_trivial(pos_path)
    meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert meta["protocol"] == "houdini_vat3_sbd"
    assert meta["validation"]["nan_count"] == 0
    assert meta["validation"]["max_position_error_cm"] < 0.1

    # 验证导出静态代理网格 UV1 == VAT_UV 且转换到 UE 空间后的整体包围盒可精准还原帧数与折行数
    vat_obj = bpy.data.objects["UECube_Alpha_vat"]
    uv_names = [layer.name for layer in vat_obj.data.uv_layers]
    assert uv_names[1] == "VAT_UV", f"Expected VAT_UV at UV1, got {uv_names}"

    num_verts = len(vat_obj.data.vertices)
    coords_bl = np.empty(num_verts * 3, dtype=np.float32)
    vat_obj.data.vertices.foreach_get("co", coords_bl)
    coords_ue = blender_to_ue_positions(coords_bl.reshape((num_verts, 3)), unit_scale=100.0)
    dec = ue_vat3_sbd.decode_ue_vat3_bounds(
        tuple(float(v) for v in coords_ue.min(axis=0)),
        tuple(float(v) for v in coords_ue.max(axis=0)),
        meta["textures"]["position"]["height"],
    )
    assert dec["is_hdr"] is True
    assert dec["num_rows"] == 1
    assert abs(dec["num_frames"] - 16.0) < 1e-3, f"Decoded frame mismatch: {dec}"

    # 验证末尾新增的 2 个隐藏 Bounds 三角形在 VAT_UV 上均为 Blender (0, 0) (对应 UE UV1.y = 1.0)
    vat_uv = vat_obj.data.uv_layers["VAT_UV"].data
    last_two_polys = list(vat_obj.data.polygons)[-2:]
    for poly in last_two_polys:
        assert len(poly.loop_indices) == 3
        for l_idx in poly.loop_indices:
            u, v = vat_uv[l_idx].uv
            assert abs(u) < 1e-6 and abs(v) < 1e-6


def test_quaternion_multirow_pot(tmp_dir):
    """测试 2: QUATERNION 双贴图 + POT 多行折行 + 无 UV 源网格自动补全 UV0/UV1"""
    obj = _make_animated_cube("UECube_Quat", uv_layers=0, frame_end=12)
    cfg = BakeConfig(
        output_dir=tmp_dir,
        output_name="UECube_Quat",
        frame_start=1,
        frame_end=12,
        fps=60,
        protocol="ue_vat3_sbd",
        normal_mode="QUATERNION",
        image_format="EXR16",
        use_single_row=False,
        mesh_format="FBX",
        export_mesh=True,
        embed_bounds_geo=True,
    )
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE")
    out_dir = pipeline.run_bake(bpy.context, cfg, target)

    pos_path = out_dir / "UECube_Quat_pos.exr"
    rot_path = out_dir / "UECube_Quat_rot.exr"
    json_path = out_dir / "UECube_Quat.vat.json"
    assert pos_path.is_file() and rot_path.is_file() and json_path.is_file()

    _verify_image_rgba_non_trivial(rot_path)
    meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert "rotation" in meta["textures"]
    assert meta["validation"]["min_normal_dot"] > 0.999

    vat_obj = bpy.data.objects["UECube_Quat_vat"]
    uv_names = [layer.name for layer in vat_obj.data.uv_layers]
    assert len(uv_names) == 2 and uv_names[1] == "VAT_UV", (
        f"0-UV source failed UV1 layout: {uv_names}"
    )


def test_ldr_png16_legacy_and_multi_uv_source(tmp_dir):
    """测试 3: LDR PNG16 Legacy 模式 + 2-UV 源网格保持 UV1 为 VAT_UV 且不丢失原有 UV"""
    obj = _make_animated_cube("UECube_LDR", uv_layers=2, frame_end=10)
    cfg = BakeConfig(
        output_dir=tmp_dir,
        output_name="UECube_LDR",
        frame_start=1,
        frame_end=10,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode="COMPRESSED_ALPHA",
        image_format="PNG16",
        use_single_row=True,
        mesh_format="FBX",
        export_mesh=False,
        embed_bounds_geo=False,
    )
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE")
    out_dir = pipeline.run_bake(bpy.context, cfg, target)

    pos_path = out_dir / "UECube_LDR_pos.png"
    json_path = out_dir / "UECube_LDR.vat.json"
    assert pos_path.is_file() and json_path.is_file()

    _verify_image_rgba_non_trivial(pos_path)
    meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert meta["textures"]["position"]["hdr"] is False
    assert (
        meta["engine_presets"]["ue_vat3_sbd"]["static_switches"][
            "Support Legacy Parameters and Instancing"
        ]
        is True
    )

    vat_obj = bpy.data.objects["UECube_LDR_vat"]
    uv_names = [layer.name for layer in vat_obj.data.uv_layers]
    assert len(uv_names) == 3 and uv_names[1] == "VAT_UV", (
        f"2-UV source failed UV1 insertion: {uv_names}"
    )


def test_multirow_pot_disk_exr_ue4_shader_roundtrip_and_ui_operator(tmp_dir):
    """测试 4: 高顶点球体经 UI 算子走 POT 多行烘焙, 回读磁盘 EXR + 网格 UV1 做 UE4 着色器全路径还原"""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    # 细分 UV 球体 (~482 顶点), 确保 POT 宽度 128/256 下触发 num_rows >= 2 且 v_pad < 1
    bpy.ops.mesh.primitive_uv_sphere_add(
        segments=24, ring_count=20, radius=0.8, location=(0.0, 0.0, 1.0)
    )
    obj = bpy.context.active_object
    obj.name = "UESphere_POT"

    scene = bpy.context.scene
    scene.frame_start = 1
    scene.frame_end = 12
    scene.render.fps = 30
    obj.location = (0.0, 0.0, 1.0)
    obj.rotation_euler = (0.0, 0.0, 0.0)
    obj.keyframe_insert(data_path="location", frame=1)
    obj.keyframe_insert(data_path="rotation_euler", frame=1)
    obj.location = (0.6, -1.1, 2.2)
    obj.rotation_euler = (0.5, -0.3, 0.9)
    obj.keyframe_insert(data_path="location", frame=12)
    obj.keyframe_insert(data_path="rotation_euler", frame=12)

    # 通过完整 UI 算子路径执行烘焙, 验证 props -> validation -> operators -> pipeline 全链路
    import source

    source.register()
    try:
        settings = scene.vat_settings
        settings.vat_protocol = "ue_vat3_sbd"
        settings.ue_normal_mode = "COMPRESSED_ALPHA"
        settings.image_format = "EXR16"
        settings.ue_layout_mode = "POT"
        settings.vat_transform = "RELATIVE"
        settings.ue_unit_scale = 100.0
        settings.ue_embed_bounds_geo = True
        settings.vat_output_directory = str(tmp_dir)

        res = bpy.ops.object.calculate_vat_resolution()
        assert res == {"FINISHED"}, f"UI operator failed: {res}"
    finally:
        source.unregister()

    out_dir = tmp_dir / "UESphere_POT_vat"
    pos_path = out_dir / "UESphere_POT_pos.exr"
    json_path = out_dir / "UESphere_POT.vat.json"
    assert pos_path.is_file() and json_path.is_file()

    meta = json.loads(json_path.read_text(encoding="utf-8"))
    tex_info = meta["textures"]["position"]
    assert tex_info["num_rows"] >= 2, f"Expected multi-row POT, got {tex_info}"
    assert meta["validation"]["nan_count"] == 0
    assert meta["validation"]["max_position_error_cm"] < 0.2

    # 回读真实落盘 EXR 像素 + 网格 VAT_UV, 按 UE4 MF_VAT_SoftBodyDeformation 核对第 12 帧位移
    pixels = _verify_image_rgba_non_trivial(pos_path)
    tex_h, tex_w, _ = pixels.shape
    vat_obj = bpy.data.objects["UESphere_POT_vat"]
    num_real_verts = meta["mesh"]["vertex_count"]

    # 从导出的网格包围盒按 UE4 HLSL 解码 U_pad / V_pad / N_frames
    all_v = len(vat_obj.data.vertices)
    all_co = np.empty(all_v * 3, dtype=np.float32)
    vat_obj.data.vertices.foreach_get("co", all_co)
    all_ue = blender_to_ue_positions(all_co.reshape((all_v, 3)), unit_scale=100.0)
    dec_b = ue_vat3_sbd.decode_ue_vat3_bounds(
        tuple(float(v) for v in all_ue.min(axis=0)),
        tuple(float(v) for v in all_ue.max(axis=0)),
        tex_h,
    )
    assert dec_b["num_rows"] == tex_info["num_rows"]
    assert abs(dec_b["num_frames"] - 12.0) < 1e-3

    # 提取每个真实顶点的 VAT_UV (跳过末尾 2 个隐藏 Bounds 三角形)
    vat_uv_layer = vat_obj.data.uv_layers["VAT_UV"].data
    vert_uv = np.zeros((num_real_verts, 2), dtype=np.float32)
    for loop in vat_obj.data.loops:
        if loop.vertex_index < num_real_verts:
            vert_uv[loop.vertex_index] = vat_uv_layer[loop.index].uv

    uv1_u = vert_uv[:, 0]
    uv1_v_ue = np.float32(1.0) - vert_uv[:, 1]
    assert float(uv1_v_ue.max()) < 0.9

    # 抽检第 12 帧 (f_idx = 11) 在真实 EXR 中的近邻采样位移与 Blender 第 12 帧真实位移对齐
    scene.frame_set(12)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    co_f12_local = np.empty(num_real_verts * 3, dtype=np.float32)
    eval_mesh.vertices.foreach_get("co", co_f12_local)
    eval_obj.to_mesh_clear()
    mat_f12 = np.array(obj.matrix_world, dtype=np.float32)
    co_f12_world = (co_f12_local.reshape((num_real_verts, 3)) @ mat_f12[:3, :3].T) + mat_f12[:3, 3]

    scene.frame_set(1)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    co_f1_local = np.empty(num_real_verts * 3, dtype=np.float32)
    eval_mesh.vertices.foreach_get("co", co_f1_local)
    eval_obj.to_mesh_clear()
    mat_f1 = np.array(obj.matrix_world, dtype=np.float32)
    co_f1_world = (co_f1_local.reshape((num_real_verts, 3)) @ mat_f1[:3, :3].T) + mat_f1[:3, 3]

    gt_delta_ue = blender_to_ue_positions(co_f12_world - co_f1_world, unit_scale=100.0)

    cols = np.floor((uv1_u * np.float32(dec_b["u_pad"])) * np.float32(tex_w)).astype(np.int32)
    sample_v = (uv1_v_ue + np.float32(11.0) / np.float32(dec_b["num_frames"])) * np.float32(
        dec_b["v_pad"]
    )
    rows_ue = np.floor(sample_v * np.float32(tex_h)).astype(np.int32)
    rows_bl = (tex_h - 1) - rows_ue
    sampled_delta = pixels[rows_bl, cols, :3]
    max_err = float(np.abs(sampled_delta - gt_delta_ue).max())
    assert max_err < 0.2, f"Disk EXR multi-row POT decode error too large: {max_err} cm"


def test_out_of_the_box_defaults_match_project_m_sbd_vat(tmp_dir):
    """测试 5: 校验插件开箱默认参数对齐项目上线 M_SBD_VAT 实例 (1024 CustomSize + 帧间插值 + 四元数)"""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    # 使用 >1024 顶点的细分球体, 验证默认 1024 定宽 CustomSize 折行为 2 行且精确高度 = 2 * 10 = 20
    bpy.ops.mesh.primitive_uv_sphere_add(
        segments=40, ring_count=32, radius=0.8, location=(0.0, 0.0, 0.8)
    )
    obj = bpy.context.active_object
    obj.name = "DefaultProjectAsset"
    scene = bpy.context.scene
    scene.frame_start = 1
    scene.frame_end = 10
    scene.render.fps = 30
    obj.location = (0.0, 0.0, 0.8)
    obj.keyframe_insert(data_path="location", frame=1)
    obj.location = (0.8, -0.4, 1.5)
    obj.keyframe_insert(data_path="location", frame=10)

    import source

    source.register()
    try:
        s = scene.vat_settings
        assert s.vat_protocol == "ue_vat3_sbd"
        assert s.ue_normal_mode == "QUATERNION"
        assert s.ue_layout_mode == "CUSTOM_WIDTH"
        assert s.ue_target_width == "1024"
        assert s.ue_interframe_interpolation is True
        assert s.ue_embed_bounds_geo is True
        assert abs(s.ue_unit_scale - 100.0) < 1e-6
        assert s.image_format == "EXR16"
        assert s.mesh_format == "FBX"

        # 仅填写输出目录即可一键产出符合项目上线规范的 1024 CustomSize 双 EXR16 + FBX + *.vat.json
        s.vat_output_directory = str(tmp_dir)
        res = bpy.ops.object.calculate_vat_resolution()
        assert res == {"FINISHED"}
    finally:
        source.unregister()

    out_dir = tmp_dir / "DefaultProjectAsset_vat"
    assert (out_dir / "DefaultProjectAsset.fbx").is_file()
    assert (out_dir / "DefaultProjectAsset_CustomSize_pos.exr").is_file()
    assert (out_dir / "DefaultProjectAsset_CustomSize_rot.exr").is_file()
    meta = json.loads((out_dir / "DefaultProjectAsset.vat.json").read_text(encoding="utf-8"))
    pos = meta["textures"]["position"]
    assert pos["width"] == 1024
    assert pos["num_rows"] >= 2
    assert pos["height"] == 10 * pos["num_rows"]
    assert pos["v_pad"] == 1.0
    sw = meta["engine_presets"]["ue_vat3_sbd"]["static_switches"]
    assert sw["Auto Playback"] is True
    assert sw["Interframe Interpolation"] is True
    assert sw["Use Compressed Normals"] is False
    assert sw["Compressed Normals Are in Position Alpha"] is False
    assert sw["Support Legacy Parameters and Instancing"] is False


def main():
    """在临时目录中串联执行 UE VAT 3.0 全部 Blender 端到端集成断言"""
    with tempfile.TemporaryDirectory(prefix="ov_ue_vat3_") as td:
        tmp_dir = Path(td)
        test_compressed_alpha_hdr_and_bounds_geo(tmp_dir)
        test_quaternion_multirow_pot(tmp_dir)
        test_ldr_png16_legacy_and_multi_uv_source(tmp_dir)
        test_multirow_pot_disk_exr_ue4_shader_roundtrip_and_ui_operator(tmp_dir)
        test_out_of_the_box_defaults_match_project_m_sbd_vat(tmp_dir)
    print("verify_ue_vat3: ALL PASS")


if __name__ == "__main__":
    main()
