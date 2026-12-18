# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2024 Luke Stilson
# Copyright (C) 2026 RIPTIDEz (Modified 2026-12-17: extracted UI-independent bake pipeline)

"""VAT 端到端线性编排管线 - 串联 Capture -> Profile.encode -> Write -> Preview/Export (不依赖 ui/)"""

import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

import bpy

from .blender import capture, helpers, image_io, mesh_io
from .core.contracts import sanitize_output_name, validate_bake_config
from .core.profiles import get_profile


class PipelineValidationError(Exception):
    """携带英文消息模板与格式化参数的运行期校验异常, 供算子层统一翻译弹窗"""

    def __init__(self, template, **params):
        """初始化校验异常

        template 语言目录中的英文消息模板
        params 模板占位符参数
        """
        super().__init__(template)
        self.issue = (template, params)


def _remove_object_and_owned_data(obj, *, bake_wrapper=False):
    """精准移除单个插件临时物体及其独占的临时 Mesh 和临时 GeometryNodeTree

    obj 待清理的插件临时物体
    """
    if obj is None or obj.name not in bpy.data.objects:
        return
    mesh_data = obj.data if isinstance(obj.data, bpy.types.Mesh) else None
    node_groups = [
        mod.node_group
        for mod in obj.modifiers
        if bake_wrapper and mod.type == "NODES" and mod.node_group is not None
    ]
    bpy.data.objects.remove(obj)
    if mesh_data is not None and mesh_data.users == 0:
        bpy.data.meshes.remove(mesh_data)
    for ng in node_groups:
        if ng.users == 0:
            bpy.data.node_groups.remove(ng)


def cleanup_temp_data(bake_obj, proxy_obj, *, custom_proxy):
    """精准清理本次烘焙产生的临时对象与数据块, 绝不调用全局 orphans_purge 以免误删用户孤立资产

    bake_obj 本次创建的 _ovbake 临时封装物体
    proxy_obj 临时生成的基准代理物体或用户自定义代理物体
    custom_proxy 为 True 时 proxy_obj 属于用户场景物体, 禁止删除
    """
    _remove_object_and_owned_data(bake_obj, bake_wrapper=True)
    if not custom_proxy:
        _remove_object_and_owned_data(proxy_obj)


def _safe_target_dir(output_dir, safe_name):
    """构造输出子目录并校验其严格位于 output_dir 内部, 防止路径穿越

    output_dir 已校验存在的导出根目录 Path
    safe_name 已清洗的导出基础名
    返回 位于 output_dir 下的安全子目录 Path
    """
    base_resolved = output_dir.resolve()
    target_dir = base_resolved / f"{safe_name}_vat"
    if target_dir.resolve() != target_dir or target_dir.parent != base_resolved:
        raise ValueError(f"Unsafe export path outside output directory: {target_dir}")
    if not base_resolved.is_dir() or (target_dir.exists() and not target_dir.is_dir()):
        raise PipelineValidationError("Export directory does not exist")
    return target_dir


def _effective_config(scene, config, target):
    """无头和面板采用相同的参考时间及 FBX 单位换算"""
    if target.proxy_method not in {"START_FRAME", "CURRENT_FRAME", "SELECTED_OBJECT"}:
        raise ValueError("未知代理方式")
    if (target.proxy_method == "SELECTED_OBJECT") != (target.custom_proxy_obj is not None):
        raise ValueError("自定义代理模式必须提供独立的基准对象")
    if target.use_collection and (target.custom_proxy_obj or config.encode_type == "CUSTOM"):
        raise ValueError("集合模式不能使用自定义代理或自定义属性")
    if not target.use_collection and (
        target.source_obj is None or target.source_obj.type != "MESH"
    ):
        raise PipelineValidationError("No valid mesh object selected")
    units = scene.unit_settings
    scale = 100.0 if units.system == "NONE" else 100.0 * units.scale_length
    frame = (
        config.frame_start
        if target.proxy_method == "START_FRAME"
        else scene.frame_current + scene.frame_subframe
    )
    name = sanitize_output_name(config.output_name)
    if config.protocol == "ue_vat3_sbd":
        # Blender 常见的 .001 后缀在 UE 包名中不是合法的对象名
        name = sanitize_output_name(re.sub(r"[^\w-]", "_", name))
    config = replace(
        config,
        output_name=name,
        proxy_method=target.proxy_method,
        rest_frame=frame,
        fbx_unit_scale=scale if config.fbx_unit_scale is None else config.fbx_unit_scale,
    )
    validate_bake_config(config)
    return config


def _plan(config, num_verts):
    """大数组分配前估算采集缓冲、编码工作区及画布占用, 不包含 Blender 本身"""
    if num_verts <= 0:
        raise PipelineValidationError("No valid mesh object selected")
    layout = get_profile(config.protocol).plan_layout(
        num_verts,
        config.num_frames,
        encode_type=config.encode_type,
        normal_mode=config.normal_mode,
        use_single_row=config.use_single_row,
        target_width=config.target_width,
    )
    if layout is None:
        raise PipelineValidationError(
            "No valid VAT layout: check the 8192 pixel and 1980 UE row limits"
        )
    samples = config.num_frames * num_verts
    # 四元数要同时保留位移、法线、切线及旋转结果, 单图压缩也有投影临时数组
    bytes_per_sample = {"QUATERNION": 56, "COMPRESSED_ALPHA": 72, "NONE": 12}.get(
        config.normal_mode, 36
    )
    canvases = 2 if config.normal_mode in {"QUATERNION", "SEPARATE"} else 1
    estimated = samples * bytes_per_sample + layout.width * layout.height * 16 * (canvases + 1)
    if estimated > config.memory_limit_mb * 1024**2:
        raise ValueError(
            f"VAT 缓冲估算 {estimated / 1024**2:.0f} MiB 超过预算 {config.memory_limit_mb} MiB, 请减少帧数或顶点数"
        )
    return layout


def _capture_and_encode(context, config, bake_obj, proxy_obj, layout):
    """采集数据仅供单次编码独占, 返回后立即释放原始帧缓冲"""
    try:
        captured = capture.capture_animation(context, bake_obj, proxy_obj, config)
    except capture.TopologyChangedError as exc:
        raise PipelineValidationError(
            "Mesh vertex count changed on frame {frame} ({actual} != {expected}); "
            "VAT requires constant topology",
            frame=exc.frame,
            actual=exc.actual,
            expected=exc.expected,
        ) from exc
    return get_profile(config.protocol).encode(config, captured, layout, in_place=True)


def _owner(scene, target, config):
    """把源对象、场景及原始名称纳入归属, 避免名称清洗后两个目标互相覆盖"""
    source = (
        bpy.data.collections.get(target.collection_name)
        if target.use_collection
        else target.source_obj
    )
    if source is None:
        raise PipelineValidationError("No valid collection selected")
    key = (
        bpy.data.filepath,
        scene.name,
        source.bl_rna.identifier,
        source.name_full,
        config.output_name,
    )
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _digest(path):
    """记录每个配套文件的摘要, 防止覆盖发布后被手动替换的模型或贴图"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _owned_files(folder, base, record):
    """限制替换范围为已知产物, 不信任旧清单中的任意文件名"""
    allowed = {f"{base}.{ext}" for ext in ("fbx", "glb", "gltf", "bin")}
    allowed.update(
        f"{base}_{role}.{ext}"
        for role in ("vat", "vnrm", "pos", "rot", "CustomSize_pos", "CustomSize_rot")
        for ext in ("exr", "png")
    )
    for file, checksum in record["files"].items():
        old = folder / file
        if file not in allowed or old.is_symlink():
            raise ValueError(f"旧清单包含无效文件: {file}")
        if old.is_file():
            if _digest(old) != checksum:
                raise FileExistsError(f"已发布文件被外部修改, 请备份后改用空目录: {old}")
            yield file


def _previous_files(folder, config, owner):
    """仅允许替换同一来源清单登记的本工具产物, 未知文件原样保留"""
    base = config.output_name
    members = set()
    for name in (f"{base}.vat.json", f"{base}-remap_info.json"):
        path = folder / name
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file():
            raise FileExistsError(f"无法安全替换清单: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        record = data.get("_openvat", {})
        if record.get("owner") != owner:
            raise FileExistsError(f"已有清单不属于当前源资产, 请换用空目录或备份后移走旧包: {path}")
        members.add(name)
        members.update(_owned_files(folder, base, record))
    return members


def _publish(stage, folder, metadata_name, previous):
    """同卷替换产物, 清单最后可见; 中途失败则逆序恢复旧包"""
    if not folder.exists():
        stage.rename(folder)
        return
    ordered = [p for p in stage.iterdir() if p.name != metadata_name] + [stage / metadata_name]
    for item in ordered:
        dest = folder / item.name
        if dest.is_symlink() or (dest.exists() and item.name not in previous):
            raise FileExistsError(f"目标目录存在未归属本次烘焙的文件: {dest}")
    backup = Path(tempfile.mkdtemp(prefix=".openvat-previous-", dir=folder.parent))
    moved = []
    published = []
    try:
        # 旧清单先移走, 不让其他工具在替换期间读到跨批次组合
        for name in sorted(previous, key=lambda n: not n.endswith(".json")):
            (folder / name).replace(backup / name)
            moved.append(name)
        for item in ordered:
            item.replace(folder / item.name)
            published.append(item.name)
    except BaseException:
        for name in reversed(published):
            (folder / name).replace(stage / name)
        for name in reversed(moved):
            (backup / name).replace(folder / name)
        backup.rmdir()
        raise
    # 若系统占用阻止清理, 保留备份而不撤销已经发布的一致结果
    shutil.rmtree(backup, ignore_errors=True)


def _replace_preview(scene, obj, image, config, owner):
    """仅退休当前场景独占且带来源标记的旧预览, 不删除用户同名对象或共用图像"""
    collection = bpy.data.collections.get(capture.PREVIEW_COLLECTION)
    for old in list(collection.objects):
        if old == obj or old.get("_openvat_owner") != owner or old.library is not None:
            continue
        if (
            old.get("_openvat_name") != old.name
            or old.users != 1
            or len(old.users_scene) != 1
            or scene not in old.users_scene
        ):
            continue
        _remove_object_and_owned_data(old)
    for old in list(bpy.data.images):
        if (
            old != image
            and old.users == 0
            and old.get("_openvat_owner") == owner
            and old.get("_openvat_name") == old.name
            and not old.is_dirty
        ):
            bpy.data.images.remove(old)
    obj["_openvat_owner"] = owner
    obj.name = f"{config.output_name}_vat"
    obj["_openvat_name"] = obj.name
    obj.data.name = f"{config.output_name}_mesh"


def _stage_and_publish(scene, proxy_obj, encoded, config, folder, owner, previous):
    """所有写入先在输出卷的独立暂存区完成, 防止失败覆盖上一次产物"""
    image = obj = decoder = None
    created_decoder = False
    with tempfile.TemporaryDirectory(
        prefix=".openvat-bake-", dir=folder.parent, ignore_cleanup_errors=True
    ) as td:
        stage = Path(td)
        try:
            image = image_io.save_textures(encoded.textures, stage)
            if encoded.enable_blender_preview:
                decoder, created_decoder = helpers.ensure_preview_decoder()
            obj = mesh_io.finalize_preview_and_export(
                scene, proxy_obj, encoded, image, config, stage, decoder=decoder
            )
            required = [t.filename for t in encoded.textures]
            if config.export_mesh:
                required.append(f"{config.output_name}.{config.mesh_format.lower()}")
            for name in required:
                if not (stage / name).is_file() or not (stage / name).stat().st_size:
                    raise RuntimeError(f"缺少有效产物: {name}")
            encoded.metadata["_openvat"] = {
                "owner": owner,
                "files": {p.name: _digest(p) for p in sorted(stage.iterdir())},
            }
            (stage / encoded.metadata_filename).write_text(
                json.dumps(encoded.metadata, indent=4, allow_nan=False), encoding="utf-8"
            )
            if image is not None:
                image["_openvat_owner"] = owner
                image["_openvat_name"] = image.name
                image.filepath_raw = str(folder / Path(image.filepath).name)
            _publish(stage, folder, encoded.metadata_filename, previous)
        except BaseException:
            _remove_object_and_owned_data(obj)
            if image is not None and image.users == 0:
                bpy.data.images.remove(image)
            # 只能回收本次创建且已解除引用的组, 不按名称删除旧工程中的用户节点
            if created_decoder and decoder.users == 0:
                bpy.data.node_groups.remove(decoder)
            raise
    _replace_preview(scene, obj, image, config, owner)


def _restore_selection(context, selected, active):
    """失败后恢复本次操作前的选区和活动物体"""
    for obj in list(context.selected_objects):
        obj.select_set(False)
    for obj in selected:
        obj.select_set(True)
    context.view_layer.objects.active = active


def run_bake(context, config, target):
    """执行一次完整的 VAT 烘焙流程并返回导出子目录 Path, 失败或结束后恢复原帧并精准清理临时数据

    context 当前 Blender 上下文
    config BakeConfig 显式烘焙配置
    target CaptureTarget Blender 侧目标物体/集合与代理配置
    返回 本次烘焙产物所在的输出子目录 Path
    """
    original_scene = context.scene
    original_frame = original_scene.frame_current, original_scene.frame_subframe
    selected, active = list(context.selected_objects), context.view_layer.objects.active
    config = _effective_config(original_scene, config, target)
    target_dir = _safe_target_dir(config.output_dir, config.output_name)
    owner = _owner(original_scene, target, config)
    previous = _previous_files(target_dir, config, owner)
    old_collection = bpy.data.collections.get(capture.PREVIEW_COLLECTION)
    linked_before = (
        old_collection is not None
        and old_collection in original_scene.collection.children_recursive
    )
    if old_collection is not None and not linked_before:
        raise ValueError("OpenVATPreview 已属于其他场景, 请先为其改名或切换场景")
    bake_obj = None
    proxy_obj = None
    succeeded = False
    try:
        if target.proxy_method == "START_FRAME":
            original_scene.frame_set(config.frame_start)
        bake_obj = capture.create_geo_nodes_bake(
            context,
            source_obj=target.source_obj,
            use_collection=target.use_collection,
            collection_name=target.collection_name,
            transform_space=target.transform_space,
            split_hard_edges=config.normal_mode != "NONE"
            and config.encode_type != "CUSTOM"
            and target.rip_edges,
        )
        layout = _plan(config, len(bake_obj.data.vertices))
        proxy_obj = capture.prepare_proxy_object(
            context,
            bake_obj,
            proxy_method=target.proxy_method,
            custom_proxy_obj=target.custom_proxy_obj,
            frame_start=config.frame_start,
        )
        encoded = _capture_and_encode(context, config, bake_obj, proxy_obj, layout)
        _stage_and_publish(original_scene, proxy_obj, encoded, config, target_dir, owner, previous)
        succeeded = True
        return target_dir
    finally:
        if context.window is not None and context.window.scene != original_scene:
            context.window.scene = original_scene
        if not succeeded or target.perform_cleanup:
            cleanup_temp_data(
                bake_obj, proxy_obj, custom_proxy=proxy_obj is target.custom_proxy_obj
            )
        original_scene.frame_set(original_frame[0], subframe=original_frame[1])
        if not succeeded:
            _restore_selection(context, selected, active)
            _cleanup_failed_setup(old_collection)


def _cleanup_failed_setup(old_collection):
    """失败只释放本次新建且已无使用者的容器"""
    coll = bpy.data.collections.get(capture.PREVIEW_COLLECTION)
    if old_collection is None and coll and not coll.objects and not coll.children:
        bpy.data.collections.remove(coll)
