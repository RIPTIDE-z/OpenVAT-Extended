"""VAT 烘焙性能基准测试 - 在后台 Blender 中经预热后按多档规模与模式测量真实分阶段耗时与内存峰值

用途:
    在优化前后运行同一套基准场景, 量化各热点阶段耗时与 Python 堆内存峰值变化 (不修改任何生产业务逻辑)
严谨性保障:
    1. 单列解码器首次构建和缓存命中耗时, 再执行微型预热烘焙以降低 FBX 导出器冷启动噪声
    2. 各阶段仅统计自身耗时, CUSTOM 总耗时含 scan_s, 嵌套调用从父阶段扣除, 其余耗时归入 other_s
    3. 独立测量面板统计和内存, 计时结束后核验模型、贴图尺寸与 JSON, UE 另回读磁盘像素检查精度
    4. 支持 --repeats N 多次重复取中位数, 支持 --json <路径> 导出结构化基线便于前后对比

预设矩阵:
    small      (289 顶点 x 30 帧, PACKED, 单行, EXR16, 轻量基线)
    medium     (1,089 顶点 x 60 帧, SEPARATE, 单行, EXR16, 典型中等资产)
    large      (4,225 顶点 x 60 帧, PACKED, 单行, EXR16, 中高模单行)
    xlarge     (16,641 顶点 x 60 帧, SEPARATE, 多行 POT, EXR16, 百万顶点帧高压档)
    custom     (4,225 顶点 x 30 帧, CUSTOM 三通道浮点属性, 单行, EXR16, 覆盖多属性扫描瓶颈)
    collection (50 碎片集合共 1,250 顶点 x 30 帧, COLLECTION_COMBINE, PACKED, 覆盖多物体合并与 UI 重绘)
    ue_quat    (16,641 顶点 x 60 帧, UE 默认 1024 CustomSize, EXR16 位置与四元数双图)
    ue_compressed (同一 UE 场景, EXR16 位置 Alpha 存储 10 位压缩法线)

运行方式 (仓库根目录):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python scripts\\bench_pipeline.py -- [选项] [预设名 ...]
选项:
    --repeats N      每个预设重复测量次数, 默认 1 (大于 1 时以中位数汇总)
    --trace-memory   额外独立跑一次 tracemalloc 采样 Python 堆内存峰值 (避免污染计时结果)
    --json <路径>    将测速结果数组额外写入指定 JSON 文件
"""

import json
import math
import shutil
import statistics
import sys
import tracemalloc
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter

import bmesh
import bpy
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "blender"))
import harness  # noqa: E402

# 相同的几何体、帧数与默认排布便于直接比较两种 UE 法线模式
_UE_CASE = {
    "protocol": "ue_vat3_sbd",
    "mode": "DEFAULT",
    "target": "ACTIVE_OBJECT",
    "cuts": 128,
    "frames": 60,
    "fmt": "EXR16",
}


BENCH_CASES = {
    "small": {
        "mode": "DEFAULT",
        "target": "ACTIVE_OBJECT",
        "cuts": 16,
        "frames": 30,
        "normal": "PACKED",
        "fmt": "EXR16",
        "single_row": True,
    },
    "medium": {
        "mode": "DEFAULT",
        "target": "ACTIVE_OBJECT",
        "cuts": 32,
        "frames": 60,
        "normal": "SEPARATE",
        "fmt": "EXR16",
        "single_row": True,
    },
    "large": {
        "mode": "DEFAULT",
        "target": "ACTIVE_OBJECT",
        "cuts": 64,
        "frames": 60,
        "normal": "PACKED",
        "fmt": "EXR16",
        "single_row": True,
    },
    "xlarge": {
        "mode": "DEFAULT",
        "target": "ACTIVE_OBJECT",
        "cuts": 128,
        "frames": 60,
        "normal": "SEPARATE",
        "fmt": "EXR16",
        "single_row": False,
    },
    "custom": {
        "mode": "CUSTOM",
        "target": "ACTIVE_OBJECT",
        "cuts": 64,
        "frames": 30,
        "normal": "NONE",
        "fmt": "EXR16",
        "single_row": True,
    },
    "collection": {
        "mode": "DEFAULT",
        "target": "COLLECTION_COMBINE",
        "pieces": 50,
        "cuts": 4,
        "frames": 30,
        "normal": "PACKED",
        "fmt": "EXR16",
        "single_row": True,
    },
    "ue_quat": {**_UE_CASE, "normal": "QUATERNION"},
    "ue_compressed": {**_UE_CASE, "normal": "COMPRESSED_ALPHA"},
}


def _create_three_attr_grid(name, cuts, frames):
    """创建带三个标量浮点顶点属性的动画网格, 用于压测 CUSTOM 模式三通道扫描

    name 物体名称
    cuts 细分段数
    frames 动画总帧数
    返回 新建网格物体
    """
    obj = harness.create_animated_grid(name, cuts=cuts, frames=frames, with_float_attrs=True)
    mesh = obj.data
    count = len(mesh.vertices)
    attr_c = mesh.attributes.new(name="vat_phase", type="FLOAT", domain="POINT")
    attr_c.data.foreach_set("value", [math.sin(i * 0.1) * 0.5 + 0.5 for i in range(count)])
    return obj


def _create_piece_collection(coll_name, pieces, cuts, frames):
    """创建由多块独立刚体动画网格组成的集合, 模拟真实破碎资产的多物体合并场景

    coll_name 集合名称
    pieces 碎片物体个数
    cuts 每块碎片网格细分段数
    frames 动画总帧数
    返回 (集合对象, 总顶点数)
    """
    scene = bpy.context.scene
    coll = bpy.data.collections.new(coll_name)
    scene.collection.children.link(coll)
    total_verts = 0

    for idx in range(pieces):
        mesh = bpy.data.meshes.new(f"{coll_name}_m_{idx}")
        bm = bmesh.new()
        bmesh.ops.create_grid(bm, x_segments=cuts, y_segments=cuts, size=0.25)
        bm.to_mesh(mesh)
        bm.free()

        obj = bpy.data.objects.new(f"{coll_name}_p_{idx}", mesh)
        coll.objects.link(obj)
        angle = idx * 0.37
        radius = 0.2 + (idx % 10) * 0.15
        obj.location = (math.cos(angle) * radius, math.sin(angle) * radius, 0.0)
        obj.keyframe_insert(data_path="location", frame=1)
        obj.location = (
            math.cos(angle) * (radius + 1.5),
            math.sin(angle) * (radius + 1.5),
            0.5 + (idx % 5) * 0.2,
        )
        obj.keyframe_insert(data_path="location", frame=frames)
        total_verts += len(mesh.vertices)

    scene.frame_start = 1
    scene.frame_end = frames
    return coll, total_verts


@contextmanager
def _instrument_timings(protocol, expected_layout):
    """按实际协议包装烘焙入口, 只累计每个阶段不含子调用的耗时"""
    from source import pipeline
    from source.blender import capture, helpers, image_io, mesh_io
    from source.core.profiles import get_profile

    profile = get_profile(protocol)
    patches = (
        (capture, "create_geo_nodes_bake", "geo_bake_s"),
        (profile, "plan_layout", "layout_s"),
        (capture, "prepare_proxy_object", "proxy_s"),
        (capture, "capture_animation", "capture_s"),
        (profile, "encode", "encode_s"),
        (pipeline, "_stage_and_publish", "publish_s"),
        (image_io, "save_textures", "image_io_s"),
        (helpers, "ensure_preview_decoder", "decoder_s"),
        (mesh_io, "finalize_preview_and_export", "finalize_s"),
        (mesh_io, "write_vat_uv", "uv_map_s"),
        (mesh_io, "export_vat_model", "export_mesh_s"),
        (pipeline, "cleanup_temp_data", "cleanup_s"),
    )
    if protocol == "ue_vat3_sbd":
        patches += (
            (capture, "_compute_frame_tangents", "tangents_s"),
            (profile, "build_tbn_quaternions_ue", "quaternion_s"),
            (profile, "encode_lambert_10bit", "lambert_s"),
            (profile, "_offline_validate", "validate_s"),
            (mesh_io, "append_bounds_triangles", "bounds_s"),
        )
    timings = {key: 0.0 for _, _, key in patches}
    active = []

    def _make_wrapper(fn, bucket):
        def _wrapped(*args, **kwargs):
            active.append(bucket)
            t0 = perf_counter()
            try:
                result = fn(*args, **kwargs)
            finally:
                elapsed = perf_counter() - t0
                timings[active.pop()] += elapsed
                # 例如 finalize 包含写 UV 与 FBX 导出, capture 包含逐帧切线计算
                if active:
                    timings[active[-1]] -= elapsed
            if bucket == "encode_s" and result.uv_layout != expected_layout:
                raise RuntimeError(
                    f"Unexpected bake layout: {result.uv_layout} != {expected_layout}"
                )
            return result

        return _wrapped

    originals = []
    try:
        for module, attr, key in patches:
            original = getattr(module, attr)
            originals.append((module, attr, original))
            setattr(module, attr, _make_wrapper(original, key))
        yield timings
    finally:
        for module, attr, original in originals:
            setattr(module, attr, original)


def _assert_image_size(path, expected_w, expected_h, label, *, samples=None):
    """校验磁盘贴图存在、非空且分辨率严格等于预期宽高

    path 贴图 Path
    expected_w 预期像素宽度
    expected_h 预期像素高度
    label 报错描述前缀
    samples 可选的像素行列索引, 提供时返回实际落盘的 RGBA 样本
    """
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Missing or empty {label}: {path}")
    img = bpy.data.images.load(str(path), check_existing=False)
    try:
        if samples is not None:
            img.colorspace_settings.name = "Non-Color"
            img.alpha_mode = "CHANNEL_PACKED"
            img.use_half_precision = False
        if (img.size[0], img.size[1]) != (expected_w, expected_h):
            raise RuntimeError(
                f"{label} size mismatch: {img.size[0]}x{img.size[1]} != {expected_w}x{expected_h}"
            )
        if samples is not None:
            pixels = np.empty((expected_h, expected_w, 4), dtype=np.float32)
            img.pixels.foreach_get(pixels.ravel())
            return pixels[samples]
    finally:
        bpy.data.images.remove(img)


def _check_ue_accuracy(metrics, compressed, label):
    """同时约束清单离线自检与磁盘解码值, 区间比较也会拒绝 NaN 和无穷大"""
    if not (
        metrics["nan_count"] == 0
        and 0 <= metrics["max_position_error_cm"] < 0.1
        and (0.99 if compressed else 0.999) < metrics["min_normal_dot"] <= 1.00001
    ):
        raise RuntimeError(f"{label} accuracy check failed: {metrics}")


def _verify_disk_samples(obj, frames, samples):
    """用源网格首中尾帧的真实局部坐标与法线验收 UE 默认物体空间 EXR"""
    from source.core.coords import (
        blender_to_ue_positions,
        blender_to_ue_vectors,
        rotate_vector_by_quat,
    )
    from source.core.profiles.ue_vat3_sbd import decode_lambert_10bit_ue4

    scene = bpy.context.scene
    original_frame = scene.frame_current
    shape = (len(frames), len(obj.data.vertices), 3)
    positions = np.empty(shape, dtype=np.float32)
    normals = np.empty_like(positions)
    try:
        for idx, frame in enumerate(frames):
            scene.frame_set(frame)
            mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
            mesh.vertices.foreach_get("co", positions[idx].ravel())
            mesh.vertices.foreach_get("normal", normals[idx].ravel())
    finally:
        scene.frame_set(original_frame)

    expected_pos = blender_to_ue_positions(positions - positions[0], in_place=True)
    expected_nrm = blender_to_ue_vectors(normals, in_place=True)
    pos = samples["position"]
    compressed = "rotation" not in samples
    if compressed:
        decoded, nans = decode_lambert_10bit_ue4(pos[..., 3])
    else:
        q = samples["rotation"]
        if not np.allclose(np.linalg.norm(q, axis=-1), 1.0, atol=1e-3):
            raise RuntimeError("Non-unit rotation in UE EXR")
        decoded = rotate_vector_by_quat(q, (0.0, 0.0, 1.0))
        nans = 0
    decoded /= np.maximum(np.linalg.norm(decoded, axis=-1, keepdims=True), 1e-8)
    metrics = {
        "nan_count": nans,
        "max_position_error_cm": float(np.max(np.abs(pos[..., :3] - expected_pos))),
        "min_normal_dot": float(np.einsum("fvi,fvi->fv", decoded, expected_nrm).min()),
    }
    _check_ue_accuracy(metrics, compressed, "UE EXR")
    return metrics


def _verify_ue_outputs(baked, base_name, spec, layout, obj):
    """核对清单、双图或压缩单图契约, 按实际帧交错排布回读所有真实顶点"""
    meta = json.loads((baked / f"{base_name}.vat.json").read_text(encoding="utf-8"))
    verts = len(obj.data.vertices)
    frames = sorted({1, spec["frames"] // 2 + 1, spec["frames"]})
    compressed = spec["normal"] == "COMPRESSED_ALPHA"
    mesh = meta["mesh"]
    checks = meta["validation"]
    switches = meta["engine_presets"]["ue_vat3_sbd"]["static_switches"]
    if (
        meta["protocol"] != "houdini_vat3_sbd"
        or meta["frame_count"] != spec["frames"]
        or mesh["file"] != f"{base_name}.fbx"
        or mesh["vertex_count"] != verts
        or mesh["vat_uv_channel"] != 1
        or mesh["vertex_order"] != "ascending"
        or mesh["row_layout"] != "frame_major"
        or switches["Use Compressed Normals"] is not compressed
        or switches["Compressed Normals Are in Position Alpha"] is not compressed
        or checks["precision"] != spec["fmt"]
        or checks["sampled_frames"] != frames
        or checks["sampled_vertices"] != verts
    ):
        raise RuntimeError(f"Invalid UE manifest: {meta}")
    _check_ue_accuracy(checks, compressed, "UE JSON")

    textures = meta["textures"]
    suffixes = {"position": "pos"} if compressed else {"position": "pos", "rotation": "rot"}
    alpha = "lambert_10bit_normal" if compressed else "opaque"
    if set(textures) != set(suffixes) or textures["position"]["alpha_semantic"] != alpha:
        raise RuntimeError(f"Invalid UE texture set: {textures}")
    if not compressed and textures["rotation"]["semantic"] != "quaternion_xyzw_tbn":
        raise RuntimeError(f"Invalid UE rotation metadata: {textures}")

    # UE 首行对应 Blender 图像顶行, 末折行的填充像素不参与精度检查
    indices = np.arange(verts)
    offsets = (np.asarray(frames)[:, None] - 1) * layout.num_wraps
    rows = layout.height - 1 - offsets - indices // layout.width
    cols = indices % layout.width
    samples = {}
    for key, suffix in suffixes.items():
        info = textures[key]
        filename = f"{base_name}_CustomSize_{suffix}.exr"
        if (
            info["file"] != filename
            or info["format"] != spec["fmt"]
            or info["width"] != layout.width
            or info["height"] != layout.height
            or info["num_rows"] != layout.num_wraps
        ):
            raise RuntimeError(f"Invalid {key} metadata: {info}")
        samples[key] = _assert_image_size(
            baked / filename, layout.width, layout.height, key, samples=(rows, cols)
        )
    return _verify_disk_samples(obj, frames, samples)


def _verify_outputs(out_dir, base_name, spec, layout, target_obj):
    """校验测速产出的贴图尺寸、模型与 JSON 有效性, 防止无效输出产生虚假提速

    out_dir 输出根目录 Path
    base_name 目标物体或集合基础名称
    spec 预设配置字典
    layout 面板和编码器共同确认的实际排布
    target_obj UE 贴图精度校验使用的源网格
    """
    baked = out_dir / f"{base_name}_vat"
    fbx_path = baked / f"{base_name}.fbx"
    if not fbx_path.is_file() or fbx_path.stat().st_size == 0:
        raise RuntimeError(f"Missing or empty FBX export: {fbx_path}")

    if spec.get("protocol") == "ue_vat3_sbd":
        return _verify_ue_outputs(baked, base_name, spec, layout, target_obj)

    expected_w, expected_h = layout.width, layout.height
    ext = ".exr" if "EXR" in spec["fmt"] else ".png"
    _assert_image_size(baked / f"{base_name}_vat{ext}", expected_w, expected_h, "position texture")
    if spec["mode"] == "DEFAULT" and spec["normal"] == "SEPARATE":
        _assert_image_size(
            baked / f"{base_name}_vnrm{ext}", expected_w, expected_h, "normal texture"
        )

    meta_path = baked / f"{base_name}-remap_info.json"
    if not meta_path.is_file():
        raise RuntimeError(f"Missing remap JSON: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if spec["mode"] == "DEFAULT":
        if "os-remap" not in meta or meta["os-remap"]["Frames"] != spec["frames"]:
            raise RuntimeError(f"Invalid os-remap metadata: {meta}")
    else:
        for attr in ("vat_mask", "vat_weight", "vat_phase"):
            if attr not in meta or meta[attr]["Frames"] != spec["frames"]:
                raise RuntimeError(f"Missing custom attribute {attr} in remap JSON")


def _measure_ui_redraw_ms(settings, expected_verts):
    """直接测量面板统计函数, 不包含 UI 绘制、场景构造或烘焙时间"""
    from source.ui import panels

    iters = 20
    t0 = perf_counter()
    for _ in range(iters):
        stats = panels._collect_encoding_stats(bpy.context, settings)
    elapsed = perf_counter() - t0
    if stats is None or stats[1] != expected_verts:
        raise RuntimeError(f"Invalid panel statistics: {stats}, expected {expected_verts} vertices")
    return elapsed / iters * 1000.0


def _measure_decoder_setup():
    """测量一次构建和预热后的缓存查找, 单独报告以免混入重复烘焙"""
    from source.blender import helpers

    start = perf_counter()
    group, created = helpers.ensure_preview_decoder()
    first_ms = (perf_counter() - start) * 1000
    samples = []
    for _ in range(5):
        start = perf_counter()
        for _ in range(100):
            reused, fresh = helpers.ensure_preview_decoder()
            if fresh or reused != group:
                raise RuntimeError("OpenVAT preview cache miss")
        samples.append((perf_counter() - start) * 1e6 / 100)
    print(
        f"[DECODER] created={created}, first_ms={first_ms:.3f}, "
        f"cached_us={statistics.median(samples):.2f}, nodes={len(group.nodes)}, "
        f"links={len(group.links)}",
        flush=True,
    )


def _measure_preview_scene_ms(base_name, frames):
    """测量带预览的整个场景切帧及读取求值结果的平均耗时, 不包含绘制"""
    scene = bpy.context.scene
    preview = scene.objects[f"{base_name}_vat"]
    if not preview.modifiers.get("OpenVATDecoder"):
        raise RuntimeError("Missing OpenVAT preview modifier")
    original = scene.frame_current, scene.frame_subframe
    try:
        scene.frame_set(1)
        start = perf_counter()
        for frame in range(2, frames + 1):
            scene.frame_set(frame)
            evaluated = preview.evaluated_get(bpy.context.evaluated_depsgraph_get())
            if len(evaluated.data.vertices) != len(preview.data.vertices):
                raise RuntimeError("Preview changed vertex count")
        return (perf_counter() - start) * 1000 / (frames - 1)
    finally:
        scene.frame_set(original[0], subframe=original[1])


def warmup():
    """执行一次极小规模预热烘焙, 降低 FBX 导出器冷启动误差"""
    scene = harness.reset_scene()
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("bench_warmup")
    try:
        harness.create_animated_grid("WarmupGrid", cuts=2, frames=2)
        s.vat_protocol = "openvat"
        s.vat_output_directory = str(out_dir)
        s.encode_target = "ACTIVE_OBJECT"
        s.encode_type = "DEFAULT"
        s.vat_normal_encoding = "PACKED"
        s.image_format = "EXR16"
        s.mesh_format = "FBX"
        s.export_mesh = True
        s.use_single_row = True
        t0 = perf_counter()
        res = bpy.ops.object.calculate_vat_resolution()
        if res != {"FINISHED"}:
            raise RuntimeError(f"Warmup bake failed: {res}")
        print(f"[WARMUP] done in {perf_counter() - t0:.3f} s", flush=True)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _setup_bench_target(base_name, spec, settings):
    """按预设创建目标网格或碎片集合并配置目标设置

    base_name 物体或集合基础名称
    spec 预设配置字典
    settings 场景的 VATSettings 配置对象
    返回 (target_obj, target_coll, verts)
    """
    if spec["target"] == "COLLECTION_COMBINE":
        target_coll, verts = _create_piece_collection(
            base_name, spec["pieces"], spec["cuts"], spec["frames"]
        )
        settings.encode_target = "COLLECTION_COMBINE"
        settings.vat_collection = target_coll
        return None, target_coll, verts

    if spec["mode"] == "CUSTOM":
        target_obj = _create_three_attr_grid(base_name, spec["cuts"], spec["frames"])
    else:
        target_obj = harness.create_animated_grid(
            base_name, cuts=spec["cuts"], frames=spec["frames"]
        )
    if spec.get("protocol") == "ue_vat3_sbd":
        # 波浪网格本身不带 UV, 两档均补同一份平面 UV0, 让四元数档覆盖真实切线采集
        mesh = target_obj.data
        coords = np.empty((len(mesh.vertices), 3), dtype=np.float32)
        loops = np.empty(len(mesh.loops), dtype=np.int32)
        mesh.vertices.foreach_get("co", coords.ravel())
        mesh.loops.foreach_get("vertex_index", loops)
        uv = mesh.uv_layers.new(name="UVMap")
        uv.uv.foreach_set("vector", (coords[loops, :2] * 0.5 + 0.5).ravel())
        mesh.update()
    settings.encode_target = "ACTIVE_OBJECT"
    return target_obj, None, len(target_obj.data.vertices)


def _time_bake(settings, layout, trace_memory):
    """只计入必要的算子调用, 扫描与烘焙分列, 内存采样独立于常规计时"""
    peak_mem = None
    scan_s = 0.0
    if trace_memory:
        tracemalloc.start()
    try:
        if settings.encode_type == "CUSTOM":
            t0 = perf_counter()
            scan_res = bpy.ops.object.scan_attributes()
            scan_s = perf_counter() - t0
            if scan_res != {"FINISHED"}:
                raise RuntimeError(f"scan_attributes failed: {scan_res}")

        with _instrument_timings(settings.vat_protocol, layout) as timings:
            t0 = perf_counter()
            res = bpy.ops.object.calculate_vat_resolution()
            total_s = (perf_counter() - t0) + scan_s
        if trace_memory:
            peak_mem = tracemalloc.get_traced_memory()[1]
    finally:
        if trace_memory:
            tracemalloc.stop()

    if res != {"FINISHED"}:
        raise RuntimeError(f"Benchmark bake failed: {res}")
    timings["scan_s"] = scan_s
    timings["other_s"] = total_s - math.fsum(timings.values())
    if min(timings.values()) < 0 or timings["encode_s"] == 0:
        raise RuntimeError(f"Missing or overlapping bake stages: {timings}")
    return total_s, timings, peak_mem


def measure_once(name, spec, *, trace_memory=False):
    """运行单次指定预设的完整烘焙并收集真实耗时与输出校验

    name 预设名称
    spec 预设配置字典
    trace_memory 为 True 时启用 tracemalloc 采样内存峰值 (仅用于单独测内存, 默认关闭以免拖慢 Python 分配计时)
    返回 单次测量指标字典
    """
    from source.ui import validation

    scene = harness.reset_scene()
    s = scene.vat_settings
    out_dir = harness.make_temp_dir(f"bench_{name}")
    try:
        base_name = f"Bench_{name}"
        target_obj, _, verts = _setup_bench_target(base_name, spec, s)

        s.vat_protocol = spec.get("protocol", "openvat")
        s.vat_output_directory = str(out_dir)
        s.encode_type = spec["mode"]
        s.proxy_method = "START_FRAME"
        s.image_format = spec["fmt"]
        s.mesh_format = "FBX"
        s.export_mesh = True
        if validation.is_ue_vat3(s):
            # 保留 UE 默认物体空间、定宽排布和内嵌 Bounds, 只切换法线编码方式
            s.ue_normal_mode = spec["normal"]
        else:
            s.vat_transform = "RELATIVE"
            s.vat_normal_encoding = spec["normal"]
            s.use_single_row = spec["single_row"]

        uv_layout = validation.plan_settings_layout(s, verts, spec["frames"])
        if uv_layout is None:
            raise RuntimeError(f"Resolution out of bounds for {name}")
        ui_est_ms = _measure_ui_redraw_ms(s, verts)
        total_s, timings, peak_mem = _time_bake(s, uv_layout, trace_memory)
        precision = _verify_outputs(out_dir, base_name, spec, uv_layout, target_obj)

        result = {
            "case": name,
            "protocol": s.vat_protocol,
            "mode": spec["mode"],
            "target": spec["target"],
            "verts": verts,
            "frames": spec["frames"],
            "tex": f"{uv_layout.width}x{uv_layout.height}",
            "num_wraps": uv_layout.num_wraps,
            "row_layout": uv_layout.row_layout,
            "normal": spec["normal"],
            "total_s": total_s,
            "ms_per_frame": total_s / spec["frames"] * 1000.0,
            **timings,
            "ui_est_ms": ui_est_ms,
        }
        if precision is not None:
            result["disk_validation"] = precision
        if s.vat_protocol == "openvat" and spec["mode"] == "DEFAULT":
            result["preview_scene_ms"] = _measure_preview_scene_ms(base_name, spec["frames"])
        if peak_mem is not None:
            result["py_peak_mb"] = peak_mem / (1024 * 1024)
        return result
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def aggregate_runs(runs, py_peak_mb=None):
    """按总耗时中位数选择代表轮次, 保证阶段求和仍能还原总耗时

    runs 单次测量字典列表
    py_peak_mb 可选的独立内存采样峰值 (MB)
    返回 格式化后的汇总字典
    """
    ordered = sorted(runs, key=lambda r: r["total_s"])
    # 偶数轮取中间两轮同一阶段的均值, 避免分别取中位数拼出不存在的耗时分布
    middle = ordered[(len(runs) - 1) // 2 : len(runs) // 2 + 1]
    base = dict(middle[0])
    for key in base:
        if key.endswith("_s"):
            base[key] = round(statistics.mean(r[key] for r in middle), 6)
    base["ms_per_frame"] = round(statistics.median(r["ms_per_frame"] for r in runs), 1)
    base["ui_est_ms"] = round(statistics.median(r["ui_est_ms"] for r in runs), 5)
    if "preview_scene_ms" in base:
        base["preview_scene_ms"] = round(statistics.median(r["preview_scene_ms"] for r in runs), 5)
    if py_peak_mb is not None:
        base["py_peak_mb"] = round(py_peak_mb, 2)
    base["repeats"] = len(runs)
    if len(runs) > 1:
        base["total_min_s"] = round(ordered[0]["total_s"], 6)
        base["total_max_s"] = round(ordered[-1]["total_s"], 6)
    return base


def parse_args(argv):
    """解析 "--" 之后的命令行选项与预设名称列表

    argv 参数列表
    返回 (repeats, trace_memory, json_path, selected_cases)
    """
    repeats = 1
    trace_memory = False
    json_path = None
    selected = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--repeats" and idx + 1 < len(argv):
            repeats = max(1, int(argv[idx + 1]))
            idx += 2
        elif arg == "--trace-memory":
            trace_memory = True
            idx += 1
        elif arg == "--json" and idx + 1 < len(argv):
            json_path = Path(argv[idx + 1])
            idx += 2
        else:
            selected.append(arg)
            idx += 1
    if not selected:
        selected = list(BENCH_CASES.keys())
    unknown = [name for name in selected if name not in BENCH_CASES]
    if unknown:
        raise SystemExit(f"Unknown benchmark case(s): {', '.join(unknown)}")
    return repeats, trace_memory, json_path, selected


def main():
    """注册源码、执行冷启动预热并按给定预设和重复次数输出真实性能基线"""
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    repeats, trace_memory, json_path, selected = parse_args(argv)

    harness.ensure_registered()
    print(f"Blender {bpy.app.version_string} Python {sys.version.split()[0]}", flush=True)
    if any(
        BENCH_CASES[n].get("protocol", "openvat") == "openvat"
        and BENCH_CASES[n]["mode"] == "DEFAULT"
        for n in selected
    ):
        _measure_decoder_setup()
    warmup()

    summary = []
    for name in selected:
        runs = [measure_once(name, BENCH_CASES[name], trace_memory=False) for _ in range(repeats)]
        py_peak_mb = None
        if trace_memory:
            # 内存采样在独立趟中执行, 绝不污染上面的计时数据
            mem_run = measure_once(name, BENCH_CASES[name], trace_memory=True)
            py_peak_mb = mem_run["py_peak_mb"]
        agg = aggregate_runs(runs, py_peak_mb=py_peak_mb)
        summary.append(agg)
        print("[BENCH]", agg, flush=True)

    if json_path is not None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[JSON] saved to {json_path}", flush=True)

    print("BENCH_DONE", flush=True)


main()
