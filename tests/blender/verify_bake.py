"""端到端 VAT 烘焙功能与产物正确性验证 - 在后台 Blender 中真实执行多种烘焙模式

测试目的:
    1. 标准模式 (PACKED + EXR16 + FBX): 校验贴图、模型、remap_info.json、分辨率与预览对象
    2. 独立法线模式 (SEPARATE + EXR16 + 动画片段): 校验 *_vat 与 *_vnrm 双图及 animations 元数据
    3. 集合合并模式 (COLLECTION_COMBINE): 校验多物体合并顶点数与产物完整性
    4. 自定义浮点属性模式 (CUSTOM + 扫描属性): 校验三通道输出与无解码器的静态对象
    5. EXR32 无重映射预览与 GLB 静态回导, UE 多边形切线、UV 冲突及异常清理
    6. 纯代码预览节点的延迟创建、重名隔离、共享复用、子帧循环与工程重开

运行方式 (仓库根目录):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_bake.py
"""

import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness

from source import pipeline
from source.blender import helpers, mesh_io
from source.blender.capture import CaptureTarget
from source.core.contracts import BakeConfig, EncodedVAT, RemapBounds, UVLayout


def _verify_image_size(filepath, expected_w, expected_h, label):
    """加载磁盘图像校验其宽高与预期分辨率严格一致

    filepath 磁盘贴图路径
    expected_w 预期像素宽度
    expected_h 预期像素高度
    label 判据名称前缀
    """
    img = bpy.data.images.load(str(filepath), check_existing=False)
    try:
        w, h = img.size[0], img.size[1]
        harness.check(
            label, w == expected_w and h == expected_h, f"{w}x{h} vs {expected_w}x{expected_h}"
        )
    finally:
        bpy.data.images.remove(img)


def case_standard_packed_bake():
    """标准模式 (PACKED + EXR16 + FBX + 世界空间) 完整烘焙与产物校验"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_bake_packed")
    try:
        obj = harness.create_animated_grid("PackedGrid", cuts=3, frames=5)
        vert_count = len(obj.data.vertices)
        s.vat_output_directory = str(out_dir)
        s.encode_target = "ACTIVE_OBJECT"
        s.encode_type = "DEFAULT"
        s.proxy_method = "START_FRAME"
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = "PACKED"
        s.image_format = "EXR16"
        s.mesh_format = "FBX"
        s.export_mesh = True
        s.use_single_row = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("PACKED 烘焙返回 FINISHED", res == {"FINISHED"})

        baked = out_dir / "PackedGrid_vat"
        exr = baked / "PackedGrid_vat.exr"
        fbx = baked / "PackedGrid.fbx"
        meta = baked / "PackedGrid-remap_info.json"
        harness.check("生成位置+法线打包 EXR", exr.is_file() and exr.stat().st_size > 0)
        harness.check("生成静态代理 FBX", fbx.is_file() and fbx.stat().st_size > 0)
        harness.check("生成 remap_info.json", meta.is_file() and meta.stat().st_size > 0)

        # PACKED 单行模式下高度应为帧数 x 2
        _verify_image_size(exr, vert_count, 5 * 2, "PACKED 贴图尺寸准确")

        info = json.loads(meta.read_text(encoding="utf-8"))
        harness.check("remap_info 包含 os-remap 5 帧", info["os-remap"]["Frames"] == 5)
        harness.check("最大 Z 位移大于 0.9", info["os-remap"]["Max"][2] >= 0.9)
        prev = bpy.data.objects.get("PackedGrid_vat")
        harness.check("创建预览对象 PackedGrid_vat", prev is not None)
        harness.check("清理后无多余临时场景", len(bpy.data.scenes) == 1)

        # 逐帧核对预览解码器输出与原动画物体在世界空间的顶点位置严格一致 (误差 < 0.005)
        for fr in (1, 3, 5):
            scene.frame_set(fr)
            dg = bpy.context.evaluated_depsgraph_get()
            src_ev = obj.evaluated_get(dg)
            src_me = src_ev.to_mesh()
            prv_ev = prev.evaluated_get(dg)
            prv_me = prv_ev.to_mesh()
            try:
                src_co = np.array([obj.matrix_world @ v.co for v in src_me.vertices])
                prv_co = np.array([prev.matrix_world @ v.co for v in prv_me.vertices])
                max_err = float(np.abs(src_co - prv_co).max())
                harness.check(
                    f"第 {fr} 帧预览解码位置精度 (<0.005)",
                    max_err < 0.005,
                    f"max_err={max_err:.6f}",
                )
            finally:
                src_ev.to_mesh_clear()
                prv_ev.to_mesh_clear()
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _world_coords(obj):
    """从给定物体直接读取世界坐标, 由调用方决定传入基准还是依赖图求值对象"""
    return np.array([obj.matrix_world @ v.co for v in obj.data.vertices])


def _at_frame(obj, frame, subframe=0.0):
    """读取场景真实求值坐标, 不使用编码器或 UV 计算函数推导期望值"""
    bpy.context.scene.frame_set(frame, subframe=subframe)
    return _world_coords(obj.evaluated_get(bpy.context.evaluated_depsgraph_get()))


def _assert_decoder_failure(config, target, owner, method):
    """分别在节点创建中途和发布末尾失败, 已有组与引用必须完整保留"""
    before = set(bpy.data.node_groups)
    images = set(bpy.data.images)
    objects = set(bpy.data.objects)
    with patch.object(owner, method, side_effect=RuntimeError("decoder test failure")):
        try:
            pipeline.run_bake(bpy.context, config, target)
        except RuntimeError as error:
            assert "decoder test failure" in str(error)
        else:
            raise AssertionError(f"未触发预期失败: {method}")
    assert set(bpy.data.node_groups) == before
    assert set(bpy.data.images) == images
    assert set(bpy.data.objects) == objects


def _check_decoder_interface(decoder):
    """固定旧版修改器实际使用的编号, 仅校验名称会漏掉切换组时参数串位"""
    sockets = decoder.interface.items_tree
    expected = (
        ("Geometry", 1),
        ("Geometry", 0),
        ("UV", 2),
        ("x_min", 3),
        ("x_max", 4),
        ("y_min", 10),
        ("y_max", 11),
        ("z_min", 12),
        ("z_max", 13),
        ("framecount", 6),
        ("resY", 7),
        ("Image", 9),
        ("frame_start", 14),
    )
    assert [(s.name, s.identifier) for s in sockets] == [
        (name, f"Socket_{index}") for name, index in expected
    ]
    assert sockets[0].in_out == "OUTPUT"
    assert all(s.in_out == "INPUT" for s in list(sockets)[1:])
    assert sockets["UV"].default_attribute_name == "VAT_UV"
    assert not any(n.type == "GROUP" for n in decoder.nodes)
    assert all(link.is_valid for link in decoder.links)


def case_decoder_lifecycle():
    """首次失败、同名用户节点、损坏缓存和多对象复用均不污染其他数据"""
    harness.reset_scene(protocol="openvat")
    obj = harness.create_animated_grid("Shared", cuts=4, frames=7, with_float_attrs=True)
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE")
    foreign = bpy.data.node_groups.new(helpers.PREVIEW_DECODER_NAME, "GeometryNodeTree")
    foreign.use_fake_user = True
    foreign_id = foreign.session_uid
    with tempfile.TemporaryDirectory(dir=harness.TEMP_ROOT) as td:
        root = Path(td)
        # 在真实管线上确认非位移预览协议连缓存查询都不会触发
        with patch.object(
            helpers, "ensure_preview_decoder", side_effect=AssertionError("unexpected decoder")
        ):
            for cfg in (
                BakeConfig(root, "UE", 1, 7, protocol="ue_vat3_sbd", export_mesh=False),
                BakeConfig(
                    root,
                    "Mask",
                    1,
                    7,
                    encode_type="CUSTOM",
                    custom_attrs=("vat_mask", "NONE", "NONE"),
                    export_mesh=False,
                ),
            ):
                pipeline.run_bake(bpy.context, cfg, target)
                assert not bpy.data.objects[cfg.output_name + "_vat"].modifiers

        a = BakeConfig(root, "A", 1, 7, export_mesh=False)
        _assert_decoder_failure(a, target, helpers, "_decoder_interface")
        _assert_decoder_failure(a, target, pipeline, "_publish")
        pipeline.run_bake(bpy.context, a, target)
        preview = bpy.data.objects["A_vat"]
        decoder = preview.modifiers["OpenVATDecoder"].node_group
        assert decoder != foreign and decoder.library is None
        assert foreign.session_uid == foreign_id and not foreign.nodes
        _check_decoder_interface(decoder)
        expected = _at_frame(obj, 5)
        np.testing.assert_allclose(_at_frame(preview, 5), expected, atol=0.001)

        # 第二个修改器使用另一帧区间及另一套参数, 不得改写第一个修改器的输入
        b = BakeConfig(root, "B", 3, 6, export_mesh=False, image_format="EXR32", no_remap=True)
        _assert_decoder_failure(b, target, pipeline, "_publish")
        for _ in range(2):
            pipeline.run_bake(bpy.context, b, target)
        second = bpy.data.objects["B_vat"]
        assert second.modifiers["OpenVATDecoder"].node_group == decoder
        assert decoder.users == 2
        np.testing.assert_allclose(_at_frame(second, 5), expected, atol=1e-5)
        np.testing.assert_allclose(_at_frame(preview, 5), expected, atol=0.001)
        assert helpers.ensure_preview_decoder() == (decoder, False)
        # 用户改过接口的旧组继续留在工程中, 新任务不得复用或修补旧组
        decoder.interface.items_tree["resY"].name = "Edited"
        replacement, created = helpers.ensure_preview_decoder()
        assert created and replacement != decoder
        assert "Edited" in decoder.interface.items_tree
        assert helpers.ensure_preview_decoder() == (replacement, False)
        replacement.interface.items_tree["UV"].default_attribute_name = ""
        fresh, created = helpers.ensure_preview_decoder()
        assert created and fresh != replacement
        bpy.data.node_groups.remove(fresh)
        bpy.data.node_groups.remove(replacement)
    harness.check("非预览协议跳过创建, 两级故障回滚, 同名组隔离和多实例输入独立", True)


def _check_preview_samples(folder, mode, fmt, single, raw, count):
    """校验所有顶点、每个整帧、区间外循环以及跨折行边界的子帧"""
    scene = harness.reset_scene(protocol="openvat")
    start = 8
    obj = harness.create_animated_grid("Grid", cuts=12, frames=start + count - 1)
    truth = [_at_frame(obj, start + i) for i in range(count)]
    scene.frame_set(1)
    config = BakeConfig(
        folder,
        mode + fmt + str(count),
        start,
        start + count - 1,
        normal_mode=mode,
        image_format=fmt,
        no_remap=raw,
        use_single_row=single,
        export_mesh=False,
    )
    target = CaptureTarget(source_obj=obj, transform_space="RELATIVE", proxy_method="CURRENT_FRAME")
    pipeline.run_bake(bpy.context, config, target)
    preview = bpy.data.objects[config.output_name + "_vat"]
    decoded = [_at_frame(preview, start + i) for i in range(count)]
    tolerance = {"PNG8": 0.006, "PNG16": 2e-5, "EXR16": 0.001, "EXR32": 1e-5}[fmt]
    max_err = float(np.abs(np.asarray(decoded) - truth).max())
    assert max_err < tolerance, (mode, fmt, max_err)
    # 以回读到的相邻整帧作线性插值, 只检验子帧计算, 避免把源 FCurve 缓动当作线性
    for step in range(-count - 1, count + 2):
        i = step % count
        for alpha in (0.0, 0.25, 0.5, 0.75):
            expected = decoded[i] * (1 - alpha) + decoded[(i + 1) % count] * alpha
            actual = _at_frame(preview, start + step, alpha)
            np.testing.assert_allclose(actual, expected, atol=1e-6, rtol=0)
    harness.check(f"{mode} {fmt} {count} 帧, 含循环子帧", True, f"最大整帧误差 {max_err:.8f}")


def case_preview_frames():
    """覆盖 169 点非满行、POT、多种位深、非 1 起始帧和单帧静态网格"""
    with tempfile.TemporaryDirectory(dir=harness.TEMP_ROOT) as td:
        for spec in (
            ("PACKED", "EXR16", True, False, 7),
            ("PACKED", "EXR32", False, False, 7),
            ("SEPARATE", "EXR32", False, True, 9),
            ("NONE", "PNG8", False, False, 7),
            ("SEPARATE", "PNG16", True, False, 9),
            ("PACKED", "EXR32", False, True, 1),
        ):
            _check_preview_samples(Path(td), *spec)


def case_decoder_reopen():
    """保存后重开临时工程, 确认解码器、图像路径及缓存均可继续使用"""
    harness.reset_scene(protocol="openvat")
    obj = harness.create_animated_grid("Persist", cuts=3, frames=5)
    expected = _at_frame(obj, 4)
    with tempfile.TemporaryDirectory(dir=harness.TEMP_ROOT) as td:
        cfg = BakeConfig(Path(td), "Persist", 1, 5, export_mesh=False)
        pipeline.run_bake(
            bpy.context, cfg, CaptureTarget(source_obj=obj, transform_space="RELATIVE")
        )
        project = str(Path(td) / "preview.blend")
        assert bpy.ops.wm.save_as_mainfile(filepath=project, copy=True, check_existing=False) == {
            "FINISHED"
        }
        assert bpy.ops.wm.open_mainfile(filepath=project, load_ui=False, use_scripts=False) == {
            "FINISHED"
        }
        preview = bpy.data.objects["Persist_vat"]
        group = preview.modifiers["OpenVATDecoder"].node_group
        assert helpers.ensure_preview_decoder() == (group, False)
        assert not bpy.data.libraries
        np.testing.assert_allclose(_at_frame(preview, 4), expected, atol=0.001)
    harness.check("重开工程后从当前文件复用节点并正确解码", True)


def _verify_static_glb(path, rest_coords):
    """真实回导 GLB, 允许因 UV 和硬边拆点, 不允许把末帧或选区中别的对象一起导出"""
    before = set(bpy.data.objects)
    result = bpy.ops.import_scene.gltf(filepath=str(path))
    imported = set(bpy.data.objects) - before
    harness.check("GLB 回导仅有目标网格", result == {"FINISHED"} and len(imported) == 1)
    obj = imported.pop()
    harness.check(
        "GLB 不含动画和形态键", obj.animation_data is None and obj.data.shape_keys is None
    )
    loaded = np.unique(_world_coords(obj).round(5), axis=0)
    expected = np.unique(rest_coords.round(5), axis=0)
    harness.check(
        "GLB 顶点为静态基准而非解码末帧",
        loaded.shape == expected.shape and np.allclose(loaded, expected, atol=1e-5),
    )


def case_exr32_no_remap_and_pot_packed():
    """校验 EXR32 无重映射预览、GLB 静态回导以及多行 POT 折行下 PACKED 位置与法线精度"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_bake_exr32")
    try:
        # 末帧 X 位移为 3, 错误地再次套用统计范围会变成 9
        obj = harness.create_animated_grid("RawGrid", cuts=3, frames=4)
        obj.location.x = 3.0
        obj.keyframe_insert(data_path="location", index=0, frame=4)
        scene.frame_set(1)
        rest = _world_coords(obj.evaluated_get(bpy.context.evaluated_depsgraph_get()))
        s.vat_output_directory = str(out_dir)
        s.encode_type = "DEFAULT"
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = "NONE"
        s.image_format = "EXR32"
        s.no_remap = True
        s.export_mesh = True
        s.mesh_format = "GLB"
        s.use_single_row = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("EXR32 no_remap 烘焙返回 FINISHED", res == {"FINISHED"})

        img = bpy.data.images.load(
            str(out_dir / "RawGrid_vat" / "RawGrid_vat.exr"), check_existing=False
        )
        try:
            w, h = img.size
            pix = np.empty(w * h * 4, dtype=np.float32)
            img.pixels.foreach_get(pix)
            pix = pix.reshape((h, w, 4))
            last_row = pix[0, :, :3]
            harness.check(
                "EXR32 no_remap 写出真实负数与超 1.0 浮点位移",
                np.allclose(last_row[:, 0], 3.0) and float(last_row[:, 1].min()) < -0.25,
                f"y_min={last_row[:, 1].min():.3f}, z_max={last_row[:, 2].max():.3f}",
            )
        finally:
            bpy.data.images.remove(img)

        scene.frame_set(4)
        dg = bpy.context.evaluated_depsgraph_get()
        preview = bpy.data.objects["RawGrid_vat"]
        decoded = _world_coords(preview.evaluated_get(dg))
        error = float(np.abs(decoded - _world_coords(obj.evaluated_get(dg))).max())
        harness.check(
            "EXR32 预览保留负数与真实位移 3",
            np.allclose(decoded[:, 0] - rest[:, 0], 3.0) and error < 1e-5,
            f"max_err={error:.6f}",
        )
        _verify_static_glb(out_dir / "RawGrid_vat" / "RawGrid.glb", rest)

        # 2) 多行 POT 折行 + PACKED 模式像素坐标与法线精确还原
        scene = harness.reset_scene(protocol="openvat")
        s = scene.vat_settings
        obj2 = harness.create_animated_grid("PotGrid", cuts=15, frames=10)
        n_verts = len(obj2.data.vertices)
        s.vat_output_directory = str(out_dir)
        s.encode_type = "DEFAULT"
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = "PACKED"
        s.image_format = "EXR32"
        s.no_remap = False
        s.export_mesh = False
        s.use_single_row = False

        res2 = bpy.ops.object.calculate_vat_resolution()
        harness.check("多行 POT PACKED 烘焙返回 FINISHED", res2 == {"FINISHED"})

        meta = json.loads(
            (out_dir / "PotGrid_vat" / "PotGrid-remap_info.json").read_text(encoding="utf-8")
        )
        img2 = bpy.data.images.load(
            str(out_dir / "PotGrid_vat" / "PotGrid_vat.exr"), check_existing=False
        )
        try:
            w2, h2 = img2.size
            harness.check("多行 POT PACKED 分辨率为 64x128", (w2, h2) == (64, 128), f"{w2}x{h2}")
            pix2 = np.empty(w2 * h2 * 4, dtype=np.float32)
            img2.pixels.foreach_get(pix2)
            pix2 = pix2.reshape((h2, w2, 4))

            scene.frame_set(1)
            dg = bpy.context.evaluated_depsgraph_get()
            ev1 = obj2.evaluated_get(dg)
            me1 = ev1.to_mesh()
            co1 = np.array([obj2.matrix_world @ v.co for v in me1.vertices], dtype=np.float32)
            ev1.to_mesh_clear()

            scene.frame_set(10)
            dg = bpy.context.evaluated_depsgraph_get()
            ev10 = obj2.evaluated_get(dg)
            me10 = ev10.to_mesh()
            mw_n = obj2.matrix_world.to_3x3().inverted_safe().transposed()
            co10 = np.array([obj2.matrix_world @ v.co for v in me10.vertices], dtype=np.float32)
            nrm10 = np.array(
                [(mw_n @ v.normal).normalized() for v in me10.vertices], dtype=np.float32
            )
            ev10.to_mesh_clear()

            mn = np.array(meta["os-remap"]["Min"], dtype=np.float32)
            mx = np.array(meta["os-remap"]["Max"], dtype=np.float32)
            slots = (n_verts - 1) - np.arange(n_verts)
            cols = slots % w2
            wraps = slots // w2
            y_pos = (h2 - 1) - (wraps * 10 + 9)
            y_nrm = (h2 // 2 - 1) - (wraps * 10 + 9)

            dec_delta = mn + pix2[y_pos, cols, :3] * (mx - mn)
            pos_err = float(np.abs(dec_delta - (co10 - co1)).max())
            dec_nrm = pix2[y_nrm, cols, :3] * 2.0 - 1.0
            nrm_dot = float(np.sum(dec_nrm * nrm10, axis=-1).min())
            harness.check("多行 POT 位置解码误差 < 1e-4", pos_err < 1e-4, f"err={pos_err:.6f}")
            harness.check(
                "多行 POT PACKED 法线点积 > 0.9999", nrm_dot > 0.9999, f"min_dot={nrm_dot:.6f}"
            )
        finally:
            bpy.data.images.remove(img2)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_separate_normals_and_anim_clips():
    """独立法线模式 (SEPARATE + 动画片段元数据) 双图输出与 JSON 动画条目校验"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_bake_separate")
    try:
        obj = harness.create_animated_grid("SepGrid", cuts=2, frames=4)
        vert_count = len(obj.data.vertices)
        bpy.ops.vat.add_anim_entry()
        scene.vat_anim_data[0].name = "WaveClip"
        scene.vat_anim_data[0].start_frame = 1
        scene.vat_anim_data[0].end_frame = 4
        scene.vat_anim_data[0].framerate = 24
        scene.vat_anim_data[0].looping = False

        s.vat_output_directory = str(out_dir)
        s.encode_type = "DEFAULT"
        s.vat_normal_encoding = "SEPARATE"
        s.image_format = "EXR16"
        s.export_mesh = False
        s.use_single_row = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("SEPARATE 烘焙返回 FINISHED", res == {"FINISHED"})

        baked = out_dir / "SepGrid_vat"
        pos_exr = baked / "SepGrid_vat.exr"
        nrm_exr = baked / "SepGrid_vnrm.exr"
        meta = baked / "SepGrid-remap_info.json"
        harness.check("生成位置贴图 SepGrid_vat.exr", pos_exr.is_file())
        harness.check("生成独立法线贴图 SepGrid_vnrm.exr", nrm_exr.is_file())
        _verify_image_size(pos_exr, vert_count, 4, "SEPARATE 位置贴图尺寸准确")
        _verify_image_size(nrm_exr, vert_count, 4, "SEPARATE 法线贴图尺寸准确")

        info = json.loads(meta.read_text(encoding="utf-8"))
        clip = info.get("animations", {}).get("WaveClip")
        harness.check(
            "JSON 正确写出命名动画片段",
            clip == {"startFrame": 1, "endFrame": 4, "framerate": 24, "looping": False},
            str(clip),
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_collection_combine_bake():
    """集合合并模式 (COLLECTION_COMBINE) 将多个网格合并后正确输出贴图"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_bake_coll")
    try:
        coll = bpy.data.collections.new("BatchPieces")
        scene.collection.children.link(coll)
        a = harness.create_animated_grid("PieceA", cuts=2, frames=4)
        b = harness.create_animated_grid("PieceB", cuts=2, frames=4)
        b.location.x = 2.0
        for item in (a, b):
            scene.collection.objects.unlink(item)
            coll.objects.link(item)
        total_verts = len(a.data.vertices) + len(b.data.vertices)

        s.vat_output_directory = str(out_dir)
        s.encode_target = "COLLECTION_COMBINE"
        s.vat_collection = coll
        s.encode_type = "DEFAULT"
        s.vat_normal_encoding = "NONE"
        s.image_format = "PNG16"
        s.export_mesh = False
        s.use_single_row = True

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("集合合并烘焙返回 FINISHED", res == {"FINISHED"})
        png = out_dir / "BatchPieces_vat" / "BatchPieces_vat.png"
        harness.check("生成集合合并 PNG16", png.is_file())
        _verify_image_size(png, total_verts, 4, "集合合并贴图宽度等于总顶点数")
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_custom_float_attributes_bake():
    """自定义浮点属性模式 (CUSTOM) 扫描并成功编码属性到贴图与 JSON"""
    scene = harness.reset_scene(protocol="openvat")
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_bake_custom")
    try:
        obj = harness.create_animated_grid("AttrGrid", cuts=2, frames=4, with_float_attrs=True)
        vert_count = len(obj.data.vertices)
        s.vat_output_directory = str(out_dir)
        s.encode_target = "ACTIVE_OBJECT"
        s.encode_type = "CUSTOM"
        s.image_format = "EXR16"
        s.export_mesh = False
        s.use_single_row = True

        scan_res = bpy.ops.object.scan_attributes()
        harness.check("扫描自定义属性返回 FINISHED", scan_res == {"FINISHED"})
        harness.check("R 通道自动填充 vat_mask", s.custom_attr_1 == "vat_mask", s.custom_attr_1)
        harness.check("G 通道自动填充 vat_weight", s.custom_attr_2 == "vat_weight", s.custom_attr_2)

        res = bpy.ops.object.calculate_vat_resolution()
        harness.check("CUSTOM 烘焙返回 FINISHED", res == {"FINISHED"})
        preview = bpy.data.objects.get("AttrGrid_vat")
        harness.check(
            "CUSTOM 保留静态网格与 VAT_UV, 不挂位移解码器",
            preview is not None and "VAT_UV" in preview.data.uv_layers and not preview.modifiers,
        )

        baked = out_dir / "AttrGrid_vat"
        exr = baked / "AttrGrid_vat.exr"
        meta = baked / "AttrGrid-remap_info.json"
        harness.check("生成 CUSTOM 贴图", exr.is_file())
        _verify_image_size(exr, vert_count, 4, "CUSTOM 贴图尺寸准确")
        info = json.loads(meta.read_text(encoding="utf-8"))
        harness.check(
            "JSON 包含 vat_mask 极值", "vat_mask" in info and info["vat_mask"]["Max"] >= 1.0
        )
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _export_ue_copy(proxy, out_dir):
    """固定贴图排布和隐藏顶点, 直接验证发布前副本的所有权, 不经过管线的旧预览替换"""
    cfg = BakeConfig(out_dir, "MeshCheck", 1, 2, protocol="ue_vat3_sbd", use_single_row=True)
    encoded = EncodedVAT(
        textures=(),
        uv_layout=UVLayout(len(proxy.data.vertices), 2, 2, 1, "ascending", "frame_major"),
        bounds=RemapBounds((-2, -2, -2), (4, 4, 4)),
        metadata_filename="MeshCheck.vat.json",
        metadata={},
        enable_blender_preview=False,
        extra={
            "bounds_triangles": {
                "min_tri_bl": ((-2, -2, -2), (-1.99, -2, -2), (-2, -1.99, -2)),
                "max_tri_bl": ((4, 4, 4), (3.99, 4, 4), (4, 3.99, 4)),
            }
        },
    )
    return mesh_io.finalize_preview_and_export(
        bpy.context.scene, proxy, encoded, None, cfg, out_dir
    )


def _verify_fbx_tangents(path, loop_count):
    """读取真实 FBX 的切线数组, 避免把缺少数据的 Layer 引用当成已导出切线"""
    from io_scene_fbx import parse_fbx

    root, _ = parse_fbx.parse(str(path))
    objects = next(item for item in root.elems if item.id == b"Objects")
    geometries = [item for item in objects.elems if item.id == b"Geometry"]
    harness.check("FBX 仅导出指定网格", len(geometries) == 1)
    tangents = [
        np.asarray(child.props[0]).reshape(-1, 3)
        for layer in geometries[0].elems
        if layer.id == b"LayerElementTangent"
        for child in layer.elems
        if child.id == b"Tangents"
    ]
    harness.check(
        "FBX 的 UV0 含完整非零切线",
        bool(tangents)
        and len(tangents[0]) == loop_count
        and np.all(np.linalg.norm(tangents[0], axis=1) > 0.99),
    )


def case_ue_ngon_uv_collision():
    """UE 五边形与硬边三角形共享顶点, UV0 和备份名都已占用时保留全部面角数据"""
    scene = harness.reset_scene()
    out_dir = harness.make_temp_dir("verify_ngon")
    try:
        mesh = bpy.data.meshes.new("NgonMesh")
        mesh.from_pydata(
            [(0, 0, 0), (1, 0, 0), (2, 1, 0.2), (1, 3, 0), (0, 2, 0), (0, 0, 1)],
            [],
            [(0, 1, 2, 3, 4), (1, 0, 5)],
        )
        mesh.update()
        mesh.normals_split_custom_set([(0.6, 0, 0.8)] * 5 + [(0, 1, 0)] * 3)
        mesh.uv_layers.new(name="VAT_UV")
        extra = mesh.uv_layers.new(name="VAT_UV_Source")
        for point in extra.uv:
            point.vector.x += 2.0
        extra.active_render = True
        proxy = bpy.data.objects.new("StaticNgon", mesh)
        scene.collection.objects.link(proxy)
        harness.select_only([proxy])
        result = _export_ue_copy(proxy, out_dir)
        out = result.data
        harness.check(
            "输出副本不改动代理或原 UV",
            result != proxy
            and out != mesh
            and mesh.polygons[0].loop_total == 5
            and mesh.uv_layers.keys() == ["VAT_UV", "VAT_UV_Source"],
        )
        harness.check(
            "UV1 独占 VAT_UV, 渲染 UV 随原 UV1 顺延",
            len(out.uv_layers) == 3
            and out.uv_layers[1].name == "VAT_UV"
            and out.uv_layers[2].name == "VAT_UV_Source"
            and out.uv_layers.active_render_index == 2,
        )
        harness.check(
            "五边形拆为三角形且保留顶点顺序, 末尾仅新增隐藏几何",
            len(out.vertices) == 12
            and all(out.vertices[v.index].co == v.co for v in mesh.vertices)
            and len(out.polygons) == 6
            and all(p.loop_total == 3 for p in out.polygons)
            and all(loop.vertex_index >= 6 for loop in out.loops[-6:])
            and all(point.vector.length == 0 for point in out.uv_layers[1].uv[-6:]),
        )
        # 用原面及顶点定位原始面角, 共享点处两侧的法线和 UV 必须各自保持
        errors = []
        for face in out.polygons[:-2]:
            source = mesh.polygons[int(5 in face.vertices)]
            corners = dict(zip(source.vertices, source.loop_indices, strict=True))
            for i in face.loop_indices:
                v = out.loops[i].vertex_index
                j = corners[v]
                errors.append((mesh.corner_normals[j].vector - out.corner_normals[i].vector).length)
                for old, new in ((0, 0), (1, 2)):
                    uv = out.uv_layers[new].uv[i].vector
                    errors.append((mesh.uv_layers[old].uv[j].vector - uv).length)
                vat_uv = out.uv_layers[1].uv[i].vector
                errors.append(abs(vat_uv.x - (v + 0.5) / 6))
                errors.append(abs(vat_uv.y - 0.75))
        harness.check("拆面后按面角保留 UV 和硬边法线", max(errors) < 2e-4, str(max(errors)))
        _verify_fbx_tangents(out_dir / "MeshCheck.fbx", len(out.loops))
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _expect_export_failure(label, expected, action):
    """核对异常原因、场景对象与网格身份, 单靠数量无法发现旧预览被替换"""
    objects = set(bpy.data.objects)
    meshes = set(bpy.data.meshes)
    error = ""
    try:
        action()
    except (RuntimeError, ValueError) as exc:
        error = str(exc)
    harness.check(label, expected in error, error)
    harness.check(
        f"{label}后无残留且旧预览完好",
        set(bpy.data.objects) == objects and set(bpy.data.meshes) == meshes,
    )


def case_export_failures_and_uv_capacity():
    """无 UV 自动补齐, 同名旧预览、取消导出、空文件、缺失伴随文件与 UV 满槽回滚"""
    harness.reset_scene()
    out_dir = harness.make_temp_dir("verify_export")
    try:
        bpy.ops.mesh.primitive_cube_add(calc_uvs=False)
        proxy = bpy.context.active_object
        preview = _export_ue_copy(proxy, out_dir)
        harness.check(
            "无 UV 的硬边网格仅在副本上补齐 UV0 和 UV1",
            not proxy.data.uv_layers and preview.data.uv_layers.keys() == ["UVMap", "VAT_UV"],
        )
        _verify_fbx_tangents(out_dir / "MeshCheck.fbx", len(preview.data.loops))
        second = _export_ue_copy(proxy, out_dir)
        harness.check(
            "同名副本由 Blender 分配后缀, 旧预览保留原名",
            preview.name == "MeshCheck_vat" and second.name == "MeshCheck_vat.001",
        )
        harness.select_only([proxy, second], active=proxy)
        path = mesh_io.export_vat_model(preview, out_dir, "Static Mesh", file_format="GLTF")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        harness.check(
            "分离 glTF 只含目标静态网格并恢复多选",
            len(manifest["nodes"]) == 1
            and not manifest.get("animations")
            and set(bpy.context.selected_objects) == {proxy, second}
            and bpy.context.active_object == proxy,
        )
        # 保留非空旧 FBX, 即便文件存在也不能把 CANCELLED 当成功
        with patch.object(bpy.ops, "export_scene") as export:
            export.fbx.return_value = {"CANCELLED"}
            _expect_export_failure("取消导出", "CANCELLED", lambda: _export_ue_copy(proxy, out_dir))
            export.gltf.return_value = {"FINISHED"}
            (out_dir / "Empty.glb").touch()
            _expect_export_failure(
                "拒绝空 GLB",
                "Empty.glb",
                lambda: mesh_io.export_vat_model(preview, out_dir, "Empty", file_format="GLB"),
            )
            path.with_suffix(".bin").unlink()
            _expect_export_failure(
                "拒绝缺失 glTF 伴随文件",
                "Static Mesh.bin",
                lambda: mesh_io.export_vat_model(
                    preview, out_dir, "Static Mesh", file_format="GLTF"
                ),
            )
        names = ["VAT_UV", *(f"UV{i}" for i in range(1, 8))]
        for name in names:
            proxy.data.uv_layers.new(name=name)
        _expect_export_failure("八层 UV 已满", "8 UV", lambda: _export_ue_copy(proxy, out_dir))
        harness.check("满槽失败不改原 UV", proxy.data.uv_layers.keys() == names)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


# 独立运行本脚本时全新工作区还没有临时目录
harness.TEMP_ROOT.mkdir(exist_ok=True)
harness.run_cases(
    (
        case_decoder_lifecycle,
        case_preview_frames,
        case_standard_packed_bake,
        case_exr32_no_remap_and_pot_packed,
        case_separate_normals_and_anim_clips,
        case_collection_combine_bake,
        case_custom_float_attributes_bake,
        case_ue_ngon_uv_collision,
        case_export_failures_and_uv_capacity,
        case_decoder_reopen,
    )
)
