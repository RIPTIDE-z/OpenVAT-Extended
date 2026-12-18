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
from functools import lru_cache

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
    normal_mode=NORMAL_QUATERNION,
    use_single_row=None,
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
    if (
        num_frames < 2
        or encode_type != "DEFAULT"
        or normal_mode not in {NORMAL_COMPRESSED_ALPHA, NORMAL_QUATERNION}
    ):
        return None
    if use_single_row is None and target_width is None:
        target_width = 1024
    if target_width == "AUTO":
        # 各候选都先通过贴图尺寸与折行校验, 像素数相同时优先项目常用宽度
        candidates = (
            plan_layout(num_vertices, num_frames, use_single_row=False, target_width=w)
            for w in (1024, 512, 2048, 256, 4096, 8192, None)
        )
        return min((a for a in candidates if a), key=lambda a: a.width * a.height, default=None)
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


@lru_cache(maxsize=1)
def _south_codes():
    """南极附近投影奇异, 预计算局部方向到最近可解码格点的小表"""
    codes = np.arange(1024, dtype=np.float32) / 1024
    decoded, _ = decode_lambert_10bit_ue4(codes)
    # 越界解码也会被 clamp 到 -1, 故用未裁剪的半径筛选合法码
    grid = np.indices((32, 32), dtype=np.float32).reshape(2, -1) / 31.5 * 4 - 2
    valid = (np.sum(grid * grid, axis=0) < 3.995) & (decoded[:, 2] < -0.55)
    axis = (np.arange(65, dtype=np.float32) - 32) / 48
    x, y = np.meshgrid(axis, axis, indexing="ij")
    samples = np.stack([x, y, -np.sqrt(1 - x * x - y * y)], axis=-1)
    scores = np.einsum("ijk,lk->ijl", samples, decoded[valid])
    return codes[valid][scores.argmax(axis=-1)]


def encode_lambert_10bit(normals_ue):
    """将 UE 空间单位法线编码为 10-bit Lambert 压缩浮点 (写入 Position.A)

    normals_ue shape=(..., 3) 的 UE 空间单位法线数组
    返回 shape=(...,) 的 float32 Alpha 数组, 不适用于 8 位 Alpha
    """
    n = np.asarray(normals_ue, dtype=np.float32)
    if n.size <= 3 * 65536:
        return _lambert_block(n)
    # 限制投影和量化暂存, 避免在整段动画上同时保留多张通道副本
    values = n.reshape(-1, 3)
    result = np.empty(len(values), dtype=np.float32)
    for start in range(0, len(values), 65536):
        result[start : start + 65536] = _lambert_block(values[start : start + 65536])
    return result.reshape(n.shape[:-1])


def _lambert_block(n):
    """投影单个方向块, 南极区域改用有效码字"""
    nz = n[..., 2]
    south = nz < np.float32(-0.75)
    inv_p = np.float32(1.0) / np.sqrt(
        np.maximum(np.float32(8.0) * nz + np.float32(8.0), np.float32(1e-6))
    )
    cx = n[..., 0] * inv_p
    cy = n[..., 1] * inv_p
    hi = np.clip(
        np.round((cx + np.float32(0.5)) * np.float32(31.5)), np.float32(0.0), np.float32(31.0)
    )
    lo = np.clip(
        np.round((cy + np.float32(0.5)) * np.float32(31.5)), np.float32(0.0), np.float32(31.0)
    )

    # 其余单位法线投影半径至多 sqrt(1.75/8), 叠加半格量化仍在安全圆内
    alpha = np.asarray((hi * 32 + lo) / 1024, dtype=np.float32)
    if np.any(south):
        xy = np.rint(n[south, :2] * 48).astype(np.int32) + 32
        alpha[south] = _south_codes()[xy[:, 0], xy[:, 1]]
    return alpha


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
    texture_size=(8192, 8192),
):
    """按 SideFXLabs VAT 3.0 与 UE4 MF_VAT_SoftBodyDeformation 协议打包嵌入式 Bounds

    base_min_ue UE 空间 (x, y, z) 下界 (cm)
    base_max_ue UE 空间 (x, y, z) 上界 (cm)
    num_rows 折行数 (1..1980)
    u_pad U 方向有效像素占比 (0..1]
    v_pad V 方向有效像素占比 (0..1]
    is_hdr True 为 HDR 真实浮点贴图, False 为 LDR [0, 1] 重映射贴图
    split_pos 是否启用双位置贴图
    texture_size 贴图宽高, 按像素限制保护量, 避免大图串列或少解一帧
    返回 (bound_min_ue, bound_max_ue) 两个 3 元素 float 元组 (单位 cm)
    """
    # 所有轴先向外对齐到 10 cm 整数倍 (乘 0.1 后为整数), 留出小数位承载元数据
    bmin_x_10 = math.floor(float(base_min_ue[0]) / 10.0)
    bmin_y_10 = math.floor(float(base_min_ue[1]) / 10.0)
    bmin_z_10 = math.floor(float(base_min_ue[2]) / 10.0)

    bmax_x_10 = max(math.ceil(float(base_max_ue[0]) / 10.0), bmin_x_10 + 1)
    bmax_y_10 = max(math.ceil(float(base_max_ue[1]) / 10.0), bmin_y_10 + 1)
    bmax_z_10 = max(math.ceil(float(base_max_ue[2]) / 10.0), bmin_z_10 + 1)

    # 满幅时向整数内侧偏移至多 1/4 像素, 给 FBX 与 FBox 舍入各留余量
    width, height = texture_size
    if min(width, height) <= 0 or not (0 < u_pad <= 1 and 0 < v_pad <= 1):
        raise ValueError("无效的 UE 贴图尺寸或有效占比")
    v_frac = max(1.0 - float(v_pad), min(2e-4, 0.25 / height))
    u_frac = max(1.0 - float(u_pad), min(2e-4, 0.25 / width))
    rows_low = num_rows % 100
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
    """按 UE4 MF_VAT_SoftBodyDeformation 的单精度计算顺序解析 Bounds 元数据

    bound_min (x, y, z) UE Bounds 最小值 (cm)
    bound_max (x, y, z) UE Bounds 最大值 (cm)
    tex_height 贴图像素高度
    返回 包含 is_hdr、u_pad、v_pad、num_rows、num_frames 的字典
    """
    # HLSL 浮点乘法在 ceil 前已舍入, 不能用 Python 双精度近似整数边界
    bmin = (np.asarray(bound_min, dtype=np.float32) * np.float32(0.1)).tolist()
    bmax = (np.asarray(bound_max, dtype=np.float32) * np.float32(0.1)).tolist()

    fractions = np.asarray([math.ceil(x) - x for x in bmin], dtype=np.float32)
    v_pad, u_pad = (1 - fractions[:2]).tolist()
    rows_low = round(float(fractions[2] * np.float32(100)))

    frac_max_y = np.float32(bmax[1] - math.floor(bmax[1]))
    is_hdr = bool(frac_max_y >= 0.5)
    code_100 = round(float(frac_max_y * np.float32(100)))
    if (code_100 % 25) < 0.05 or (code_100 % 10) < 0.05:
        hundreds = 0
    else:
        step = 25 - abs((code_100 % 50) - 25)
        hundreds = step - (step // 10)

    num_rows = int(rows_low + hundreds * 100)
    num_frames = (
        round(float(np.float32(tex_height * v_pad))) / num_rows if num_rows > 0 else float("nan")
    )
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


def _validate_addresses(layout, num_verts, bounds, hdr):
    """逐列和逐活动行检查半像素边界, 不分配顶点数乘帧数的索引表"""
    d = decode_ue_vat3_bounds(*bounds, layout.height)
    w, h = layout.width, layout.height
    u, v = _compute_active_ratios(layout, num_verts)
    if (
        d["num_rows"] != layout.num_wraps
        or d["num_frames"] != layout.num_frames
        or d["is_hdr"] != hdr
        or abs(d["u_pad"] - u) * w >= 0.49
        or abs(d["v_pad"] - v) * h >= 0.49
    ):
        raise ValueError("Bounds 精度不足, 无法准确还原帧数或像素中心, 请调整排布或关闭内嵌 Bounds")
    cols = np.arange(min(num_verts, w), dtype=np.int32)
    xs = compute_loop_uvs(cols, num_verts, layout)[::2]
    wraps = np.arange(layout.num_wraps, dtype=np.int32)
    ys = 1 - compute_loop_uvs(wraps * w, num_verts, layout)[1::2]
    offset = np.arange(layout.num_frames, dtype=np.float32)[:, None] / layout.num_frames
    rows = (ys + offset) * np.float32(d["v_pad"]) * h
    if (
        np.any(ys >= 0.9)
        or not np.array_equal(np.floor(xs * np.float32(d["u_pad"]) * w), cols)
        or not np.array_equal(np.floor(rows.ravel()), np.arange(rows.size))
    ):
        raise ValueError("UE VAT 寻址偏离目标像素, 请调整宽度或减少帧数")
    return d


def _projected_bounds(config, info):
    """估算 FBX 往返和扩展后 FBox 精度; 导入器仍须检查引擎实际结果"""
    lo, hi = np.asarray([info["norm_bmin"], info["norm_bmax"]], dtype=np.float32)
    if not config.embed_bounds_geo:
        return lo, hi
    scale = np.float32(config.fbx_unit_scale or 100)
    lo = lo / scale * scale
    hi = hi / scale * scale
    if info["is_hdr"]:
        lo -= np.ceil(np.maximum(0, -info["delta_min_ue"]) / 10) * 10
        hi += np.ceil(np.maximum(0, info["delta_max_ue"]) / 10) * 10
    center = (hi + lo) * 0.5
    extent = (hi - lo) * 0.5
    return center - extent, center + extent


def _quantize(samples, fmt):
    """按目标文件位深仿真, 平台最终纹理精度由 UE 端另行确认"""
    if fmt == "EXR32":
        return samples
    if fmt == "EXR16":
        return samples.astype(np.float16).astype(np.float32)
    levels = 255 if fmt == "PNG8" else 65535
    return (np.rint(samples.astype(np.float64) * levels) / levels).astype(np.float32)


def _offline_validate(deltas_ue, normals_ue, pos_canvas, rot_canvas, uv_layout, options):
    """按源文件精度抽检首/中/尾帧的整数帧采样, 不替代 UE 平台纹理和插值验收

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
    decoded_b = options["decoded"]
    fmt = options["format"]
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
        sampled_pos = _quantize(pos_canvas[rows_bl, cols, :], fmt)
        pos_rgb = sampled_pos[:, :3]
        dec_delta = pos_rgb if is_hdr else bmin_arr + pos_rgb * (bmax_arr - bmin_arr)
        gt_delta = (
            deltas_ue[f_idx, vert_indices]
            if num_verts > MAX_VALIDATION_VERTICES
            else deltas_ue[f_idx]
        )
        err = float(np.abs(dec_delta - gt_delta).max())
        if not math.isfinite(err):
            raise ValueError(f"第 {f_idx + 1} 帧位置解码非有限")
        max_pos_err = max(max_pos_err, err)

        if use_compressed_alpha:
            dec_nrm, nans = decode_lambert_10bit_ue4(sampled_pos[:, 3])
            total_nans += nans
        else:
            q_raw = _quantize(rot_canvas[rows_bl, cols, :], fmt)
            q = q_raw if is_hdr else q_raw * np.float32(2.0) - np.float32(1.0)
            if not np.allclose(
                np.einsum("ij,ij->i", q, q), 1, atol=0.02 if fmt == "PNG8" else 0.002
            ):
                raise ValueError(f"第 {f_idx + 1} 帧四元数不是有效的单位旋转")
            dec_nrm = rotate_vector_by_quat(q, (0.0, 0.0, 1.0))

        dec_len = np.linalg.norm(dec_nrm, axis=-1, keepdims=True)
        dec_unit = dec_nrm / np.maximum(dec_len, np.float32(1e-8))
        gt_nrm = (
            normals_ue[f_idx, vert_indices]
            if num_verts > MAX_VALIDATION_VERTICES
            else normals_ue[f_idx]
        )
        dots = np.sum(dec_unit * gt_nrm, axis=-1)
        if not np.isfinite(dots).all():
            raise ValueError(f"第 {f_idx + 1} 帧法线解码非有限")
        min_nrm_dot = min(min_nrm_dot, float(dots.min()))

    if total_nans or min_nrm_dot < (0.94 if use_compressed_alpha else 0.999):
        raise ValueError("UE VAT 离线解码出现无效法线或方向偏差过大")
    return {
        "precision": fmt,
        "addressing": "all_active_rows_and_columns",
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
    pos_ext = [max(0.0, float(v)) for v in delta_max_ue]
    neg_ext = [max(0.0, -float(v)) for v in delta_min_ue]
    # 未显式定义动画片段时与项目母材质 M_SBD_VAT 保持一致 (Auto Playback = True)
    auto_play = all(clip.looping for clip in config.animations)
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
    active_bmin = info["norm_bmin"]
    active_bmax = info["norm_bmax"]

    return {
        "schema_version": "1.0",
        "protocol": "houdini_vat3_sbd",
        "frame_count": config.num_frames,
        "frame_start": config.frame_start,
        "frame_end": config.frame_end,
        "coordinate_system": {
            "target": "unreal",
            "handedness": "left",
            "up_axis": "Z",
            "unit_scale": float(config.unit_scale or config.fbx_unit_scale or 100),
            "fbx_unit_scale": float(config.fbx_unit_scale or 100),
        },
        "mesh": {
            "file": f"{config.output_name}.{mesh_ext}" if config.export_mesh else None,
            "vertex_count": info["num_verts"],
            "vat_uv_channel": 1,
            "vertex_order": uv_layout.vertex_order,
            "row_layout": uv_layout.row_layout,
            "proxy_method": config.proxy_method,
            "rest_frame": config.frame_start if config.rest_frame is None else config.rest_frame,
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
                "Bound Min": list(info["legacy_bmin"] if is_hdr else active_bmin),
                "Bound Max": list(info["legacy_bmax"] if is_hdr else active_bmax),
                "static_switches": {
                    "Auto Playback": auto_play,
                    "Support Legacy Parameters and Instancing": use_legacy,
                    "Compressed Normals Are in Position Alpha": use_compressed,
                    "Use Compressed Normals": use_compressed,
                    "Interframe Interpolation": bool(config.interframe_interpolation),
                },
            }
        },
        "validation": validation,
    }


def _bounds_info(config, captured, layout, deltas):
    """分别处理位移重映射、静态基准和实际动画包络, 避免 LDR 剔除运动顶点"""
    num_verts = deltas.shape[1]
    hdr = config.image_format.startswith("EXR")
    u, v = _compute_active_ratios(layout, num_verts)
    lo, hi = deltas.min(axis=(0, 1)), deltas.max(axis=(0, 1))
    if not (np.isfinite(lo).all() and np.isfinite(hi).all()):
        raise ValueError("UE 单位换算后位移超出浮点范围")
    if config.image_format == "EXR16" and max(hi.max(), -lo.min()) > 65504:
        raise ValueError("位移超出 EXR16 可表示的 ±65504 cm 范围")
    opts = {"u_pad": u, "v_pad": v, "is_hdr": hdr, "texture_size": (layout.width, layout.height)}
    zero = (0.0, 0.0, 0.0)
    legacy = pack_ue_vat3_bounds(zero if hdr else lo, zero if hdr else hi, layout.num_wraps, **opts)
    active = legacy
    if config.embed_bounds_geo:
        if captured.rest_positions is None:
            raise ValueError("网格内嵌 Bounds 需要静态基准坐标")
        rest = blender_to_ue_positions(
            captured.rest_positions, unit_scale=config.fbx_unit_scale or 100.0
        )
        low, high = rest.min(axis=0), rest.max(axis=0)
        if not hdr:
            # LDR 用同一组上下界还原位移并进行剔除, 按点求和比叠加两个独立极值更紧
            low = np.minimum(low, lo)
            high = np.maximum(high, hi)
            for frame in deltas:
                posed = rest + frame
                low = np.minimum(low, posed.min(axis=0))
                high = np.maximum(high, posed.max(axis=0))
        active = pack_ue_vat3_bounds(low, high, layout.num_wraps, **opts)
    info = {
        "num_verts": num_verts,
        "delta_min_ue": lo,
        "delta_max_ue": hi,
        "legacy_bmin": legacy[0],
        "legacy_bmax": legacy[1],
        "norm_bmin": active[0],
        "norm_bmax": active[1],
        "u_pad": u,
        "v_pad": v,
        "is_hdr": hdr,
        "format": config.image_format,
        "use_compressed": config.normal_mode == NORMAL_COMPRESSED_ALPHA,
    }
    _validate_addresses(layout, num_verts, active, hdr)
    info["decoded"] = _validate_addresses(layout, num_verts, _projected_bounds(config, info), hdr)
    return info


def encode(config, captured, uv_layout, *, in_place=False):
    """按 UE4/UE5 Houdini VAT 3.0 SBD 协议编码位置、法线/四元数贴图与自描述 *.vat.json

    config BakeConfig 烘焙配置
    captured CapturedAnimation 原始采集缓冲
    uv_layout UVLayout 布局契约
    in_place 为 True 时直接原地翻转并缩放 captured 的位移/法线/切线缓冲, 减少峰值内存占用
    返回 EncodedVAT 标准化产物
    """
    if (
        config.protocol != "ue_vat3_sbd"
        or uv_layout is None
        or (
            uv_layout.row_layout != "frame_major"
            or uv_layout.vertex_order != "ascending"
            or uv_layout.num_wraps > 1980
            or uv_layout.num_frames * uv_layout.num_wraps > uv_layout.height
        )
    ):
        raise ValueError("UE VAT 3.0 排布不合法")
    captured.validate(config, uv_layout, in_place=in_place)
    fbx_scale = float(config.fbx_unit_scale or 100)
    deltas_ue = blender_to_ue_positions(
        captured.deltas, unit_scale=config.unit_scale or fbx_scale, in_place=in_place
    )
    pack_info = _bounds_info(config, captured, uv_layout, deltas_ue)
    normals_ue = blender_to_ue_vectors(captured.normals, in_place=in_place)
    is_hdr = pack_info["is_hdr"]
    use_compressed = pack_info["use_compressed"]
    norm_bmin, norm_bmax = pack_info["norm_bmin"], pack_info["norm_bmax"]

    pos_canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
    pos_canvas[..., 3] = np.float32(1.0)
    scatter_frames_interleaved(pos_canvas, deltas_ue, uv_layout, slice(0, 3))
    if not is_hdr:
        # 在结果画布上归一化, 保留原始位移供独立误差比较
        rgb = pos_canvas[..., :3]
        low = np.asarray(norm_bmin, dtype=np.float32)
        rgb -= low
        rgb /= np.asarray(norm_bmax, dtype=np.float32) - low
        np.clip(rgb, 0, 1, out=rgb)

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
        # 转换后的数组已是本次编码独占的单位向量
        quats = build_tbn_quaternions_ue(normals_ue, tangents_ue, in_place=True, normalized=True)
        if not is_hdr:
            # LDR 模式下直接原地重映射 [-1, 1] -> [0, 1], 避免分配第二份 (F, V, 4) 缓冲
            quats *= np.float32(0.5)
            quats += np.float32(0.5)

        rot_canvas = np.zeros((uv_layout.height, uv_layout.width, 4), dtype=np.float32)
        scatter_frames_interleaved(rot_canvas, quats, uv_layout, slice(0, 4))
        del quats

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

    pack_info.update(pos_filename=pos_filename, rot_filename=rot_filename)
    validation = _offline_validate(
        deltas_ue, normals_ue, pos_canvas, rot_canvas, uv_layout, pack_info
    )
    metadata = _build_metadata_json(config, uv_layout, pack_info, validation)

    # 构造两个在 UE 中自动塌缩隐藏的 Bounds 元数据三角形 (在 UE 空间严格内缩再转回 Blender 坐标)
    extra = {}
    if config.embed_bounds_geo:
        tri_size_cm = 0.01
        bx0, by0, bz0 = norm_bmin
        bx1, by1, bz1 = norm_bmax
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
