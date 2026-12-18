"""UI 交互、按钮置灰状态机、汉化取词与失败回滚的 Blender 后台验证

测试目的:
    1. zh_HANS 翻译在真实 Blender 环境生效
    2. 各非法状态下算子 poll() 正确置灰 (空目录、未保存 // 路径、非物体模式、非法代理、自定义属性空选等)
    3. 自定义代理顶点数不匹配时 execute() 报错并彻底清理临时对象与临时场景
    4. NLA 排版按闭区间生成唯一片段, 非法输入与中途失败均保留原动画
    5. 注册冲突、部分注册失败及重复注销不会误删外部 RNA

运行方式 (仓库根目录):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_ui_poll.py
"""

import math
import runpy
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness


def _expect_error(label, operation, error_type, expected):
    """同时检查异常类型及具体原因, 防止无关异常误判为通过"""
    try:
        operation()
    except error_type as exc:
        harness.check(label, expected in str(exc), str(exc).strip())
    else:
        harness.check(label, False, "未抛出预期异常")


def case_translations_active():
    """中文翻译在 zh_HANS 界面与报告上下文中正常生效"""
    from source.ui import translate

    view = bpy.context.preferences.view
    view.language = "zh_HANS"
    view.use_translate_interface = True
    view.use_translate_reports = True

    harness.check("编码面板标题译文", translate.tr("OpenVAT Encoding") == "烘焙参数")
    harness.check("主按钮译文", translate.tr("Encode Vertex Animation Texture") == "开始烘焙 VAT")
    harness.check(
        "带占位符报告译文",
        "2 个浮点顶点属性"
        in translate.tr_report("Found {count} float point attribute(s)", count=2),
    )


def case_poll_state_machine():
    """全部不可运行状态均正确置灰算子按钮, 满足条件后恢复可用"""
    scene = harness.reset_scene()
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_ui_poll")
    try:
        # 空场景下烘焙、打开目录、扫描与移除动画按钮均应置灰
        s.vat_output_directory = ""
        harness.check("空场景禁用烘焙", not bpy.ops.object.calculate_vat_resolution.poll())
        harness.check("空目录禁用打开目录", not bpy.ops.object.open_output_directory.poll())
        harness.check("空场景禁用扫描属性", not bpy.ops.object.scan_attributes.poll())
        harness.check("空列表禁用移除动画", not bpy.ops.vat.remove_anim_entry.poll())

        # 动画列表增删状态联动
        bpy.ops.vat.add_anim_entry()
        harness.check("添加条目后启用移除", bpy.ops.vat.remove_anim_entry.poll())
        bpy.ops.vat.remove_anim_entry()
        harness.check("移除清空后再次禁用", not bpy.ops.vat.remove_anim_entry.poll())

        # 建立合法动画网格, 检查未保存工程下 "//" 相对路径被拦截
        obj = harness.create_animated_grid("PollGrid", cuts=2, frames=5)
        s.vat_output_directory = "//"
        harness.check(
            "未保存工程禁用 // 输出路径", not bpy.ops.object.calculate_vat_resolution.poll()
        )
        harness.check("未保存工程禁用 // 打开目录", not bpy.ops.object.open_output_directory.poll())

        # 配置有效目录后主按钮与工具按钮均启用
        s.vat_output_directory = str(out_dir)
        harness.check("有效状态下启用烘焙", bpy.ops.object.calculate_vat_resolution.poll())
        harness.check("有效状态下启用打开目录", bpy.ops.object.open_output_directory.poll())
        harness.check("有效状态下启用扫描属性", bpy.ops.object.scan_attributes.poll())

        # UE VAT 3.0 至少需要 2 帧 (frame_end == frame_start 时置灰)
        scene.frame_end = scene.frame_start
        harness.check("UE VAT 3.0 单帧禁用烘焙", not bpy.ops.object.calculate_vat_resolution.poll())
        scene.frame_end = 5
        harness.check("恢复多帧重新启用烘焙", bpy.ops.object.calculate_vat_resolution.poll())

        # 编辑模式应置灰, 切回物体模式恢复
        bpy.ops.object.mode_set(mode="EDIT")
        harness.check("编辑模式禁用烘焙", not bpy.ops.object.calculate_vat_resolution.poll())
        bpy.ops.object.mode_set(mode="OBJECT")
        harness.check("切回物体模式恢复启用", bpy.ops.object.calculate_vat_resolution.poll())

        # OpenVAT CUSTOM 模式不支持 COLLECTION_COMBINE 且属性全 NONE 时禁用
        s.vat_protocol = "openvat"
        s.encode_type = "CUSTOM"
        s.encode_target = "COLLECTION_COMBINE"
        harness.check("自定义模式+集合合并禁用", not bpy.ops.object.calculate_vat_resolution.poll())
        s.encode_target = "ACTIVE_OBJECT"
        harness.check("自定义属性全 NONE 禁用", not bpy.ops.object.calculate_vat_resolution.poll())

        # 切回标准模式并检查 SELECTED_OBJECT 选中数量校验
        s.encode_type = "DEFAULT"
        s.proxy_method = "SELECTED_OBJECT"
        harness.check(
            "仅选 1 物体时自定义代理禁用", not bpy.ops.object.calculate_vat_resolution.poll()
        )

        # 预览集合内的物体不能作为烘焙目标
        s.proxy_method = "START_FRAME"
        prev_coll = bpy.data.collections.new("OpenVATPreview")
        scene.collection.children.link(prev_coll)
        prev_coll.objects.link(obj)
        harness.check("预览集合内目标禁用", not bpy.ops.object.calculate_vat_resolution.poll())
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def case_mismatched_proxy_cleanup():
    """自定义代理顶点数不匹配时算子报错退出, 且原场景恢复、无临时数据残留"""
    from source.ui.translate import tr_report

    scene = harness.reset_scene()
    s = scene.vat_settings
    out_dir = harness.make_temp_dir("verify_ui_poll_proxy")
    try:
        target = harness.create_animated_grid("TargetGrid", cuts=3, frames=4)
        proxy = harness.create_animated_grid("BadProxy", cuts=1, frames=4)
        harness.select_only([target, proxy], active=target)
        s.vat_output_directory = str(out_dir)
        s.encode_type = "DEFAULT"
        s.proxy_method = "SELECTED_OBJECT"

        harness.check(
            "双网格选中时 poll 允许进入运行期求值校验",
            bpy.ops.object.calculate_vat_resolution.poll(),
        )

        _expect_error(
            "顶点数不匹配时报告双方实际顶点数和出错帧",
            bpy.ops.object.calculate_vat_resolution,
            RuntimeError,
            tr_report(
                "Custom proxy vertex count ({proxy_verts}) must match target ({target_verts}) on frame {frame}",
                proxy_verts=len(proxy.data.vertices),
                target_verts=len(target.data.vertices),
                frame=scene.frame_start,
            ),
        )
        harness.check("异常后恢复原场景", bpy.context.scene == scene)
        harness.check("异常后无 _ovbake 残留", bpy.data.objects.get("TargetGrid_ovbake") is None)
        harness.check("异常后无临时场景残留", len(bpy.data.scenes) == 1)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _nla_scene():
    """在同一轨道复用同一个 Action, 同时保留两条带非默认字段的旧记录"""
    scene = harness.reset_scene()
    obj = harness.create_animated_grid("NlaGrid", cuts=1, frames=4)
    anim = obj.animation_data
    action = anim.action
    action.name = "Move"
    anim.action = None
    track = anim.nla_tracks.new()
    track.strips.new("First", 10, action)
    track.strips.new("Second", 18, action)
    scene.frame_start, scene.frame_end = 3, 44
    scene.render.fps, scene.render.fps_base = 24, 1.001
    for index in range(2):
        entry = scene.vat_anim_data.add()
        entry.name = f"Old{index}"
        entry.start_frame, entry.end_frame = 4 + index, 11 + index
        entry.framerate, entry.looping = 17.5 + index, bool(index)
    scene.vat_anim_index = 1
    return scene, anim, track


def _nla_snapshot(scene, anim):
    """按值比较原动画及 VAT 数据, 不持有会因清空列表而失效的 RNA 引用"""
    return (
        [
            (s.name, s.frame_start, s.frame_end, s.scale, s.repeat)
            for t in anim.nla_tracks
            for s in t.strips
        ],
        [(e.name, e.start_frame, e.end_frame, e.framerate, e.looping) for e in scene.vat_anim_data],
        scene.vat_anim_index,
        scene.frame_start,
        scene.frame_end,
    )


def case_nla_layout():
    """直接运行 NLA 脚本时同名片段不覆盖、零间隔不共帧、非整数 FPS 不截断"""
    from scripts import PopulateVATAnimDataFromNLA as nla
    from source.ui import operators

    scene, _anim, track = _nla_scene()
    runpy.run_path(nla.__file__, run_name="__main__")
    clips = scene.vat_anim_data
    harness.check("同一 Action 导出为唯一名称", [e.name for e in clips] == ["Move", "Move.001"])
    harness.check(
        "零间隔实际帧位与 VAT 闭区间一致",
        [(s.frame_start, s.frame_end) for s in track.strips]
        == [(e.start_frame, e.end_frame) for e in clips]
        == [(1, 4), (5, 8)]
        and (scene.frame_start, scene.frame_end, scene.vat_anim_index) == (1, 8, 0),
    )
    fps = scene.render.fps / scene.render.fps_base
    config = operators._build_bake_config(scene, harness.TEMP_ROOT, "TestNLA")
    harness.check(
        "场景与动画条目保留实际 FPS",
        config.fps == fps
        and all(math.isclose(e.framerate, fps, rel_tol=1e-6) for e in config.animations),
    )

    # 新片段向右移动时会穿过原有相邻位置, 验证移动顺序及保留条目重名处理
    with patch.multiple(nla, CLEAR_EXISTING_VAT_DATA=False, START_FRAME=13, GAP_FRAMES=2):
        nla.main()
    harness.check(
        "追加保留原条目、名称和正间隔",
        [(e.name, e.start_frame, e.end_frame) for e in clips]
        == [("Move", 1, 4), ("Move.001", 5, 8), ("Move.002", 13, 16), ("Move.003", 19, 22)]
        and [(s.frame_start, s.frame_end) for s in track.strips] == [(13, 16), (19, 22)]
        and (scene.frame_start, scene.frame_end) == (1, 22),
    )


def case_nla_preflight():
    """锁定、独奏、区间冲突和不支持的 Strip 必须在写入前拒绝"""
    from scripts import PopulateVATAnimDataFromNLA as nla

    scene, anim, track = _nla_scene()

    def reject(reason, error_type=RuntimeError):
        before = _nla_snapshot(scene, anim)
        with patch.object(nla, "_move_strips", side_effect=AssertionError("未完成预检就开始移动")):
            _expect_error(f"拒绝 {reason}", nla.main, error_type, reason)
        harness.check(f"{reason} 时原数据不变", _nla_snapshot(scene, anim) == before)

    track.lock = True
    reject("已锁定")
    track.lock = False
    track.is_solo = True
    reject("独奏")
    track.is_solo = False
    track.strips[1].use_animated_influence = True
    reject("带控制曲线")
    track.strips[1].use_animated_influence = False
    track.strips[1].frame_end = 21.5
    reject("时长必须为正整数帧", ValueError)
    track.strips[1].frame_end = 21
    with patch.object(nla, "START_FRAME", scene.bl_rna.properties["frame_end"].hard_max):
        reject("超出 Blender 场景范围", ValueError)
    with patch.object(nla, "GAP_FRAMES", -1):
        reject("间隔不能为负", ValueError)

    action = track.strips[0].action
    obstacle = track.strips.new("Muted", 1, action)
    obstacle.mute = True
    reject("与静音片段重叠")
    track.strips.remove(obstacle)
    other = anim.nla_tracks.new()
    other.strips.new("Overlap", 11, action)
    reject("与 Overlap 重叠")
    anim.nla_tracks.remove(other)

    # 通过真实 NLA 编辑器上下文构造非 CLIP 片段, 不依赖启动时的编辑器类型
    area = bpy.context.screen.areas[0]
    previous = area.type
    try:
        area.type = "NLA_EDITOR"
        region = next(r for r in area.regions if r.type == "WINDOW")
        track.select = True
        for strip in track.strips:
            strip.select = True
        with bpy.context.temp_override(area=area, region=region):
            bpy.ops.nla.transition_add()
        reject("片段类型 TRANSITION")
        track.strips[1].mute = True
        reject("片段类型 TRANSITION")
    finally:
        area.type = previous


def case_nla_rollback():
    """模拟第二次写入失败, 回滚已移动的片段、旧条目、选中索引及帧区间"""
    from scripts import PopulateVATAnimDataFromNLA as nla

    scene, anim, _track = _nla_scene()
    before = _nla_snapshot(scene, anim)
    add = nla.add_vat_entry

    def fail_after_add(*args):
        entry = add(*args)
        if entry.name == "Move.001":
            raise RuntimeError("模拟条目写入失败")
        return entry

    with patch.object(nla, "add_vat_entry", fail_after_add):
        _expect_error("捕获指定写入故障", nla.main, RuntimeError, "模拟条目写入失败")
        harness.check(
            "替换失败后完整恢复 NLA 和 VAT 场景数据", _nla_snapshot(scene, anim) == before
        )
        with patch.object(nla, "CLEAR_EXISTING_VAT_DATA", False):
            _expect_error("捕获追加故障", nla.main, RuntimeError, "模拟条目写入失败")
        harness.check(
            "追加失败后完整恢复 NLA 和 VAT 场景数据", _nla_snapshot(scene, anim) == before
        )


def case_registration_ownership():
    """拒绝重复注册和外部同名 RNA, 注销与安装校验均能识别被替换的属性和算子"""
    import source
    from scripts.install_verify import registration_errors
    from source.ui import operators

    class VAT_OT_ForeignEntry(bpy.types.Operator):
        bl_idname = "vat.add_anim_entry"
        bl_label = "Foreign Entry"

        def execute(self, _context):
            return {"FINISHED"}

    scene = bpy.types.Scene
    foreign = bpy.props.IntProperty(default=7)
    try:
        _expect_error("拒绝重复注册", source.register, RuntimeError, "请勿重复注册")
        harness.check("原注册完整且校验通过", not registration_errors("source"))
        del scene.vat_anim_index
        scene.vat_anim_index = foreign
        bpy.utils.unregister_class(operators.VAT_OT_AddAnimEntry)
        bpy.utils.register_class(VAT_OT_ForeignEntry)
        harness.check(
            "安装验证识别同类型外部属性和同名外部算子",
            set(registration_errors("source")) == {"Scene.vat_anim_index", "vat.add_anim_entry"},
        )
        source.unregister()
        source.unregister()
        _expect_error(
            "拒绝外部属性冲突", source.register, RuntimeError, "Scene.vat_anim_index 已存在"
        )
        harness.check("重复注销保留外部属性", scene.vat_anim_index is foreign)
        del scene.vat_anim_index
        _expect_error(
            "拒绝同标识算子冲突", source.register, RuntimeError, "vat.add_anim_entry 已注册"
        )
        harness.check("拒绝注册后保留外部算子", VAT_OT_ForeignEntry.is_registered)
    finally:
        source.unregister()
        if getattr(scene, "vat_anim_index", None) is foreign:
            del scene.vat_anim_index
        if VAT_OT_ForeignEntry.is_registered:
            bpy.utils.unregister_class(VAT_OT_ForeignEntry)
        source.register()


def case_partial_registration_rollback():
    """场景属性创建中途失败时撤销已注册项, 随后可重新完整注册"""
    import source
    from scripts.install_verify import registration_errors

    def fail_second_property(scene, name, prop):
        if name == "vat_anim_data" and hasattr(scene, "vat_settings"):
            raise RuntimeError("模拟第二个属性注册失败")
        setattr(scene, name, prop)

    source.unregister()
    try:
        with patch.object(source, "setattr", fail_second_property, create=True):
            _expect_error(
                "触发部分注册失败", source.register, RuntimeError, "模拟第二个属性注册失败"
            )
        harness.check(
            "回滚后无 RNA 类或属性残留",
            not any(cls.is_registered for cls in source._collect_classes())
            and not any(
                hasattr(bpy.types.Scene, n)
                for n in ("vat_settings", "vat_anim_data", "vat_anim_index")
            ),
        )
    finally:
        source.unregister()
        source.register()
    harness.check("翻译表与 RNA 可重新注册", not registration_errors("source"))


harness.run_cases(
    (
        case_translations_active,
        case_poll_state_machine,
        case_mismatched_proxy_cleanup,
        case_nla_layout,
        case_nla_preflight,
        case_nla_rollback,
        case_registration_ownership,
        case_partial_registration_rollback,
    )
)
