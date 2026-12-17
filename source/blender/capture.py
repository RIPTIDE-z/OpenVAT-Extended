# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted Blender depsgraph capture module)

"""Blender 几何封装与单遍 depsgraph 动画数据采集 (不依赖 ui/)"""

from dataclasses import dataclass

import bpy
import numpy as np

from ..core.contracts import CapturedAnimation
from .helpers import apply_modifier, get_evaluated_mesh, read_point_float_attribute

# 存放预览对象与临时封装对象的场景集合名称
PREVIEW_COLLECTION = "OpenVATPreview"


class TopologyChangedError(Exception):
    """动画帧求值顶点数与首帧不一致时抛出的拓扑变化异常"""

    def __init__(self, frame, actual, expected):
        """初始化拓扑变化异常

        frame 发生顶点数变化的帧号
        actual 该帧求值得到的实际顶点数
        expected 基准帧的预期顶点数
        """
        super().__init__(f"Vertex count changed on frame {frame}: {actual} != {expected}")
        self.frame = frame
        self.actual = actual
        self.expected = expected


@dataclass(frozen=True)
class CaptureTarget:
    """Blender 侧待采集目标、变换空间、参考代理与预处理选项"""

    source_obj: object | None = None
    use_collection: bool = False
    collection_name: str = ""
    transform_space: str = "ORIGINAL"
    proxy_method: str = "START_FRAME"
    custom_proxy_obj: object | None = None
    rip_edges: bool = False
    perform_cleanup: bool = True


def _wire_hard_edge_split(nodes, links, geom_socket, output_node):
    """在几何节点树末端插入基于 sharp_edge 与 sharp_face 的动态拆边节点

    nodes 节点树的 nodes 集合
    links 节点树的 links 集合
    geom_socket 上游 RealizeInstances 输出的 Geometry 接口
    output_node 节点树的 NodeGroupOutput 节点
    """
    split_node = nodes.new("GeometryNodeSplitEdges")
    split_node.location = (520, 0)

    sharp_edge = nodes.new("GeometryNodeInputNamedAttribute")
    sharp_edge.data_type = "BOOLEAN"
    sharp_edge.inputs["Name"].default_value = "sharp_edge"
    sharp_edge.location = (200, -140)

    sharp_face = nodes.new("GeometryNodeInputNamedAttribute")
    sharp_face.data_type = "BOOLEAN"
    sharp_face.inputs["Name"].default_value = "sharp_face"
    sharp_face.location = (200, -280)

    or_node = nodes.new("FunctionNodeBooleanMath")
    or_node.operation = "OR"
    or_node.location = (380, -200)

    links.new(geom_socket, split_node.inputs["Mesh"])
    links.new(sharp_edge.outputs["Attribute"], or_node.inputs[0])
    links.new(sharp_face.outputs["Attribute"], or_node.inputs[1])
    links.new(or_node.outputs[0], split_node.inputs["Selection"])
    links.new(split_node.outputs["Mesh"], output_node.inputs["Geometry"])


def create_geo_nodes_bake(
    context,
    *,
    source_obj=None,
    use_collection=False,
    collection_name="",
    transform_space="ORIGINAL",
    split_hard_edges=False,
):
    """创建 _ovbake 临时封装物体, 通过 Geometry Nodes 实时引用源物体或集合并实例化为统一网格

    context 当前 Blender 上下文
    source_obj 单物体模式下的源网格物体
    use_collection 为 True 时通过 CollectionInfo 合并整个集合, 为 False 时引用 source_obj
    collection_name use_collection 为 True 时指定的目标集合名称
    transform_space ObjectInfo 变换空间 ("ORIGINAL" 或 "RELATIVE")
    split_hard_edges 为 True 时在节点树末端实时按 sharp_edge/sharp_face 拆边, 确保每帧拓扑一致
    返回 新创建的 _ovbake 临时物体
    """
    scene = context.scene
    if not use_collection and source_obj is None:
        raise RuntimeError("No active object selected")

    base_name = collection_name if use_collection else source_obj.name
    bake_name = f"{base_name}_ovbake"

    # 创建空网格载体并挂载新建几何节点组
    mesh = bpy.data.meshes.new(f"{bake_name}_mesh")
    obj = bpy.data.objects.new(bake_name, mesh)
    scene.collection.objects.link(obj)

    node_group = bpy.data.node_groups.new(f"{bake_name}_group", "GeometryNodeTree")
    mod = obj.modifiers.new(name="GeometryNodes", type="NODES")
    mod.node_group = node_group

    nodes = node_group.nodes
    links = node_group.links
    nodes.clear()

    node_group.interface.new_socket(
        name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry"
    )

    output_node = nodes.new("NodeGroupOutput")
    output_node.location = (700, 0)
    output_node.is_active_output = True

    realize_node = nodes.new("GeometryNodeRealizeInstances")
    realize_node.location = (360, 0)

    if use_collection:
        if collection_name not in bpy.data.collections:
            raise ValueError(f"Collection '{collection_name}' not found")
        source_node = nodes.new("GeometryNodeCollectionInfo")
        collection = bpy.data.collections[collection_name]
        # 递归检查场景集合树, 避免把原本位于子层级的集合重复链接到场景根部
        if collection not in set(scene.collection.children_recursive):
            scene.collection.children.link(collection)
        source_node.inputs["Collection"].default_value = collection
        source_node.inputs["Separate Children"].default_value = False
        source_node.inputs["Reset Children"].default_value = False
        source_node.transform_space = "RELATIVE"
        links.new(source_node.outputs["Instances"], realize_node.inputs["Geometry"])
    else:
        source_node = nodes.new("GeometryNodeObjectInfo")
        source_node.inputs["Object"].default_value = source_obj
        source_node.transform_space = transform_space
        source_node.inputs["As Instance"].default_value = False
        links.new(source_node.outputs["Geometry"], realize_node.inputs["Geometry"])

    source_node.location = (0, 0)
    if split_hard_edges:
        _wire_hard_edge_split(nodes, links, realize_node.outputs["Geometry"], output_node)
    else:
        links.new(realize_node.outputs["Geometry"], output_node.inputs["Geometry"])

    # 直接通过 depsgraph 一次性拷贝当前基准帧求值网格填充 obj.data, 替代三连算子开销
    depsgraph = context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    init_mesh = bpy.data.meshes.new_from_object(eval_obj)
    init_mesh.name = f"{bake_name}_mesh_eval"
    old_mesh = obj.data
    obj.data = init_mesh
    bpy.data.meshes.remove(old_mesh)

    # 移入 OpenVATPreview 集合管理并设为活动选中态
    vat_coll = bpy.data.collections.get(PREVIEW_COLLECTION)
    if not vat_coll:
        vat_coll = bpy.data.collections.new(PREVIEW_COLLECTION)
        scene.collection.children.link(vat_coll)
    elif vat_coll not in set(scene.collection.children_recursive):
        scene.collection.children.link(vat_coll)

    for c in obj.users_collection:
        c.objects.unlink(obj)
    vat_coll.objects.link(obj)

    obj.select_set(True)
    context.view_layer.objects.active = obj
    if source_obj is not None:
        source_obj.select_set(False)
    return obj


def prepare_proxy_object(context, bake_obj, *, proxy_method, custom_proxy_obj=None):
    """按代理方式冻结静态基准网格或直接复用选中的自定义代理

    context 当前 Blender 上下文
    bake_obj 已生成的 _ovbake 临时跟踪物体
    proxy_method 代理模式 ("START_FRAME" / "CURRENT_FRAME" / "SELECTED_OBJECT")
    custom_proxy_obj SELECTED_OBJECT 模式下用户选中的代理物体
    返回 用作位移计算零点的静态代理物体
    """
    if custom_proxy_obj is not None:
        return custom_proxy_obj

    temp_obj = bake_obj.copy()
    temp_obj.data = bake_obj.data.copy()
    # 使用 frame_set 触发依赖图完整求值, 确保起始帧骨骼与形态键已更新到目标姿态
    if proxy_method == "START_FRAME":
        context.scene.frame_set(context.scene.frame_start)
    context.scene.collection.objects.link(temp_obj)
    for modifier in temp_obj.modifiers[:]:
        apply_modifier(temp_obj, modifier)
    return temp_obj


def read_proxy_positions(context, proxy_obj):
    """读取静态基准代理网格求值后的顶点局部坐标数组 (优先零深拷贝直读 eval_obj.data)

    context 当前 Blender 上下文
    proxy_obj 静态基准代理物体
    返回 shape=(V, 3) 的 float32 顶点坐标数组
    """
    depsgraph = context.evaluated_depsgraph_get()
    eval_proxy = proxy_obj.evaluated_get(depsgraph)
    proxy_mesh, needs_clear = get_evaluated_mesh(eval_proxy)
    try:
        num_verts = len(proxy_mesh.vertices)
        pos_proxy = np.empty(num_verts * 3, dtype=np.float32)
        proxy_mesh.vertices.foreach_get("co", pos_proxy)
        return pos_proxy.reshape((num_verts, 3))
    finally:
        if needs_clear:
            eval_proxy.to_mesh_clear()


def _capture_custom_buffers(context, bake_obj, config, num_verts):
    """单遍采集自定义三通道浮点顶点属性缓冲

    context 当前 Blender 上下文
    bake_obj _ovbake 目标物体
    config BakeConfig 配置
    num_verts 预期顶点数
    返回 CapturedAnimation 实例
    """
    scene = context.scene
    custom_buf = np.zeros((config.num_frames, num_verts, 3), dtype=np.float32)
    active_channels = [
        (ch, name) for ch, name in enumerate(config.custom_attrs) if name and name.upper() != "NONE"
    ]
    for f_idx, frame in enumerate(range(config.frame_start, config.frame_end + 1)):
        scene.frame_set(frame)
        depsgraph = context.evaluated_depsgraph_get()
        eval_obj = bake_obj.evaluated_get(depsgraph)
        eval_mesh, needs_clear = get_evaluated_mesh(eval_obj, num_verts)
        try:
            actual_verts = len(eval_mesh.vertices)
            if actual_verts != num_verts:
                raise TopologyChangedError(frame, actual_verts, num_verts)
            for ch, name in active_channels:
                arr = read_point_float_attribute(eval_mesh, name)
                if arr is not None and arr.shape[0] == num_verts:
                    custom_buf[f_idx, :, ch] = arr
        finally:
            if needs_clear:
                eval_obj.to_mesh_clear()
    return CapturedAnimation(
        mode="CUSTOM",
        vertex_count=num_verts,
        frame_start=config.frame_start,
        frame_end=config.frame_end,
        custom_values=custom_buf,
        custom_attrs=config.custom_attrs,
    )


def _compute_frame_tangents(eval_mesh, coords, num_verts):
    """计算当前求值网格的逐顶点切线向量, 优先使用 UV0 MikkTSpace 切线, 含多边形或无 UV 时回退到边向量

    eval_mesh 当前帧已求值的 Blender Mesh
    coords shape=(V, 3) 的当前帧顶点坐标
    num_verts 顶点数
    返回 shape=(V, 3) 的 float32 切线数组
    """
    num_loops = len(eval_mesh.loops)
    if len(eval_mesh.uv_layers) > 0 and num_loops > 0:
        try:
            eval_mesh.calc_tangents()
            loop_verts = np.empty(num_loops, dtype=np.int32)
            loop_tangents = np.empty(num_loops * 3, dtype=np.float32)
            eval_mesh.loops.foreach_get("vertex_index", loop_verts)
            eval_mesh.loops.foreach_get("tangent", loop_tangents)
            eval_mesh.free_tangents()
            vert_tangents = np.zeros((num_verts, 3), dtype=np.float32)
            np.add.at(vert_tangents, loop_verts, loop_tangents.reshape((num_loops, 3)))
            return vert_tangents
        except RuntimeError:
            # 网格包含 5 边以上 N-gon 时 calc_tangents 会抛错, 自动回退到首条关联边向量
            pass

    num_edges = len(eval_mesh.edges)
    vert_tangents = np.zeros((num_verts, 3), dtype=np.float32)
    if num_edges > 0:
        edge_verts = np.empty(num_edges * 2, dtype=np.int32)
        eval_mesh.edges.foreach_get("vertices", edge_verts)
        ev = edge_verts.reshape((num_edges, 2))
        edge_dirs = coords[ev[:, 1]] - coords[ev[:, 0]]
        # 每个顶点取最后一条关联边方向 (纯拓扑确定, 随刚体碎片逐帧同步旋转)
        vert_tangents[ev[:, 0]] = edge_dirs
        vert_tangents[ev[:, 1]] = edge_dirs
    return vert_tangents


def capture_animation(context, bake_obj, proxy_obj, config, *, pos_proxy=None):
    """单遍遍历帧区间, 通过 depsgraph + eval_obj.data 零深拷贝直读全帧原始浮点缓冲

    context 当前 Blender 上下文
    bake_obj 已挂载几何节点封装的 _ovbake 目标物体
    proxy_obj 静态基准代理物体
    config BakeConfig 显式烘焙配置
    pos_proxy 可选的预读基准顶点坐标数组, 传入时免去重复求值 proxy_obj
    返回 引擎无关的 CapturedAnimation 中间表示
    """
    scene = context.scene
    num_frames = config.num_frames
    num_verts = len(bake_obj.data.vertices)

    if config.encode_type == "CUSTOM":
        return _capture_custom_buffers(context, bake_obj, config, num_verts)

    need_normals = config.normal_mode != "NONE"
    need_tangents = config.protocol == "ue_vat3_sbd" and config.normal_mode == "QUATERNION"
    if pos_proxy is None:
        pos_proxy = read_proxy_positions(context, proxy_obj)
    delta_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32)
    nrm_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32) if need_normals else None
    tan_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32) if need_tangents else None

    for f_idx, frame in enumerate(range(config.frame_start, config.frame_end + 1)):
        scene.frame_set(frame)
        depsgraph = context.evaluated_depsgraph_get()
        eval_obj = bake_obj.evaluated_get(depsgraph)
        eval_mesh, needs_clear = get_evaluated_mesh(eval_obj, num_verts)
        try:
            actual_verts = len(eval_mesh.vertices)
            if actual_verts != num_verts:
                raise TopologyChangedError(frame, actual_verts, num_verts)
            eval_mesh.vertices.foreach_get("co", delta_buf[f_idx].ravel())
            if need_tangents:
                tan_buf[f_idx] = _compute_frame_tangents(eval_mesh, delta_buf[f_idx], num_verts)
            delta_buf[f_idx] -= pos_proxy
            if need_normals:
                eval_mesh.vertices.foreach_get("normal", nrm_buf[f_idx].ravel())
        finally:
            if needs_clear:
                eval_obj.to_mesh_clear()

    return CapturedAnimation(
        mode="DEFAULT",
        vertex_count=num_verts,
        frame_start=config.frame_start,
        frame_end=config.frame_end,
        deltas=delta_buf,
        normals=nrm_buf,
        tangents=tan_buf,
        rest_positions=pos_proxy,
    )
