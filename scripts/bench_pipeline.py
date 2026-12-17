"""VAT 烘焙性能基准测试 - 在后台 Blender 中经预热后按多档规模与模式测量真实分阶段耗时与内存峰值

用途:
    在优化前后运行同一套基准场景, 量化各热点阶段耗时与 Python 堆内存峰值变化 (不修改任何生产业务逻辑)
严谨性保障:
    1. 测量前强制执行一次微型预热烘焙, 消除 EEVEE 着色器编译、节点库加载与 FBX 导出器冷启动噪声
    2. 全阶段耗时闭环核算 (含 other_s 兜底差值), 配合 tracemalloc 测量烘焙期 Python 内存峰值
    3. 每次测速后校验产物存在性、贴图精确尺寸与 remap_info.json 有效性, 防止错误跳过逻辑造成虚假提速
    4. 支持 --repeats N 多次重复取中位数, 支持 --json <路径> 导出结构化基线便于前后对比

预设矩阵:
    small      (289 顶点 x 30 帧, PACKED, 单行, EXR16, 轻量基线)
    medium     (1,089 顶点 x 60 帧, SEPARATE, 单行, EXR16, 典型中等资产)
    large      (4,225 顶点 x 60 帧, PACKED, 单行, EXR16, 中高模单行)
    xlarge     (16,641 顶点 x 60 帧, SEPARATE, 多行 POT, EXR16, 百万顶点帧高压档)
    custom     (4,225 顶点 x 30 帧, CUSTOM 三通道浮点属性, 单行, EXR16, 覆盖多属性扫描瓶颈)
    collection (50 碎片集合共 1,250 顶点 x 30 帧, COLLECTION_COMBINE, PACKED, 覆盖多物体合并与 UI 重绘)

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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "blender"))
import harness  # noqa: E402

# 基准测试预设矩阵: 覆盖小/中/大/超大四档规模以及自定义三属性与多碎片集合合并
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
def _instrument_timings():
    """以无侵入包装方式统计单次烘焙各核心函数的累计耗时, 退出时自动还原原函数

    返回 dict, 键为各阶段名称, 值为累计秒数
    """
    from source import pipeline
    from source.blender import capture, image_io, mesh_io
    from source.core.profiles import openvat

    timings = {
        "geo_bake_s": 0.0,
        "capture_s": 0.0,
        "encode_s": 0.0,
        "image_io_s": 0.0,
        "uv_map_s": 0.0,
        "export_mesh_s": 0.0,
        "cleanup_s": 0.0,
    }
    patches = (
        (capture, "create_geo_nodes_bake", "geo_bake_s"),
        (capture, "capture_animation", "capture_s"),
        (openvat, "encode", "encode_s"),
        (image_io, "save_textures", "image_io_s"),
        (mesh_io, "write_vat_uv", "uv_map_s"),
        (mesh_io, "export_vat_model", "export_mesh_s"),
        (pipeline, "cleanup_temp_data", "cleanup_s"),
    )
    originals = []
    for module, attr, key in patches:
        original = getattr(module, attr)
        originals.append((module, attr, original))

        def _make_wrapper(fn, bucket):
            def _wrapped(*args, **kwargs):
                t0 = perf_counter()
                try:
                    return fn(*args, **kwargs)
                finally:
                    timings[bucket] += perf_counter() - t0

            return _wrapped

        setattr(module, attr, _make_wrapper(original, key))

    try:
        yield timings
    finally:
        for module, attr, original in originals:
            setattr(module, attr, original)


def _assert_image_size(path, expected_w, expected_h, label):
    """校验磁盘贴图存在、非空且分辨率严格等于预期宽高

    path 贴图 Path
    expected_w 预期像素宽度
    expected_h 预期像素高度
    label 报错描述前缀
    """
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Missing or empty {label}: {path}")
    img = bpy.data.images.load(str(path), check_existing=False)
    try:
        if (img.size[0], img.size[1]) != (expected_w, expected_h):
            raise RuntimeError(
                f"{label} size mismatch: {img.size[0]}x{img.size[1]} != {expected_w}x{expected_h}"
            )
    finally:
        bpy.data.images.remove(img)


def _verify_outputs(out_dir, base_name, spec, expected_w, expected_h):
    """校验测速产出的贴图尺寸、模型与 JSON 有效性, 防止无效输出产生虚假提速

    out_dir 输出根目录 Path
    base_name 目标物体或集合基础名称
    spec 预设配置字典
    expected_w 预期贴图宽度
    expected_h 预期贴图高度
    """
    baked = out_dir / f"{base_name}_vat"
    ext = ".exr" if "EXR" in spec["fmt"] else ".png"
    _assert_image_size(baked / f"{base_name}_vat{ext}", expected_w, expected_h, "position texture")

    fbx_path = baked / f"{base_name}.fbx"
    if not fbx_path.is_file() or fbx_path.stat().st_size == 0:
        raise RuntimeError(f"Missing or empty FBX export: {fbx_path}")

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
            if attr not in meta:
                raise RuntimeError(f"Missing custom attribute {attr} in remap JSON")


def _measure_ui_redraw_ms(spec, target_obj, target_coll):
    """测量面板展开预估详情时的单次重绘统计耗时 (与 panels._collect_encoding_stats 口径一致)

    spec 预设配置字典
    target_obj 单物体模式的目标物体, 集合模式为 None
    target_coll 集合模式的目标集合, 单物体模式为 None
    返回 平均单次调用耗时 (毫秒)
    """
    from source.blender import helpers

    iters = 5
    t0 = perf_counter()
    for _ in range(iters):
        if spec["target"] == "ACTIVE_OBJECT":
            helpers.get_virtual_ripped_vertex_count(target_obj)
        else:
            for child in target_coll.all_objects:
                if child.type == "MESH":
                    helpers.get_virtual_ripped_vertex_count(child)
    return (perf_counter() - t0) / iters * 1000.0


def warmup():
    """执行一次极小规模预热烘焙, 消除 EEVEE 着色器编译、节点库加载与 FBX 导出器冷启动误差"""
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
    settings.encode_target = "ACTIVE_OBJECT"
    return target_obj, None, len(target_obj.data.vertices)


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
        target_obj, target_coll, verts = _setup_bench_target(base_name, spec, s)

        s.vat_protocol = "openvat"
        s.vat_output_directory = str(out_dir)
        s.encode_type = spec["mode"]
        s.proxy_method = "START_FRAME"
        s.vat_transform = "RELATIVE"
        s.vat_normal_encoding = spec["normal"]
        s.image_format = spec["fmt"]
        s.mesh_format = "FBX"
        s.export_mesh = True
        s.use_single_row = spec["single_row"]

        if spec["mode"] == "CUSTOM":
            scan_res = bpy.ops.object.scan_attributes()
            if scan_res != {"FINISHED"}:
                raise RuntimeError(f"scan_attributes failed for {name}: {scan_res}")

        uv_layout = validation.plan_settings_layout(s, verts, spec["frames"])
        if uv_layout is None:
            raise RuntimeError(f"Resolution out of bounds for {name}")
        expected_w, expected_h = uv_layout.width, uv_layout.height

        ui_est_ms = _measure_ui_redraw_ms(spec, target_obj, target_coll)

        # 计时阶段默认不开启 tracemalloc, 避免其对海量 Python 对象分配引入 5~10 倍观测失真
        peak_mem = None
        if trace_memory:
            tracemalloc.start()
        try:
            with _instrument_timings() as timings:
                t0 = perf_counter()
                res = bpy.ops.object.calculate_vat_resolution()
                total_s = perf_counter() - t0
            if trace_memory:
                _cur_mem, peak_mem = tracemalloc.get_traced_memory()
        finally:
            if trace_memory:
                tracemalloc.stop()

        if res != {"FINISHED"}:
            raise RuntimeError(f"Benchmark case {name} failed with {res}")

        _verify_outputs(out_dir, base_name, spec, expected_w, expected_h)

        tracked_sum = sum(timings.values())
        other_s = max(0.0, total_s - tracked_sum)

        result = {
            "case": name,
            "mode": spec["mode"],
            "target": spec["target"],
            "verts": verts,
            "frames": spec["frames"],
            "tex": f"{expected_w}x{expected_h}",
            "normal": spec["normal"],
            "total_s": total_s,
            "ms_per_frame": total_s / spec["frames"] * 1000.0,
            "geo_bake_s": timings["geo_bake_s"],
            "capture_s": timings["capture_s"],
            "encode_s": timings["encode_s"],
            "image_io_s": timings["image_io_s"],
            "uv_map_s": timings["uv_map_s"],
            "export_mesh_s": timings["export_mesh_s"],
            "cleanup_s": timings["cleanup_s"],
            "other_s": other_s,
            "ui_est_ms": ui_est_ms,
        }
        if peak_mem is not None:
            result["py_peak_mb"] = peak_mem / (1024 * 1024)
        return result
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def aggregate_runs(runs, py_peak_mb=None):
    """汇总同一预设的多次测量结果, 取各数值指标中位数并记录 total_s 极差

    runs 单次测量字典列表
    py_peak_mb 可选的独立内存采样峰值 (MB)
    返回 格式化后的汇总字典
    """
    base = dict(runs[0])
    float_keys = (
        "total_s",
        "geo_bake_s",
        "capture_s",
        "encode_s",
        "image_io_s",
        "uv_map_s",
        "export_mesh_s",
        "cleanup_s",
        "other_s",
    )
    for key in float_keys:
        base[key] = round(statistics.median(r[key] for r in runs), 3)
    base["ms_per_frame"] = round(statistics.median(r["ms_per_frame"] for r in runs), 1)
    base["ui_est_ms"] = round(statistics.median(r["ui_est_ms"] for r in runs), 2)
    if py_peak_mb is not None:
        base["py_peak_mb"] = round(py_peak_mb, 2)
    base["repeats"] = len(runs)
    if len(runs) > 1:
        base["total_min_s"] = round(min(r["total_s"] for r in runs), 3)
        base["total_max_s"] = round(max(r["total_s"] for r in runs), 3)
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
