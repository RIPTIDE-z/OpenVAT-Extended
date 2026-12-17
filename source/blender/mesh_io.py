# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted Blender mesh UV/preview/export module)

"""Blender 网格 UV 写入、预览对象装配与静态模型导出 (消费 UVLayout/EncodedVAT 契约, 不依赖 ui/)"""

import bmesh
import bpy
import numpy as np

from ..core.layout import compute_loop_uvs
from .capture import PREVIEW_COLLECTION
from .helpers import apply_modifier, clean_mesh_data, set_modifier_input


def write_vat_uv(obj, uv_layout, *, target_channel=None):
    """按 UVLayout 契约在 Object Mode 下向量化写入名为 VAT_UV 的像素中心 UV 层

    obj 目标代理网格物体
    uv_layout UVLayout 布局契约 (与贴图编码共享 vertex_order)
    target_channel 可选固定槽位索引 (如 UE VAT 3.0 要求固定写入 UV1)
    """
    mesh = obj.data
    num_verts = len(mesh.vertices)
    num_loops = len(mesh.loops)

    # 若协议要求固定槽位 (如 UE 的 UV1), 确保 UV0 存在并把 VAT_UV 精准放到目标槽位
    extra_layers = []
    if target_channel == 1:
        if len(mesh.uv_layers) == 0:
            mesh.uv_layers.new(name="UVMap")
        elif len(mesh.uv_layers) > 1:
            # 暂存 1 号及之后的原有 UV 层, 让 VAT_UV 占据 UV1 后再把它们依次顺延挂回
            for layer in list(mesh.uv_layers)[1:]:
                buf = np.empty(num_loops * 2, dtype=np.float32)
                layer.data.foreach_get("uv", buf)
                extra_layers.append((layer.name, buf))
            while len(mesh.uv_layers) > 1:
                mesh.uv_layers.remove(mesh.uv_layers[-1])

    uv_layer = mesh.uv_layers.new(name="VAT_UV")
    if num_verts > 0 and num_loops > 0:
        loop_verts = np.empty(num_loops, dtype=np.int32)
        mesh.loops.foreach_get("vertex_index", loop_verts)
        uv_flat = compute_loop_uvs(loop_verts, num_verts, uv_layout)
        uv_layer.data.foreach_set("uv", uv_flat)

    for layer_name, buf in extra_layers:
        restored = mesh.uv_layers.new(name=layer_name)
        if num_loops > 0:
            restored.data.foreach_set("uv", buf)

    vat_idx = mesh.uv_layers.find("VAT_UV")
    mesh.uv_layers.active_index = vat_idx if vat_idx >= 0 else len(mesh.uv_layers) - 1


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

    obj 待导出的静态代理网格物体 (需已被设为活动选中物体)
    target_dir 输出子目录 Path
    export_name 不含扩展名的导出文件名
    file_format 导出格式 ("FBX" / "GLB" / "GLTF")
    include_materials 为 True 时一并导出材质与贴图引用
    include_tangents 为 True 时导出切线空间数据
    返回 导出文件的完整 Path
    """
    if obj is None or obj.type != "MESH":
        raise ValueError("Active object must be a mesh")

    # 显式添加自定义拆分法线层, 确保导出时保留代理网格基准法线
    bpy.ops.mesh.customdata_custom_splitnormals_add()

    target_dir.mkdir(parents=True, exist_ok=True)
    fmt = file_format.upper()
    export_ext = "fbx" if fmt == "FBX" else "glb" if fmt == "GLB" else "gltf"
    export_path = target_dir / f"{export_name}.{export_ext}"

    if fmt == "FBX":
        bpy.ops.export_scene.fbx(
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
    elif fmt in {"GLB", "GLTF"}:
        bpy.ops.export_scene.gltf(
            filepath=str(export_path),
            export_format="GLB" if fmt == "GLB" else "GLTF_SEPARATE",
            use_selection=True,
            export_apply=True,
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
    else:
        raise ValueError(f"Unsupported export format: {file_format}. Use 'FBX', 'GLB', or 'GLTF'.")

    print(f"Exported {obj.name} to {export_path} as {fmt}")
    return export_path


def finalize_preview_and_export(
    original_scene,
    proxy_obj,
    encoded,
    preview_image,
    config,
    target_dir,
):
    """创建带 VAT_UV 与可选预览解码器的代理物体, 移入预览集合并按配置导出静态模型

    original_scene 原始工作场景
    proxy_obj 静态基准代理对象
    encoded EncodedVAT 编码产物契约
    preview_image 供 Blender 预览解码器引用的位置贴图 Image (或 None)
    config BakeConfig 显式烘焙配置
    target_dir 导出子目录 Path
    返回 创建的预览网格物体
    """
    vat_obj = proxy_obj.copy()
    vat_obj.data = proxy_obj.data.copy()
    original_scene.collection.objects.link(vat_obj)

    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = vat_obj
    vat_obj.select_set(True)

    for modifier in vat_obj.modifiers[:]:
        apply_modifier(vat_obj, modifier)

    target_uv_channel = 1 if config.protocol == "ue_vat3_sbd" else None
    write_vat_uv(vat_obj, encoded.uv_layout, target_channel=target_uv_channel)

    bounds_triangles = encoded.extra.get("bounds_triangles")
    if bounds_triangles:
        append_bounds_triangles(vat_obj, bounds_triangles)

    # 按编码协议标志用数据 API 挂载 ov_vat-decoder-vs 预览解码器, 避免依赖隐式算子上下文
    if encoded.enable_blender_preview and preview_image is not None:
        mod = vat_obj.modifiers.new(name="OpenVATDecoder", type="NODES")
        mod.node_group = bpy.data.node_groups["ov_vat-decoder-vs"]

        min_x, min_y, min_z = encoded.bounds.min_xyz
        max_x, max_y, max_z = encoded.bounds.max_xyz
        # Socket_2=VAT_UV属性名, Socket_6=帧数, Socket_7=贴图高度, Socket_9=位置贴图
        # Socket_3/4=X范围, Socket_10/11=Y范围, Socket_12/13=Z范围, Socket_14=起始帧
        set_modifier_input(mod, "Socket_2", "VAT_UV", is_attribute_name=True)
        set_modifier_input(mod, "Socket_6", encoded.uv_layout.num_frames)
        set_modifier_input(mod, "Socket_7", encoded.uv_layout.height)
        set_modifier_input(mod, "Socket_9", preview_image)
        set_modifier_input(mod, "Socket_3", min_x)
        set_modifier_input(mod, "Socket_4", max_x)
        set_modifier_input(mod, "Socket_10", min_y)
        set_modifier_input(mod, "Socket_11", max_y)
        set_modifier_input(mod, "Socket_12", min_z)
        set_modifier_input(mod, "Socket_13", max_z)
        set_modifier_input(mod, "Socket_14", config.frame_start)

    vat_obj.name = f"{config.output_name}_vat"

    vat_coll = bpy.data.collections.get(PREVIEW_COLLECTION)
    if not vat_coll:
        vat_coll = bpy.data.collections.new(PREVIEW_COLLECTION)
        original_scene.collection.children.link(vat_coll)
    elif vat_coll.name not in {c.name for c in original_scene.collection.children}:
        original_scene.collection.children.link(vat_coll)

    original_scene.collection.objects.unlink(vat_obj)
    vat_coll.objects.link(vat_obj)

    bpy.ops.object.select_all(action="DESELECT")
    vat_obj.select_set(True)
    bpy.context.view_layer.objects.active = vat_obj
    if config.clean_mesh:
        clean_mesh_data(vat_obj)

    vat_obj.data.name = f"{config.output_name}_mesh"

    if config.export_mesh:
        export_vat_model(
            vat_obj,
            target_dir,
            config.output_name,
            file_format=config.mesh_format,
            include_materials=False,
            include_tangents=True,
        )

    return vat_obj
