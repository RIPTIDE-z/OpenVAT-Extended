# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""OpenVAT 核心渲染与导出模块 - 负责临时场景搭建、VAT_UV 生成、逐帧 EEVEE 烘焙、合成器叠加与模型导出"""

import os

import bmesh
import bpy

from . import utils


def get_scene_compositor_tree(scene: bpy.types.Scene, ensure: bool = True, name: str | None = None):
    """以兼容 Blender 4.x 与 5.x 的方式获取或创建场景合成器节点树

    scene 目标 Blender 场景
    ensure 为 True 且场景尚无合成器节点树时自动创建并绑定
    name Blender 5.x 新建 CompositorNodeTree 时使用的名称
    返回 CompositorNodeTree 实例或 None
    """
    if scene is None:
        raise ValueError("Scene is None")

    # Blender 5.0+ 移除 scene.node_tree, 改为通过 scene.compositing_node_group 挂载节点组
    if hasattr(scene, "compositing_node_group"):
        tree = scene.compositing_node_group

        if tree is None and ensure:
            base_name = name or f"{scene.name}_Compositor"
            tree = bpy.data.node_groups.new(base_name, "CompositorNodeTree")
            scene.compositing_node_group = tree

        return tree

    # Blender 4.x 兼容路径: 启用 use_nodes 并返回旧版 scene.node_tree
    if ensure and not getattr(scene, "use_nodes", False):
        scene.use_nodes = True

    return scene.node_tree


def get_compositor_output_socket(tree: bpy.types.NodeTree, ensure_interface: bool = True):
    """以兼容 Blender 4.x 与 5.x 的方式获取合成器最终输出节点与其输入接口

    tree 目标合成器节点树
    ensure_interface Blender 5.x 下为 True 时自动创建 Image 输出接口
    返回 (输出节点, 图像输入 Socket) 二元组
    """
    # Blender 5.x 使用 NodeGroupOutput 加接口定义替代旧版 CompositorNodeComposite
    if tree.bl_idname == "CompositorNodeTree" and hasattr(
        bpy.context.scene, "compositing_node_group"
    ):
        out_node = None
        for n in tree.nodes:
            if n.bl_idname == "NodeGroupOutput":
                out_node = n
                break
        if out_node is None:
            out_node = tree.nodes.new("NodeGroupOutput")
            out_node.is_active_output = True

        if ensure_interface:
            tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")

        return out_node, out_node.inputs[0]

    # Blender 4.x 路径: 查找或新建标准 Composite 节点
    comp = None
    for n in tree.nodes:
        if n.bl_idname == "CompositorNodeComposite":
            comp = n
            break
    if comp is None:
        comp = tree.nodes.new("CompositorNodeComposite")
    return comp, comp.inputs[0]


def setup_alpha_over_node(
    alpha_over_node,
    image_node,
    render_layers_node,
    output_socket,
    links,
):
    """配置并连接 Alpha Over 节点, 将本帧渲染结果叠加到已累积的历史帧贴图上

    alpha_over_node CompositorNodeAlphaOver 节点实例
    image_node 读取上一帧累计贴图的 CompositorNodeImage 节点(作为背景 BG)
    render_layers_node 输出本帧渲染结果的 CompositorNodeRLayers 节点(作为前景 FG)
    output_socket 合成器最终输出输入口
    links 合成器节点树的 links 集合
    返回 配置完成的 alpha_over_node
    """
    # Alpha 模式适配: Blender 5.x 使用 Straight Alpha 输入口, 4.x 使用 use_premultiply 属性
    straight_input = None
    for inp in alpha_over_node.inputs:
        if getattr(inp, "identifier", "") == "straight_alpha" or inp.name == "Straight Alpha":
            straight_input = inp
            break

    if straight_input is not None:
        straight_input.default_value = True
    elif hasattr(alpha_over_node, "use_premultiply"):
        alpha_over_node.use_premultiply = False

    # 混合系数固定为 1.0, 确保本帧非透明像素完全覆盖历史背景
    fac_input = alpha_over_node.inputs.get("Fac", None)
    if fac_input is None and len(alpha_over_node.inputs) > 0:
        fac_input = alpha_over_node.inputs[0]
    if fac_input is not None:
        fac_input.default_value = 1.0

    # BG/FG 接口适配: 5.x 按名称查找, 4.x 按固定下标 1/2 取用
    bg_socket = alpha_over_node.inputs.get("Background", None)
    fg_socket = alpha_over_node.inputs.get("Foreground", None)

    if bg_socket is None or fg_socket is None:
        if len(alpha_over_node.inputs) >= 3:
            bg_socket = alpha_over_node.inputs[1]
            fg_socket = alpha_over_node.inputs[2]
        else:
            raise RuntimeError("Alpha Over node does not have expected BG/FG inputs")

    img_out = image_node.outputs.get("Image", None) or image_node.outputs[0]
    rl_out = render_layers_node.outputs.get("Image", None) or render_layers_node.outputs[0]
    alpha_out = alpha_over_node.outputs.get("Image", None) or alpha_over_node.outputs[0]

    # 历史累叠图接背景, 当前帧渲染层接前景, 合成后输出至最终节点
    links.new(img_out, bg_socket)
    links.new(rl_out, fg_socket)
    links.new(alpha_out, output_socket)

    return alpha_over_node


def create_uv_map(obj, screen_width, screen_height, frames):
    """通过 BMesh 为代理网格写入名为 VAT_UV 的逐顶点像素中心 UV 映射

    obj 目标代理网格物体
    screen_width VAT 贴图总宽度(像素)
    screen_height VAT 贴图总高度(像素)
    frames 动画总帧数(用于多行折行计算每组行块高度)
    """
    bpy.ops.object.mode_set(mode="EDIT")
    bm = bmesh.from_edit_mesh(obj.data)
    uv_layer = bm.loops.layers.uv.new("VAT_UV")
    index_layer = bm.verts.layers.int.new("index_orig")

    for i, vert in enumerate(bm.verts):
        vert[index_layer] = i

    # 按原始顶点索引倒序分配 UV, 以匹配 ov_calculate-position-vs 节点组内部像素排布方向
    sorted_verts = sorted(bm.verts, key=lambda v: v[index_layer], reverse=True)
    num_verts = len(sorted_verts)
    pixel_size_x = 1.0 / screen_width
    pixel_size_y = 1.0 / screen_height

    # 将每个顶点映射到其对应列的第 0 帧像素中心, 避免采样时跨像素插值串扰
    for i, vert in enumerate(sorted_verts):
        uv_x = (i % screen_width) / screen_width + pixel_size_x / 2
        uv_y = 1.0 - ((i // screen_width) * frames) / screen_height - pixel_size_y / 2

        for loop in vert.link_loops:
            loop[uv_layer].uv = (uv_x, uv_y)

    bmesh.update_edit_mesh(obj.data)
    bpy.ops.object.mode_set(mode="OBJECT")
    obj.data.uv_layers.active_index = len(obj.data.uv_layers) - 1


def get_max_y(res_x, res_y, ortho_scale=10.0):
    """计算正交相机视口顶边对应的世界空间 Y 坐标, 用于定位跟踪平面起始行

    res_x 渲染分辨率宽度
    res_y 渲染分辨率高度
    ortho_scale 正交相机视野缩放尺寸, 默认 10.0
    返回 正交视口上边界的 Y 轴坐标
    """
    aspect = res_x / res_y
    if aspect >= 1:
        return ortho_scale / aspect / 2
    else:
        return ortho_scale / 2


def setup_vat_tracker(
    vat_scene,
    obj_name,
    num_frames,
    width,
    height,
    num_wraps,
    proxy_name,
    original_scene,
    nodegroup_method,
    pack_normals,
    use_custom,
    custom_attribute,
    custom_remap,
):
    """在临时 VAT 渲染场景中创建跟踪平面并配置 ov_calculate-position-vs 节点组输入

    vat_scene 临时 VAT 渲染场景
    obj_name 挂载了位移属性的 _ovbake 临时物体名称
    num_frames 动画总帧数
    width 贴图宽度(像素)
    height 贴图高度(像素)
    num_wraps 多行折行数, 单行模式为 1
    proxy_name 静态代理基准物体名称
    original_scene 保存用户设置与极值属性的原始场景
    nodegroup_method 跟踪计算节点组名称(通常为 "ov_calculate-position-vs")
    pack_normals 是否打包法线到同一贴图下半区
    use_custom 是否处于自定义浮点属性编码模式
    custom_attribute 遗留矢量属性名参数
    custom_remap 自定义属性是否启用 0-1 重映射
    """
    # 在正交视口顶端生成跟踪平面, 节点组按当前帧号将顶点数据展开为对应像素行
    ypos = get_max_y(width, height)
    bpy.ops.mesh.primitive_plane_add(location=(0, ypos, 0))
    tracker_plane = bpy.context.object
    tracker_plane.name = f"{obj_name}_vat-tracking"

    bpy.ops.object.modifier_add(type="NODES")
    mod = tracker_plane.modifiers[-1]
    mod.name = "ov_tracking"

    mod.node_group = bpy.data.node_groups[nodegroup_method]

    # 按 vat_node_groups.blend 中 ov_calculate-position-vs 的 Socket 定义写入编码参数:
    # Socket_4=目标动画物体, Socket_2=帧数, Socket_10=折行数, Socket_8/9=宽高, Socket_11=代理物体
    # Socket_6/7=X最小最大, Socket_12/13=Y最小最大, Socket_14/15=Z最小最大, Socket_19=起始帧
    utils.set_modifier_input(mod, "Socket_4", bpy.data.objects[obj_name])
    utils.set_modifier_input(mod, "Socket_2", num_frames)
    utils.set_modifier_input(mod, "Socket_10", num_wraps)
    utils.set_modifier_input(mod, "Socket_8", width)
    utils.set_modifier_input(mod, "Socket_9", height)
    utils.set_modifier_input(mod, "Socket_11", bpy.data.objects[proxy_name])
    utils.set_modifier_input(mod, "Socket_6", original_scene["min_x"])
    utils.set_modifier_input(mod, "Socket_7", original_scene["max_x"])
    utils.set_modifier_input(mod, "Socket_12", original_scene["min_y"])
    utils.set_modifier_input(mod, "Socket_13", original_scene["max_y"])
    utils.set_modifier_input(mod, "Socket_14", original_scene["min_z"])
    utils.set_modifier_input(mod, "Socket_15", original_scene["max_z"])
    utils.set_modifier_input(mod, "Socket_19", vat_scene.frame_start)

    if use_custom:
        # Socket_23=启用自定义属性, Socket_20/26/27=R/G/B属性名, Socket_22=启用0-1重映射
        utils.set_modifier_input(mod, "Socket_23", True)
        utils.set_modifier_input(mod, "Socket_20", original_scene.vat_settings.custom_attr_1)
        utils.set_modifier_input(mod, "Socket_26", original_scene.vat_settings.custom_attr_2)
        utils.set_modifier_input(mod, "Socket_27", original_scene.vat_settings.custom_attr_3)
        if custom_remap:
            utils.set_modifier_input(mod, "Socket_22", True)
    else:
        # PACKED 模式下在视口中线(Y=0)复制第二个跟踪平面并开启 Socket_17 输出法线到下半区
        if bpy.data.scenes[original_scene.name].vat_settings.vat_normal_encoding == "PACKED":
            normal_tracker = tracker_plane.copy()
            normal_tracker.data = tracker_plane.data.copy()
            vat_scene.collection.objects.link(normal_tracker)
            normal_tracker.location[1] = 0
            normal_mod = normal_tracker.modifiers.get("ov_tracking")
            if normal_mod:
                utils.set_modifier_input(normal_mod, "Socket_17", True)


def setup_proxy_scene(
    obj, num_frames, width, height, num_wraps, temp_obj, pack_normals, framestart
):
    """创建临时代理场景, 写入 VAT_UV、触发 VAT 渲染、组装预览对象并导出静态代理网格

    obj _ovbake 临时目标对象(流程结束后删除)
    num_frames 动画总帧数
    width 贴图宽度(像素)
    height 贴图高度(像素)
    num_wraps 多行折行数
    temp_obj 基准帧静态代理对象
    pack_normals 是否将法线打包到位置贴图下半区
    framestart 编码起始帧
    """
    original_scene = bpy.context.scene
    settings = original_scene.vat_settings

    # 新建隔离的代理场景以生成静态代理与 VAT_UV, 不干扰用户主场景物体
    bpy.ops.scene.new(type="NEW")
    proxy_scene = bpy.context.scene
    proxy_scene.name = f"{obj.name}_proxy_scene"

    proxy_scene.frame_end = framestart + num_frames - 1

    if settings.proxy_method == "START_FRAME":
        proxy_scene.frame_current = framestart
    proxy_scene.frame_start = framestart

    proxy_obj = temp_obj.copy()
    proxy_obj.data = temp_obj.data.copy()
    proxy_scene.collection.objects.link(proxy_obj)

    bpy.context.view_layer.objects.active = proxy_obj
    proxy_obj.select_set(True)

    for modifier in proxy_obj.modifiers[:]:
        utils.apply_modifier(proxy_obj, modifier)

    # 进出一次编辑模式刷新网格内部拓扑缓存后再挂载节点组与创建 VAT_UV
    bpy.ops.object.editmode_toggle()
    bpy.ops.object.editmode_toggle()

    bpy.ops.object.modifier_add(type="NODES")
    proxy_obj.modifiers[-1].node_group = bpy.data.node_groups["ov_generated-pos"]
    create_uv_map(proxy_obj, width, height, num_frames)

    # 执行核心 VAT(及可选独立法线)贴图烘焙渲染
    setup_vat_scene(
        proxy_obj, obj.name, original_scene.name, num_frames, width, height, num_wraps, pack_normals
    )

    # 提取刚烘焙出的位置贴图数据块用于驱动预览解码器
    base_format = "".join(filter(str.isalpha, original_scene.vat_settings.image_format))
    image_extension = "." + base_format.lower()
    image_result = bpy.data.images[obj.name.replace("_ovbake", "") + "_vat" + image_extension]

    # 从代理对象复制最终的预览/导出网格到原始场景
    bpy.context.window.scene = proxy_scene
    vat_obj = proxy_obj.copy()
    vat_obj.data = proxy_obj.data.copy()

    original_scene.collection.objects.link(vat_obj)
    bpy.context.window.scene = original_scene
    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = vat_obj
    vat_obj.select_set(True)

    # 移除旧修改器并挂载 ov_vat-decoder-vs 预览解码节点组, 让用户拖动时间轴即可回放 VAT
    for modifier in vat_obj.modifiers[:]:
        vat_obj.modifiers.remove(modifier)
    bpy.ops.object.modifier_add(type="NODES")
    mod = vat_obj.modifiers[-1]
    mod.node_group = bpy.data.node_groups["ov_vat-decoder-vs"]

    # Socket_2=VAT_UV属性名, Socket_6=帧数, Socket_7=贴图高度, Socket_9=位置贴图
    # Socket_3/4=X范围, Socket_10/11=Y范围, Socket_12/13=Z范围, Socket_14=起始帧
    utils.set_modifier_input(mod, "Socket_2", "VAT_UV", is_attribute_name=True)
    utils.set_modifier_input(mod, "Socket_6", num_frames)
    utils.set_modifier_input(mod, "Socket_7", height)
    utils.set_modifier_input(mod, "Socket_9", image_result)
    utils.set_modifier_input(mod, "Socket_3", original_scene["min_x"])
    utils.set_modifier_input(mod, "Socket_4", original_scene["max_x"])
    utils.set_modifier_input(mod, "Socket_10", original_scene["min_y"])
    utils.set_modifier_input(mod, "Socket_11", original_scene["max_y"])
    utils.set_modifier_input(mod, "Socket_12", original_scene["min_z"])
    utils.set_modifier_input(mod, "Socket_13", original_scene["max_z"])
    utils.set_modifier_input(mod, "Socket_14", original_scene.frame_start)

    bpy.ops.object.editmode_toggle()
    bpy.ops.object.editmode_toggle()
    vat_obj.name = obj.name.replace("_ovbake", "_vat")

    # 将预览对象移入 OpenVATPreview 集合, 与用户源物体区分管理
    vat_coll = bpy.data.collections.get("OpenVATPreview")
    if not vat_coll:
        vat_coll = bpy.data.collections.new("OpenVATPreview")

    original_scene.collection.objects.unlink(vat_obj)
    vat_coll.objects.link(vat_obj)
    tempmain = vat_obj.name.replace("_vat", "_ovbake")
    bpy.ops.object.select_all(action="DESELECT")
    vat_obj.select_set(True)

    bpy.context.view_layer.objects.active = vat_obj
    if settings.clean_mesh:
        utils.clean_mesh_data(vat_obj)

    vat_obj.data.name = vat_obj.name.replace("_vat", "_mesh")
    bpy.data.objects.remove(obj)

    if settings.export_mesh:
        export_vat_model(settings.mesh_format, include_materials=False, include_tangents=True)


def setup_vat_scene(
    proxy_obj, obj_name, original_scene_name, num_frames, width, height, num_wraps, pack_normals
):
    """创建临时正交渲染场景并依次完成位置 VAT、可选反归一化及独立法线贴图烘焙

    proxy_obj 带 VAT_UV 的静态代理物体
    obj_name _ovbake 临时物体名称
    original_scene_name 保存用户编码配置的原始场景名称
    num_frames 动画总帧数
    width 贴图宽度(像素)
    height 贴图高度(像素)
    num_wraps 多行折行数
    pack_normals 是否打包法线到同一贴图
    """
    bpy.ops.scene.new(type="NEW")
    vat_scene = bpy.context.scene
    vat_scene.name = f"{obj_name}_vat"
    original_scene = bpy.data.scenes[original_scene_name]
    output_dir = bpy.path.abspath(original_scene.vat_settings.vat_output_directory)

    # 同步帧范围并搭建俯视正交相机(无透视畸变, 严格一一对应像素网格)
    vat_scene.frame_start = bpy.data.scenes[original_scene_name].frame_start
    vat_scene.frame_end = bpy.data.scenes[original_scene_name].frame_end
    camera = bpy.data.cameras.new("Camera")
    camera_obj = bpy.data.objects.new("Camera", camera)
    vat_scene.collection.objects.link(camera_obj)
    vat_scene.camera = camera_obj
    camera_obj.location = (0, 0, 10)
    camera_obj.data.type = "ORTHO"
    camera_obj.data.ortho_scale = 10

    # 使用 Raw 视图变换、透明背景与单采样关闭抖动, 保证输出像素精确反映编码数值
    vat_scene.render.resolution_x = width
    vat_scene.render.resolution_y = height
    vat_scene.display_settings.display_device = "sRGB"
    vat_scene.view_settings.view_transform = "Raw"
    vat_scene.render.film_transparent = True

    fmt = original_scene.vat_settings.image_format
    img_settings = vat_scene.render.image_settings

    if fmt in {"PNG8", "PNG16"}:
        img_settings.file_format = "PNG"
        img_settings.color_mode = "RGBA"
        img_settings.color_depth = "16"
        img_settings.compression = 0
    elif fmt in {"EXR16", "EXR32"}:
        img_settings.file_format = "OPEN_EXR"
        img_settings.color_mode = "RGBA"
        img_settings.color_depth = "32"
        img_settings.exr_codec = "NONE"

    vat_scene.render.image_settings.compression = 0
    vat_scene.render.dither_intensity = 0
    vat_scene.render.use_compositing = False
    vat_scene.render.use_sequencer = False
    vat_scene.eevee.taa_render_samples = 1

    base_format = "".join(filter(str.isalpha, fmt))
    image_format = "." + base_format.lower()

    # 先渲染一张全透明空白底图并加载为 Image 数据块, 供后续合成器 Alpha Over 累叠使用
    original_scene = bpy.data.scenes[original_scene_name]
    os.makedirs(output_dir, exist_ok=True)
    render_vat_scene(vat_scene, 0, output_dir, image_format, fmt)
    vat_scene.render.use_compositing = True

    setup_compositing(vat_scene, output_dir, vat_scene.name, proxy_obj, image_format, fmt)

    nodegroup_method = "ov_calculate-position-vs"

    encode_settings = original_scene.vat_settings
    use_custom = False
    custom_attribute = ""
    custom_remap = False
    if encode_settings.encode_type == "CUSTOM":
        use_custom = True
        custom_attribute = encode_settings.user_attribute
        custom_remap = encode_settings.custom_remap
        pack_normals = False

    # 创建跟踪平面并逐帧渲染叠加生成完整位置贴图
    setup_vat_tracker(
        vat_scene,
        obj_name,
        num_frames,
        width,
        height,
        num_wraps,
        proxy_obj.name,
        original_scene,
        nodegroup_method,
        pack_normals,
        use_custom,
        custom_attribute,
        custom_remap,
    )
    print("VAT Tracker Created")
    print("Starting render process...")

    render_vat_scene(vat_scene, num_frames, output_dir, image_format, fmt)

    output_name = vat_scene.name.replace("_ovbake", "")
    output_path = os.path.join(output_dir, f"{output_name}", f"{output_name}{image_format}")
    vat_scene.render.filepath = output_path

    # EXR32 且启用无重映射时, 通过合成器 Map Range 将 [0, 1] 贴图反归一化回真实浮点位移
    if original_scene.vat_settings.image_format == "EXR32":
        if original_scene.vat_settings.no_remap:
            setup_unnormalize(vat_scene, original_scene, "os-remap")
            bpy.ops.render.render(write_still=True)
            bpy.data.images[output_name + ".exr"].reload()

    # 独立法线图(SEPARATE)模式: 切换跟踪平面 Socket_17 输出法线并重复逐帧渲染叠加流程
    if not pack_normals:
        if bpy.data.scenes[original_scene_name].vat_settings.encode_type == "DEFAULT":
            if bpy.data.scenes[original_scene_name].vat_settings.vat_normal_encoding != "NONE":
                print("Starting normals render process...")
                utils.set_modifier_input(bpy.context.object.modifiers[-1], "Socket_17", True)
                rendername = vat_scene.name.replace("_ovbake_vat", "_vnrm")
                vat_scene.render.use_compositing = False

                # 先生成空白底图, 再切换合成器底图节点为法线图执行全帧叠加
                render_vat_nrml(vat_scene, 0, output_dir, image_format, fmt)
                vat_scene.render.use_compositing = True

                tree = get_scene_compositor_tree(
                    vat_scene, ensure=True, name=f"{vat_scene.name}_vnrm"
                )

                image_node = tree.nodes["Image"]
                image = bpy.data.images.get(rendername + image_format)
                image_node.image = image
                image.colorspace_settings.name = "Non-Color"

                render_vat_nrml(vat_scene, num_frames, output_dir, image_format, fmt)


def setup_compositing(vat_scene, output_dir, scene_name, proxy_obj, image_format, raw_format):
    """搭建逐帧叠加合成器节点图(Render Layers 经 Alpha Over 覆盖到历史图像)

    vat_scene 临时 VAT 渲染场景
    output_dir 导出根目录路径
    scene_name VAT 渲染场景名称
    proxy_obj 代理网格对象
    image_format 小写扩展名(".exr" 或 ".png")
    raw_format 原始格式枚举名(如 "EXR16")
    """
    tree = get_scene_compositor_tree(vat_scene, ensure=True, name=f"{vat_scene.name}_Compositor")
    if tree is None:
        print("❌ No compositor tree available on scene; skipping compositing setup.")
        return

    links = tree.links

    for node in list(tree.nodes):
        tree.nodes.remove(node)

    render_layers_node = tree.nodes.new("CompositorNodeRLayers")
    image_node = tree.nodes.new("CompositorNodeImage")
    alpha_over_node = tree.nodes.new("CompositorNodeAlphaOver")

    output_node, output_socket = get_compositor_output_socket(tree, ensure_interface=True)

    # 绑定预渲染的累积底图并设为 Non-Color, 防止色彩空间转换破坏编码数值
    image_name = vat_scene.name.replace("_ovbake", "") + image_format
    image = bpy.data.images.get(image_name)
    if not image:
        print(f"Image not found: {image_name}")
        return

    image_node.image = image
    image.colorspace_settings.name = "Non-Color"

    setup_alpha_over_node(alpha_over_node, image_node, render_layers_node, output_socket, links)


def setup_unnormalize(vat_scene, original_scene, attribute_name):
    """在合成器中构建按通道 Map Range 节点图, 将 [0, 1] 归一化 EXR32 还原为真实浮点位移

    vat_scene 临时 VAT 渲染场景
    original_scene 存放 min_x..max_z 自定义属性的原始场景
    attribute_name 重映射属性名称标识
    """
    tree = get_scene_compositor_tree(vat_scene, ensure=True, name=f"{vat_scene.name}_unnorm")
    if tree is None:
        print("❌ No compositor node tree available.")
        return

    links = tree.links

    for node in list(tree.nodes):
        tree.nodes.remove(node)

    min_x = original_scene["min_x"]
    min_y = original_scene["min_y"]
    min_z = original_scene["min_z"]
    max_x = original_scene["max_x"]
    max_y = original_scene["max_y"]
    max_z = original_scene["max_z"]

    image_name = vat_scene.name.replace("_ovbake", "") + ".exr"
    image = bpy.data.images.get(image_name)
    if not image:
        print(f"Image not found: {image_name}")
        return
    image.colorspace_settings.name = "Non-Color"
    # 强制使用 32-bit 全浮点缓冲加载 EXR, 避免半精度截断
    image.use_half_precision = False

    image_node = tree.nodes.new("CompositorNodeImage")
    separate_node = tree.nodes.new("CompositorNodeSepRGBA")
    combine_node = tree.nodes.new("CompositorNodeCombRGBA")

    image_node.image = image
    links.new(image_node.outputs[0], separate_node.inputs[0])

    # 对 R/G/B 三个通道分别建立不钳制的 [0, 1] -> [min, max] 线性映射
    for i, (min_val, max_val) in enumerate([(min_x, max_x), (min_y, max_y), (min_z, max_z)]):
        map_range = tree.nodes.new("CompositorNodeMapRange")
        map_range.inputs["From Min"].default_value = 0.0
        map_range.inputs["From Max"].default_value = 1.0
        map_range.inputs["To Min"].default_value = min_val
        map_range.inputs["To Max"].default_value = max_val
        map_range.use_clamp = False
        map_range.location = (300, -120 * i)

        links.new(separate_node.outputs[i], map_range.inputs[0])
        links.new(map_range.outputs[0], combine_node.inputs[i])

    # Alpha 通道原样透传
    links.new(separate_node.outputs[3], combine_node.inputs[3])

    output_node, output_socket = get_compositor_output_socket(tree, ensure_interface=True)
    links.new(combine_node.outputs[0], output_socket)

    print("✅ Unnormalize-only compositing setup complete using Map Range nodes.")


def render_vat_scene(vat_scene, num_frames, output_dir, image_format, raw_format):
    """逐帧渲染位置 VAT 贴图并反复重载磁盘图像, 借合成器将所有帧叠加到同一张图中

    vat_scene 临时 VAT 渲染场景
    num_frames 待渲染帧数; 传 0 时仅渲染一帧底图用于初始化合成器 Image 节点
    output_dir 导出根目录路径
    image_format 小写扩展名(".exr" 或 ".png")
    raw_format 贴图格式枚举("PNG8" / "PNG16" / "EXR16" / "EXR32")
    """
    start_frame = vat_scene.frame_start
    end_frame = vat_scene.frame_start + num_frames
    output_name = vat_scene.name.replace("_ovbake", "")
    output_path = os.path.join(output_dir, f"{output_name}", f"{output_name}{image_format}")
    img_settings = vat_scene.render.image_settings

    # 按所选格式配置最终写盘位深、通道与压缩算法
    if raw_format == "PNG8":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "8"
        img_settings.compression = 0
    elif raw_format == "PNG16":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "16"
        img_settings.compression = 0
    elif raw_format == "EXR16":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "16"
        img_settings.exr_codec = "ZIP"
    elif raw_format == "EXR32":
        img_settings.color_mode = "RGBA"
        img_settings.color_depth = "32"
        img_settings.exr_codec = "NONE"

    nrmoutput_path = os.path.join(
        output_dir, f"{output_name}", vat_scene.name.replace("_vat", "_vnrm") + image_format
    )
    if os.path.exists(output_path):
        bpy.data.images.remove(bpy.data.images.load(output_path))

    # 从 start_frame - 1 开始预热并在每帧写盘后 reload, 让合成器能读到上一帧累积像素
    for frame in range(start_frame - 1, end_frame):
        vat_scene.frame_set(frame)
        vat_scene.render.filepath = output_path
        bpy.ops.render.render(write_still=True)
        img = bpy.data.images.get(output_name + image_format)
        if img is not None:
            img.reload()
        else:
            img = bpy.data.images.load(output_path)
            print(f"Rendered template frame for compositing {frame}")
        if "EXR" in raw_format:
            img.use_half_precision = False

    # 末次补渲以确保最后一帧叠加结果落盘
    img = bpy.data.images.load(output_path)
    if img is not None:
        img.reload()
        if "EXR" in raw_format:
            img.use_half_precision = False
        vat_scene.render.filepath = output_path
        bpy.ops.render.render(write_still=True)

    print(f"VAT Encoding finished, exported to {output_dir}")


def render_vat_nrml(vat_scene, num_frames, output_dir, image_format, raw_format):
    """逐帧渲染独立顶点法线贴图(*_vnrm), 叠加机制与 render_vat_scene 相同

    vat_scene 临时 VAT 渲染场景
    num_frames 待渲染帧数; 传 0 时仅渲染空白底图用于初始化合成器
    output_dir 导出根目录路径
    image_format 小写扩展名(".exr" 或 ".png")
    raw_format 贴图格式枚举("PNG8" / "PNG16" / "EXR16" / "EXR32")
    """
    start_frame = vat_scene.frame_start
    end_frame = vat_scene.frame_start + num_frames
    output_name = vat_scene.name.replace("_ovbake", "")
    rendername = output_name.replace("_vat", "_vnrm")
    output_path = os.path.join(output_dir, f"{output_name}", f"{rendername}{image_format}")
    img_settings = vat_scene.render.image_settings

    if raw_format == "PNG8":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "8"
        img_settings.compression = 0
    elif raw_format == "PNG16":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "16"
        img_settings.compression = 0
    elif raw_format == "EXR16":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "16"
        img_settings.exr_codec = "ZIP"
    elif raw_format == "EXR32":
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "32"
        img_settings.exr_codec = "NONE"

    if os.path.exists(output_path):
        bpy.data.images.remove(bpy.data.images.load(output_path))
    for frame in range(start_frame - 1, end_frame):
        vat_scene.frame_set(frame)
        vat_scene.render.filepath = output_path
        bpy.ops.render.render(write_still=True)
        img = bpy.data.images.get(rendername + image_format)
        if img is not None:
            img.reload()
        else:
            img = bpy.data.images.load(output_path)
            print(f"Rendered template frame for normals compositing {frame}")

    img = bpy.data.images.load(output_path)
    if img is not None:
        img.reload()
        vat_scene.render.filepath = output_path
        bpy.ops.render.render(write_still=True)

        # 恢复场景默认 RGBA 通道模式
        bpy.context.scene.render.image_settings.color_mode = "RGBA"
    print(f"VNRM Encoding finished, exported to {output_dir}")


def export_vat_model(file_format="FBX", include_materials=False, include_tangents=True):
    """将当前选中的静态 VAT 代理网格导出为 FBX、GLB 或 GLTF 文件

    file_format 导出格式, 支持 "FBX"、"GLB"、"GLTF"
    include_materials 为 True 时一并导出材质与贴图引用
    include_tangents 为 True 时导出切线空间数据(含 n-gon 时 Blender FBX 导出器会自动跳过)
    """
    obj = bpy.context.active_object

    if obj is None or obj.type != "MESH":
        raise Exception("Active object must be a mesh")

    # 显式添加自定义拆分法线层, 确保导出时保留代理网格基准法线
    bpy.ops.mesh.customdata_custom_splitnormals_add()

    export_directory = bpy.path.abspath(bpy.context.scene.vat_settings.vat_output_directory)
    object_directory = os.path.join(export_directory, obj.name)
    os.makedirs(object_directory, exist_ok=True)

    export_name = obj.name.replace("_vat", "")
    export_ext = (
        "fbx" if file_format.upper() == "FBX" else "glb" if file_format.upper() == "GLB" else "gltf"
    )
    export_path = os.path.join(object_directory, f"{export_name}.{export_ext}")

    # FBX 导出禁用修改器与动画, 仅输出基准帧静态网格与 VAT_UV
    if file_format.upper() == "FBX":
        bpy.ops.export_scene.fbx(
            filepath=export_path,
            use_selection=True,
            use_active_collection=False,
            global_scale=1.0,
            apply_unit_scale=True,
            bake_space_transform=False,
            object_types={"MESH"},
            use_mesh_modifiers=False,
            use_mesh_modifiers_render=False,
            mesh_smooth_type="OFF",
            use_subsurf=False,
            use_mesh_edges=False,
            use_tspace=include_tangents,
            add_leaf_bones=False,
            bake_anim=False,
            path_mode="COPY" if include_materials else "STRIP",
            embed_textures=include_materials,
        )

    elif file_format.upper() in {"GLB", "GLTF"}:
        bpy.ops.export_scene.gltf(
            filepath=export_path,
            export_format="GLB" if file_format.upper() == "GLB" else "GLTF_SEPARATE",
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

    print(f"Exported {obj.name} to {export_path} as {file_format.upper()}")


def create_geo_nodes_bake(use_collection=False, collection_name=""):
    """创建 _ovbake 临时封装物体, 通过 Geometry Nodes 实时引用源物体或集合并实例化为统一网格

    use_collection 为 True 时通过 CollectionInfo 合并整个集合, 为 False 时通过 ObjectInfo 引用活动物体
    collection_name use_collection 为 True 时指定的目标集合名称
    """
    context = bpy.context
    scene = context.scene
    vat_settings = scene.vat_settings

    active_obj = context.active_object
    if not use_collection:
        if not active_obj:
            raise RuntimeError("No active object selected")

    base_name = collection_name if use_collection else active_obj.name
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

    # 通过 Blender 4.4+ interface API 创建 Geometry 输出接口
    node_group.interface.new_socket(
        name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry"
    )

    output_node = nodes.new("NodeGroupOutput")
    output_node.location = (600, 0)
    output_node.is_active_output = True
    output_node = nodes.new("NodeGroupOutput")
    output_node.location = (600, 0)
    output_node.is_active_output = True

    # 强制 RealizeInstances, 把集合实例或实例化几何展平为可逐顶点读取的单一网格
    realize_node = nodes.new("GeometryNodeRealizeInstances")
    realize_node.location = (400, 0)

    if use_collection:
        if collection_name not in bpy.data.collections:
            raise ValueError(f"Collection '{collection_name}' not found")
        source_node = nodes.new("GeometryNodeCollectionInfo")
        collection = bpy.data.collections[collection_name]
        if collection.name not in scene.collection.children:
            scene.collection.children.link(collection)
        source_node.inputs["Collection"].default_value = collection
        source_node.inputs["Separate Children"].default_value = False
        source_node.inputs["Reset Children"].default_value = False
        source_node.transform_space = "RELATIVE"
        links.new(source_node.outputs["Instances"], realize_node.inputs["Geometry"])
    else:
        source_node = nodes.new("GeometryNodeObjectInfo")
        source_node.inputs["Object"].default_value = active_obj
        source_node.transform_space = vat_settings.vat_transform

        source_node.inputs["As Instance"].default_value = False
        links.new(source_node.outputs["Geometry"], realize_node.inputs["Geometry"])

    source_node.location = (0, 0)
    links.new(realize_node.outputs["Geometry"], output_node.inputs["Geometry"])

    # 复制一份并转为静态网格后合并回 obj, 使 obj.data 具有与首帧求值一致的初始顶点数
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    context.view_layer.objects.active = obj

    bpy.ops.object.duplicate()
    dup = context.active_object
    bpy.ops.object.convert(target="MESH")

    obj.select_set(True)
    dup.select_set(True)
    context.view_layer.objects.active = obj
    bpy.ops.object.join()

    # 遗留 COLLAPSE 代理模式分支(当前 UI 未开放该选项)
    if vat_settings.proxy_method == "COLLAPSE":
        bpy.context.scene.cursor.location[0] = 0
        bpy.context.scene.cursor.location[1] = 0
        bpy.context.scene.cursor.location[2] = 0
        bpy.ops.object.editmode_toggle()
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.merge(type="CURSOR")
        bpy.ops.object.editmode_toggle()

    scene = bpy.context.scene

    # 确保 OpenVATPreview 集合存在且链接到当前场景, 并将临时烘焙对象放入其中
    vat_coll = bpy.data.collections.get("OpenVATPreview")
    if not vat_coll:
        vat_coll = bpy.data.collections.new("OpenVATPreview")
        scene.collection.children.link(vat_coll)
    elif vat_coll.name not in {c.name for c in scene.collection.children}:
        scene.collection.children.link(vat_coll)

    for c in obj.users_collection:
        c.objects.unlink(obj)
    vat_coll.objects.link(obj)

    obj.select_set(True)
    context.view_layer.objects.active = obj
    if active_obj:
        active_obj.select_set(False)
