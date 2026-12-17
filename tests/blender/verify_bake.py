"""端到端 VAT 烘焙功能与产物正确性验证 - 在后台 Blender 中真实执行多种烘焙模式

测试目的:
    1. 标准模式 (PACKED + EXR16 + FBX): 校验贴图、模型、remap_info.json、分辨率与预览对象
    2. 独立法线模式 (SEPARATE + EXR16 + 动画片段): 校验 *_vat 与 *_vnrm 双图及 animations 元数据
    3. 集合合并模式 (COLLECTION_COMBINE): 校验多物体合并顶点数与产物完整性
    4. 自定义浮点属性模式 (CUSTOM + 扫描属性): 校验扫描自动填充与三通道重映射输出

运行方式 (仓库根目录):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_bake.py
"""

import json
import shutil
import sys
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness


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
    scene = harness.reset_scene()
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
        harness.check(
            "创建预览对象 PackedGrid_vat", bpy.data.objects.get("PackedGrid_vat") is not None
        )
        harness.check("清理后无多余临时场景", len(bpy.data.scenes) == 1)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_separate_normals_and_anim_clips():
    """独立法线模式 (SEPARATE + 动画片段元数据) 双图输出与 JSON 动画条目校验"""
    scene = harness.reset_scene()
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
    scene = harness.reset_scene()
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
    scene = harness.reset_scene()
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


harness.run_cases(
    (
        case_standard_packed_bake,
        case_separate_normals_and_anim_clips,
        case_collection_combine_bake,
        case_custom_float_attributes_bake,
    )
)
