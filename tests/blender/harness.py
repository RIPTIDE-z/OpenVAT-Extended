"""Blender 后台集成测试公共框架 - 判据记录、场景复位、动画测试资产构造与用例调度

用法: 测试脚本先把本目录加入 sys.path 再导入本模块
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import harness
导入时会自动将仓库根目录加入 sys.path, 并提供直接注册 source 源码的辅助函数
"""

import math
import sys
import tempfile
import traceback
from pathlib import Path

import bmesh
import bpy

# 仓库根目录与本地临时根目录 (遵循 AGENTS.md, 所有临时文件统一写入 Temp/)
REPO_ROOT = Path(__file__).resolve().parents[2]
TEMP_ROOT = REPO_ROOT / "Temp"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def make_temp_dir(prefix):
    """在 Temp/ 下创建唯一临时目录, 避免 Windows 下删后立刻重建同名目录触发拒绝访问

    prefix 目录名前缀
    返回 新建临时目录的 Path 对象
    """
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{prefix}_", dir=TEMP_ROOT))


# 当前测试进程中失败的判据名称列表
FAILURES = []


def check(label, condition, detail=""):
    """记录单项测试判据并实时打印 [PASS] 或 [FAIL]

    label 判据说明
    condition 判据布尔结果
    detail 可选的失败或补充详情
    返回 condition 本身
    """
    print(
        f"[{'PASS' if condition else 'FAIL'}] {label}{f' | {detail}' if detail else ''}",
        flush=True,
    )
    if not condition:
        FAILURES.append(label)
    return condition


def ensure_registered():
    """在 --factory-startup 后台环境中直接从仓库 source 注册扩展, 确保测的是最新源码

    返回 已注册的 source 包对象
    """
    import source

    if not hasattr(bpy.types.Scene, "vat_settings"):
        source.register()
    return source


def reset_scene(*, protocol=None):
    """清空场景物体、网格、集合、图像与多余场景, 恢复干净的单场景初始态

    protocol 可选协议覆写 (如 OpenVAT 回归测试显式指定 "openvat", 缺省保持插件开箱默认协议)
    """
    # 先确保只保留一个主场景
    scenes = list(bpy.data.scenes)
    main_scene = scenes[0]
    if bpy.context.window is not None and bpy.context.window.scene != main_scene:
        bpy.context.window.scene = main_scene
    for extra_scene in scenes[1:]:
        bpy.data.scenes.remove(extra_scene)

    for kind in ("objects", "meshes", "materials", "collections", "images", "actions"):
        data = getattr(bpy.data, kind)
        for item in list(data):
            data.remove(item)

    # 恢复活动集合到场景根集合并重置时间轴范围
    layer = bpy.context.view_layer
    layer.active_layer_collection = layer.layer_collection
    main_scene.frame_start = 1
    main_scene.frame_end = 10
    main_scene.frame_set(1)
    if hasattr(main_scene, "vat_anim_data"):
        main_scene.vat_anim_data.clear()
    # 将全部 vat_settings 属性复位为默认值, 避免前一个测试用例的配置串扰下一个用例
    if hasattr(main_scene, "vat_settings"):
        settings = main_scene.vat_settings
        for prop in settings.bl_rna.properties:
            if prop.identifier != "rna_type":
                settings.property_unset(prop.identifier)
        if protocol is not None:
            settings.vat_protocol = protocol
    return main_scene


def select_only(objects, active=None):
    """清空当前选区后仅选中给定物体列表, 并指定活动物体

    objects 要选中的物体序列
    active 活动物体, 缺省为 objects[0]
    """
    for obj in bpy.data.objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = active or (objects[0] if objects else None)


def create_animated_grid(name="AnimGrid", cuts=4, frames=10, with_float_attrs=False):
    """创建带形态键波浪形变与整体位移关键帧的确定性测试网格

    name 物体名称
    cuts 网格细分段数, 顶点数为 (cuts + 1)^2
    frames 动画总帧数 (1..frames)
    with_float_attrs 为 True 时写入两个标量浮点顶点属性用于测试自定义属性编码
    返回 新创建的网格物体
    """
    mesh = bpy.data.meshes.new(f"{name}_mesh")
    bm = bmesh.new()
    bmesh.ops.create_grid(bm, x_segments=cuts, y_segments=cuts, size=1.0)
    bm.to_mesh(mesh)
    bm.free()

    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)

    # 创建 Basis 与 Wave 形态键, 模拟真实的逐顶点局部非刚性形变
    obj.shape_key_add(name="Basis", from_mix=False)
    wave = obj.shape_key_add(name="Wave", from_mix=False)
    for v_idx, v in enumerate(mesh.vertices):
        wave.data[v_idx].co.z += 0.5 * math.sin(v.co.x * 3.0 + v.co.y * 2.0)

    wave.value = 0.0
    wave.keyframe_insert(data_path="value", frame=1)
    wave.value = 1.0
    wave.keyframe_insert(data_path="value", frame=max(2, frames // 2))
    wave.value = 0.25
    wave.keyframe_insert(data_path="value", frame=frames)

    # 同时添加物体级位移关键帧, 便于测试 OBJECT / WORLD 两种空间模式
    obj.location = (0.0, 0.0, 0.0)
    obj.keyframe_insert(data_path="location", frame=1)
    obj.location = (0.5, -0.3, 1.0)
    obj.keyframe_insert(data_path="location", frame=frames)

    if with_float_attrs:
        count = len(mesh.vertices)
        attr_a = mesh.attributes.new(name="vat_mask", type="FLOAT", domain="POINT")
        attr_b = mesh.attributes.new(name="vat_weight", type="FLOAT", domain="POINT")
        attr_a.data.foreach_set("value", [i / max(1, count - 1) for i in range(count)])
        attr_b.data.foreach_set("value", [1.0 - i / max(1, count - 1) for i in range(count)])

    bpy.context.scene.frame_start = 1
    bpy.context.scene.frame_end = frames
    select_only([obj], active=obj)
    return obj


def run_cases(cases):
    """依次执行全部测试场景, 汇总输出 ALL PASS 或以退出码 1 结束

    cases 测试函数序列, 每个函数需包含简洁中文文档字符串说明测试目的
    """
    print(f"Blender {bpy.app.version_string} Python {sys.version.split()[0]}", flush=True)
    ensure_registered()
    for case in cases:
        print(f"== {case.__doc__}", flush=True)
        try:
            case()
        except Exception:
            traceback.print_exc()
            check(f"{case.__name__} 执行完成", False)
    print(
        "ALL PASS" if not FAILURES else f"失败 {len(FAILURES)} 项: {FAILURES}",
        flush=True,
    )
    if FAILURES:
        sys.exit(1)
