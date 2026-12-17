# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: restructured as openvat_extended)

"""OpenVAT 核心采集、编码、贴图写盘与导出模块

性能改进架构:
    1. 单遍 depsgraph + eval_obj.data 零深拷贝直读顶点/法线/属性缓冲 (免去每帧 to_mesh 深拷贝与 EEVEE 逐帧渲染)
    2. 全程 float32 原地归一化与法线映射, 杜绝 numpy 隐式 float64 提升与临时大数组内存尖峰
    3. 按连续折行块切片写入画布, 替代百万级二维花式随机索引, 并复用单张画布与写盘场景
    4. Object Mode 纯数据层 foreach_set 向量化生成 VAT_UV, 消除 EditMode 切换与 BMesh 排序开销
"""

import math
import os

import bpy
import numpy as np

from . import utils


def create_uv_map(obj, screen_width, screen_height, frames):
    """通过纯数据层 numpy 向量化为代理网格写入名为 VAT_UV 的逐顶点像素中心 UV 映射

    obj 目标代理网格物体
    screen_width VAT 贴图总宽度 (像素)
    screen_height VAT 贴图总高度 (像素)
    frames 动画总帧数 (用于多行折行计算每组行块高度)
    """
    mesh = obj.data
    num_verts = len(mesh.vertices)
    num_loops = len(mesh.loops)

    # 性能改进: 直接在 Object Mode 下通过 foreach_get/foreach_set 向量化写入 UV,
    # 避免进入 EditMode、构建 BMesh 与 Python 逐 loop 循环
    uv_layer = mesh.uv_layers.new(name="VAT_UV")
    if num_verts == 0 or num_loops == 0:
        mesh.uv_layers.active_index = len(mesh.uv_layers) - 1
        return

    # 保持与原版及 ov_vat-decoder-vs 完全一致的倒序槽位分配: slot = (N - 1) - vertex_index
    loop_verts = np.empty(num_loops, dtype=np.int32)
    mesh.loops.foreach_get("vertex_index", loop_verts)
    slots = (num_verts - 1) - loop_verts

    inv_w = np.float32(1.0 / screen_width)
    inv_h = np.float32(1.0 / screen_height)
    uv_x = (slots % screen_width).astype(np.float32) * inv_w + inv_w * np.float32(0.5)
    uv_y = (
        np.float32(1.0)
        - ((slots // screen_width) * frames).astype(np.float32) * inv_h
        - inv_h * np.float32(0.5)
    )

    uv_flat = np.empty(num_loops * 2, dtype=np.float32)
    uv_flat[0::2] = uv_x
    uv_flat[1::2] = uv_y
    uv_layer.data.foreach_set("uv", uv_flat)
    mesh.uv_layers.active_index = len(mesh.uv_layers) - 1


def _configure_save_scene(save_scene, raw_format, *, is_normal=False):
    """配置用于一次性写盘的轻量场景色彩管理与图像位深参数

    save_scene 临时写盘场景
    raw_format 贴图格式枚举 ("PNG8" / "PNG16" / "EXR16" / "EXR32")
    is_normal 为 True 时按独立法线图通道约定配置
    """
    save_scene.display_settings.display_device = "sRGB"
    save_scene.view_settings.view_transform = "Raw"
    save_scene.render.dither_intensity = 0.0
    img_settings = save_scene.render.image_settings

    if raw_format == "PNG8":
        img_settings.file_format = "PNG"
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "8"
        img_settings.compression = 0
    elif raw_format == "PNG16":
        img_settings.file_format = "PNG"
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "16"
        img_settings.compression = 0
    elif raw_format == "EXR16":
        img_settings.file_format = "OPEN_EXR"
        img_settings.color_mode = "RGB"
        img_settings.color_depth = "16"
        img_settings.exr_codec = "ZIP"
    elif raw_format == "EXR32":
        img_settings.file_format = "OPEN_EXR"
        img_settings.color_mode = "RGB" if is_normal else "RGBA"
        img_settings.color_depth = "32"
        img_settings.exr_codec = "NONE"


def _write_canvas_to_disk(
    tmp_img,
    save_scene,
    pixels_rgba,
    image_name,
    output_path,
    raw_format,
    *,
    is_normal=False,
    reload_for_preview=True,
):
    """复用临时浮点 Image 与 Raw 写盘场景将画布一次性落盘, 按需加载为预览 Image 数据块

    tmp_img 可复用的 float_buffer Blender Image 对象
    save_scene 可复用的临时 Raw 写盘场景
    pixels_rgba shape=(height, width, 4) 的连续 float32 RGBA 数组
    image_name 最终注册到 bpy.data.images 的名称
    output_path 磁盘输出完整路径
    raw_format 贴图格式枚举 ("PNG8" / "PNG16" / "EXR16" / "EXR32")
    is_normal 是否为独立法线贴图
    reload_for_preview 为 True 时将落盘文件加载为供预览解码器引用的 Image 数据块
    返回 reload_for_preview 为 True 时返回加载后的 Image, 否则返回 None
    """
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    tmp_img.pixels.foreach_set(pixels_rgba.ravel())
    _configure_save_scene(save_scene, raw_format, is_normal=is_normal)
    tmp_img.save_render(output_path, scene=save_scene)

    if not reload_for_preview:
        return None

    # 清理同名旧图像数据块, 避免生成 .001 副本导致预览节点引用错位
    existing = bpy.data.images.get(image_name)
    if existing is not None:
        bpy.data.images.remove(existing)

    loaded = bpy.data.images.load(output_path, check_existing=False)
    loaded.name = image_name
    loaded.colorspace_settings.name = "Non-Color"
    if "EXR" in raw_format:
        loaded.use_half_precision = False
    return loaded


def _scatter_frames_to_canvas(canvas, data_fvc, width, num_frames, y_base):
    """按连续折行块将 (F, V, 3) 顶点帧数据切片写入 (H, W, 4) 画布, 消除随机花式索引开销

    canvas 目标 shape=(H, W, 4) 的 float32 画布 (原地写入)
    data_fvc shape=(F, V, 3) 的编码后三通道 float32 数据
    width 贴图宽度 (像素)
    num_frames 动画总帧数 F
    y_base 第 0 帧第 0 折行在 Blender 底边坐标系下的起始 Y 索引 (位置区为 H-1, 打包法线区为 H//2-1)
    """
    num_verts = data_fvc.shape[1]
    num_wraps = math.ceil(num_verts / width)

    # 性能改进: 利用零拷贝反转视图 rev[f, slot] = data_fvc[F-1-f, V-1-slot],
    # 将每段折行转成连续矩形块直接切片拷贝, 替代百万级二维花式索引分配
    rev = data_fvc[::-1, ::-1, :]
    for wrap_idx in range(num_wraps):
        start = wrap_idx * width
        end = min(start + width, num_verts)
        span = end - start
        y_top = y_base - wrap_idx * num_frames
        y_low = y_top - num_frames + 1
        canvas[y_low : y_top + 1, :span, :3] = rev[:, start:end, :]
        canvas[y_low : y_top + 1, :span, 3] = np.float32(1.0)


def _read_proxy_positions(context, temp_obj):
    """读取基准代理网格的顶点局部坐标数组 (优先零深拷贝直读 eval_obj.data)

    context 当前 Blender 上下文
    temp_obj 静态基准代理物体
    返回 shape=(V, 3) 的 float32 顶点坐标数组
    """
    depsgraph = context.evaluated_depsgraph_get()
    eval_proxy = temp_obj.evaluated_get(depsgraph)
    # 性能改进: 当求值对象本身已是 Mesh 时直接读取 eval_proxy.data, 避免 to_mesh 深拷贝
    if isinstance(eval_proxy.data, bpy.types.Mesh):
        proxy_mesh = eval_proxy.data
        num_verts = len(proxy_mesh.vertices)
        pos_proxy = np.empty(num_verts * 3, dtype=np.float32)
        proxy_mesh.vertices.foreach_get("co", pos_proxy)
        return pos_proxy.reshape((num_verts, 3))

    proxy_mesh = eval_proxy.to_mesh()
    try:
        num_verts = len(proxy_mesh.vertices)
        pos_proxy = np.empty(num_verts * 3, dtype=np.float32)
        proxy_mesh.vertices.foreach_get("co", pos_proxy)
        return pos_proxy.reshape((num_verts, 3))
    finally:
        eval_proxy.to_mesh_clear()


def _get_evaluated_mesh(eval_obj, expected_verts):
    """优先返回零深拷贝的 eval_obj.data, 必要时回退为 to_mesh()

    eval_obj 依赖图求值后的对象
    expected_verts 预期顶点数
    返回 (Mesh 对象, 是否需要调用 eval_obj.to_mesh_clear())
    """
    data = eval_obj.data
    if isinstance(data, bpy.types.Mesh) and len(data.vertices) == expected_verts:
        return data, False
    return eval_obj.to_mesh(), True


def capture_animation_buffers(context, obj, temp_obj, settings, frame_start, frame_end):
    """单遍遍历帧区间, 通过 depsgraph + eval_obj.data 零拷贝直读全帧位置/法线或自定义浮点属性

    context 当前 Blender 上下文
    obj 已挂载几何节点封装的 _ovbake 目标物体
    temp_obj 静态基准代理物体
    settings 场景的 VATSettings 配置对象
    frame_start 起始帧
    frame_end 结束帧 (含)
    返回 包含采集数组与拓扑信息的字典
    """
    scene = context.scene
    num_frames = frame_end - frame_start + 1
    num_verts = len(obj.data.vertices)
    is_custom = settings.encode_type == "CUSTOM"
    need_normals = (not is_custom) and (settings.vat_normal_encoding != "NONE")

    if is_custom:
        attrs = [settings.custom_attr_1, settings.custom_attr_2, settings.custom_attr_3]
        custom_buf = np.zeros((num_frames, num_verts, 3), dtype=np.float32)
        active_channels = [
            (ch, name) for ch, name in enumerate(attrs) if name and name.upper() != "NONE"
        ]
        # 性能改进: 单遍时间轴 + eval_obj.data 零深拷贝直读全部有效属性
        for f_idx, frame in enumerate(range(frame_start, frame_end + 1)):
            scene.frame_set(frame)
            depsgraph = context.evaluated_depsgraph_get()
            eval_obj = obj.evaluated_get(depsgraph)
            eval_mesh, needs_clear = _get_evaluated_mesh(eval_obj, num_verts)
            try:
                for ch, name in active_channels:
                    arr = utils._read_point_attribute_array(eval_mesh, name)
                    if arr is not None and arr.shape[0] == num_verts:
                        custom_buf[f_idx, :, ch] = arr
            finally:
                if needs_clear:
                    eval_obj.to_mesh_clear()
        return {"mode": "CUSTOM", "attrs": attrs, "values": custom_buf}

    # 性能改进: 直接写入预分配的 C 连续切片视图 delta_buf[f_idx].ravel() 并原地减 pos_proxy,
    # 同时免去每帧 to_mesh 深拷贝与临时 co_tmp/nrm_tmp 中转数组
    pos_proxy = _read_proxy_positions(context, temp_obj)
    delta_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32)
    nrm_buf = np.empty((num_frames, num_verts, 3), dtype=np.float32) if need_normals else None

    for f_idx, frame in enumerate(range(frame_start, frame_end + 1)):
        scene.frame_set(frame)
        depsgraph = context.evaluated_depsgraph_get()
        eval_obj = obj.evaluated_get(depsgraph)
        eval_mesh, needs_clear = _get_evaluated_mesh(eval_obj, num_verts)
        try:
            eval_mesh.vertices.foreach_get("co", delta_buf[f_idx].ravel())
            delta_buf[f_idx] -= pos_proxy
            if need_normals:
                eval_mesh.vertices.foreach_get("normal", nrm_buf[f_idx].ravel())
        finally:
            if needs_clear:
                eval_obj.to_mesh_clear()

    return {"mode": "DEFAULT", "deltas": delta_buf, "normals": nrm_buf}


def _normalize_in_place_f32(buf, mins_f32, maxs_f32):
    """全程 float32 原地执行 (buf - mins) / (maxs - mins), 零 span 通道归零, 避免 float64 隐式提升

    buf shape=(F, V, 3) 的 float32 数组 (原地修改)
    mins_f32 shape=(3,) 的 float32 最小值数组
    maxs_f32 shape=(3,) 的 float32 最大值数组
    """
    spans = maxs_f32 - mins_f32
    inv_spans = np.zeros(3, dtype=np.float32)
    nonzero = spans != np.float32(0.0)
    inv_spans[nonzero] = np.float32(1.0) / spans[nonzero]
    buf -= mins_f32
    buf *= inv_spans


def _encode_normals_in_place_f32(normals):
    """全程 float32 原地将法线数组单位化并映射到 [0, 1], 消除 float64 提升与临时大数组

    normals shape=(F, V, 3) 的 float32 法线数组 (原地修改)
    """
    # 用 einsum 直接计算平方长度 (shape=(F, V)), 仅占法线缓冲 1/3 内存且不产生 float64 中间态
    sq_len = np.einsum("fvc,fvc->fv", normals, normals)
    valid = sq_len > np.float32(1e-16)
    inv_len = np.zeros_like(sq_len)
    inv_len[valid] = np.float32(1.0) / np.sqrt(sq_len[valid])
    normals *= inv_len[:, :, None]
    normals *= np.float32(0.5)
    normals += np.float32(0.5)


def _store_scene_bounds(scene, mins, maxs):
    """将三通道重映射上下界写入场景自定义属性供预览解码器读取

    scene 目标 Blender 场景
    mins 三元素最小值序列
    maxs 三元素最大值序列
    """
    for key, val in zip(
        ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z"),
        (*mins, *maxs),
        strict=True,
    ):
        scene[key] = float(val)


def _encode_custom_and_save(
    original_scene, captured, canvas, tmp_img, save_scene, pos_filename, pos_path, remap_path
):
    """原地编码自定义三通道浮点属性并复用画布落盘

    original_scene 原始场景
    captured 采集结果字典
    canvas 可复用的 RGBA float32 画布
    tmp_img 临时浮点 Blender Image
    save_scene 临时 Raw 写盘场景
    pos_filename 输出贴图文件名
    pos_path 输出贴图完整路径
    remap_path remap_info.json 路径
    返回 加载后的位置贴图 Image 数据块
    """
    settings = original_scene.vat_settings
    attrs = captured["attrs"]
    values = captured["values"]
    num_frames = values.shape[0]
    height, width, _ = canvas.shape

    channel_remap_data = {}
    mins = np.zeros(3, dtype=np.float32)
    maxs = np.zeros(3, dtype=np.float32)

    for ch, attr in enumerate(attrs):
        if not attr or attr.upper() == "NONE":
            channel_remap_data["None"] = {"Min": 0.0, "Max": 0.0, "Frames": num_frames}
            continue
        lo = utils.round_to_nearest_ten(float(values[:, :, ch].min()), math.floor)
        hi = utils.round_to_nearest_ten(float(values[:, :, ch].max()), math.ceil)
        mins[ch] = np.float32(lo)
        maxs[ch] = np.float32(hi)
        channel_remap_data[attr] = {"Min": lo, "Max": hi, "Frames": num_frames}

    utils.write_custom_remap_json(
        channel_remap_data,
        original_scene.frame_start,
        original_scene.frame_end,
        remap_path,
        remap_path,
    )
    _store_scene_bounds(original_scene, mins.tolist(), maxs.tolist())

    if settings.custom_remap:
        _normalize_in_place_f32(values, mins, maxs)

    _scatter_frames_to_canvas(canvas, values, width, num_frames, height - 1)
    return _write_canvas_to_disk(
        tmp_img,
        save_scene,
        canvas,
        pos_filename,
        pos_path,
        settings.image_format,
        is_normal=False,
        reload_for_preview=True,
    )


def encode_and_save_vat(
    original_scene,
    captured,
    output_dir,
    output_name,
    width,
    height,
    num_frames,
    remap_path,
):
    """由已采集的浮点数组原地编码、写出 remap_info.json 并复用单张画布与场景一次性落盘

    original_scene 保存用户设置与动画列表的原始场景
    captured capture_animation_buffers 返回的采集结果字典
    output_dir 导出根目录路径
    output_name 不含扩展名的位置贴图与子目录名 (例如 "Cube_vat")
    width 贴图宽度 (像素)
    height 贴图高度 (像素)
    num_frames 动画总帧数
    remap_path remap_info.json 输出路径
    返回 加载后的位置贴图 Blender Image 数据块
    """
    settings = original_scene.vat_settings
    raw_format = settings.image_format
    base_format = "".join(filter(str.isalpha, raw_format))
    ext = "." + base_format.lower()
    pos_filename = f"{output_name}{ext}"
    pos_path = os.path.join(output_dir, output_name, pos_filename)

    # 性能改进: 整个编码落盘流程只分配一块 canvas、一个 tmp_img 与一个 save_scene, SEPARATE 双图复用
    canvas = np.zeros((height, width, 4), dtype=np.float32)
    tmp_img = bpy.data.images.new(
        name=f"__ov_tmp_{pos_filename}",
        width=width,
        height=height,
        alpha=True,
        float_buffer=True,
    )
    tmp_img.colorspace_settings.name = "Non-Color"
    save_scene = bpy.data.scenes.new(name="__ov_save_scene")

    try:
        if captured["mode"] == "CUSTOM":
            return _encode_custom_and_save(
                original_scene,
                captured,
                canvas,
                tmp_img,
                save_scene,
                pos_filename,
                pos_path,
                remap_path,
            )

        # 标准模式: 向量化计算三轴 Min/Max 并按原协议 0.1 步长向外取整
        deltas = captured["deltas"]
        normals = captured["normals"]
        raw_min = deltas.min(axis=(0, 1))
        raw_max = deltas.max(axis=(0, 1))
        overall_min = [utils.round_to_nearest_ten(float(v), math.floor) for v in raw_min]
        overall_max = [utils.round_to_nearest_ten(float(v), math.ceil) for v in raw_max]

        utils.write_standard_remap_json(
            "colPos",
            overall_min,
            overall_max,
            num_frames,
            remap_path,
            remap_path,
            original_scene.vat_anim_data,
        )
        _store_scene_bounds(original_scene, overall_min, overall_max)

        # EXR32 且启用无重映射时直接写出原始浮点位移, 否则全程 float32 原地归一化
        if not (raw_format == "EXR32" and settings.no_remap):
            _normalize_in_place_f32(
                deltas,
                np.asarray(overall_min, dtype=np.float32),
                np.asarray(overall_max, dtype=np.float32),
            )

        _scatter_frames_to_canvas(canvas, deltas, width, num_frames, height - 1)

        if normals is not None:
            _encode_normals_in_place_f32(normals)
            if settings.vat_normal_encoding == "PACKED":
                # 与原版正交相机 Y=0 对齐: 打包法线从图像纵向中线 (height // 2 - 1) 向下排布
                _scatter_frames_to_canvas(canvas, normals, width, num_frames, height // 2 - 1)

        pos_image = _write_canvas_to_disk(
            tmp_img,
            save_scene,
            canvas,
            pos_filename,
            pos_path,
            raw_format,
            is_normal=False,
            reload_for_preview=True,
        )

        # 独立法线图复用同一块 canvas (原地清零) 与同一 tmp_img/save_scene, 且不冗余回载到预览图像库
        if normals is not None and settings.vat_normal_encoding == "SEPARATE":
            nrm_name = output_name.replace("_vat", "_vnrm")
            nrm_filename = f"{nrm_name}{ext}"
            nrm_path = os.path.join(output_dir, output_name, nrm_filename)
            canvas.fill(np.float32(0.0))
            _scatter_frames_to_canvas(canvas, normals, width, num_frames, height - 1)
            _write_canvas_to_disk(
                tmp_img,
                save_scene,
                canvas,
                nrm_filename,
                nrm_path,
                raw_format,
                is_normal=True,
                reload_for_preview=False,
            )

        return pos_image
    finally:
        bpy.data.images.remove(tmp_img)
        bpy.data.scenes.remove(save_scene)


def build_preview_and_export(
    original_scene,
    obj,
    temp_obj,
    image_result,
    num_frames,
    width,
    height,
):
    """创建带 VAT_UV 与预览解码器的静态代理物体, 放入 OpenVATPreview 集合并按设置导出模型

    original_scene 原始工作场景
    obj _ovbake 临时目标对象 (流程结束后移除)
    temp_obj 基准帧静态代理对象
    image_result 刚烘焙出的位置贴图 Image 数据块
    num_frames 动画总帧数
    width 贴图宽度 (像素)
    height 贴图高度 (像素)
    """
    settings = original_scene.vat_settings
    output_rename = obj.name.replace("_ovbake", "")

    # 直接在原始场景中复制基准代理并写入向量化 VAT_UV, 省去原版临时 proxy_scene 与冗余 editmode 切换
    vat_obj = temp_obj.copy()
    vat_obj.data = temp_obj.data.copy()
    original_scene.collection.objects.link(vat_obj)

    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = vat_obj
    vat_obj.select_set(True)

    for modifier in vat_obj.modifiers[:]:
        utils.apply_modifier(vat_obj, modifier)

    create_uv_map(vat_obj, width, height, num_frames)

    # 挂载 ov_vat-decoder-vs 预览解码节点组, 使预览物体在 Blender 时间轴中可实时播放 VAT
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

    vat_obj.name = f"{output_rename}_vat"

    # 移入 OpenVATPreview 集合管理
    vat_coll = bpy.data.collections.get("OpenVATPreview")
    if not vat_coll:
        vat_coll = bpy.data.collections.new("OpenVATPreview")
        original_scene.collection.children.link(vat_coll)
    elif vat_coll.name not in {c.name for c in original_scene.collection.children}:
        original_scene.collection.children.link(vat_coll)

    original_scene.collection.objects.unlink(vat_obj)
    vat_coll.objects.link(vat_obj)

    bpy.ops.object.select_all(action="DESELECT")
    vat_obj.select_set(True)
    bpy.context.view_layer.objects.active = vat_obj
    if settings.clean_mesh:
        utils.clean_mesh_data(vat_obj)

    vat_obj.data.name = f"{output_rename}_mesh"
    bpy.data.objects.remove(obj)

    if settings.export_mesh:
        export_vat_model(settings.mesh_format, include_materials=False, include_tangents=True)


def export_vat_model(file_format="FBX", include_materials=False, include_tangents=True):
    """将当前选中的静态 VAT 代理网格导出为 FBX、GLB 或 GLTF 文件

    file_format 导出格式, 支持 "FBX"、"GLB"、"GLTF"
    include_materials 为 True 时一并导出材质与贴图引用
    include_tangents 为 True 时导出切线空间数据 (含 n-gon 时 Blender FBX 导出器会自动跳过)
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
    if not use_collection and not active_obj:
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

    node_group.interface.new_socket(
        name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry"
    )

    output_node = nodes.new("NodeGroupOutput")
    output_node.location = (600, 0)
    output_node.is_active_output = True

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

    # 直接通过 depsgraph 一次性拷贝首帧求值网格填充 obj.data, 替代三连算子开销
    depsgraph = context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    init_mesh = bpy.data.meshes.new_from_object(eval_obj)
    init_mesh.name = f"{bake_name}_mesh_eval"
    old_mesh = obj.data
    obj.data = init_mesh
    bpy.data.meshes.remove(old_mesh)

    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    context.view_layer.objects.active = obj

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
