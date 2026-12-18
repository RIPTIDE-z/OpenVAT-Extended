# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted Blender mesh UV/preview/export module)

"""Blender 网格 UV 写入、预览对象装配与静态模型导出 (消费 UVLayout/EncodedVAT 契约, 不依赖 ui/)"""

import json
from contextlib import contextmanager
from urllib.parse import unquote

import bmesh
import bpy
import numpy as np

from ..core.layout import compute_loop_uvs
from .capture import PREVIEW_COLLECTION
from .helpers import clean_mesh_data, set_modifier_input


def _insert_vat_uv(mesh, target_channel):
    """在输出副本上为 VAT_UV 预留唯一名称和槽位, 不挤掉原有材质 UV"""
    layers = mesh.uv_layers
    # Blender 的 UV 层上限为 8, 占满时必须在改名或移层之前失败
    if len(layers) >= 8:
        raise ValueError("Cannot add VAT_UV: all 8 UV layers are in use")
    if "VAT_UV" in layers:
        # Blender 5.3 的 UV 重命名会合并同名层, 必须先找出未被任何属性占用的名称
        backup = "VAT_UV_Source"
        suffix = 1
        while backup in mesh.attributes:
            backup = f"VAT_UV_Source.{suffix:03d}"
            suffix += 1
        layers["VAT_UV"].name = backup
    elif "VAT_UV" in mesh.attributes:
        raise ValueError("Cannot add VAT_UV: a non-UV attribute already uses this name")

    if target_channel == 1 and not layers:
        # 使用 Blender 默认展开补齐 UV0, 避免无材质 UV 的网格切线退化
        layers.new(name="UVMap")
    index = 1 if target_channel == 1 else len(layers)
    layers.new(name="VAT_UV", do_init=False)
    if index == 1 and len(layers) > 2:
        _shift_material_uvs(mesh)
    if layers.find("VAT_UV") != index:
        raise RuntimeError(f"Failed to create VAT_UV in UV channel {index}")
    layers.active_index = index
    return layers[index]


def _shift_material_uvs(mesh):
    """把原 UV1 起的材质层依次移至 VAT_UV 之后, 每次仅暂存一层循环数据"""
    layers = mesh.uv_layers
    render_index = layers.active_render_index
    clone_index = mesh.uv_layer_clone_index
    stencil_index = mesh.uv_layer_stencil_index
    coords = np.empty(len(mesh.loops) * 2, dtype=np.float32)
    for _ in range(len(layers) - 2):
        layer = layers[1]
        name = layer.name
        layer.uv.foreach_get("vector", coords)
        pins = None
        if layer.pin:
            pins = np.empty(len(mesh.loops), dtype=np.bool_)
            layer.pin_ensure().data.foreach_get("value", pins)
        layers.remove(layer)
        restored = layers.new(name=name, do_init=False)
        restored.uv.foreach_set("vector", coords)
        if pins is not None:
            restored.pin_ensure().data.foreach_set("value", pins)
    layers.active_render_index = render_index + (render_index > 0)
    mesh.uv_layer_clone_index = clone_index + (clone_index > 0)
    mesh.uv_layer_stencil_index = stencil_index + (stencil_index > 0)


def write_vat_uv(obj, uv_layout, *, target_channel=None):
    """按 UVLayout 契约在 Object Mode 下向量化写入名为 VAT_UV 的像素中心 UV 层

    obj 目标代理网格物体
    uv_layout UVLayout 布局契约 (与贴图编码共享 vertex_order)
    target_channel 可选固定槽位索引 (如 UE VAT 3.0 要求固定写入 UV1)
    """
    mesh = obj.data
    num_verts = len(mesh.vertices)
    num_loops = len(mesh.loops)

    uv_layer = _insert_vat_uv(mesh, target_channel)
    if num_verts > 0 and num_loops > 0:
        loop_verts = np.empty(num_loops, dtype=np.int32)
        mesh.loops.foreach_get("vertex_index", loop_verts)
        uv_flat = compute_loop_uvs(loop_verts, num_verts, uv_layout)
        uv_layer.uv.foreach_set("vector", uv_flat)


def _triangulate_ngons(mesh):
    """仅拆分会令 FBX 跳过整网格切线的五边及以上面, 不增删或重排 VAT 顶点"""
    sizes = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get("loop_total", sizes)
    if not np.any(sizes > 4):
        return

    # 旧的自定义法线编码依赖原面局部坐标系, 让 BMesh 随每个面角传递解码后的法线和 UV
    normals = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get("vector", normals)
    attr = mesh.attributes.new(".ov_corner_normal", "FLOAT_VECTOR", "CORNER")
    name = attr.name
    attr.data.foreach_set("vector", normals)
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bmesh.ops.triangulate(bm, faces=[face for face in bm.faces if len(face.verts) > 4])
        bm.to_mesh(mesh)
    finally:
        bm.free()
    normals = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    mesh.attributes[name].data.foreach_get("vector", normals)
    mesh.attributes.remove(mesh.attributes[name])
    mesh.normals_split_custom_set(normals.reshape(-1, 3))
    mesh.update()


def append_bounds_triangles(obj, bounds_triangles):
    """在静态代理网格末尾追加两个极小角点三角形, 承载 UE VAT 3.0 嵌入式 LocalObjectBounds

    两个三角形的 VAT_UV 均设为 Blender (0.0, 0.0), 经 FBX 翻转后在 UE 中成为 UV1.y = 1.0 >= 0.9,
    会被 MF_VAT_SoftBodyDeformation 自动塌缩至原点隐藏

    obj 目标代理网格物体 (须已写入 VAT_UV)
    bounds_triangles 包含 min_tri_bl 与 max_tri_bl 两组三顶点 Blender 坐标的字典
    """
    mesh = obj.data
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        vat_uv_layer = bm.loops.layers.uv.get("VAT_UV")
        # 按名称排除 VAT_UV (bmesh BMLayerItem 不可按 != 直接判等), 为其余 UV 层写入非退化三角 UV 消除零切线告警
        other_uv_layers = [layer for name, layer in bm.loops.layers.uv.items() if name != "VAT_UV"]
        tri_uv0 = ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0))
        for key in ("min_tri_bl", "max_tri_bl"):
            tri_pts = bounds_triangles.get(key)
            if not tri_pts or len(tri_pts) != 3:
                continue
            verts = [bm.verts.new(pt) for pt in tri_pts]
            face = bm.faces.new(verts)
            for idx, loop in enumerate(face.loops):
                if vat_uv_layer is not None:
                    loop[vat_uv_layer].uv = (0.0, 0.0)
                for layer in other_uv_layers:
                    loop[layer].uv = tri_uv0[idx]
        bm.to_mesh(mesh)
        mesh.update()
    finally:
        bm.free()


@contextmanager
def _export_selection(obj):
    """FBX 读取上下文选区, glTF 逐对象查询 select_get, 导出期间两者都只指向输出副本"""
    objects = bpy.context.view_layer.objects
    active = objects.active
    selected = list(objects.selected)
    try:
        for item in selected:
            item.select_set(False)
        obj.select_set(True)
        objects.active = obj
        if not obj.select_get():
            raise RuntimeError(f"Cannot select export mesh: {obj.name}")
        with bpy.context.temp_override(
            object=obj, active_object=obj, selected_objects=[obj], selected_editable_objects=[obj]
        ):
            yield
    finally:
        obj.select_set(False)
        for item in selected:
            item.select_set(True)
        objects.active = active


def _require_export_file(path):
    """拒绝算子返回成功却未生成有效文件的情况"""
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Export file is missing or empty: {path}")


def _check_gltf_files(path):
    """按照 glTF 清单检查分离的二进制缓冲与贴图, 文件名可能经过 URI 转义"""
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not manifest.get("buffers"):
        raise RuntimeError(f"Missing glTF mesh buffers: {path}")
    for entry in (*manifest["buffers"], *manifest.get("images", [])):
        uri = entry.get("uri", "")
        if "bufferView" not in entry and not uri.startswith("data:"):
            _require_export_file(path.parent / unquote(uri))


def export_vat_model(
    obj,
    target_dir,
    export_name,
    *,
    file_format="FBX",
    include_materials=False,
    include_tangents=True,
):
    """将指定静态 VAT 代理网格导出为 FBX、GLB 或 GLTF 文件

    obj 待导出的静态代理网格物体
    target_dir 输出子目录 Path
    export_name 不含扩展名的导出文件名
    file_format 导出格式 ("FBX" / "GLB" / "GLTF")
    include_materials 为 True 时一并导出材质与贴图引用
    include_tangents 为 True 时导出切线空间数据
    返回 导出文件的完整 Path
    """
    if obj is None or obj.type != "MESH":
        raise ValueError("Export object must be a mesh")

    fmt = file_format.upper()
    if fmt not in {"FBX", "GLB", "GLTF"}:
        raise ValueError(f"Unsupported export format: {file_format}. Use 'FBX', 'GLB', or 'GLTF'.")
    target_dir.mkdir(parents=True, exist_ok=True)
    export_path = target_dir / f"{export_name}.{fmt.lower()}"
    use_tangents = include_tangents and bool(obj.data.uv_layers) and bool(obj.data.loops)
    with _export_selection(obj):
        result = _export_static_mesh(export_path, fmt, include_materials, use_tangents)
    if result != {"FINISHED"}:
        raise RuntimeError(f"{fmt} export failed: {result}")
    _require_export_file(export_path)
    if fmt == "GLTF":
        _check_gltf_files(export_path)

    print(f"Exported {obj.name} to {export_path} as {fmt}")
    return export_path


def _export_static_mesh(export_path, fmt, include_materials, include_tangents):
    """直接导出冻结后的网格与拆分法线, 不对其再次求值或附加动画"""
    if fmt == "FBX":
        return bpy.ops.export_scene.fbx(
            filepath=str(export_path),
            use_selection=True,
            use_active_collection=False,
            global_scale=1.0,
            apply_unit_scale=True,
            bake_space_transform=False,
            object_types={"MESH"},
            use_mesh_modifiers=False,
            use_mesh_modifiers_render=False,
            # 写入面级平滑组信息, 避免 UE4/UE5 导入 FBX 时报 "No smoothing group information was found"
            mesh_smooth_type="FACE",
            use_subsurf=False,
            use_mesh_edges=False,
            use_tspace=include_tangents,
            add_leaf_bones=False,
            bake_anim=False,
            path_mode="COPY" if include_materials else "STRIP",
            embed_textures=include_materials,
        )
    return bpy.ops.export_scene.gltf(
        filepath=str(export_path),
        export_format="GLB" if fmt == "GLB" else "GLTF_SEPARATE",
        use_selection=True,
        export_apply=False,
        export_animations=False,
        export_morph=False,
        export_skins=False,
        export_texcoords=True,
        export_normals=True,
        export_tangents=include_tangents,
        export_materials="EXPORT" if include_materials else "NONE",
        export_yup=True,
        export_cameras=False,
        export_lights=False,
        export_extras=False,
        will_save_settings=False,
        use_active_scene=True,
    )


def _attach_decoder(obj, encoded, preview_image, config, decoder):
    """静态模型导出成功后才挂载位移解码器, 不把末帧写回静态基准"""
    if decoder is None or preview_image is None:
        raise ValueError("OpenVAT 缺少预览解码器或位移贴图")
    mod = obj.modifiers.new(name="OpenVATDecoder", type="NODES")
    mod.node_group = decoder
    if config.image_format == "EXR32" and config.no_remap:
        # 原始浮点位移无需按统计极值再放大一次, GN 的各轴 Map Range 均用恒等映射
        lower, upper = (0.0,) * 3, (1.0,) * 3
    else:
        lower, upper = encoded.bounds.min_xyz, encoded.bounds.max_xyz
    # 从实际节点接口获取标识符, 不依赖库文件时代的 Socket 编号或全局名称
    ids = {
        item.name: item.identifier
        for item in decoder.interface.items_tree
        if item.item_type == "SOCKET" and item.in_out == "INPUT"
    }
    set_modifier_input(mod, ids["UV"], "VAT_UV", is_attribute_name=True)
    set_modifier_input(mod, ids["framecount"], encoded.uv_layout.num_frames)
    set_modifier_input(mod, ids["resY"], encoded.uv_layout.height)
    set_modifier_input(mod, ids["Image"], preview_image)
    set_modifier_input(mod, ids["frame_start"], config.frame_start)
    for axis, lo, hi in zip("xyz", lower, upper, strict=True):
        set_modifier_input(mod, ids[f"{axis}_min"], lo)
        set_modifier_input(mod, ids[f"{axis}_max"], hi)


def finalize_preview_and_export(
    original_scene,
    proxy_obj,
    encoded,
    preview_image,
    config,
    target_dir,
    *,
    decoder=None,
):
    """创建带 VAT_UV 与可选预览解码器的代理物体, 移入预览集合并按配置导出静态模型

    original_scene 原始工作场景
    proxy_obj 已冻结的静态基准代理对象, 仅供复制
    encoded EncodedVAT 编码产物契约
    preview_image 供 Blender 预览解码器引用的位置贴图 Image (或 None)
    config BakeConfig 显式烘焙配置
    target_dir 导出子目录 Path
    decoder 本次管线取得的 OpenVAT 预览节点组, 非预览模式不传
    返回 创建的预览网格物体, 由调用方在文件发布成功后接管和处理重名
    """
    vat_obj = proxy_obj.copy()
    vat_mesh = None
    try:
        vat_mesh = proxy_obj.data.copy()
        vat_obj.data = vat_mesh
        vat_obj.name = f"{config.output_name}_vat"
        vat_mesh.name = f"{config.output_name}_mesh"
        original_scene.collection.objects.link(vat_obj)
        if config.clean_mesh:
            clean_mesh_data(vat_obj)

        target_uv_channel = 1 if config.protocol == "ue_vat3_sbd" else None
        write_vat_uv(vat_obj, encoded.uv_layout, target_channel=target_uv_channel)
        if config.export_mesh:
            _triangulate_ngons(vat_mesh)
        # 隐藏顶点不占贴图槽位, 隐藏面必须排在所有真实三角形之后
        bounds_triangles = encoded.extra.get("bounds_triangles")
        if bounds_triangles:
            append_bounds_triangles(vat_obj, bounds_triangles)

        if config.export_mesh:
            export_vat_model(
                vat_obj, target_dir, config.output_name, file_format=config.mesh_format
            )
        if encoded.enable_blender_preview:
            _attach_decoder(vat_obj, encoded, preview_image, config, decoder)

        vat_coll = bpy.data.collections.get(PREVIEW_COLLECTION)
        if vat_coll is None:
            vat_coll = bpy.data.collections.new(PREVIEW_COLLECTION)
        if vat_coll not in set(original_scene.collection.children_recursive):
            original_scene.collection.children.link(vat_coll)
        vat_coll.objects.link(vat_obj)
        original_scene.collection.objects.unlink(vat_obj)
        return vat_obj
    except BaseException:
        # 调用方尚未拿到返回值, 仅按本次副本引用回收, 绝不按名称查找或删除旧预览
        bpy.data.objects.remove(vat_obj, do_unlink=True)
        if vat_mesh is not None and vat_mesh.users == 0:
            bpy.data.meshes.remove(vat_mesh)
        raise
