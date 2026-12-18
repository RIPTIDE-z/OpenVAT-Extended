# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted Blender depsgraph capture module)

"""Blender 几何封装与单遍 depsgraph 动画数据采集 (不依赖 ui/)"""

from contextlib import contextmanager
from dataclasses import dataclass

import bpy
import numpy as np

from ..core.contracts import CapturedAnimation
from .helpers import get_evaluated_mesh, read_point_float_attribute

# 预览对象的场景集合名称, 临时物体仅链接到当前场景根部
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
    # 不把外部目标临时挂到当前场景, 在分配任何临时数据前拒绝跨场景输入
    collection = None
    if use_collection:
        collection = bpy.data.collections.get(collection_name)
        if collection is None:
            raise ValueError(f"Collection '{collection_name}' not found")
        if collection not in scene.collection.children_recursive:
            raise ValueError(f"Collection '{collection_name}' is outside the current scene")
    elif source_obj is None:
        raise RuntimeError("No active object selected")
    elif source_obj not in scene.objects.values():
        raise ValueError(f"Object '{source_obj.name}' is outside the current scene")

    base_name = collection_name if use_collection else source_obj.name
    bake_name = f"{base_name}_ovbake"

    # 返回前所有数据块归本函数所有, 名称可能被截断或自动加后缀, 回滚只认实际引用
    mesh = bpy.data.meshes.new(f"{bake_name}_mesh")
    obj = node_group = init_mesh = None
    try:
        obj = bpy.data.objects.new(bake_name, mesh)
        scene.collection.objects.link(obj)
        node_group = bpy.data.node_groups.new(f"{bake_name}_group", "GeometryNodeTree")
        mod = obj.modifiers.new(name="GeometryNodes", type="NODES")
        mod.node_group = node_group
        _wire_bake_nodes(node_group, source_obj, collection, transform_space, split_hard_edges)

        # 记录基准拓扑供排布和逐帧校验, 保留几何节点栈用于动画求值
        init_mesh = _freeze_mesh(context, obj)
        init_mesh.name = f"{bake_name}_mesh_eval"
        obj.data = init_mesh
        bpy.data.meshes.remove(mesh)
    except BaseException:
        bpy.data.batch_remove(ids=[x for x in (obj, mesh, node_group, init_mesh) if x is not None])
        raise
    return obj


def _wire_bake_nodes(node_group, source_obj, collection, transform_space, split_hard_edges):
    """只装配节点和输入引用, 不改动源物体、集合链接或选区"""
    nodes = node_group.nodes
    links = node_group.links

    node_group.interface.new_socket(
        name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry"
    )

    output_node = nodes.new("NodeGroupOutput")
    output_node.location = (700, 0)
    output_node.is_active_output = True

    realize_node = nodes.new("GeometryNodeRealizeInstances")
    realize_node.location = (360, 0)

    if collection is not None:
        source_node = nodes.new("GeometryNodeCollectionInfo")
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


def _freeze_mesh(context, obj):
    """一次冻结完整求值栈, 保留 UV、稳定 ID 等数据层, 不应用物体世界变换"""
    depsgraph = context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    # 不在当前依赖图中时 evaluated_get 可能原样返回输入, 不能把原始网格误作求值结果
    if not evaluated.is_evaluated or evaluated.type != "MESH":
        raise ValueError(f"Cannot evaluate mesh '{obj.name}' in the current view layer")
    return bpy.data.meshes.new_from_object(
        evaluated, preserve_all_data_layers=True, depsgraph=depsgraph
    )


def prepare_proxy_object(
    context, bake_obj, *, proxy_method, custom_proxy_obj=None, frame_start=None
):
    """按代理方式冻结独立静态基准网格, 调用者负责清理返回的物体及网格

    context 当前 Blender 上下文
    bake_obj 已生成的 _ovbake 临时跟踪物体
    proxy_method 代理模式 ("START_FRAME" / "CURRENT_FRAME" / "SELECTED_OBJECT")
    custom_proxy_obj SELECTED_OBJECT 模式下用户选中的代理物体
    frame_start 显式烘焙起始帧, 省略时才用场景起始帧
    返回 用局部顶点位置作为位移零点、物体变换为单位矩阵的静态代理
    """
    scene = context.scene
    if proxy_method == "SELECTED_OBJECT" and custom_proxy_obj is None:
        raise ValueError("SELECTED_OBJECT requires a custom proxy mesh")
    if custom_proxy_obj is None and proxy_method == "START_FRAME":
        scene.frame_set(scene.frame_start if frame_start is None else frame_start)

    # 重新建物体而非复制用户对象, 避免继承父级、动画、约束或重复叠加世界变换
    mesh = _freeze_mesh(context, custom_proxy_obj if custom_proxy_obj is not None else bake_obj)
    proxy = None
    try:
        if custom_proxy_obj is not None:
            _Topology(bake_obj.data).check_proxy(mesh, scene.frame_current)
        mesh.animation_data_clear()
        proxy = bpy.data.objects.new(f"{bake_obj.name}_proxy", mesh)
        scene.collection.objects.link(proxy)
    except BaseException:
        bpy.data.batch_remove(ids=[mesh] if proxy is None else [proxy, mesh])
        raise
    return proxy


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


def _index_layers(mesh):
    """按实际存储顺序读取面角、面边界与边端点, 不对索引排序或写回用户网格"""
    layers = {
        "loops.vertex_index": (mesh.loops, "vertex_index", 1),
        "loops.edge_index": (mesh.loops, "edge_index", 1),
        # Blender 的面角连续存储, 各面起点和总面角数共同确定所有面长度
        "polygons.loop_start": (mesh.polygons, "loop_start", 1),
        "edges.vertices": (mesh.edges, "vertices", 2),
    }
    # Blender 5.x 的内置面角属性与 Loop 索引同序, 直接批读可避开逐角 RNA 取值
    for key, name in (("loops.vertex_index", ".corner_vert"), ("loops.edge_index", ".corner_edge")):
        attr = mesh.attributes.get(name)
        if attr is not None and attr.domain == "CORNER" and attr.data_type == "INT":
            layers[key] = (attr.data, "value", 1)
    # 拆边后同一源顶点的 ID 可能重复, 因此 ID 只能补充而不能替代连接关系校验
    for name in ("id", ".orig_index", "orig_index", "stable_id", "vertex_id"):
        attr = mesh.attributes.get(name)
        if attr is not None and attr.domain == "POINT" and attr.data_type == "INT":
            layers[f"point ID '{name}'"] = (attr.data, "value", 1)
    return layers


class _Topology:
    """以封装物体的基准求值网格为准, 不跨帧持有 Blender 求值数据引用

    自定义代理必须保留目标原有顶点、面角、面和边的顺序, 不做空间最近邻猜测
    无唯一稳定 ID 时无法区分仅交换坐标的同构重排与合法形变, 此类输入不受支持
    """

    def __init__(self, mesh):
        self.num_verts = len(mesh.vertices)
        self.indices = {}
        for name, (items, key, width) in _index_layers(mesh).items():
            values = np.empty(len(items) * width, dtype=np.int32)
            if values.size:
                items.foreach_get(key, values)
            self.indices[name] = values
        # 逐层共用同一块读回和比较缓冲, 避免每帧复制整份拓扑或分配等长布尔数组
        size = max(values.size for values in self.indices.values())
        self._scratch = np.empty(size, dtype=np.int32)
        self._changed = np.empty(size, dtype=np.bool_)

    def check_proxy(self, mesh, frame):
        """代理须与目标逐索引对应, 多个无连接的孤立点必须有可区分的稳定 ID"""
        actual = len(mesh.vertices)
        if actual != self.num_verts:
            raise ValueError(
                f"Custom proxy vertex count ({actual}) must match target ({self.num_verts}) "
                f"on frame {frame}"
            )
        self.check(mesh, frame, subject="Custom proxy")
        # 边端点和面角都不会引用孤立点, 仅凭连接关系无法识别它们之间的重排
        isolated = np.ones(self.num_verts, dtype=np.bool_)
        isolated[self.indices["edges.vertices"]] = False
        count = np.count_nonzero(isolated)
        if count > 1 and not any(
            np.unique(values[isolated]).size == count
            for name, values in self.indices.items()
            if name.startswith("point ID ")
        ):
            raise ValueError(
                f"Cannot verify custom proxy vertex order on frame {frame}: "
                "isolated vertices require distinct POINT/INT IDs"
            )

    def check(self, mesh, frame, *, subject="Mesh"):
        """逐项比较有序索引, 顶点数异常保留管线原有的专用异常契约"""
        actual = len(mesh.vertices)
        if actual != self.num_verts:
            raise TopologyChangedError(frame, actual, self.num_verts)

        error = f"{subject} topology or vertex order changed on frame {frame}"
        layers = _index_layers(mesh)
        if layers.keys() != self.indices.keys():
            raise ValueError(
                f"{error}: missing or added {', '.join(layers.keys() ^ self.indices.keys())}"
            )
        for name, (items, key, width) in layers.items():
            expected = self.indices[name]
            size = len(items) * width
            if size != expected.size:
                raise ValueError(f"{error}: {name} length {size} != {expected.size}")
            if not size:
                continue
            values = self._scratch[:size]
            items.foreach_get(key, values)
            changed = self._changed[:size]
            np.not_equal(values, expected, out=changed)
            if changed.any():
                raise ValueError(f"{error}: {name} differs at index {changed.argmax()}")


@contextmanager
def _frame_mesh(context, bake_obj, topology, frame):
    """普通与自定义采集共享帧求值、拓扑校验和临时网格释放路径"""
    context.scene.frame_set(frame)
    depsgraph = context.evaluated_depsgraph_get()
    eval_obj = bake_obj.evaluated_get(depsgraph)
    eval_mesh, needs_clear = get_evaluated_mesh(eval_obj)
    try:
        topology.check(eval_mesh, frame)
        yield eval_mesh
    finally:
        if needs_clear:
            eval_obj.to_mesh_clear()


def _capture_custom_buffers(context, bake_obj, config, topology):
    """单遍采集自定义三通道浮点顶点属性缓冲

    context 当前 Blender 上下文
    bake_obj _ovbake 目标物体
    config BakeConfig 配置
    topology 基准拓扑与复用的校验缓冲
    返回 CapturedAnimation 实例
    """
    num_verts = topology.num_verts
    custom_buf = np.zeros((config.num_frames, num_verts, 3), dtype=np.float32)
    # foreach_get 要求连续内存, 逐通道复用读回缓冲后再写入交错的 RGB 视图
    channel = np.empty(num_verts, dtype=np.float32)
    active_channels = [
        (ch, name) for ch, name in enumerate(config.custom_attrs) if name and name.upper() != "NONE"
    ]
    for f_idx, frame in enumerate(range(config.frame_start, config.frame_end + 1)):
        with _frame_mesh(context, bake_obj, topology, frame) as eval_mesh:
            for ch, name in active_channels:
                if read_point_float_attribute(eval_mesh, name, out=channel) is None:
                    raise ValueError(
                        f"Missing or invalid attribute '{name}' on frame {frame}: "
                        f"expected POINT/FLOAT with {num_verts} values"
                    )
                custom_buf[f_idx, :, ch] = channel
    return CapturedAnimation(
        mode="CUSTOM",
        vertex_count=num_verts,
        frame_start=config.frame_start,
        frame_end=config.frame_end,
        custom_values=custom_buf,
        custom_attrs=config.custom_attrs,
    )


class _TangentBuffers:
    """按基准拓扑一次选定代表面角和备选邻点, 仅重读随动画变化的 UV 与向量"""

    def __init__(self, topology):
        count = topology.num_verts
        self.lengths = np.empty(count, dtype=np.float32)
        self.valid = np.empty(count, dtype=np.bool_)
        self.edge_valid = np.empty(count, dtype=np.bool_)
        self.fallback = np.empty((count, 3), dtype=np.float32)

        # 以索引最小的邻点构造确定的有向边, 孤立顶点指向自身并走退化回退
        edges = topology.indices["edges.vertices"].reshape(-1, 2)
        self.neighbor = np.full(count, count, dtype=np.intp)
        np.minimum.at(self.neighbor, edges[:, 0], edges[:, 1])
        np.minimum.at(self.neighbor, edges[:, 1], edges[:, 0])
        isolated = np.flatnonzero(self.neighbor == count)
        self.neighbor[isolated] = isolated
        self.flip = self.neighbor < np.arange(count)

        loops = topology.indices["loops.vertex_index"]
        starts = topology.indices["polygons.loop_start"]
        ends = np.append(starts[1:], len(loops))
        # Blender 的 calc_tangents 只支持三角形和四边形, 不改拓扑强行三角化
        self.corners = None
        if not loops.size or np.any(ends - starts > 4):
            return

        # 每顶点只能存一条切线, 固定取首个面角而不平均镜像接缝两侧方向
        first = np.full(count, len(loops), dtype=np.intp)
        indices = np.arange(len(loops))
        np.minimum.at(first, loops, indices)
        self.loose = np.flatnonzero(first == len(loops))
        first[self.loose] = 0
        previous, following = indices - 1, indices + 1
        previous[starts] = ends - 1
        following[ends - 1] = starts
        self.corners = (first, previous[first], following[first])
        self.uv = np.empty((3, count, 2), dtype=np.float32)
        self.loop_vectors = np.empty((len(loops), 3), dtype=np.float32)

    def read_uv_tangents(self, mesh, out):
        """读取显式 UV0 的 MikkTSpace 切线, 仅标记非退化且有限的面角为可用"""
        uv0 = mesh.uv_layers[0]
        # UV 与切线依次读回, 共用同一面角缓冲
        loop_uv = self.loop_vectors.ravel()[: 2 * len(mesh.loops)].reshape(-1, 2)
        uv0.uv.foreach_get("vector", loop_uv.ravel())
        for indices, target in zip(self.corners, self.uv, strict=True):
            np.take(loop_uv, indices, axis=0, mode="clip", out=target)

        # 退化 UV 也可能被 Blender 填入单位 X 轴, 因此先检查所选面角两条 UV 边的行列式
        center, a, b = self.uv
        a -= center
        b -= center
        np.multiply(a[:, 0], b[:, 1], out=self.lengths)
        np.multiply(a[:, 1], b[:, 0], out=a[:, 1])
        self.lengths -= a[:, 1]
        np.abs(self.lengths, out=self.lengths)
        np.greater(self.lengths, 1e-12, out=self.valid)
        np.isfinite(self.lengths, out=self.valid, where=self.valid)
        self.valid[self.loose] = False
        if not self.valid.any():
            return

        try:
            mesh.calc_tangents(uvmap=uv0.name)
            mesh.loops.foreach_get("tangent", self.loop_vectors.ravel())
        except RuntimeError:
            self.valid.fill(False)
            return
        finally:
            mesh.free_tangents()
        np.take(self.loop_vectors, self.corners[0], axis=0, mode="clip", out=out)
        np.einsum("ij,ij->i", out, out, out=self.lengths)
        np.greater(self.lengths, 1e-16, out=self.valid, where=self.valid)
        np.isfinite(self.lengths, out=self.valid, where=self.valid)

    def edge_tangents(self, coords, out):
        """首选随碎片旋转的稳定边, 零长边或孤立点用固定轴交给编码层正交化"""
        np.take(coords, self.neighbor, axis=0, mode="clip", out=out)
        out -= coords
        np.negative(out, out=out, where=self.flip[:, None])
        np.einsum("ij,ij->i", out, out, out=self.lengths)
        np.greater(self.lengths, 1e-16, out=self.edge_valid)
        np.isfinite(self.lengths, out=self.edge_valid, where=self.edge_valid)
        np.sqrt(self.lengths, out=self.lengths)
        np.divide(out, self.lengths[:, None], out=out, where=self.edge_valid[:, None])
        np.logical_not(self.edge_valid, out=self.edge_valid)
        np.copyto(out, (1.0, 0.0, 0.0), where=self.edge_valid[:, None])


def _compute_frame_tangents(eval_mesh, coords, num_verts, *, buffers=None, out=None):
    """生成逐顶点局部切线, 无 UV、含五边及以上面或面角退化时回退到拓扑边

    单顶点结果无法表达多套切线和镜像手性, 需保留接缝两侧切线时应预先沿接缝拆点
    """
    if buffers is None:
        buffers = _TangentBuffers(_Topology(eval_mesh))
    if out is None:
        out = np.empty((num_verts, 3), dtype=np.float32)
    if buffers.corners is None or not eval_mesh.uv_layers:
        buffers.edge_tangents(coords, out)
        return out

    buffers.read_uv_tangents(eval_mesh, out)
    if not buffers.valid.all():
        buffers.edge_tangents(coords, buffers.fallback)
        np.logical_not(buffers.valid, out=buffers.valid)
        np.copyto(out, buffers.fallback, where=buffers.valid[:, None])
    return out


def capture_animation(context, bake_obj, proxy_obj, config, *, pos_proxy=None):
    """单遍遍历帧区间, 通过 depsgraph + eval_obj.data 零深拷贝直读全帧原始浮点缓冲

    context 当前 Blender 上下文
    bake_obj 已挂载几何节点封装的 _ovbake 目标物体
    proxy_obj 静态基准代理物体
    config BakeConfig 显式烘焙配置
    pos_proxy 可选的预读基准顶点坐标数组, 传入时免去重复求值 proxy_obj
    返回 引擎无关的 CapturedAnimation 中间表示
    """
    topology = _Topology(bake_obj.data)
    num_frames = config.num_frames
    num_verts = topology.num_verts

    if config.encode_type == "CUSTOM":
        return _capture_custom_buffers(context, bake_obj, config, topology)

    need_normals = config.normal_mode != "NONE"
    need_tangents = config.protocol == "ue_vat3_sbd" and config.normal_mode == "QUATERNION"
    if pos_proxy is None:
        pos_proxy = read_proxy_positions(context, proxy_obj)
    if pos_proxy.shape != (num_verts, 3):
        raise ValueError(
            f"Expected proxy positions of shape ({num_verts}, 3), got {pos_proxy.shape}"
        )
    delta_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32)
    nrm_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32) if need_normals else None
    tan_buf = tangent_buffers = None
    if need_tangents:
        tan_buf = np.empty_like(delta_buf)
        tangent_buffers = _TangentBuffers(topology)

    for f_idx, frame in enumerate(range(config.frame_start, config.frame_end + 1)):
        with _frame_mesh(context, bake_obj, topology, frame) as eval_mesh:
            eval_mesh.vertices.foreach_get("co", delta_buf[f_idx].ravel())
            if need_tangents:
                _compute_frame_tangents(
                    eval_mesh,
                    delta_buf[f_idx],
                    num_verts,
                    buffers=tangent_buffers,
                    out=tan_buf[f_idx],
                )
            delta_buf[f_idx] -= pos_proxy
            if need_normals:
                eval_mesh.vertices.foreach_get("normal", nrm_buf[f_idx].ravel())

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
