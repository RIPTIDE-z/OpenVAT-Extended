"""纯 Python 领域核心单元测试与分层依赖守卫 - 脱离 Blender 运行

测试目的:
    1. 分层依赖红线: AST 静态检查 source/core/ 严禁导入 bpy/bmesh/mathutils/blender/ui;
       source/blender/ 与 source/pipeline.py 严禁导入 ui
    2. 排布数学: 单行/多行 POT 分辨率规划、超限返回 None、正序与倒序 UV 与画布块排布严格对应
    3. OpenVAT 协议: 标准位移/法线 (PACKED & SEPARATE)、EXR32 无重映射、零 span 通道与自定义属性编码精度

运行方式 (仓库根目录):
    uv run --no-project --python 3.14 --with pytest --with numpy pytest tests/unit/test_core.py
"""

import ast
import logging
from pathlib import Path

import numpy as np

from source.core.contracts import AnimClip, BakeConfig, CapturedAnimation, sanitize_output_name
from source.core.layout import compute_loop_uvs, plan_uv_layout, scatter_frames_to_canvas
from source.core.profiles import get_profile

LOG = logging.getLogger(__name__)
SOURCE = Path(__file__).resolve().parents[2] / "source"


def _imported_roots(path):
    """提取单个 Python 文件中所有 import / from-import 语句引用的模块名与相对目标

    path 目标 .py 文件路径
    返回 模块标识集合
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.add(node.module.split(".")[0])
                for part in node.module.split("."):
                    found.add(part)
            for alias in node.names:
                found.add(alias.name)
    return found


def test_architecture_layer_boundaries():
    """静态守卫三层单向依赖: core 零 bpy/blender/ui, blender 与 pipeline 零 ui"""
    LOG.info("校验 source/core/、source/blender/ 与 source/pipeline.py 的模块导入边界")
    core_forbidden = {"bpy", "bmesh", "mathutils", "blender", "ui", "pipeline"}
    for py in sorted((SOURCE / "core").rglob("*.py")):
        bad = _imported_roots(py) & core_forbidden
        assert not bad, f"{py.relative_to(SOURCE)} 违反 core 分层红线, 导入了: {sorted(bad)}"

    for py in sorted((SOURCE / "blender").rglob("*.py")):
        bad = _imported_roots(py) & {"ui", "pipeline"}
        assert not bad, f"{py.relative_to(SOURCE)} 违反 blender 分层红线, 导入了: {sorted(bad)}"

    pipe_bad = _imported_roots(SOURCE / "pipeline.py") & {"ui"}
    assert not pipe_bad, f"pipeline.py 违反分层红线, 导入了: {sorted(pipe_bad)}"


def test_layout_resolution_and_uv_canvas_alignment():
    """验证单行、多行 POT 分辨率规划以及正序/倒序 UV 与画布写入像素一一对应"""
    single = plan_uv_layout(100, 30, use_single_row=True, packed=True, vertex_order="reversed")
    assert (single.width, single.height, single.num_wraps) == (100, 60, 1)

    pot = plan_uv_layout(256, 10, use_single_row=False, packed=True, vertex_order="reversed")
    assert (pot.width, pot.height, pot.num_wraps) == (64, 128, 4)

    # 超出 8192x8192 上限时安全返回 None
    assert plan_uv_layout(500000, 500, use_single_row=False, packed=False) is None

    # 校验 reversed 与 ascending 两种顺序下, UV 采样坐标都能精确定位到对应顶点的帧像素
    for order in ("reversed", "ascending"):
        layout = plan_uv_layout(256, 10, use_single_row=False, packed=False, vertex_order=order)
        data = np.zeros((10, 256, 3), dtype=np.float32)
        for fr in range(10):
            data[fr, :, 0] = np.arange(256, dtype=np.float32)
            data[fr, :, 1] = float(fr)
        canvas = np.zeros((layout.height, layout.width, 4), dtype=np.float32)
        scatter_frames_to_canvas(canvas, data, layout, layout.height - 1)

        uvs = compute_loop_uvs(np.arange(256, dtype=np.int32), 256, layout).reshape((256, 2))
        cols = np.floor(uvs[:, 0] * layout.width).astype(np.int32)
        # frame 0 的 Blender Y 行下标
        rows_f0 = np.floor(uvs[:, 1] * layout.height).astype(np.int32)
        for v in (0, 1, 63, 64, 255):
            assert canvas[rows_f0[v], cols[v], 0] == float(v)
            assert canvas[rows_f0[v], cols[v], 1] == 0.0
            # frame 9 位于 frame 0 下方 9 行
            assert canvas[rows_f0[v] - 9, cols[v], 0] == float(v)
            assert canvas[rows_f0[v] - 9, cols[v], 1] == 9.0


def test_openvat_profile_standard_and_custom_encoding():
    """验证 OpenVAT 协议在 SEPARATE、PACKED、EXR32 无重映射与 CUSTOM 模式下的数学正确性"""
    profile = get_profile("openvat")

    # 1) SEPARATE 双图模式 + 零位移 X 轴 (检验除零防护与单位法线映射)
    deltas = np.zeros((4, 8, 3), dtype=np.float32)
    deltas[:, :, 1] = np.linspace(-1.0, 2.0, 32, dtype=np.float32).reshape(4, 8)
    deltas[:, :, 2] = 0.5
    normals = np.tile(np.array([0.0, 0.0, 2.0], dtype=np.float32), (4, 8, 1))

    cfg = BakeConfig(
        output_dir=Path(),
        output_name="UnitTest",
        frame_start=1,
        frame_end=4,
        normal_mode="SEPARATE",
        image_format="EXR16",
        animations=(AnimClip("Idle", 1, 4, 24, True),),
    )
    layout = profile.plan_layout(8, 4, encode_type="DEFAULT", normal_mode="SEPARATE")
    cap = CapturedAnimation(
        mode="DEFAULT", vertex_count=8, frame_start=1, frame_end=4, deltas=deltas, normals=normals
    )
    encoded = profile.encode(cfg, cap, layout)

    assert len(encoded.textures) == 2
    assert encoded.textures[0].filename == "UnitTest_vat.exr"
    assert encoded.textures[1].filename == "UnitTest_vnrm.exr"
    assert encoded.metadata["os-remap"]["Frames"] == 4
    assert encoded.metadata["animations"]["Idle"]["framerate"] == 24
    # 零跨度 X 通道保持 0, 无 NaN
    pos_pix = encoded.textures[0].pixels_rgba
    assert np.isfinite(pos_pix).all()
    assert float(pos_pix[:, :, 0].max()) == 0.0
    # 单位法线 (0, 0, 1) -> (0.5, 0.5, 1.0)
    nrm_pix = encoded.textures[1].pixels_rgba
    assert np.allclose(nrm_pix[0, 0, :3], [0.5, 0.5, 1.0], atol=1e-6)

    # 2) EXR32 no_remap 直接输出原始浮点位移
    raw_deltas = np.full((3, 5, 3), -2.5, dtype=np.float32)
    cfg_raw = BakeConfig(
        output_dir=Path(),
        output_name="Raw",
        frame_start=1,
        frame_end=3,
        normal_mode="NONE",
        image_format="EXR32",
        no_remap=True,
    )
    layout_raw = profile.plan_layout(5, 3, normal_mode="NONE")
    cap_raw = CapturedAnimation(
        mode="DEFAULT", vertex_count=5, frame_start=1, frame_end=3, deltas=raw_deltas
    )
    enc_raw = profile.encode(cfg_raw, cap_raw, layout_raw)
    assert np.allclose(enc_raw.textures[0].pixels_rgba[:, :, :3], -2.5, atol=1e-6)

    # 3) CUSTOM 三通道浮点属性编码
    vals = np.zeros((3, 4, 3), dtype=np.float32)
    vals[:, :, 0] = 0.5
    cfg_custom = BakeConfig(
        output_dir=Path(),
        output_name="Custom",
        frame_start=1,
        frame_end=3,
        encode_type="CUSTOM",
        custom_attrs=("mask", "NONE", "NONE"),
    )
    layout_c = profile.plan_layout(4, 3, encode_type="CUSTOM")
    cap_c = CapturedAnimation(
        mode="CUSTOM",
        vertex_count=4,
        frame_start=1,
        frame_end=3,
        custom_values=vals,
        custom_attrs=("mask", "NONE", "NONE"),
    )
    enc_c = profile.encode(cfg_custom, cap_c, layout_c)
    assert "mask" in enc_c.metadata and "None" in enc_c.metadata
    assert np.isfinite(enc_c.textures[0].pixels_rgba).all()


def test_sanitize_output_name_security():
    """验证文件名清洗可拦截路径穿越、Windows 非法字符、保留设备名与全空白输入"""
    for dangerous in ("../../etc/passwd", r"a\b/c", "..\\secret", "foo/../../bar"):
        safe = sanitize_output_name(dangerous)
        assert "/" not in safe and "\\" not in safe and ".." not in safe
        assert safe

    assert sanitize_output_name('Glass:Shard*?"<>|') == "Glass_Shard______"
    assert sanitize_output_name("CON") == "_CON"
    assert sanitize_output_name("nul") == "_nul"
    assert sanitize_output_name("COM3") == "_COM3"
    assert sanitize_output_name("   ...  ") == "vat_output"
    assert sanitize_output_name("") == "vat_output"


def test_openvat_edge_cases_non_destructive_zero_normals_and_fps():
    """验证 in_place=False 不破坏采集缓冲、零法线无 NaN、单帧与场景自定义帧率"""
    profile = get_profile("openvat")

    # 1) in_place=False 不修改原始 deltas 与 normals
    orig_deltas = np.array([[[0.0, 0.0, 0.0], [1.0, -2.0, 3.0]]], dtype=np.float32)
    orig_normals = np.array([[[0.0, 0.0, 0.0], [0.0, 0.0, 1.0]]], dtype=np.float32)
    cap = CapturedAnimation(
        mode="DEFAULT",
        vertex_count=2,
        frame_start=15,
        frame_end=15,
        deltas=orig_deltas.copy(),
        normals=orig_normals.copy(),
    )
    cfg = BakeConfig(
        output_dir=Path(),
        output_name="SingleFrame",
        frame_start=15,
        frame_end=15,
        fps=24,
        normal_mode="PACKED",
        image_format="EXR16",
    )
    layout = profile.plan_layout(2, 1, encode_type="DEFAULT", normal_mode="PACKED")
    encoded = profile.encode(cfg, cap, layout, in_place=False)

    assert np.array_equal(cap.deltas, orig_deltas)
    assert np.array_equal(cap.normals, orig_normals)
    pix = encoded.textures[0].pixels_rgba
    assert pix.shape == (2, 2, 4)
    assert np.isfinite(pix).all()
    # 零长度法线 (0,0,0) 安全映射到 (0.5, 0.5, 0.5)
    assert np.allclose(pix[0, 1, :3], [0.5, 0.5, 0.5], atol=1e-6)

    # 2) CUSTOM 模式写出 BakeConfig 中的场景实际 fps
    vals = np.zeros((1, 2, 3), dtype=np.float32)
    cap_c = CapturedAnimation(
        mode="CUSTOM",
        vertex_count=2,
        frame_start=5,
        frame_end=5,
        custom_values=vals,
        custom_attrs=("a", "NONE", "NONE"),
    )
    cfg_c = BakeConfig(
        output_dir=Path(),
        output_name="CustomFPS",
        frame_start=5,
        frame_end=5,
        fps=24,
        encode_type="CUSTOM",
        custom_attrs=("a", "NONE", "NONE"),
    )
    enc_c = profile.encode(cfg_c, cap_c, profile.plan_layout(2, 1, encode_type="CUSTOM"))
    assert enc_c.metadata["animations"][0]["framerate"] == 24
