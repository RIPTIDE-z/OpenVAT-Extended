# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""UE4/UE5 Houdini VAT 3.0 Soft Body Deformation (SBD) 编码协议 (纯 numpy, 零 bpy 依赖)

严格对齐 UE4 主干 MF_VAT_SoftBodyDeformation 与 SideFXLabs VAT 3.0 官方规范:
    - 坐标系: Blender 右手 Z-up (m) -> UE 左手 Z-up (cm, (x, -y, z) * unit_scale)
    - UV 顺序: 正序 ascending (0..V-1), 与 UE TexCoord[1] 像素中心采样一致
    - 法线支持:
        1) COMPRESSED_ALPHA: 单张 RGBA 贴图, RGB 为位移偏移, Alpha 为南极防 NaN 的 10-bit Lambert 压缩法线
        2) QUATERNION: 双张贴图 (*_pos + *_rot), Rotation Texture 存绝对 TBN 朝向四元数
    - 元数据:
        1) 按 SideFXLabs embed_data_to_bounds_msg 精确打包 HDR/LDR Bounds 小数位
        2) 输出自描述 *.vat.json 清单与可选 FBX 隐藏元数据三角形坐标
"""

import math

import numpy as np

from ..contracts import EncodedVAT, RemapBounds, TextureArtifact
from ..coords import (
    blender_to_ue_positions,
    blender_to_ue_vectors,
    build_tbn_quaternions_ue,
    rotate_vector_by_quat,
    ue_to_blender_point,
)
from ..layout import compute_loop_uvs, plan_uv_layout, scatter_frames_interleaved

# 支持的 UE VAT 3.0 SBD 法线模式
NORMAL_COMPRESSED_ALPHA = "COMPRESSED_ALPHA"
NORMAL_QUATERNION = "QUATERNION"
# 离线自检单帧最多抽检顶点数 (超大规模网格均匀跨行采样, 兼顾全折行覆盖与毫秒级耗时)
MAX_VALIDATION_VERTICES = 65536


def plan_layout(
    num_vertices,
    num_frames,
    *,
    encode_type="DEFAULT",
    normal_mode=NORMAL_COMPRESSED_ALPHA,
    use_single_row=True,
    target_width=None,
):
    """按 UE VAT 3.0 SBD 协议规划贴图分辨率与正序 ascending + 帧交错 frame_major UVLayout

    num_vertices 待编码顶点数
    num_frames 待编码总帧数
    encode_type 兼容接口占位参数 (UE VAT 3.0 SBD 始终输出位移与法线/旋转)
    normal_mode 法线编码方式 (单图或双图均不翻倍贴图高度)
    use_single_row 为 True 时单行排布, 为 False 时按 target_width (CustomSize) 或 2 的幂多行折行
    target_width 可选定宽上限 (如 1024), 设置时采用精确高度 num_frames * num_wraps (v_pad == 1.0)
    返回 UVLayout 实例, 超出 8192 分辨率或 1980 折行上限时返回 None
    """
    _ = encode_type, normal_mode
    layout = plan_uv_layout(
        num_vertices,
        num_frames,
        use_single_row=use_single_row,
        packed=False,
        vertex_order="ascending",
        row_layout="frame_major",
        target_width=target_width,
    )
    # SideFXLabs VAT 3.0 Bounds 百位编码协议上限为 1980 行, 超限时前置拦截避免采集完才报错
    if layout is None or layout.num_wraps > 1980:
        return None
    return layout


def encode_lambert_10bit(normals_ue):
    """将 UE 空间单位法线编码为 10-bit Lambert 压缩浮点 (写入 Position.A), 全域无 NaN

    normals_ue shape=(..., 3) 的 UE 空间单位法线数组
    返回 shape=(...,) 的 float32 Alpha 数组, 经 EXR16/PNG16 往返后 UE4 解码 100% 无 NaN
    """
    n = np.asarray(normals_ue, dtype=np.float32)
    nz = n[..., 2]
    # 精确南极 (0, 0, -1) 处 8*nz+8 == 0, 需显式映射到安全南极边缘避免除零翻转至北极
    south = nz < np.float32(-0.9995)
    inv_p = np.float32(1.0) / np.sqrt(
        np.maximum(np.float32(8.0) * nz + np.float32(8.0), np.float32(1e-6))
    )
    cx = n[..., 0] * inv_p
    cy = n[..., 1] * inv_p
    if np.any(south):
        cx = np.where(south, np.float32(0.0), cx)
        cy = np.where(south, np.float32(-0.48), cy)

    # 半径收缩至 0.485 并在量化后校验 f_dec < 3.995, 确保 UE4 sqrt(1 - dot/4) 在 float16 下绝对无 NaN
    r = np.hypot(cx, cy)
    over_r = r > np.float32(0.485)
    if np.any(over_r):
        scale = np.float32(0.485) / r[over_r]
        cx = cx.copy()
        cy = cy.copy()
        cx[over_r] *= scale
        cy[over_r] *= scale

    hi = np.clip(
        np.round((cx + np.float32(0.5)) * np.float32(31.5)), np.float32(0.0), np.float32(31.0)
    )
    lo = np.clip(
        np.round((cy + np.float32(0.5)) * np.float32(31.5)), np.float32(0.0), np.float32(31.0)
    )

    # 对极端格点做二次圆内校验, 越界格点向圆心 (15.5, 15.5) 回退 1 格
    fx = hi * np.float32(4.0 / 31.5) - np.float32(2.0)
    fy = lo * np.float32(4.0 / 31.5) - np.float32(2.0)
    over = (fx * fx + fy * fy) >= np.float32(3.995)
    if np.any(over):
        hi[over] += np.where(hi[over] > np.float32(15.5), np.float32(-1.0), np.float32(1.0))
        lo[over] += np.where(lo[over] > np.float32(15.5), np.float32(-1.0), np.float32(1.0))

    hi *= np.float32(32.0 / 1024.0)
    hi += lo * np.float32(1.0 / 1024.0)
    return hi


def decode_lambert_10bit_ue4(alpha):
    """按 UE4 MF_VAT_SoftBodyDeformation 的精确 HLSL 公式逆向解码 10-bit 压缩法线

    alpha shape=(...,) 的 Position.A 浮点数组
    返回 (shape=(..., 3) 本地法线数组, nan_count 越界计数)
    """
    a = np.asarray(alpha, dtype=np.float32)
    a10 = a * np.float32(1024.0)
    hi = np.floor(a10 / np.float32(32.0))
    lo = a10 - hi * np.float32(32.0)
    f2 = np.stack([hi / np.float32(31.5), lo / np.float32(31.5)], axis=-1)
    fenc = f2 * np.float32(4.0) - np.float32(2.0)
    f = np.sum(fenc * fenc, axis=-1)
    nan_count = int(np.sum(f > np.float32(4.0)))
    s = np.sqrt(np.maximum(np.float32(1.0) - f / np.float32(4.0), np.float32(0.0)))
    n_local = np.clip(
        np.stack(
            [fenc[..., 0] * s, fenc[..., 1] * s, np.float32(1.0) - f / np.float32(2.0)], axis=-1
        ),
        np.float32(-1.0),
        np.float32(1.0),
    )
    return n_local, nan_count


def _encode_max_y_code(num_rows, *, is_hdr, split_pos=False):
    """按 SideFXLabs embed_data_to_bounds_msg.parm 规则计算 BoundMax.Y 的小数编码位

    num_rows 折行数 (1..1980)
    is_hdr 是否为 HDR 浮点贴图 (True 时落入 [0.5, 1.0), False 时落入 [0.0, 0.5))
    split_pos 是否使用双位置贴图
    返回 编码到 BMax.y 小数部分的 [0, 1) 浮点数
    """
    if not (1 <= num_rows <= 1980):
        raise ValueError(f"UE VAT 3.0 num_rows must be within [1, 1980], got {num_rows}")

    hundreds = num_rows // 100
    base = (0.5 if is_hdr else 0.0) + (0.25 if split_pos else 0.0)

    if hundreds == 0:
        # 使用 0.70 (HDR) 或 0.20 (LDR): 远离 0.5 边界且整除 10, 保证百位解码严格为 0
        if not split_pos:
            return 0.70 if is_hdr else 0.20
        return base

    # 按 SideFXLabs 官方跳十规则编码百位步进 (跳过 0.1 整数倍以兼容旧版)
    step = hundreds
    if step > 18:
        step += 2
    elif step > 9:
        step += 1
    if math.floor(base / 0.25) % 2 == 0:
        return base + step * 0.01
    return base + 0.25 - step * 0.01


def pack_ue_vat3_bounds(
    base_min_ue,
    base_max_ue,
    num_rows,
    *,
    u_pad=1.0,
    v_pad=1.0,
    is_hdr=True,
    split_pos=False,
):
    """按 SideFXLabs VAT 3.0 与 UE4 MF_VAT_SoftBodyDeformation 协议打包嵌入式 Bounds

    base_min_ue UE 空间 (x, y, z) 下界 (cm)
    base_max_ue UE 空间 (x, y, z) 上界 (cm)
    num_rows 折行数 (1..1980)
    u_pad U 方向有效像素占比 (0..1]
    v_pad V 方向有效像素占比 (0..1]
    is_hdr True 为 HDR 真实浮点贴图, False 为 LDR [0, 1] 重映射贴图
    split_pos 是否启用双位置贴图
    返回 (bound_min_ue, bound_max_ue) 两个 3 元素 float 元组 (单位 cm)
    """
    # 所有轴先向外对齐到 10 cm 整数倍 (乘 0.1 后为整数), 留出小数位承载元数据
    bmin_x_10 = math.floor(float(base_min_ue[0]) / 10.0)
    bmin_y_10 = math.floor(float(base_min_ue[1]) / 10.0)
    bmin_z_10 = math.floor(float(base_min_ue[2]) / 10.0)

    bmax_x_10 = max(math.ceil(float(base_max_ue[0]) / 10.0), bmin_x_10 + 1)
    bmax_y_10 = max(math.ceil(float(base_max_ue[1]) / 10.0), bmin_y_10 + 1)
    bmax_z_10 = max(math.ceil(float(base_max_ue[2]) / 10.0), bmin_z_10 + 1)

    # BMin.x 存 V_pad, BMin.y 存 U_pad, BMin.z 存 num_rows % 100
    # 当小数部分恰为 0 (如 u_pad/v_pad == 1.0 或 rows_low == 0) 时扣减 2e-4 (0.002 cm),
    # 足以抵御 UE FBox (Origin - Extent) 在数千米跨度下的 float32 舍入误差, 防止 ceil() 跳整数
    v_frac = 1.0 - float(v_pad)
    u_frac = 1.0 - float(u_pad)
    rows_low = num_rows % 100
    eps_10 = 2e-4
    if v_frac < eps_10:
        v_frac = eps_10
    if u_frac < eps_10:
        u_frac = eps_10
    z_frac = rows_low * 0.01 if rows_low > 0 else 1e-3

    bound_min = (
        round((bmin_x_10 - v_frac) * 10.0, 6),
        round((bmin_y_10 - u_frac) * 10.0, 6),
        round((bmin_z_10 - z_frac) * 10.0, 6),
    )

    # BMax.y 存 is_hdr / split_pos / num_rows 百位
    max_y_code = _encode_max_y_code(num_rows, is_hdr=is_hdr, split_pos=split_pos)
    bound_max = (
        round(bmax_x_10 * 10.0, 6),
        round((bmax_y_10 + max_y_code) * 10.0, 6),
        round(bmax_z_10 * 10.0, 6),
    )
    return bound_min, bound_max


def decode_ue_vat3_bounds(bound_min, bound_max, tex_height):
    """按 UE4 MF_VAT_SoftBodyDeformation 完全相同的数学节点反向解析 Bounds 元数据

    bound_min (x, y, z) UE Bounds 最小值 (cm)
    bound_max (x, y, z) UE Bounds 最大值 (cm)
    tex_height 贴图像素高度
    返回 包含 is_hdr、u_pad、v_pad、num_rows、num_frames 的字典
    """
    bmin = [v * 0.1 for v in bound_min]
    bmax = [v * 0.1 for v in bound_max]

    v_pad = 1.0 - (math.ceil(bmin[0]) - bmin[0])
    u_pad = 1.0 - (math.ceil(bmin[1]) - bmin[1])
    rows_low = round((math.ceil(bmin[2]) - bmin[2]) * 100.0)

    frac_max_y = bmax[1] - math.floor(bmax[1])
    is_hdr = frac_max_y >= 0.5
    code_100 = round(frac_max_y * 100.0)
    if (code_100 % 25) < 0.05 or (code_100 % 10) < 0.05:
        hundreds = 0
    else:
        step = 25 - abs((code_100 % 50) - 25)
        hundreds = step - (step // 10)

    num_rows = int(rows_low + hundreds * 100)
    num_frames = round(tex_height * v_pad) / num_rows if num_rows > 0 else float("nan")
    return {
        "is_hdr": is_hdr,
        "u_pad": u_pad,
        "v_pad": v_pad,
        "num_rows": num_rows,
        "num_frames": num_frames,
    }


def _compute_active_ratios(uv_layout, num_vertices):
    """计算 POT 多行折行或单行排布下的 U_pad 与 V_pad 有效像素占比

    uv_layout UVLayout 布局契约
    num_vertices 顶点数
    返回 (u_pad, v_pad)
    """
    active_w = min(uv_layout.width, num_vertices)
    active_h = uv_layout.num_frames * uv_layout.num_wraps
    return active_w / uv_layout.width, active_h / uv_layout.height


def _offline_validate(deltas_ue, normals_ue, pos_canvas, rot_canvas, uv_layout, options):
    """按 UE4 MF_VAT_SoftBodyDeformation 完整着色器路径仿真解码首/中/尾帧, 写入 *.vat.json

    完整走通 compute_loop_uvs -> FBX V 翻转 -> decode_ue_vat3_bounds -> SampleU/SampleV
    近邻采样 -> 位置与法线还原, 避免编码/校验循环自证
    """
    num_frames, num_verts, _ = deltas_ue.shape
    sample_frames = sorted({0, num_frames // 2, num_frames - 1})
    use_compressed_alpha = options["use_compressed"]
    bmin_arr = np.asarray(options["norm_bmin"], dtype=np.float32)
    bmax_arr = np.asarray(options["norm_bmax"], dtype=np.float32)

    # 1. 复现 Blender 写入 FBX 再导入 UE4 后的实际 UV1 (超大网格均匀抽样覆盖全部折行)
    if num_verts > MAX_VALIDATION_VERTICES:
        vert_indices = np.linspace(0, num_verts - 1, MAX_VALIDATION_VERTICES, dtype=np.int32)
    else:
        vert_indices = np.arange(num_verts, dtype=np.int32)
    uv_flat = compute_loop_uvs(vert_indices, num_verts, uv_layout)
    uv1_u = uv_flat[0::2]
    uv1_v_ue = np.float32(1.0) - uv_flat[1::2]

    # 2. 按 UE4 HLSL 从打包 Bounds 解出 U_pad / V_pad / N_frames / is_hdr (经 float32 舍入模拟 FBX)
    bmin_f32 = tuple(float(np.float32(v)) for v in options["norm_bmin"])
    bmax_f32 = tuple(float(np.float32(v)) for v in options["norm_bmax"])
    decoded_b = decode_ue_vat3_bounds(bmin_f32, bmax_f32, uv_layout.height)
    is_hdr = decoded_b["is_hdr"]
    u_pad = np.float32(decoded_b["u_pad"])
    v_pad = np.float32(decoded_b["v_pad"])
    n_frames_dec = np.float32(decoded_b["num_frames"])

    # 3. 按 MF_VAT_SoftBodyDeformation: SampleU = UV1.x * U_pad, SampleV = (UV1.y + f / N) * V_pad
    sample_u = uv1_u * u_pad
    cols = np.clip(
        np.floor(sample_u * np.float32(uv_layout.width)).astype(np.int32), 0, uv_layout.width - 1
    )

    max_pos_err = 0.0
    min_nrm_dot = 1.0
    total_nans = 0

    for f_idx in sample_frames:
        sample_v = uv1_v_ue * v_pad + (np.float32(f_idx) / n_frames_dec) * v_pad
        rows_ue = np.clip(
            np.floor(sample_v * np.float32(uv_layout.height)).astype(np.int32),
            0,
            uv_layout.height - 1,
        )
        rows_bl = (uv_layout.height - 1) - rows_ue
        sampled_pos = pos_canvas[rows_bl, cols, :]
        # 模拟 EXR16 半精度往返以便真实反映目标贴图精度
        pos_rgb = sampled_pos[:, :3].astype(np.float16).astype(np.float32)
        dec_delta = pos_rgb if is_hdr else bmin_arr + pos_rgb * (bmax_arr - bmin_arr)
        gt_delta = (
            deltas_ue[f_idx, vert_indices]
            if num_verts > MAX_VALIDATION_VERTICES
            else deltas_ue[f_idx]
        )
        err = float(np.abs(dec_delta - gt_delta).max())
        max_pos_err = max(max_pos_err, err)

        if use_compressed_alpha:
            alpha_f16 = sampled_pos[:, 3].astype(np.float16)
            dec_nrm, nans = decode_lambert_10bit_ue4(alpha_f16)
            total_nans += nans
        else:
            q_raw = rot_canvas[rows_bl, cols, :].astype(np.float16).astype(np.float32)
            q = q_raw if is_hdr else q_raw * np.float32(2.0) - np.float32(1.0)
            dec_nrm = rotate_vector_by_quat(q, (0.0, 0.0, 1.0))

        dec_len = np.linalg.norm(dec_nrm, axis=-1, keepdims=True)
        dec_unit = dec_nrm / np.maximum(dec_len, np.float32(1e-8))
        gt_nrm = (
            normals_ue[f_idx, vert_indices]
            if num_verts > MAX_VALIDATION_VERTICES
            else normals_ue[f_idx]
        )
        dots = np.sum(dec_unit * gt_nrm, axis=-1)
        min_nrm_dot = min(min_nrm_dot, float(dots.min()))

    return {
        "sampled_frames": [f + 1 for f in sample_frames],
        "sampled_vertices": int(vert_indices.shape[0]),
        "max_position_error_cm": round(max_pos_err, 5),
        "min_normal_dot": round(min_nrm_dot, 5),
        "nan_count": total_nans,
    }


def _build_metadata_json(config, uv_layout, info, validation):
    """组装自描述 *.vat.json 清单, 供 UE4/UE5 参数化导入脚本直接消费"""
    delta_min_ue = info["delta_min_ue"]
    delta_max_ue = info["delta_max_ue"]
    pos_ext = [round(max(0.0, float(v)), 4) for v in delta_max_ue]
    neg_ext = [round(max(0.0, -float(v)), 4) for v in delta_min_ue]
    # 未显式定义动画片段时与项目母材质 M_SBD_VAT 保持一致 (Auto Playback = True)
    looping_any = any(clip.looping for clip in config.animations) if config.animations else True
    use_compressed = info["use_compressed"]
    is_hdr = info["is_hdr"]

    textures_meta = {
        "position": {
            "file": info["pos_filename"],
            "width": uv_layout.width,
            "height": uv_layout.height,
            "num_rows": uv_layout.num_wraps,
            "u_pad": round(info["u_pad"], 6),
            "v_pad": round(info["v_pad"], 6),
            "format": config.image_format,
            "hdr": is_hdr,
            "alpha_semantic": "lambert_10bit_normal" if use_compressed else "opaque",
        }
    }
    if info["rot_filename"] is not None:
        textures_meta["rotation"] = {
            "file": info["rot_filename"],
            "width": uv_layout.width,
            "height": uv_layout.height,
            "num_rows": uv_layout.num_wraps,
            "u_pad": round(info["u_pad"], 6),
            "v_pad": round(info["v_pad"], 6),
            "format": config.image_format,
            "hdr": is_hdr,
            "semantic": "quaternion_xyzw_tbn",
        }

    mesh_ext = "fbx" if config.mesh_format == "FBX" else config.mesh_format.lower()
    use_legacy = not config.embed_bounds_geo
    active_bmin = info["legacy_bmin"] if use_legacy else info["embed_bmin"]
    active_bmax = info["legacy_bmax"] if use_legacy else info["embed_bmax"]

    return {
        "schema_version": "1.0",
        "protocol": "houdini_vat3_sbd",
        "coordinate_system": {
            "target": "unreal",
            "handedness": "left",
            "up_axis": "Z",
            "unit_scale": float(config.unit_scale),
        },
        "mesh": {
            "file": f"{config.output_name}.{mesh_ext}",
            "vertex_count": info["num_verts"],
            "vat_uv_channel": 1,
            "vertex_order": uv_layout.vertex_order,
            "rest_frame": config.frame_start,
            "embedded_bounds_geo": config.embed_bounds_geo,
            "positive_bounds_extension": pos_ext,
            "negative_bounds_extension": neg_ext,
        },
        "textures": textures_meta,
        "remap": {
            "min": [round(float(v), 4) for v in delta_min_ue],
            "max": [round(float(v), 4) for v in delta_max_ue],
            "packed_bound_min": list(active_bmin),
            "packed_bound_max": list(active_bmax),
        },
        "animations": {
            clip.name: {
                "start_frame": clip.start_frame,
                "end_frame": clip.end_frame,
                "fps": clip.framerate,
                "looping": clip.looping,
            }
            for clip in config.animations
        },
        "engine_presets": {
            "ue_vat3_sbd": {
                "Houdini FPS": float(config.fps),
                "Display Frame": 1.0,
                "Bound Min": list(info["legacy_bmin"]),
                "Bound Max": list(info["legacy_bmax"]),
                "static_switches": {
                    "Auto Playback": looping_any,
                    "Support Legacy Parameters and Instancing": use_legacy,
                    "Compressed Normals Are in Position Alpha": use_compressed,
                    "Use Compressed Normals": use_compressed,
                    "Interframe Interpolation": bool(config.interframe_interpolation),
                },
            }
        },
        "validation": validation,
    }


def encode(config, captured, uv_layout, *, in_place=True):
    """按 UE4/UE5 Houdini VAT 3.0 SBD 协议编码位置、法线/四元数贴图与自描述 *.vat.json

    config BakeConfig 烘焙配置
    captured CapturedAnimation 原始采集缓冲
    uv_layout UVLayout 布局契约
    in_place 为 True 时直接原地翻转并缩放 captured 的位移/法线/切线缓冲, 减少峰值内存占用
    返回 EncodedVAT 标准化产物
    """
    deltas_ue = blender_to_ue_positions(
        captured.deltas, unit_scale=config.unit_scale, in_place=in_place
    )
    normals_ue = blender_to_ue_vectors(captured.normals, in_place=in_place)
    num_verts = deltas_ue.shape[1]

    is_hdr = "EXR" in config.image_format.upper()
    use_compressed = config.normal_mode != NORMAL_QUATERNION
    u_pad, v_pad = _compute_active_ratios(uv_layout, num_verts)

    delta_min_ue = deltas_ue.min(axis=(0, 1))
    delta_max_ue = deltas_ue.max(axis=(0, 1))

    # Legacy 标量参数的 Bounds 只需包裹位移范围 (HDR 下为轻量占位, LDR 下为真实位移范围)
    legacy_base_min = (0.0, 0.0, 0.0) if is_hdr else tuple(float(v) for v in delta_min_ue)
    legacy_base_max = (0.0, 0.0, 0.0) if is_hdr else tuple(float(v) for v in delta_max_ue)
    legacy_bmin, legacy_bmax = pack_ue_vat3_bounds(
        legacy_base_min,
        legacy_base_max,
        uv_layout.num_wraps,
        u_pad=u_pad,
        v_pad=v_pad,
        is_hdr=is_hdr,
    )

    # 嵌入 FBX 网格的 Bounds 必须严格包住静止网格本身 (按实际 FBX 导出单位倍率换算到 UE 厘米)
    fbx_scale = float(config.fbx_unit_scale)
    if captured.rest_positions is not None:
        rest_ue = blender_to_ue_positions(captured.rest_positions, unit_scale=fbx_scale)
        rest_min_ue = rest_ue.min(axis=0)
        rest_max_ue = rest_ue.max(axis=0)
        embed_base_min = np.minimum(rest_min_ue, delta_min_ue) if not is_hdr else rest_min_ue
        embed_base_max = np.maximum(rest_max_ue, delta_max_ue) if not is_hdr else rest_max_ue
    else:
        embed_base_min = legacy_base_min
        embed_base_max = legacy_base_max

    embed_bmin, embed_bmax = pack_ue_vat3_bounds(
        embed_base_min,
        embed_base_max,
        uv_layout.num_wraps,
        u_pad=u_pad,
        v_pad=v_pad,
        is_hdr=is_hdr,
    )

    # 确定 LDR 归一化使用的实际 Bounds (非 Legacy 时与网格内嵌 Bounds 一致)
    norm_bmin = embed_bmin if config.embed_bounds_geo else legacy_bmin
    norm_bmax = embed_bmax if config.embed_bounds_geo else legacy_bmax

    if is_hdr:
        pos_rgb = deltas_ue
    else:
        bmin_f32 = np.asarray(norm_bmin, dtype=np.float32)
        bspan_f32 = np.asarray(norm_bmax, dtype=np.float32) - bmin_f32
        safe_span = np.where(bspan_f32 != np.float32(0.0), bspan_f32, np.float32(1.0))
        pos_rgb = np.clip((deltas_ue - bmin_f32) / safe_span, np.float32(0.0), np.float32(1.0))

    pos_canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
    pos_canvas[..., 3] = np.float32(1.0)
    scatter_frames_interleaved(pos_canvas, pos_rgb, uv_layout, slice(0, 3))

    ext = ".exr" if is_hdr else ".png"
    # 定宽 CustomSize 模式下在贴图名自动附加 _CustomSize 标记, 匹配项目 UE AssetCheck 的非 POT 豁免规范
    use_custom_tag = (
        not config.use_single_row
        and config.target_width is not None
        and "customsize" not in config.output_name.lower()
    )
    tex_prefix = f"{config.output_name}_CustomSize" if use_custom_tag else config.output_name
    pos_filename = f"{tex_prefix}_pos{ext}"
    rot_filename = None
    rot_canvas = None
    textures = []

    if use_compressed:
        # 将 10-bit Lambert 压缩法线按相同帧交错行序写入 Position.A
        alpha_fv = encode_lambert_10bit(normals_ue)
        scatter_frames_interleaved(pos_canvas, alpha_fv, uv_layout, 3)

        textures.append(
            TextureArtifact(
                filename=pos_filename,
                pixels_rgba=pos_canvas,
                raw_format=config.image_format,
                is_normal=False,
                has_alpha=True,
                reload_for_preview=False,
            )
        )
    else:
        tangents_ue = (
            blender_to_ue_vectors(captured.tangents, in_place=in_place)
            if captured.tangents is not None
            else None
        )
        quats = build_tbn_quaternions_ue(normals_ue, tangents_ue, in_place=in_place)
        if not is_hdr:
            # LDR 模式下直接原地重映射 [-1, 1] -> [0, 1], 避免分配第二份 (F, V, 4) 缓冲
            quats *= np.float32(0.5)
            quats += np.float32(0.5)

        rot_canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
        scatter_frames_interleaved(rot_canvas, quats, uv_layout, slice(0, 4))

        rot_filename = f"{tex_prefix}_rot{ext}"
        textures.append(
            TextureArtifact(
                filename=pos_filename,
                pixels_rgba=pos_canvas,
                raw_format=config.image_format,
                is_normal=False,
                has_alpha=False,
                reload_for_preview=False,
            )
        )
        textures.append(
            TextureArtifact(
                filename=rot_filename,
                pixels_rgba=rot_canvas,
                raw_format=config.image_format,
                is_normal=True,
                has_alpha=True,
                reload_for_preview=False,
            )
        )

    pack_info = {
        "num_verts": num_verts,
        "delta_min_ue": delta_min_ue,
        "delta_max_ue": delta_max_ue,
        "legacy_bmin": legacy_bmin,
        "legacy_bmax": legacy_bmax,
        "embed_bmin": embed_bmin,
        "embed_bmax": embed_bmax,
        "norm_bmin": norm_bmin,
        "norm_bmax": norm_bmax,
        "u_pad": u_pad,
        "v_pad": v_pad,
        "is_hdr": is_hdr,
        "use_compressed": use_compressed,
        "pos_filename": pos_filename,
        "rot_filename": rot_filename,
    }
    validation = _offline_validate(
        deltas_ue, normals_ue, pos_canvas, rot_canvas, uv_layout, pack_info
    )
    metadata = _build_metadata_json(config, uv_layout, pack_info, validation)

    # 构造两个在 UE 中自动塌缩隐藏的 Bounds 元数据三角形 (在 UE 空间严格内缩再转回 Blender 坐标)
    extra = {}
    if config.embed_bounds_geo:
        tri_size_cm = 0.01
        bx0, by0, bz0 = embed_bmin
        bx1, by1, bz1 = embed_bmax
        # 最小角三角形向包络盒内部 (+X/+Y) 延伸, 最大角三角形向包络盒内部 (-X/-Y) 延伸
        min_tri_ue = (
            (bx0, by0, bz0),
            (bx0 + tri_size_cm, by0, bz0),
            (bx0, by0 + tri_size_cm, bz0),
        )
        max_tri_ue = (
            (bx1, by1, bz1),
            (bx1 - tri_size_cm, by1, bz1),
            (bx1, by1 - tri_size_cm, bz1),
        )
        extra["bounds_triangles"] = {
            "min_tri_bl": tuple(
                ue_to_blender_point(p, fbx_unit_scale=fbx_scale) for p in min_tri_ue
            ),
            "max_tri_bl": tuple(
                ue_to_blender_point(p, fbx_unit_scale=fbx_scale) for p in max_tri_ue
            ),
        }

    return EncodedVAT(
        textures=tuple(textures),
        uv_layout=uv_layout,
        bounds=RemapBounds(min_xyz=norm_bmin, max_xyz=norm_bmax),
        metadata_filename=f"{config.output_name}.vat.json",
        metadata=metadata,
        enable_blender_preview=False,
        extra=extra,
    )
