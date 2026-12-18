# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""UE4/UE5 VAT 3.0 SBD 纯 Python 数学与协议单元测试 (不依赖 bpy)"""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from source.core.contracts import AnimClip, BakeConfig, CapturedAnimation, validate_bake_config
from source.core.coords import (
    blender_to_ue_positions,
    blender_to_ue_vectors,
    build_tbn_quaternions_ue,
    rotate_vector_by_quat,
    ue_to_blender_point,
)
from source.core.profiles import get_profile
from source.core.profiles import ue_vat3_sbd as profile_ue


def test_profile_registered():
    """ue_vat3_sbd 协议已在注册表中且提供 plan_layout 与 encode"""
    prof = get_profile("ue_vat3_sbd")
    assert prof is profile_ue
    assert callable(prof.plan_layout)
    assert callable(prof.encode)


def test_blender_ue_coordinate_roundtrip():
    """验证 Blender RH (m) <-> UE LH (cm) 坐标与方向变换"""
    pts_bl = np.array([[1.0, 2.5, -0.75], [-3.0, 0.0, 4.2]], dtype=np.float32)
    pts_ue = blender_to_ue_positions(pts_bl, unit_scale=100.0)
    assert np.allclose(pts_ue, [[100.0, -250.0, -75.0], [-300.0, 0.0, 420.0]], atol=1e-4)

    for p_bl, p_ue in zip(pts_bl, pts_ue, strict=True):
        recovered = ue_to_blender_point(p_ue, fbx_unit_scale=100.0)
        assert np.allclose(recovered, p_bl, atol=1e-6)

    nrm_bl = np.array([[0.0, 2.0, 0.0], [3.0, -4.0, 0.0]], dtype=np.float32)
    nrm_ue = blender_to_ue_vectors(nrm_bl)
    assert np.allclose(nrm_ue, [[0.0, -1.0, 0.0], [0.6, 0.8, 0.0]], atol=1e-6)


def test_lambert_10bit_sphere_and_poles_float16_zero_nans():
    """20,000 球面均匀法线与 6 极点经 EXR16 半精度往返后 0 NaN 且南极不翻转"""
    n_fib = 20000
    idx = np.arange(n_fib, dtype=np.float64) + 0.5
    phi = np.arccos(1.0 - 2.0 * idx / n_fib)
    theta = np.pi * (1.0 + 5.0**0.5) * idx
    fib = np.stack(
        [np.sin(phi) * np.cos(theta), np.sin(phi) * np.sin(theta), np.cos(phi)],
        axis=-1,
    )
    poles = np.array(
        [
            [1.0, 0.0, 0.0],
            [-1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.0, -1.0, 0.0],
            [0.0, 0.0, 1.0],
            [0.0, 0.0, -1.0],
        ],
        dtype=np.float64,
    )
    normals = np.vstack([fib, poles]).astype(np.float32)

    alpha = profile_ue.encode_lambert_10bit(normals)
    alpha_f16 = alpha.astype(np.float16)
    decoded, nan_count = profile_ue.decode_lambert_10bit_ue4(alpha_f16)
    dots = np.sum(normals * decoded, axis=-1)

    assert nan_count == 0
    assert not np.any(np.isnan(decoded))
    assert float(dots.mean()) > 0.99
    # 不仅防止南极翻转, 也限制格点投影的最差角误差
    assert float(dots.min()) > 0.95
    png, invalid = profile_ue.decode_lambert_10bit_ue4(np.rint(alpha * 65535) / 65535)
    assert invalid == 0 and np.sum(png * normals, axis=-1).min() > 0.95


@pytest.mark.parametrize(
    ("num_rows", "num_frames", "u_pad", "v_pad", "is_hdr"),
    [
        (1, 120, 1.0, 1.0, True),
        (1, 120, 1.0, 1.0, False),
        (3, 60, 0.75, 180.0 / 256.0, True),
        (17, 45, 0.9123, 765.0 / 1024.0, True),
        (100, 10, 1.0, 1000.0 / 1024.0, True),
        (125, 8, 0.5, 1000.0 / 1024.0, False),
        (450, 4, 0.875, 1800.0 / 2048.0, True),
        (999, 2, 0.625, 1998.0 / 2048.0, True),
        (1500, 2, 0.95, 3000.0 / 4096.0, False),
        (1980, 2, 1.0, 3960.0 / 4096.0, True),
    ],
)
def test_pack_decode_ue_vat3_bounds_float32_safe(num_rows, num_frames, u_pad, v_pad, is_hdr):
    """HDR/LDR 与单行/多行/百位折行经 float32 舍入后与 UE4 HLSL 解码 100% 一致"""
    tex_h = round((num_frames * num_rows) / v_pad)
    bmin, bmax = profile_ue.pack_ue_vat3_bounds(
        (-45.3, -12.7, -5.0),
        (68.2, 31.4, 92.8),
        num_rows,
        u_pad=u_pad,
        v_pad=v_pad,
        is_hdr=is_hdr,
    )
    # 模拟 FBX 经过 float32 精度往返后的 UE LocalObjectBounds
    bmin_f32 = tuple(float(np.float32(v)) for v in bmin)
    bmax_f32 = tuple(float(np.float32(v)) for v in bmax)
    decoded = profile_ue.decode_ue_vat3_bounds(bmin_f32, bmax_f32, tex_h)

    assert decoded["is_hdr"] is is_hdr
    assert decoded["num_rows"] == num_rows
    assert abs(decoded["num_frames"] - num_frames) < 1e-4
    assert abs(decoded["u_pad"] - u_pad) < 5e-4
    assert abs(decoded["v_pad"] - v_pad) < 5e-4


def test_pack_bounds_degenerate_flat_mesh_has_positive_span():
    """扁平退化网格 (min == max == 0) 的打包 Bounds 每轴至少保持 10 cm 跨度"""
    bmin, bmax = profile_ue.pack_ue_vat3_bounds((0.0, 0.0, 0.0), (0.0, 0.0, 0.0), 1)
    for lo, hi in zip(bmin, bmax, strict=True):
        assert hi - lo >= 10.0


def test_tbn_quaternions_orthonormal_and_hemisphere_aligned():
    """绝对 TBN 四元数还原法线/切线精度 < 1e-5, 且处理零切线/共线切线及帧间半球对齐"""
    rng = np.random.default_rng(7)
    num_frames, num_verts = 16, 64
    angles = np.linspace(0.0, 2.0 * np.pi, num_frames, dtype=np.float32)

    base_n = rng.standard_normal((num_verts, 3)).astype(np.float32)
    base_n /= np.linalg.norm(base_n, axis=-1, keepdims=True)
    base_t = rng.standard_normal((num_verts, 3)).astype(np.float32)
    # 故意把前两个顶点的切线设为零向量与法线共线向量, 校验防退化回退
    base_t[0] = np.array([0.0, 0.0, 0.0], dtype=np.float32)
    base_t[1] = base_n[1]

    normals = np.empty((num_frames, num_verts, 3), dtype=np.float32)
    tangents = np.empty((num_frames, num_verts, 3), dtype=np.float32)
    for f, a in enumerate(angles):
        c, s = np.cos(a), np.sin(a)
        rot_z = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
        normals[f] = base_n @ rot_z.T
        tangents[f] = base_t @ rot_z.T

    quats = build_tbn_quaternions_ue(normals, tangents)
    assert quats.shape == (num_frames, num_verts, 4)
    assert np.allclose(np.linalg.norm(quats, axis=-1), 1.0, atol=1e-5)

    rec_n = rotate_vector_by_quat(quats, (0.0, 0.0, 1.0))
    rec_t = rotate_vector_by_quat(quats, (1.0, 0.0, 0.0))
    assert float(np.abs(rec_n - normals).max()) < 1e-4
    # 还原的切线与法线严格正交
    assert float(np.abs(np.sum(rec_n * rec_t, axis=-1)).max()) < 1e-4
    # 帧间相邻四元数点积全部非负 (已完成半球对齐)
    for f in range(1, num_frames):
        dots = np.sum(quats[f] * quats[f - 1], axis=-1)
        assert float(dots.min()) >= -1e-6


def _make_sample_captured(num_frames=12, num_verts=32):
    """构造用于 UE VAT 3.0 编码测试的合成动画缓冲"""
    rng = np.random.default_rng(123)
    rest = rng.uniform(-0.5, 0.5, size=(num_verts, 3)).astype(np.float32)
    deltas = rng.uniform(-1.2, 1.2, size=(num_frames, num_verts, 3)).astype(np.float32)
    normals = rng.standard_normal((num_frames, num_verts, 3)).astype(np.float32)
    normals /= np.linalg.norm(normals, axis=-1, keepdims=True)
    tangents = rng.standard_normal((num_frames, num_verts, 3)).astype(np.float32)
    return CapturedAnimation(
        mode="DEFAULT",
        vertex_count=num_verts,
        frame_start=1,
        frame_end=num_frames,
        deltas=deltas,
        normals=normals,
        tangents=tangents,
        rest_positions=rest,
    )


def test_ue_vat3_encode_compressed_alpha_hdr():
    """UE VAT 3.0 HDR EXR16 + Compressed Alpha 单图编码与 *.vat.json 契约校验"""
    captured = _make_sample_captured(num_frames=15, num_verts=40)
    uv_layout = profile_ue.plan_layout(40, 15, use_single_row=True)
    assert uv_layout.vertex_order == "ascending"
    assert uv_layout.width == 40 and uv_layout.height == 15

    config = BakeConfig(
        output_dir=Path(),
        output_name="GlassBreak",
        frame_start=1,
        frame_end=15,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode="COMPRESSED_ALPHA",
        image_format="EXR16",
        use_single_row=True,
        unit_scale=100.0,
        embed_bounds_geo=True,
        animations=(
            AnimClip(name="Shatter", start_frame=1, end_frame=15, framerate=30, looping=False),
        ),
    )
    encoded = profile_ue.encode(config, captured, uv_layout)

    assert encoded.enable_blender_preview is False
    assert encoded.metadata_filename == "GlassBreak.vat.json"
    assert len(encoded.textures) == 1
    tex = encoded.textures[0]
    assert tex.filename == "GlassBreak_pos.exr"
    assert tex.has_alpha is True

    meta = encoded.metadata
    assert meta["protocol"] == "houdini_vat3_sbd"
    assert meta["mesh"]["vat_uv_channel"] == 1
    assert meta["mesh"]["vertex_order"] == "ascending"
    assert meta["validation"]["nan_count"] == 0
    assert meta["validation"]["max_position_error_cm"] < 0.1
    assert meta["engine_presets"]["ue_vat3_sbd"]["static_switches"]["Auto Playback"] is False
    assert (
        meta["engine_presets"]["ue_vat3_sbd"]["static_switches"][
            "Compressed Normals Are in Position Alpha"
        ]
        is True
    )

    # 隐藏 Bounds 三角形在转换回 UE 空间后必须严格落在 [packed_bound_min, packed_bound_max] 内
    tris = encoded.extra["bounds_triangles"]
    all_pts_bl = np.array(tris["min_tri_bl"] + tris["max_tri_bl"], dtype=np.float32)
    all_pts_ue = blender_to_ue_positions(all_pts_bl, unit_scale=100.0)
    bmin = np.array(meta["remap"]["packed_bound_min"], dtype=np.float32)
    bmax = np.array(meta["remap"]["packed_bound_max"], dtype=np.float32)
    assert np.allclose(all_pts_ue.min(axis=0), bmin, atol=1e-3)
    assert np.allclose(all_pts_ue.max(axis=0), bmax, atol=1e-3)


def test_ue_vat3_encode_quaternion_and_ldr_png16():
    """UE VAT 3.0 四元数双图与 LDR PNG16 Legacy 模式编码验证"""
    captured = _make_sample_captured(num_frames=10, num_verts=20)
    uv_layout = profile_ue.plan_layout(20, 10, use_single_row=False)

    cfg_quat = BakeConfig(
        output_dir=Path(),
        output_name="ClothFlag",
        frame_start=1,
        frame_end=10,
        fps=60,
        protocol="ue_vat3_sbd",
        normal_mode="QUATERNION",
        image_format="EXR16",
        use_single_row=False,
        embed_bounds_geo=True,
    )
    enc_q = profile_ue.encode(cfg_quat, captured, uv_layout)
    assert [t.filename for t in enc_q.textures] == ["ClothFlag_pos.exr", "ClothFlag_rot.exr"]
    assert enc_q.textures[1].has_alpha is True
    assert enc_q.metadata["validation"]["min_normal_dot"] > 0.999
    assert (
        enc_q.metadata["engine_presets"]["ue_vat3_sbd"]["static_switches"][
            "Compressed Normals Are in Position Alpha"
        ]
        is False
    )

    cfg_ldr = BakeConfig(
        output_dir=Path(),
        output_name="ClothLDR",
        frame_start=1,
        frame_end=10,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode="COMPRESSED_ALPHA",
        image_format="PNG16",
        use_single_row=True,
        embed_bounds_geo=False,
    )
    uv_single = profile_ue.plan_layout(20, 10, use_single_row=True)
    enc_ldr = profile_ue.encode(cfg_ldr, captured, uv_single)
    assert enc_ldr.textures[0].filename == "ClothLDR_pos.png"
    assert enc_ldr.textures[0].has_alpha is True
    assert float(enc_ldr.textures[0].pixels_rgba[..., :3].min()) >= 0.0
    assert float(enc_ldr.textures[0].pixels_rgba[..., :3].max()) <= 1.0
    assert "bounds_triangles" not in enc_ldr.extra
    assert (
        enc_ldr.metadata["engine_presets"]["ue_vat3_sbd"]["static_switches"][
            "Support Legacy Parameters and Instancing"
        ]
        is True
    )
    dec = profile_ue.decode_ue_vat3_bounds(
        enc_ldr.metadata["remap"]["packed_bound_min"],
        enc_ldr.metadata["remap"]["packed_bound_max"],
        uv_single.height,
    )
    assert dec["is_hdr"] is False
    assert dec["num_rows"] == 1
    assert abs(dec["num_frames"] - 10.0) < 1e-4


def test_plan_layout_rejects_rows_above_1980():
    """折行数超过 SideFXLabs VAT 3.0 1980 行百位编码上限时 plan_layout 提前返回 None"""
    # 1981 * 8192 = 16,228,352 顶点在 8192 宽度下需 1981 行, 超过 1980 行上限
    assert profile_ue.plan_layout(1981 * 8192, 2, use_single_row=False) is None
    assert profile_ue.plan_layout(0, 2) is None
    assert profile_ue.plan_layout(100, 1) is None
    assert profile_ue.plan_layout(8193, 2, use_single_row=True) is None
    assert profile_ue.plan_layout(1, 8193, use_single_row=True) is None
    auto = profile_ue.plan_layout(1025, 100, target_width="AUTO")
    assert auto.width * auto.height <= 256 * 512


@pytest.mark.parametrize("width", [1024, 2048, 4096, 8192])
def test_full_width_addressing_and_repeat(width):
    """用独立周期数据覆盖末列, 原保护量会把 4096 宽的 1595 列采到前一列"""
    cfg = BakeConfig(Path(), "Ramp", 1, 2, protocol="ue_vat3_sbd", target_width=width, unit_scale=1)
    cap = _make_sample_captured(2, width)
    cap.deltas.fill(0)
    cap.deltas[..., 0] = np.arange(width) % 100
    layout = profile_ue.plan_layout(width, 2, target_width=width)
    first = profile_ue.encode(cfg, cap, layout)
    assert first.metadata["validation"]["max_position_error_cm"] == 0
    mn = np.float32(first.bounds.min_xyz[1]) * np.float32(0.1)
    pad = 1 - (np.ceil(mn) - mn)
    slots = np.arange(width, dtype=np.float32)
    cols = np.floor(((slots + 0.5) / width) * pad * width)
    np.testing.assert_array_equal(cols, slots)
    second = profile_ue.encode(cfg, cap, layout, in_place=True)
    for a, b in zip(first.textures, second.textures, strict=True):
        np.testing.assert_array_equal(a.pixels_rgba, b.pixels_rgba)
    with pytest.raises(ValueError, match="in_place"):
        profile_ue.encode(cfg, cap, layout)


@pytest.mark.parametrize(
    ("rows", "frames"), [(1, 2499), (4, 625), (21, 120), (4, 1024), (8, 1024), (1, 8192)]
)
def test_tall_canvas_roundtrip(rows, frames):
    """有效高度接近半像素临界值或 8192 时, 两端均须解出精确整数帧"""
    from scripts import ue_import_vat

    h = rows * frames
    bounds = profile_ue.pack_ue_vat3_bounds(
        (-100, -100, -100), (100, 100, 100), rows, texture_size=(1024, h)
    )
    for module in (profile_ue, ue_import_vat):
        decoded = module.decode_ue_vat3_bounds(*bounds, h)
        assert decoded["num_frames"] == frames
        assert abs(1 - decoded["v_pad"]) * h < 0.49


def test_defaults_validation_and_limits():
    """直接调用也执行格式、片段和浮点范围检查"""
    cfg = BakeConfig(Path(), "Direct", 1, 4, protocol="ue_vat3_sbd")
    assert (cfg.normal_mode, cfg.use_single_row, cfg.target_width) == ("QUATERNION", False, 1024)
    clip = AnimClip("Clip", 1, 4, 24, True)
    for overrides in [
        {"image_format": "PNG8", "normal_mode": "COMPRESSED_ALPHA"},
        {"mesh_format": "GLB"},
        {"unit_scale": float("nan")},
        {"frame_end": 1},
        {"animations": (clip, clip)},
        {"animations": (replace(clip, end_frame=5),)},
        {"normal_mode": "PACKED"},
        {"fps": 0},
    ]:
        with pytest.raises(ValueError):
            validate_bake_config(replace(cfg, **overrides))
    cap = _make_sample_captured(4, 8)
    layout = profile_ue.plan_layout(8, 4)
    for value in (np.nan, np.inf, 700.0):
        cap.deltas[1, 0, 0] = value
        with pytest.raises(ValueError):
            profile_ue.encode(cfg, cap, layout)
    cap.deltas[1, 0, 0] = 1.234
    result = profile_ue.encode(replace(cfg, image_format="EXR32", export_mesh=False), cap, layout)
    assert result.metadata["validation"]["max_position_error_cm"] == 0
    assert result.metadata["mesh"]["file"] is None


def test_ldr_motion_envelope_and_legacy_range():
    """内嵌 LDR 必须包住运动顶点, Legacy 标量也应还原同一份位移"""
    cfg = BakeConfig(Path(), "Motion", 1, 2, protocol="ue_vat3_sbd", image_format="PNG16")
    cap = _make_sample_captured(2, 2)
    cap.rest_positions[:] = [[10, 0, 0], [11, 0, 0]]
    cap.deltas.fill(0)
    cap.deltas[1, :, 0] = 1
    result = profile_ue.encode(cfg, cap, profile_ue.plan_layout(2, 2))
    preset = result.metadata["engine_presets"]["ue_vat3_sbd"]
    assert result.bounds.max_xyz[0] >= 1200
    assert preset["Bound Min"] == list(result.bounds.min_xyz)
    assert preset["Bound Max"] == list(result.bounds.max_xyz)
    assert result.metadata["validation"]["max_position_error_cm"] < 0.01


def test_quaternion_block_boundaries(monkeypatch):
    """小分块与整块得到相同朝向, 跨帧半球连续且不改写调用方数据"""
    from source.core import coords

    cap = _make_sample_captured(31, 17)
    reference = build_tbn_quaternions_ue(cap.normals, cap.tangents)
    for size in (4, 67):
        monkeypatch.setattr(coords, "_TBN_BLOCK_SIZE", size)
        actual = build_tbn_quaternions_ue(cap.normals, cap.tangents)
        assert np.allclose(reference, actual, atol=1e-6)
        assert np.min(np.sum(actual[1:] * actual[:-1], axis=-1)) >= -1e-6


@pytest.mark.parametrize("width", [5, 8, 32])
@pytest.mark.parametrize("order", ["ascending", "reversed"])
def test_interleaved_scatter_direct_views(width, order):
    """非整行尾部、非满宽 POT 和倒序必须保持每个通道与填充区不串位"""
    from source.core.contracts import UVLayout
    from source.core.layout import scatter_frames_interleaved

    frames, verts = 5, 15
    rows = (verts + width - 1) // width
    layout = UVLayout(width, 32, frames, rows, order, "frame_major")
    data = np.arange(frames * verts * 4, dtype=np.float32).reshape(frames, verts, 4)
    canvas = np.zeros((32, width, 4), np.float32)
    for channels in (slice(0, 3), 3):
        scatter_frames_interleaved(canvas, data[..., channels], layout, channels)
    expected = np.zeros_like(canvas)
    for f in range(frames):
        for v in range(verts):
            slot = v if order == "ascending" else verts - 1 - v
            expected[-1 - f * rows - slot // width, slot % width] = data[f, v]
    np.testing.assert_array_equal(canvas, expected)


def test_ue_vat3_in_place_false_preserves_caller_buffers():
    """in_place=False 时不篡改调用方传入的 deltas/normals/tangents 原始数组"""
    captured = _make_sample_captured(num_frames=6, num_verts=16)
    deltas_orig = captured.deltas.copy()
    normals_orig = captured.normals.copy()
    tangents_orig = captured.tangents.copy()
    uv_layout = profile_ue.plan_layout(16, 6, use_single_row=True)
    cfg = BakeConfig(
        output_dir=Path(),
        output_name="KeepOrig",
        frame_start=1,
        frame_end=6,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode="QUATERNION",
        image_format="EXR16",
        use_single_row=True,
    )
    profile_ue.encode(cfg, captured, uv_layout, in_place=False)
    assert np.array_equal(captured.deltas, deltas_orig)
    assert np.array_equal(captured.normals, normals_orig)
    assert np.array_equal(captured.tangents, tangents_orig)


# 依次覆盖: 定宽 1024 CustomSize (1354v -> 1024x24, v_pad=1)、3 行 POT (num_rows>1, v_pad<1)、小网格 POT (u_pad<1 且 v_pad<1)、单行排布
@pytest.mark.parametrize(
    ("num_verts", "num_frames", "use_single_row", "target_width"),
    [
        (1354, 12, False, 1024),
        (20, 10, False, 1024),
        (1354, 12, False, None),
        (20, 10, False, None),
        (37, 15, True, None),
    ],
)
def test_ue_vat3_full_shader_emulation_every_vertex_every_frame(
    num_verts, num_frames, use_single_row, target_width
):
    """完整仿真 UE4 MF_VAT_SoftBodyDeformation 采样全部顶点与全部帧, 验证 CustomSize/POT/单行零错位"""
    from source.core.layout import compute_loop_uvs

    captured = _make_sample_captured(num_frames=num_frames, num_verts=num_verts)
    uv_layout = profile_ue.plan_layout(
        num_verts, num_frames, use_single_row=use_single_row, target_width=target_width
    )
    assert uv_layout is not None
    assert uv_layout.row_layout == "frame_major"
    if target_width is not None:
        assert uv_layout.width == min(target_width, num_verts)
        assert uv_layout.height == num_frames * uv_layout.num_wraps

    cfg = BakeConfig(
        output_dir=Path(),
        output_name="EmuTest",
        frame_start=1,
        frame_end=num_frames,
        fps=30,
        protocol="ue_vat3_sbd",
        normal_mode="QUATERNION",
        image_format="EXR16",
        use_single_row=use_single_row,
        target_width=target_width,
        embed_bounds_geo=True,
    )
    deltas_gt = blender_to_ue_positions(captured.deltas, unit_scale=100.0)
    normals_gt = blender_to_ue_vectors(captured.normals)

    encoded = profile_ue.encode(cfg, captured, uv_layout)
    if target_width is not None:
        assert encoded.textures[0].filename == "EmuTest_CustomSize_pos.exr"
        assert encoded.textures[1].filename == "EmuTest_CustomSize_rot.exr"
        assert encoded.metadata["textures"]["position"]["v_pad"] == 1.0
        assert (
            encoded.metadata["engine_presets"]["ue_vat3_sbd"]["static_switches"][
                "Interframe Interpolation"
            ]
            is True
        )
    pos_canvas = encoded.textures[0].pixels_rgba
    rot_canvas = encoded.textures[1].pixels_rgba
    bmin = encoded.metadata["remap"]["packed_bound_min"]
    bmax = encoded.metadata["remap"]["packed_bound_max"]

    # 1. 按 UE4 HLSL 从 float32 LocalObjectBounds 解出 U_pad / V_pad / N_frames
    bmin_f32 = tuple(float(np.float32(v)) for v in bmin)
    bmax_f32 = tuple(float(np.float32(v)) for v in bmax)
    dec_b = profile_ue.decode_ue_vat3_bounds(bmin_f32, bmax_f32, uv_layout.height)
    assert dec_b["num_rows"] == uv_layout.num_wraps
    assert abs(dec_b["num_frames"] - num_frames) < 1e-3

    # 2. 按 Blender write_vat_uv -> FBX V-flip 计算 UE4 TexCoord[1]
    verts = np.arange(num_verts, dtype=np.int32)
    uv_bl = compute_loop_uvs(verts, num_verts, uv_layout)
    uv1_u = uv_bl[0::2]
    uv1_v = np.float32(1.0) - uv_bl[1::2]
    # 确保全部真实顶点的 UV1.y 严格小于 UE4 隐藏 Bounds 三角形阈值 0.9
    assert float(uv1_v.max()) < 0.9

    u_pad = np.float32(dec_b["u_pad"])
    v_pad = np.float32(dec_b["v_pad"])
    n_dec = np.float32(dec_b["num_frames"])

    # 3. 遍历每一帧、每一个顶点按 UE4 SampleU/SampleV 近邻采样核对位置与法线
    cols = np.floor((uv1_u * u_pad) * np.float32(uv_layout.width)).astype(np.int32)
    for f in range(num_frames):
        sample_v = (uv1_v + np.float32(f) / n_dec) * v_pad
        rows_ue = np.floor(sample_v * np.float32(uv_layout.height)).astype(np.int32)
        rows_bl = (uv_layout.height - 1) - rows_ue
        sampled_pos = pos_canvas[rows_bl, cols, :3]
        sampled_q = rot_canvas[rows_bl, cols, :]
        rec_n = rotate_vector_by_quat(sampled_q, (0.0, 0.0, 1.0))

        assert float(np.abs(sampled_pos - deltas_gt[f]).max()) < 1e-3
        assert float(np.sum(rec_n * normals_gt[f], axis=-1).min()) > 0.9999
