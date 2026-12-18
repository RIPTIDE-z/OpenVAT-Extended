"""NLA 轨道转 VAT 动画元数据辅助脚本 - 将物体的 NLA 片段首尾顺序重排并写入 scene.vat_anim_data

在 Blender 脚本编辑器中直接运行, 适用于将多段独立动作合并烘焙进单张 VAT 贴图前自动排版时间轴
"""

import math
from contextlib import ExitStack
from itertools import pairwise
from typing import NamedTuple

import bpy

# ------------------------------------------------------------
# 配置项
# ------------------------------------------------------------

# 重排后第一条动画片段的起始帧
START_FRAME = 1
# 相邻两条动画片段之间保留的间隔帧数
GAP_FRAMES = 0
# 为 True 时仅处理当前活动物体, 为 False 时处理所有带动画数据的选中物体
USE_ACTIVE_OBJECT_ONLY = True
# 为 True 时在写入前清空 scene.vat_anim_data 中已有的动画条目
CLEAR_EXISTING_VAT_DATA = True
# 为 True 时优先使用 Action 名称作为片段名, 为 False 时使用 NLA Strip 名称
USE_ACTION_NAME = True


# ------------------------------------------------------------
# 辅助函数
# ------------------------------------------------------------


def get_target_objects():
    """按配置收集待处理的目标动画物体列表

    返回 物体列表, 无有效物体时返回空列表
    """
    if USE_ACTIVE_OBJECT_ONLY:
        obj = bpy.context.object
        return [obj] if obj else []

    return [obj for obj in bpy.context.selected_objects if obj.animation_data]


class _Move(NamedTuple):
    """保留原位置, 避免前一个片段的写入影响后续规划"""

    strip: bpy.types.NlaStrip
    old_start: float
    old_end: float
    start: int
    end: int
    name: str


def _track_strips(obj, track):
    """过滤静音片段并检查可编辑性及片段类型"""
    for strip in track.strips:
        # 静音的过渡条仍会跟随相邻动作改变边界, 不可当作普通静音片段跳过
        if strip.mute and strip.type != "TRANSITION":
            continue
        if track.lock or strip.is_property_readonly("frame_start_ui"):
            raise RuntimeError(f"{obj.name}/{track.name}: NLA 轨道已锁定或只读")
        if strip.type != "CLIP" or not strip.action:
            raise RuntimeError(f"{strip.name}: 不支持的 NLA 片段类型 {strip.type}")
        yield strip


def get_nla_strips(obj):
    """只接受可独立平移的动作片段, 不拆分混合动画或改变独奏状态"""
    anim = obj.animation_data
    if not anim or not anim.nla_tracks:
        return []
    if not obj.is_editable or not anim.use_nla or anim.use_tweak_mode:
        raise RuntimeError(f"{obj.name}: NLA 不可编辑、已禁用或处于微调模式")
    if any(track.is_solo for track in anim.nla_tracks):
        raise RuntimeError(f"{obj.name}: 请先关闭 NLA 独奏 (Solo)")

    strips = [
        strip for track in anim.nla_tracks if not track.mute for strip in _track_strips(obj, track)
    ]
    # 同一物体的跨轨重叠可能是分层混合, 不能当作独立动作拆开
    strips.sort(key=lambda strip: strip.frame_start)
    for left, right in pairwise(strips):
        if left.frame_end > right.frame_start:
            raise RuntimeError(f"{obj.name}: NLA 片段 {left.name} 与 {right.name} 重叠")
    return strips


def _unique_name(obj, strip, used):
    """按 Blender 的数字后缀惯例消除同一 Action 多次使用及追加时的重名"""
    base = (strip.action.name if USE_ACTION_NAME else strip.name).strip() or "Anim"
    if not USE_ACTIVE_OBJECT_ONLY:
        base = f"{obj.name}_{base}".strip()
    name = base
    suffix = 1
    while name in used:
        name = f"{base}.{suffix:03d}"
        suffix += 1
    used.add(name)
    return name


def _check_track_order(obj, moves):
    """静音片段仍占据轨道, 禁止目标区间与其重叠或越过它改变原始顺序"""
    for track in obj.animation_data.nla_tracks:
        if track.mute:
            continue
        previous_end = -math.inf
        for strip in track.strips:
            move = moves.get(strip)
            start, end = (move.start, move.end) if move else (strip.frame_start, strip.frame_end)
            if start < previous_end:
                raise RuntimeError(f"{obj.name}/{track.name}: 目标位置与静音片段重叠或越界")
            previous_end = end


def _reserved_names(scene):
    """检查脚本配置及保留的条目, 预留已有清单键"""
    if not isinstance(START_FRAME, int) or not isinstance(GAP_FRAMES, int) or GAP_FRAMES < 0:
        raise ValueError("START_FRAME 和 GAP_FRAMES 必须为整数, 间隔不能为负")
    if (
        not scene.is_editable
        or not hasattr(scene, "vat_anim_data")
        or not hasattr(scene, "vat_anim_index")
    ):
        raise RuntimeError("请先启用 OpenVAT 并选择可编辑场景")
    if CLEAR_EXISTING_VAT_DATA:
        return set()
    used = {entry.name.strip() for entry in scene.vat_anim_data}
    if "" in used or len(used) != len(scene.vat_anim_data):
        raise ValueError("已有 VAT 片段名称为空或重复, 无法追加")
    return used


def _plan(scene, objects):
    """在任何 RNA 写入前确认名称、整数采样区间和每条轨道的最终布局"""
    used = _reserved_names(scene)
    cursor = START_FRAME
    moves = {}
    for obj in objects:
        strips = get_nla_strips(obj)
        for strip in strips:
            duration = strip.frame_end - strip.frame_start
            if not duration.is_integer() or duration <= 0:
                raise ValueError(f"{strip.name}: VAT 片段时长必须为正整数帧")
            # 整体平移不会同步场景时间上的控制曲线, 避免改变影响力或时间重映射
            if cursor != strip.frame_start and (
                strip.use_animated_influence or strip.use_animated_time
            ):
                raise RuntimeError(f"{strip.name}: 无法安全平移带控制曲线的 NLA 片段")
            end = cursor + int(duration)
            name = _unique_name(obj, strip, used)
            moves[strip] = _Move(strip, strip.frame_start, strip.frame_end, cursor, end, name)
            # VAT 首末帧都参与采样, 零间隔也必须从下一帧开始
            cursor = end + 1 + GAP_FRAMES
        if strips:
            _check_track_order(obj, moves)
    if not moves:
        raise RuntimeError("未找到可用的 NLA 动作片段")

    start, end = START_FRAME, cursor - 1 - GAP_FRAMES
    # 追加模式下总区间也需覆盖保留的旧条目
    if not CLEAR_EXISTING_VAT_DATA:
        for entry in scene.vat_anim_data:
            start, end = min(start, entry.start_frame), max(end, entry.end_frame)
    props = scene.bl_rna.properties
    if start < props["frame_start"].hard_min or end > props["frame_end"].hard_max:
        raise ValueError("目标帧区间超出 Blender 场景范围")
    return list(moves.values()), start, end


def _restore_strip(move):
    """按相反的移动顺序恢复两个原始边界, 不再触发 UI 自动调整"""
    move.strip.frame_start_raw = move.old_start
    move.strip.frame_end_raw = move.old_end


def _move_strips(moves, rollback):
    """左移从前往后, 右移从后往前, 先为相邻片段腾出空间"""
    left = [move for move in moves if move.start < move.old_start]
    right = [move for move in reversed(moves) if move.start > move.old_start]
    for move in left + right:
        rollback.callback(_restore_strip, move)
        # UI 起始帧属性整体平移片段, 同时保留动作长度、重复次数和缩放
        move.strip.frame_start_ui = move.start
    for move in moves:
        if (move.strip.frame_start, move.strip.frame_end) != (move.start, move.end):
            raise RuntimeError(f"{move.name}: Blender 未能按计划平移 NLA 片段")


def _restore_entries(data, previous):
    """集合清空后旧 RNA 引用已失效, 按值恢复每条记录及其循环开关"""
    if not CLEAR_EXISTING_VAT_DATA:
        # 追加失败时只移除新增部分, 不重建已有条目
        while len(data) > len(previous):
            data.remove(len(data) - 1)
        return
    data.clear()
    for values in previous:
        entry = data.add()
        entry.name, entry.start_frame, entry.end_frame, entry.framerate, entry.looping = values


def add_vat_entry(scene, name, start_frame, end_frame, fps):
    """将实际场景播放速率和闭区间写入新条目"""
    entry = scene.vat_anim_data.add()
    entry.name = name
    entry.start_frame = start_frame
    entry.end_frame = end_frame
    entry.framerate = fps
    if not math.isclose(entry.framerate, fps, rel_tol=1e-6):
        raise RuntimeError(f"{name}: 无法写入实际场景帧率 {fps}")
    return entry


def main():
    """先完成全部规划, 再将 NLA、场景帧区间和 VAT 列表作为一次变更提交"""
    scene = bpy.context.scene
    moves, start, end = _plan(scene, get_target_objects())
    fps = scene.render.fps / scene.render.fps_base
    # 旧扩展的整数属性无法保存 23.976 等速率, 在动原动画前明确拒绝
    fields = scene.bl_rna.properties["vat_anim_data"].fixed_type.properties
    rate = fields.get("framerate")
    if not rate or rate.type != "FLOAT" or not rate.hard_min <= fps <= rate.hard_max:
        raise ValueError("当前 OpenVAT 动画属性无法保存实际场景帧率")

    data = scene.vat_anim_data
    previous = [(e.name, e.start_frame, e.end_frame, e.framerate, e.looping) for e in data]
    with ExitStack() as rollback:
        _move_strips(moves, rollback)
        rollback.callback(setattr, scene, "frame_end", scene.frame_end)
        rollback.callback(setattr, scene, "frame_start", scene.frame_start)
        scene.frame_start, scene.frame_end = start, end
        if (scene.frame_start, scene.frame_end) != (start, end):
            raise RuntimeError("Blender 未能按计划设置场景帧区间")

        rollback.callback(setattr, scene, "vat_anim_index", scene.vat_anim_index)
        rollback.callback(_restore_entries, data, previous)
        if CLEAR_EXISTING_VAT_DATA:
            data.clear()
        scene.vat_anim_index = len(data)
        for move in moves:
            add_vat_entry(scene, move.name, move.start, move.end, fps)
        rollback.pop_all()

    print(f"Created {len(moves)} VAT animation entries. Timeline range: {start} - {end}")


if __name__ == "__main__":
    main()
