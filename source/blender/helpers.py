# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted Blender helper utilities)

"""Blender 底层辅助函数 - 节点组加载、4.x/5.x Socket 兼容、求值属性读取、拆边与网格清理"""

from pathlib import Path

import bpy
import numpy as np

# 内置预制几何节点库文件绝对路径, 存放预览解码节点组 ov_vat-decoder-vs
NODE_GROUPS_BLEND_FILE = str(Path(__file__).resolve().parents[1] / "vat_node_groups.blend")


def ensure_node_group(group_name):
    """确保指定名称的节点组已存在于 bpy.data.node_groups, 缺失时从内置库追加

    group_name 目标节点组名称
    """
    if group_name in bpy.data.node_groups:
        return
    with bpy.data.libraries.load(NODE_GROUPS_BLEND_FILE, link=False) as (data_from, data_to):
        if group_name in data_from.node_groups:
            data_to.node_groups.append(group_name)


def set_modifier_input(modifier, socket_id, value, is_attribute_name=False):
    """以兼容 Blender 4.x 与 5.x 的方式写入 Geometry Nodes 修改器输入接口

    modifier 目标 NodesModifier 实例
    socket_id 节点组输入接口内部标识符, 例如 "Socket_2"
    value 要写入的标量、对象引用或属性名字符串
    is_attribute_name 为 True 时写入属性名绑定而非直接数值
    """
    # Blender 5.x 将修改器输入重构为嵌套强类型 properties.inputs, 不再支持扁平 ID 属性索引
    if hasattr(modifier, "properties") and hasattr(modifier.properties, "inputs"):
        socket = getattr(modifier.properties.inputs, socket_id)
        if is_attribute_name:
            socket.attribute_name = value
        else:
            socket.value = value
    else:
        key = f"{socket_id}_attribute_name" if is_attribute_name else socket_id
        modifier[key] = value


def get_evaluated_mesh(eval_obj, expected_verts=None):
    """优先返回零深拷贝的 eval_obj.data, 必要时回退为 to_mesh()

    eval_obj 依赖图求值后的对象
    expected_verts 可选的预期顶点数, 传入时用于校验顶点数一致
    返回 (Mesh 对象, 是否需要调用 eval_obj.to_mesh_clear())
    """
    data = eval_obj.data
    if isinstance(data, bpy.types.Mesh) and (
        expected_verts is None or len(data.vertices) == expected_verts
    ):
        return data, False
    return eval_obj.to_mesh(), True


def read_point_float_attribute(mesh, attribute_name):
    """通过 foreach_get 将求值网格上的标量浮点顶点属性零拷贝读取为 numpy.float32 数组

    mesh 求值后的 Blender Mesh 数据块
    attribute_name 标量浮点属性名称
    返回 shape=(N,) 的 float32 数组, 属性缺失或空网格返回 None
    """
    attr = mesh.attributes.get(attribute_name)
    if attr is None or attr.domain != "POINT" or len(attr.data) == 0:
        return None
    buf = np.empty(len(attr.data), dtype=np.float32)
    attr.data.foreach_get("value", buf)
    return buf


def apply_modifier(obj, modifier):
    """将物体当前依赖图求值结果冻结为独立网格并移除指定修改器, 同时回收 0 引用的旧临时网格

    obj 目标网格物体
    modifier 要移除的修改器实例
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    obj_eval = obj.evaluated_get(depsgraph)
    mesh_from_eval = bpy.data.meshes.new_from_object(obj_eval)

    old_mesh = obj.data
    obj.modifiers.remove(modifier)
    obj.data = mesh_from_eval
    if old_mesh is not None and old_mesh.users == 0:
        bpy.data.meshes.remove(old_mesh)


def clean_mesh_data(obj):
    """清理导出代理网格上的顶点色属性、形态键与顶点组, 源模型不受影响

    obj 待清理的导出代理网格物体
    """
    if not obj or obj.type != "MESH":
        return
    # 直接使用 obj.data, 避免链接外部库存在同名 Mesh 时按名称查找命中错误数据块
    mesh = obj.data
    color_attrs = [
        attr for attr in mesh.attributes if attr.data_type in {"FLOAT_COLOR", "BYTE_COLOR"}
    ]
    for attr in color_attrs:
        mesh.attributes.remove(attr)
    if mesh.shape_keys:
        key = mesh.shape_keys
        for block in list(key.key_blocks):
            key.key_blocks.remove(block)
        obj.shape_key_clear()
    while obj.vertex_groups:
        obj.vertex_groups.active_index = 0
        obj.vertex_groups.remove(obj.vertex_groups[0])


def get_virtual_ripped_vertex_count(obj):
    """估算网格在所有边全部拆开时的最大可能顶点数 (即求值网格的 Loop 总数)

    obj 待估算的 Blender 物体
    返回 估算的最大顶点数, 非网格物体返回 0
    """
    if not obj or obj.type != "MESH":
        return 0

    # 无任何视口启用的修改器时, 拓扑 Loop 数与基础网格完全一致, 直接 O(1) 读取免去 to_mesh() 开销
    if not any(mod.show_viewport for mod in obj.modifiers):
        return len(obj.data.loops)

    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    count = len(eval_mesh.loops)
    eval_obj.to_mesh_clear()
    return count


def get_evaluated_point_float_attributes(context):
    """安全扫描活动网格求值结果上的全部标量浮点 (FLOAT) 顶点属性

    context 当前 Blender 上下文
    返回 EnumProperty 所需的 (属性名, 显示名, 说明) 元组列表
    """
    depsgraph = context.evaluated_depsgraph_get()
    obj = context.active_object
    if not obj or obj.type != "MESH":
        return []

    eval_obj = obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    try:
        return [
            (attr.name, attr.name, "")
            for attr in eval_mesh.attributes
            if attr.domain == "POINT" and attr.data_type == "FLOAT"
        ]
    finally:
        eval_obj.to_mesh_clear()
