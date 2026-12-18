# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""Blender 端到端集成测试: 验证 UE4/UE5 VAT 3.0 SBD 烘焙、RGBA 落盘、隐藏 Bounds 三角形与 UV1 槽位"""

import json
import struct
import sys
import tempfile
import zlib
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import bpy
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from source import pipeline  # noqa: E402
from source.blender import image_io  # noqa: E402
from source.blender.capture import CaptureTarget  # noqa: E402
from source.core.contracts import AnimClip, BakeConfig, TextureArtifact  # noqa: E402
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


def _read_pixels(image_path, *, data_alpha=True):
    """以数据通道回读真实文件, 禁止 sRGB 转换与 Alpha 预乘"""
    img = bpy.data.images.load(str(image_path), check_existing=False)
    try:
        img.colorspace_settings.name = "Non-Color"
        img.alpha_mode = "CHANNEL_PACKED"
        img.use_half_precision = False
        w, h = img.size
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        pixels = buf.reshape((h, w, 4))
        assert np.isfinite(pixels).all(), f"NaN or Inf found in {image_path}"
        if data_alpha:
            assert np.ptp(pixels[..., 3]) > 1e-3, f"Flat alpha in {image_path}"
        return pixels
    finally:
        bpy.data.images.remove(img)


def _assert_rgba_png(path, pixels, bits):
    """绕开 Blender 解码器核对 PNG 位深、块校验和、自上而下的每个整数样本"""
    data = path.read_bytes()
    height, width, _ = pixels.shape
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    offset = 8
    tags = []
    blocks = []
    while offset < len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        assert zlib.crc32(data[offset + 4 : end]) == struct.unpack_from(">I", data, end)[0]
        payload = data[offset + 8 : end]
        tags.append(tag)
        if tag == b"IHDR":
            assert struct.unpack(">IIBBBBB", payload) == (width, height, bits, 6, 0, 0, 0)
        elif tag == b"IDAT":
            blocks.append(payload)
        offset = end + 4
    assert tags == [b"IHDR", *([b"IDAT"] * len(blocks)), b"IEND"]
    rows = np.frombuffer(zlib.decompress(b"".join(blocks)), np.uint8).reshape(height, -1)
    assert not rows[:, 0].any(), "Expected unfiltered PNG scanlines"
    samples = rows[:, 1:].view(">u2" if bits == 16 else "u1").reshape(pixels.shape)
    expected = np.floor(pixels[::-1].astype(np.float64) * ((1 << bits) - 1) + 0.5)
    np.testing.assert_array_equal(samples, expected)


def test_data_image_roundtrip(tmp_dir):
    """跨写盘分块边界, 校验零 Alpha、低 Alpha、EXR 负值及其真实位深精度"""
    pixels = np.random.default_rng(311).random((257, 257, 4), dtype=np.float32)
    pixels[0, 0] = (1.0, 0.125, 0.5, 0.0)
    pixels[-1, -1] = (0.3, 0.7, 0.1, 0.01)
    for bits in (8, 16):
        texture = TextureArtifact(f"rgba{bits}.png", pixels, f"PNG{bits}", has_alpha=True)
        assert image_io.save_textures((texture,), tmp_dir) is None
        _assert_rgba_png(tmp_dir / texture.filename, pixels, bits)
    hdr = pixels[:3] * 5.1 - 2.5
    hdr[0, 0, 3] = 0.0
    for bits in (16, 32):
        texture = TextureArtifact(f"rgba{bits}.exr", hdr, f"EXR{bits}", has_alpha=True)
        assert image_io.save_textures((texture,), tmp_dir) is None
        expected = hdr.astype(np.float16).astype(np.float32) if bits == 16 else hdr
        np.testing.assert_array_equal(_read_pixels(tmp_dir / texture.filename), expected)
    print("PASS: raw RGBA PNG8/16 and EXR16/32 pixels")


def test_image_ownership_and_failed_readback(tmp_dir):
    """同名用户图和既有预览不可替换, 双图中任一实际文件损坏都必须阻止交付"""
    pixels = np.full((3, 4, 4), 0.25, dtype=np.float32)
    pos = TextureArtifact("owner_pos.png", pixels.copy(), "PNG16", reload_for_preview=True)
    pos.pixels_rgba[..., 3] = 1
    rot = TextureArtifact("owner_rot.png", pixels, "PNG16", has_alpha=True)
    user = bpy.data.images.new(pos.filename, width=1, height=1)
    preview = None
    try:
        preview = image_io.save_textures((pos, rot), tmp_dir)
        assert preview is not None and preview != user
        assert bpy.data.images[pos.filename] == user and tuple(preview.size) == (4, 3)
        images = set(bpy.data.images)
        scenes = set(bpy.data.scenes)
        # 固定上一轮真实文件, 分别模拟位置 RGB、旋转 Alpha 或尺寸写错
        with patch.object(image_io, "_write_textures"):
            for original, channel in ((pos, 0), (rot, 3)):
                altered = original.pixels_rgba.copy()
                altered[1, 2, channel] = 0.75
                batch = tuple(
                    replace(item, pixels_rgba=altered) if item is original else item
                    for item in (pos, rot)
                )
                with np.testing.assert_raises_regex(ValueError, original.filename):
                    image_io.save_textures(batch, tmp_dir)
                assert set(bpy.data.images) == images and set(bpy.data.scenes) == scenes
            with np.testing.assert_raises_regex(ValueError, rot.filename):
                image_io.save_textures((pos, replace(rot, pixels_rgba=pixels[:2])), tmp_dir)
        # 已经分配了 Raw 场景和第一张图后, 第二张图写盘失败也不能遗留临时数据
        invalid = pixels.copy()
        invalid[0, 0, 3] = np.nan
        with np.testing.assert_raises_regex(ValueError, rot.filename):
            image_io.save_textures((pos, replace(rot, pixels_rgba=invalid)), tmp_dir)
        assert set(bpy.data.images) == images and set(bpy.data.scenes) == scenes
    finally:
        if preview is not None:
            bpy.data.images.remove(preview)
        bpy.data.images.remove(user)
    print("PASS: independent previews and cleanup after write/readback failures")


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

    _read_pixels(pos_path)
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

    _read_pixels(rot_path)
    meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert "rotation" in meta["textures"]
    assert meta["validation"]["min_normal_dot"] > 0.999

    vat_obj = bpy.data.objects["UECube_Quat_vat"]
    uv_names = [layer.name for layer in vat_obj.data.uv_layers]
    assert len(uv_names) == 2 and uv_names[1] == "VAT_UV", (
        f"0-UV source failed UV1 layout: {uv_names}"
    )


def _verify_cube_png(obj, out_dir, meta, bits):
    """独立从源立方体逐帧变换计算位移和法线, 核对单行 PNG 的所有有效像素"""
    scene = bpy.context.scene
    positions, normals = [], []
    for frame in range(scene.frame_start, scene.frame_end + 1):
        scene.frame_set(frame)
        world = obj.matrix_world
        positions.append([world @ v.co for v in obj.data.vertices])
        normals.append([world.to_3x3() @ v.normal for v in obj.data.vertices])
    positions = np.asarray(positions)
    delta = (positions - positions[0]) * (100, -100, 100)
    normals = np.asarray(normals) * (1, -1, 1)

    textures = meta["textures"]
    compressed = "rotation" not in textures
    pos = _read_pixels(out_dir / textures["position"]["file"], data_alpha=compressed)[::-1]
    levels = (1 << bits) - 1
    lo = np.asarray(meta["remap"]["packed_bound_min"])
    hi = np.asarray(meta["remap"]["packed_bound_max"])
    expected = (delta - lo) / (hi - lo)
    np.testing.assert_allclose(pos[..., :3], expected, rtol=0, atol=0.5 / levels + 5e-7)
    if compressed:
        # 按材质原式分离 10-bit Lambert 码, 不复用编码器的量化或解码函数
        high, low = np.divmod(pos[..., 3] * 1024, 32)
        xy = np.stack((high, low), axis=-1) * (4 / 31.5) - 2
        radius_sq = np.sum(xy * xy, axis=-1, keepdims=True)
        assert radius_sq.max() <= 4
        decoded = np.concatenate((xy * np.sqrt(1 - radius_sq / 4), 1 - radius_sq / 2), axis=-1)
        assert np.sum(decoded * normals, axis=-1).min() > 0.97
    else:
        # 旋转矩阵第三列是变换后的 Z 轴, 直接比较源法线可识别 RGB 被除以 W 的错误
        q = _read_pixels(out_dir / textures["rotation"]["file"])[::-1] * 2 - 1
        np.testing.assert_allclose(np.linalg.norm(q, axis=-1), 1, rtol=0, atol=2 / levels + 1e-6)
        x, y, z, w = np.moveaxis(q, -1, 0)
        decoded = np.stack(
            (2 * (x * z + w * y), 2 * (y * z - w * x), 1 - 2 * (x * x + y * y)), axis=-1
        )
        np.testing.assert_allclose(decoded, normals, rtol=0, atol=8 / levels + 1e-6)


def test_ldr_png_legacy_and_multi_uv_source(tmp_dir, bits, mode):
    """测试 3: LDR 压缩法线和四元数双图, 保留原有两层 UV 并插入 VAT_UV"""
    name = f"UECube_LDR{bits}_{mode}"
    obj = _make_animated_cube(name, uv_layers=2, frame_end=10)
    cfg = BakeConfig(
        output_dir=tmp_dir,
        output_name=name,
        frame_start=1,
        frame_end=10,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode=mode,
        image_format=f"PNG{bits}",
        use_single_row=True,
        mesh_format="FBX",
        export_mesh=False,
        embed_bounds_geo=False,
    )
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE")
    out_dir = pipeline.run_bake(bpy.context, cfg, target)

    json_path = out_dir / f"{name}.vat.json"
    meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert meta["mesh"]["file"] is None and not (out_dir / f"{name}.fbx").exists()
    assert meta["textures"]["position"]["hdr"] is False
    assert ("rotation" in meta["textures"]) == (mode == "QUATERNION")
    _verify_cube_png(obj, out_dir, meta, bits)
    assert (
        meta["engine_presets"]["ue_vat3_sbd"]["static_switches"][
            "Support Legacy Parameters and Instancing"
        ]
        is True
    )

    vat_obj = bpy.data.objects[f"{name}_vat"]
    uv_names = [layer.name for layer in vat_obj.data.uv_layers]
    assert len(uv_names) == 3 and uv_names[1] == "VAT_UV", (
        f"2-UV source failed UV1 insertion: {uv_names}"
    )
    print(f"PASS: UE PNG{bits} {mode}, all frames and vertices")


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
    pixels = _read_pixels(pos_path)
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
    tmp_root = ROOT / "Temp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmp_root, prefix="ov_ue_vat3_") as td:
        tmp_dir = Path(td)
        test_data_image_roundtrip(tmp_dir)
        test_image_ownership_and_failed_readback(tmp_dir)
        test_compressed_alpha_hdr_and_bounds_geo(tmp_dir)
        test_quaternion_multirow_pot(tmp_dir)
        test_ldr_png_legacy_and_multi_uv_source(tmp_dir, 16, "COMPRESSED_ALPHA")
        for bits in (16, 8):
            test_ldr_png_legacy_and_multi_uv_source(tmp_dir, bits, "QUATERNION")
        test_multirow_pot_disk_exr_ue4_shader_roundtrip_and_ui_operator(tmp_dir)
        test_out_of_the_box_defaults_match_project_m_sbd_vat(tmp_dir)
    print("verify_ue_vat3: ALL PASS")


if __name__ == "__main__":
    main()
