# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""跨层数据契约 - 定义配置、原始采集缓冲、UV 排布与编码产物的纯数据结构 (零 bpy 依赖)"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import numpy as np

# 顶点在贴图中的索引排布方向: reversed 兼容 OpenVAT 原版解码节点, ascending 面向标准引擎协议
VertexOrder = Literal["reversed", "ascending"]

# Windows 非法路径字符与控制字符正则
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows 保留设备名集合
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def sanitize_output_name(raw_name, fallback="vat_output"):
    """清洗物体或集合名称为安全单层文件名, 防止路径穿越与 Windows 非法文件名

    raw_name 原始 Blender 物体名或集合名
    fallback 清洗后为空时的默认回退名
    返回 安全的单层文件/目录基础名
    """
    cleaned = _INVALID_FILENAME_CHARS.sub("_", str(raw_name or ""))
    # 消除任何 ".." 路径穿越片段, 并去掉首尾空格与句点 (Windows 禁止文件名以空格或点结尾)
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip(" .")
    if not cleaned or not cleaned.strip("_"):
        return fallback
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


@dataclass(frozen=True)
class AnimClip:
    """单条命名动画片段的时间轴元数据"""

    name: str
    start_frame: int
    end_frame: int
    framerate: int
    looping: bool


@dataclass(frozen=True)
class BakeConfig:
    """单次 VAT 烘焙的完整显式配置, 隔离 UI 属性组与底层管线"""

    output_dir: Path
    output_name: str
    frame_start: int
    frame_end: int
    fps: int = 30
    protocol: str = "openvat"
    encode_type: str = "DEFAULT"
    normal_mode: str = "PACKED"
    image_format: str = "EXR16"
    no_remap: bool = False
    use_single_row: bool = True
    mesh_format: str = "FBX"
    export_mesh: bool = True
    clean_mesh: bool = True
    unit_scale: float = 100.0
    fbx_unit_scale: float = 100.0
    embed_bounds_geo: bool = True
    target_width: int | None = None
    interframe_interpolation: bool = True
    custom_attrs: tuple[str, str, str] = ("NONE", "NONE", "NONE")
    animations: tuple[AnimClip, ...] = ()

    @property
    def num_frames(self):
        """返回本次烘焙包含的总帧数"""
        return self.frame_end - self.frame_start + 1


@dataclass(frozen=True)
class RemapBounds:
    """三通道重映射上下界 (用于 JSON 写出与预览解码器还原)"""

    min_xyz: tuple[float, float, float]
    max_xyz: tuple[float, float, float]


@dataclass(frozen=True)
class UVLayout:
    """贴图分辨率、折行数与顶点顺序契约, 由编码协议生成并被 UV 写入与画布排布共同消费"""

    width: int
    height: int
    num_frames: int
    num_wraps: int
    vertex_order: VertexOrder = "reversed"
    row_layout: Literal["wrap_major", "frame_major"] = "wrap_major"


@dataclass
class CapturedAnimation:
    """引擎无关的 Blender 逐帧浮点原始缓冲 (上游采集层与下游编码协议之间的中间表示)"""

    mode: str
    vertex_count: int
    frame_start: int
    frame_end: int
    deltas: np.ndarray | None = None
    normals: np.ndarray | None = None
    tangents: np.ndarray | None = None
    rest_positions: np.ndarray | None = None
    custom_values: np.ndarray | None = None
    custom_attrs: tuple[str, str, str] = ("NONE", "NONE", "NONE")


@dataclass(frozen=True)
class TextureArtifact:
    """单张待落盘贴图的像素缓冲与写盘规格"""

    filename: str
    pixels_rgba: np.ndarray
    raw_format: str
    is_normal: bool = False
    has_alpha: bool = False
    reload_for_preview: bool = False


@dataclass(frozen=True)
class EncodedVAT:
    """编码协议的标准化完整产出, 供通用 I/O 层写盘与装配预览 (零协议硬编码)"""

    textures: tuple[TextureArtifact, ...]
    uv_layout: UVLayout
    bounds: RemapBounds
    metadata_filename: str
    metadata: dict
    enable_blender_preview: bool = True
    extra: dict = field(default_factory=dict)
