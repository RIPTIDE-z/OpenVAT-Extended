"""UI 交互、按钮置灰状态机、汉化取词与失败回滚的 Blender 后台验证

测试目的:
    1. zh_HANS 翻译在真实 Blender 环境生效
    2. 各非法状态下算子 poll() 正确置灰 (空目录、未保存 // 路径、非物体模式、非法代理、自定义属性空选等)
    3. 自定义代理顶点数不匹配时 execute() 报错并彻底清理临时对象与临时场景

运行方式 (仓库根目录):
    <Blender 可执行文件> -b --factory-startup --python-exit-code 1 --python tests\\blender\\verify_ui_poll.py
"""

import shutil
import sys
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness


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

        raised = False
        try:
            bpy.ops.object.calculate_vat_resolution()
        except RuntimeError:
            raised = True

        harness.check("顶点数不匹配时抛出明确错误", raised)
        harness.check("异常后恢复原场景", bpy.context.scene == scene)
        harness.check("异常后无 _ovbake 残留", bpy.data.objects.get("TargetGrid_ovbake") is None)
        harness.check("异常后无临时场景残留", len(bpy.data.scenes) == 1)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


harness.run_cases(
    (
        case_translations_active,
        case_poll_state_machine,
        case_mismatched_proxy_cleanup,
    )
)
