"""NLA 轨道转 VAT 动画元数据辅助脚本 - 将物体的 NLA 片段首尾顺序重排并写入 scene.vat_anim_data

在 Blender 脚本编辑器中直接运行, 适用于将多段独立动作合并烘焙进单张 VAT 贴图前自动排版时间轴
"""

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


def get_nla_strips(obj):
    """收集物体所有未静音的 NLA 轨道与片段, 并按原时间轴位置稳定排序

    obj 目标 Blender 物体
    返回 包含物体、轨道、片段及原起始帧信息的字典列表
    """
    anim_data = obj.animation_data
    if not anim_data:
        return []

    strips = []
    # 跳过被静音的轨道与片段, 仅提取参与最终求值的动画条
    for track_index, track in enumerate(anim_data.nla_tracks):
        if track.mute:
            continue

        for strip_index, strip in enumerate(track.strips):
            if strip.mute:
                continue

            strips.append(
                {
                    "object": obj,
                    "track": track,
                    "strip": strip,
                    "track_index": track_index,
                    "strip_index": strip_index,
                    "original_start": strip.frame_start,
                }
            )

    # 按原起始帧、轨道索引、片段索引与物体名排序, 保证重排顺序可预测
    strips.sort(
        key=lambda x: (
            x["original_start"],
            x["track_index"],
            x["strip_index"],
            x["object"].name,
        )
    )

    return strips


def clear_vat_anim_data(scene):
    """清空场景上已有的 VAT 动画片段集合

    scene 目标 Blender 场景
    """
    data = scene.vat_anim_data

    # 现代 Blender 的 CollectionProperty 支持 clear(), 旧版本则逐项删除
    if hasattr(data, "clear"):
        data.clear()
    else:
        while len(data) > 0:
            data.remove(0)


def add_vat_entry(scene, name, start_frame, end_frame):
    """向 scene.vat_anim_data 追加一条动画片段记录

    scene 目标 Blender 场景
    name 动画片段名称
    start_frame 片段起始帧
    end_frame 片段结束帧
    返回 新创建的 VATAnimEntry 对象
    """
    entry = scene.vat_anim_data.add()
    entry.name = name
    entry.start_frame = int(start_frame)
    entry.end_frame = int(end_frame)
    return entry


# ------------------------------------------------------------
# 主流程
# ------------------------------------------------------------

scene = bpy.context.scene
objects = get_target_objects()

if not objects:
    raise RuntimeError("No valid animated object found.")

all_strips = []
for obj in objects:
    all_strips.extend(get_nla_strips(obj))

if not all_strips:
    raise RuntimeError("No usable NLA strips found.")

if CLEAR_EXISTING_VAT_DATA:
    clear_vat_anim_data(scene)

# 游标记录下一条片段应放置的起始帧位置
cursor = START_FRAME

for item in all_strips:
    obj = item["object"]
    strip = item["strip"]

    # 保持每条片段原有的时长不变, 仅平移到连续时间轴位置
    duration = strip.frame_end - strip.frame_start
    new_start = cursor
    new_end = cursor + duration

    strip.frame_start = new_start
    strip.frame_end = new_end

    name_source = strip.action.name if USE_ACTION_NAME and strip.action else strip.name

    # 多物体模式下拼接物体名前缀以防不同物体的同名片段互相覆盖
    if not USE_ACTIVE_OBJECT_ONLY:
        clip_name = f"{obj.name}_{name_source}"
    else:
        clip_name = name_source

    # VAT 元数据使用整数帧范围, 对起止帧四舍五入后写入场景列表
    add_vat_entry(scene, clip_name, round(strip.frame_start), round(strip.frame_end))

    cursor = new_end + GAP_FRAMES

# 将场景渲染帧范围同步更新为重排后的完整区间
scene.frame_start = START_FRAME
scene.frame_end = round(cursor - GAP_FRAMES)

print("Sequential NLA layout complete.")
print(f"Created {len(scene.vat_anim_data)} VAT animation entries.")
print(f"Timeline range: {scene.frame_start} - {scene.frame_end}")
