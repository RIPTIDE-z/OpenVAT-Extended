# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""跨引擎坐标系与旋转变换数学库 (纯 numpy, 零 bpy 依赖)"""

import numpy as np


def blender_to_ue_positions(pos_bl, unit_scale=100.0):
    """将 Blender 右手 Z-up 米制坐标/偏移转换为 UE 左手 Z-up 厘米坐标: (x, -y, z) * unit_scale

    pos_bl shape=(..., 3) 的浮点坐标或位移数组
    unit_scale 单位缩放系数, 默认 100.0 (米转厘米)
    返回 同形状的 float32 UE 坐标数组
    """
    arr = np.asarray(pos_bl, dtype=np.float32)
    out = arr.copy()
    out[..., 1] = -out[..., 1]
    out *= np.float32(unit_scale)
    return out


def ue_to_blender_point(point_ue, fbx_unit_scale=100.0):
    """将 UE 左手厘米坐标反算回 Blender 右手米制坐标, 用于在 FBX 中埋入隐藏 Bounds 三角形

    point_ue 三元素 (x, y, z) UE 坐标
    fbx_unit_scale Blender FBX 导出至 UE 的默认单位倍率 (100.0)
    返回 (bx, by, bz) 浮点三元组
    """
    inv = 1.0 / float(fbx_unit_scale)
    return (float(point_ue[0]) * inv, -float(point_ue[1]) * inv, float(point_ue[2]) * inv)


def blender_to_ue_vectors(vec_bl):
    """将 Blender 方向向量 (法线/切线) 转换到 UE 左手 Z-up 并单位化: normalize(x, -y, z)

    vec_bl shape=(..., 3) 的方向向量数组
    返回 单位化后的 float32 UE 方向向量数组
    """
    arr = np.asarray(vec_bl, dtype=np.float32).copy()
    arr[..., 1] = -arr[..., 1]
    lengths = np.linalg.norm(arr, axis=-1, keepdims=True)
    safe_len = np.where(lengths > np.float32(1e-8), lengths, np.float32(1.0))
    return np.where(lengths > np.float32(1e-8), arr / safe_len, np.float32(0.0)).astype(np.float32)


def _fallback_tangents(normals):
    """当网格无切线或切线与法线共线时, 构造确定且连续的正交备选切线

    normals shape=(..., 3) 的单位法线数组
    返回 与法线正交的单位切线数组
    """
    ref_x = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    ref_y = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    # 法线接近 X 轴时改用 Y 轴作参考, 避免叉积退化为零向量
    use_y = np.abs(normals[..., 0:1]) > np.float32(0.9)
    ref = np.where(use_y, ref_y, ref_x)
    # 施密特正交化: T = normalize(ref - dot(ref, N) * N)
    proj = np.sum(ref * normals, axis=-1, keepdims=True) * normals
    t = ref - proj
    t_len = np.linalg.norm(t, axis=-1, keepdims=True)
    safe = np.where(t_len > np.float32(1e-8), t_len, np.float32(1.0))
    return (t / safe).astype(np.float32)


def matrices_to_quaternions_xyzw(mats):
    """将批量 3x3 正交旋转矩阵 (det=+1) 向量化转换为单位四元数 (qx, qy, qz, qw)

    mats shape=(..., 3, 3) 的旋转矩阵数组, 列向量为 [BasisX, BasisY, BasisZ]
    返回 shape=(..., 4) 的 float32 单位四元数数组 (qx, qy, qz, qw)
    """
    m = np.asarray(mats, dtype=np.float64)
    shape = m.shape[:-2]
    m_flat = m.reshape(-1, 3, 3)
    n = m_flat.shape[0]
    q = np.zeros((n, 4), dtype=np.float64)

    m00, m01, m02 = m_flat[:, 0, 0], m_flat[:, 0, 1], m_flat[:, 0, 2]
    m10, m11, m12 = m_flat[:, 1, 0], m_flat[:, 1, 1], m_flat[:, 1, 2]
    m20, m21, m22 = m_flat[:, 2, 0], m_flat[:, 2, 1], m_flat[:, 2, 2]
    trace = m00 + m11 + m22

    # Shepperd 四分支法: 始终取最大对角项开方, 避免接近 180 度旋转时的数值奇点
    b0 = trace > 0.0
    b1 = (~b0) & (m00 >= m11) & (m00 >= m22)
    b2 = (~b0) & (~b1) & (m11 >= m22)
    b3 = (~b0) & (~b1) & (~b2)

    if np.any(b0):
        s = np.sqrt(np.maximum(trace[b0] + 1.0, 1e-12)) * 2.0
        q[b0, 3] = 0.25 * s
        q[b0, 0] = (m21[b0] - m12[b0]) / s
        q[b0, 1] = (m02[b0] - m20[b0]) / s
        q[b0, 2] = (m10[b0] - m01[b0]) / s
    if np.any(b1):
        s = np.sqrt(np.maximum(1.0 + m00[b1] - m11[b1] - m22[b1], 1e-12)) * 2.0
        q[b1, 3] = (m21[b1] - m12[b1]) / s
        q[b1, 0] = 0.25 * s
        q[b1, 1] = (m01[b1] + m10[b1]) / s
        q[b1, 2] = (m02[b1] + m20[b1]) / s
    if np.any(b2):
        s = np.sqrt(np.maximum(1.0 + m11[b2] - m00[b2] - m22[b2], 1e-12)) * 2.0
        q[b2, 3] = (m02[b2] - m20[b2]) / s
        q[b2, 0] = (m01[b2] + m10[b2]) / s
        q[b2, 1] = 0.25 * s
        q[b2, 2] = (m12[b2] + m21[b2]) / s
    if np.any(b3):
        s = np.sqrt(np.maximum(1.0 + m22[b3] - m00[b3] - m11[b3], 1e-12)) * 2.0
        q[b3, 3] = (m10[b3] - m01[b3]) / s
        q[b3, 0] = (m02[b3] + m20[b3]) / s
        q[b3, 1] = (m12[b3] + m21[b3]) / s
        q[b3, 2] = 0.25 * s

    norms = np.linalg.norm(q, axis=-1, keepdims=True)
    q = np.where(norms > 1e-12, q / np.where(norms > 1e-12, norms, 1.0), np.array([0, 0, 0, 1.0]))
    return q.reshape((*shape, 4)).astype(np.float32)


def build_tbn_quaternions_ue(normals_ue, tangents_ue=None):
    """由每帧 UE 空间法线与可选切线构造绝对 TBN 朝向四元数, 保证 det=+1 与帧间半球对齐

    normals_ue shape=(F, V, 3) 的 UE 空间单位法线数组
    tangents_ue 可选 shape=(F, V, 3) 的 UE 空间切线数组, 为 None 时自动生成正交切线
    返回 shape=(F, V, 4) 的 float32 单位四元数 (qx, qy, qz, qw),
        满足 Rotate(q, (0,0,1)) == N_ue 且 Rotate(q, (1,0,0)) == T_ue
    """
    n_len = np.linalg.norm(normals_ue, axis=-1, keepdims=True)
    n = np.where(
        n_len > np.float32(1e-8),
        normals_ue / np.maximum(n_len, np.float32(1e-8)),
        np.array([0, 0, 1], dtype=np.float32),
    )

    fb_t = _fallback_tangents(n)
    if tangents_ue is None:
        t = fb_t
    else:
        # 对输入切线做施密特正交化, 若与法线共线或为零向量则回退到稳定正交切线
        proj = np.sum(tangents_ue * n, axis=-1, keepdims=True) * n
        t_orth = tangents_ue - proj
        t_len = np.linalg.norm(t_orth, axis=-1, keepdims=True)
        valid_t = t_len > np.float32(1e-4)
        t = np.where(valid_t, t_orth / np.where(valid_t, t_len, np.float32(1.0)), fb_t)

    # 与 UE4 MF_VAT_SoftBodyDeformation 中 CrossProduct(BasisZ, BasisX) 严格一致: BasisY = N x T, 保证 det=+1
    b = np.cross(n, t)
    b_len = np.linalg.norm(b, axis=-1, keepdims=True)
    b = np.where(
        b_len > np.float32(1e-8),
        b / np.maximum(b_len, np.float32(1e-8)),
        np.array([0, 1, 0], dtype=np.float32),
    )
    t = np.cross(b, n)

    # 列向量依次为 [T, B, N], 满足 R @ (1,0,0) = T, R @ (0,1,0) = B, R @ (0,0,1) = N
    mats = np.stack([t, b, n], axis=-1)
    quats = matrices_to_quaternions_xyzw(mats)

    # 帧间半球对齐: 保证相邻两帧 dot(q_t, q_{t-1}) >= 0, 兼容其他引擎的直接四元数插值着色器
    num_frames = quats.shape[0]
    for f in range(1, num_frames):
        dots = np.sum(quats[f] * quats[f - 1], axis=-1)
        flip = dots < 0.0
        if np.any(flip):
            quats[f, flip] = -quats[f, flip]

    return quats


def rotate_vector_by_quat(quats, vec):
    """按 UE4 MF_VAT_SoftBodyDeformation 相同公式用四元数旋转向量: v + 2(i x (w*v + i x v))

    quats shape=(..., 4) 的四元数数组 (qx, qy, qz, qw)
    vec 三元素基向量, 如 (0, 0, 1) 或 (1, 0, 0)
    返回 shape=(..., 3) 的旋转后向量数组
    """
    q_xyz = quats[..., :3]
    q_w = quats[..., 3:4]
    v = np.broadcast_to(np.asarray(vec, dtype=np.float32), q_xyz.shape)
    return v + np.float32(2.0) * np.cross(q_xyz, q_w * v + np.cross(q_xyz, v))
