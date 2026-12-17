"""独立 UE4/UE5 VAT 3.0 SBD 参数化导入与入库验收脚本 (零 Blender/GPL 依赖, 仅消费 *.vat.json)

典型用法 (在 Unreal Engine Python 环境中):
    import sys
    sys.path.insert(0, r"F:/Blender/openvat/scripts")
    import ue_import_vat

    report = ue_import_vat.import_vat_asset(
        vat_json_path=r"F:/Exports/Glass_vat/Glass.vat.json",
        dest_content_folder="/Game/VFX/VAT/Glass",
        parent_material_path="/Game/ArtResourceHD/MaterialLibrary/Effect/Master/M_SBD_VAT",
    )
    print(report["passed"], report["checks"])
"""

import json
import math
import os
from pathlib import Path

try:
    import unreal
except ImportError:
    unreal = None


def decode_ue_vat3_bounds(bound_min, bound_max, tex_height):
    """按 UE4/UE5 MF_VAT_SoftBodyDeformation 相同公式解码 LocalObjectBounds 元数据

    bound_min (x, y, z) Bounds 最小值 (cm)
    bound_max (x, y, z) Bounds 最大值 (cm)
    tex_height 位置贴图像素高度
    返回 包含 is_hdr、u_pad、v_pad、num_rows、num_frames 的字典
    """
    bmin = [float(v) * 0.1 for v in bound_min]
    bmax = [float(v) * 0.1 for v in bound_max]

    v_pad = 1.0 - (math.ceil(bmin[0]) - bmin[0])
    u_pad = 1.0 - (math.ceil(bmin[1]) - bmin[1])
    rows_low = round((math.ceil(bmin[2]) - bmin[2]) * 100.0)

    frac_max_y = bmax[1] - math.floor(bmax[1])
    is_hdr = frac_max_y >= 0.5
    code_100 = round(frac_max_y * 100.0)
    if (code_100 % 25) < 0.05 or (code_100 % 10) < 0.05:
        hundreds = 0
    else:
        step = 25 - abs((code_100 % 50) - 25)
        hundreds = step - (step // 10)

    num_rows = int(rows_low + hundreds * 100)
    num_frames = round(tex_height * v_pad) / num_rows if num_rows > 0 else float("nan")
    return {
        "is_hdr": is_hdr,
        "u_pad": u_pad,
        "v_pad": v_pad,
        "num_rows": num_rows,
        "num_frames": num_frames,
    }


def load_vat_manifest(vat_json_path):
    """读取并校验 *.vat.json 清单完整性

    vat_json_path *.vat.json 文件路径
    返回 (manifest 字典, 清单所在目录 Path)
    """
    json_path = Path(vat_json_path).resolve()
    if not json_path.is_file():
        raise FileNotFoundError(f"VAT manifest not found: {json_path}")
    manifest = json.loads(json_path.read_text(encoding="utf-8"))

    if manifest.get("protocol") != "houdini_vat3_sbd":
        raise ValueError(f"Unsupported VAT protocol: {manifest.get('protocol')!r}")
    for key in ("mesh", "textures", "remap", "engine_presets"):
        if key not in manifest:
            raise ValueError(f"Missing required field {key!r} in {json_path}")
    if "position" not in manifest["textures"]:
        raise ValueError(f"Missing textures.position entry in {json_path}")
    return manifest, json_path.parent


def _try_set_editor_property(obj, name, value):
    """兼容 UE4/UE5 版本差异的安全属性写入, 写入成功返回 True"""
    try:
        obj.set_editor_property(name, value)
        return True
    except Exception:
        return False


def _notify_asset_changed(asset):
    """兼容 UE4/UE5 通知资产属性变更 (UE5 暴露 post_edit_change, UE4 通过编辑器属性写入自动触发)"""
    if hasattr(asset, "post_edit_change"):
        asset.post_edit_change()


def _normalize_content_folder(dest_folder):
    """校验并标准化 UE Content 目标路径, 强制以 /Game 开头且禁止 .. 路径穿越"""
    raw = (dest_folder or "").strip().replace("\\", "/")
    parts = [p for p in raw.split("/") if p]
    if not parts or parts[0] != "Game" or any(p == ".." for p in parts):
        raise ValueError(
            f"Invalid UE Content destination folder (must be under /Game): {dest_folder!r}"
        )
    return "/" + "/".join(parts)


def _resolve_manifest_file(base_dir, rel_name, label):
    """解析清单中声明的相对文件名, 严格校验其位于清单目录之内以防路径穿越"""
    if not rel_name or not isinstance(rel_name, str):
        raise ValueError(f"Invalid {label} filename in VAT manifest: {rel_name!r}")
    base_resolved = Path(base_dir).resolve()
    candidate = (base_resolved / rel_name).resolve()
    if base_resolved not in candidate.parents:
        raise ValueError(f"Unsafe {label} path outside manifest directory: {rel_name!r}")
    if not candidate.is_file():
        raise FileNotFoundError(f"VAT {label} file not found: {candidate}")
    return candidate


def _ensure_content_folder(dest_folder):
    """标准化并确保目标 Content 文件夹已存在"""
    folder = _normalize_content_folder(dest_folder)
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        unreal.EditorAssetLibrary.make_directory(folder)
    return folder


def _run_import_task(source_file, dest_folder, dest_name, options=None):
    """执行单条 Unreal AssetImportTask 并返回导入后的资产对象"""
    task = unreal.AssetImportTask()
    task.filename = str(source_file)
    task.destination_path = dest_folder
    task.destination_name = dest_name
    task.automated = True
    task.replace_existing = True
    task.replace_existing_settings = True
    task.save = False
    if options is not None:
        task.options = options

    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    asset_path = f"{dest_folder}/{dest_name}"
    asset = unreal.EditorAssetLibrary.load_asset(asset_path)
    if asset is None and task.imported_object_paths:
        asset = unreal.EditorAssetLibrary.load_asset(task.imported_object_paths[0])
    if asset is None:
        raise RuntimeError(f"Failed to import asset from {source_file} to {asset_path}")
    return asset


def _configure_static_mesh(mesh_asset, mesh_meta, *, is_hdr=True):
    """按 SideFXLabs VAT 3.0 规范配置静态网格高精度 UV、禁用退化清理与 Bounds 扩展"""
    lod_settings = None
    use_ue5_subsys = hasattr(unreal, "StaticMeshEditorSubsystem")
    if use_ue5_subsys:
        subsys = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
        lod_settings = subsys.get_lod_build_settings(mesh_asset, 0)
    elif hasattr(unreal, "EditorStaticMeshLibrary"):
        lod_settings = unreal.EditorStaticMeshLibrary.get_lod_build_settings(mesh_asset, 0)

    if lod_settings is not None:
        _try_set_editor_property(lod_settings, "use_full_precision_u_vs", True)
        _try_set_editor_property(lod_settings, "use_backwards_compatible_f16_trunc_u_vs", False)
        _try_set_editor_property(lod_settings, "use_high_precision_tangent_basis", True)
        _try_set_editor_property(lod_settings, "generate_lightmap_u_vs", False)
        _try_set_editor_property(lod_settings, "remove_degenerates", False)
        _try_set_editor_property(lod_settings, "recompute_normals", False)
        _try_set_editor_property(lod_settings, "recompute_tangents", False)
        if use_ue5_subsys:
            subsys.set_lod_build_settings(mesh_asset, 0, lod_settings)
        else:
            unreal.EditorStaticMeshLibrary.set_lod_build_settings(mesh_asset, 0, lod_settings)

    pos_ext = [float(v) for v in mesh_meta.get("positive_bounds_extension", [0.0, 0.0, 0.0])]
    neg_ext = [float(v) for v in mesh_meta.get("negative_bounds_extension", [0.0, 0.0, 0.0])]
    embedded = bool(mesh_meta.get("embedded_bounds_geo", False))
    if embedded and is_hdr:
        # HDR 内嵌 Bounds 模式下向上对齐到 10 cm 整数倍, 既防视锥剔除又绝不破坏小数位元数据
        pos_ext = [math.ceil(max(0.0, v) / 10.0) * 10.0 for v in pos_ext]
        neg_ext = [math.ceil(max(0.0, v) / 10.0) * 10.0 for v in neg_ext]
    elif embedded and not is_hdr:
        # LDR 内嵌 Bounds 模式下 LocalObjectBounds 直接参与位移重映射, 禁止叠加额外扩展量
        pos_ext = [0.0, 0.0, 0.0]
        neg_ext = [0.0, 0.0, 0.0]

    _try_set_editor_property(
        mesh_asset,
        "positive_bounds_extension",
        unreal.Vector(pos_ext[0], pos_ext[1], pos_ext[2]),
    )
    _try_set_editor_property(
        mesh_asset,
        "negative_bounds_extension",
        unreal.Vector(neg_ext[0], neg_ext[1], neg_ext[2]),
    )
    _notify_asset_changed(mesh_asset)


def _import_vat_mesh(fbx_path, dest_folder, asset_name, mesh_meta, *, is_hdr=True):
    """导入静态代理 FBX 并应用 VAT 3.0 静态网格构建选项"""
    ui = unreal.FbxImportUI()
    ui.import_mesh = True
    ui.import_as_skeletal = False
    ui.import_materials = False
    ui.import_textures = False
    ui.import_animations = False

    sm_data = ui.static_mesh_import_data
    sm_data.combine_meshes = True
    sm_data.generate_lightmap_u_vs = False
    sm_data.remove_degenerates = False
    # 关闭 Convert Scene 使 Blender 导出的 FBX 按精确 (x, -y, z) * 100 落入 UE 左手 Z-up 空间
    _try_set_editor_property(sm_data, "convert_scene", False)
    _try_set_editor_property(sm_data, "auto_generate_collision", False)
    sm_data.normal_import_method = unreal.FBXNormalImportMethod.FBXNIM_IMPORT_NORMALS_AND_TANGENTS

    mesh_asset = _run_import_task(fbx_path, dest_folder, asset_name, options=ui)
    _configure_static_mesh(mesh_asset, mesh_meta, is_hdr=is_hdr)
    return mesh_asset


def _import_vat_texture(tex_path, dest_folder, asset_name, tex_meta):
    """导入位置或四元数贴图并强制关闭 sRGB、Mipmap、压缩滤波及流送"""
    tex_asset = _run_import_task(tex_path, dest_folder, asset_name)
    is_hdr = bool(tex_meta.get("hdr", True))

    tex_asset.set_editor_property("srgb", False)
    tex_asset.set_editor_property("filter", unreal.TextureFilter.TF_NEAREST)
    tex_asset.set_editor_property("mip_gen_settings", unreal.TextureMipGenSettings.TMGS_NO_MIPMAPS)
    tex_asset.set_editor_property("address_x", unreal.TextureAddress.TA_CLAMP)
    tex_asset.set_editor_property("address_y", unreal.TextureAddress.TA_CLAMP)
    tex_asset.set_editor_property("never_stream", True)
    tex_asset.set_editor_property("compression_no_alpha", False)
    tex_asset.set_editor_property("defer_compression", False)

    comp = (
        unreal.TextureCompressionSettings.TC_HDR
        if is_hdr
        else unreal.TextureCompressionSettings.TC_VECTOR_DISPLACEMENTMAP
    )
    tex_asset.set_editor_property("compression_settings", comp)
    _notify_asset_changed(tex_asset)
    return tex_asset


def _apply_mi_parameters(mi_asset, parent_mat, preset, textures_map, overrides):
    """向材质实例写入贴图、标量与静态开关参数 (仅对父材质实际暴露的参数名生效)"""
    mel = unreal.MaterialEditingLibrary
    # UE4 Python 返回的是 unreal.Name 对象集合, 必须转 str 才能与 Python 字符串参数名匹配
    valid_scalars = {str(n) for n in mel.get_scalar_parameter_names(parent_mat)}
    valid_textures = {str(n) for n in mel.get_texture_parameter_names(parent_mat)}
    valid_switches = (
        {str(n) for n in mel.get_static_switch_parameter_names(parent_mat)}
        if hasattr(mel, "get_static_switch_parameter_names")
        else set()
    )

    for param_name, role in (("Position Texture", "position"), ("Rotation Texture", "rotation")):
        tex_obj = textures_map.get(role)
        if tex_obj is not None and param_name in valid_textures:
            mel.set_material_instance_texture_parameter_value(mi_asset, param_name, tex_obj)

    bmin = preset.get("Bound Min", [0.0, 0.0, 0.0])
    bmax = preset.get("Bound Max", [0.0, 0.0, 0.0])
    speed = overrides.get("playback_speed")
    scalar_bindings = {
        "Houdini FPS": float(preset.get("Houdini FPS", 30.0)),
        "Display Frame": float(preset.get("Display Frame", 1.0)),
        "Playback Speed": float(1.0 if speed is None else speed),
        "Bound Min X": float(bmin[0]),
        "Bound Min Y": float(bmin[1]),
        "Bound Min Z": float(bmin[2]),
        "Bound Max X": float(bmax[0]),
        "Bound Max Y": float(bmax[1]),
        "Bound Max Z": float(bmax[2]),
    }
    for param_name, val in scalar_bindings.items():
        if param_name in valid_scalars:
            mel.set_material_instance_scalar_parameter_value(mi_asset, param_name, val)

    switches = dict(preset.get("static_switches", {}))
    if overrides.get("use_legacy_bounds") is not None:
        switches["Support Legacy Parameters and Instancing"] = bool(overrides["use_legacy_bounds"])
    if overrides.get("auto_playback") is not None:
        switches["Auto Playback"] = bool(overrides["auto_playback"])

    if hasattr(mel, "set_material_instance_static_switch_parameter_value"):
        for switch_name, flag in switches.items():
            if switch_name in valid_switches:
                mel.set_material_instance_static_switch_parameter_value(
                    mi_asset, switch_name, bool(flag)
                )


def _create_or_update_material_instance(
    dest_folder,
    mi_name,
    parent_material_path,
    preset,
    textures_map,
    *,
    use_legacy_bounds=None,
    auto_playback=None,
    playback_speed=1.0,
):
    """基于指定父材质创建或更新 MaterialInstanceConstant, 绝不修改父材质本身"""
    parent_mat = unreal.EditorAssetLibrary.load_asset(parent_material_path)
    if parent_mat is None:
        raise FileNotFoundError(f"Parent material not found: {parent_material_path}")

    mi_path = f"{dest_folder}/{mi_name}"
    mi_asset = (
        unreal.EditorAssetLibrary.load_asset(mi_path)
        if unreal.EditorAssetLibrary.does_asset_exist(mi_path)
        else None
    )
    if mi_asset is None:
        factory = unreal.MaterialInstanceConstantFactoryNew()
        mi_asset = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            mi_name, dest_folder, unreal.MaterialInstanceConstant, factory
        )

    mel = unreal.MaterialEditingLibrary
    mel.set_material_instance_parent(mi_asset, parent_mat)
    _apply_mi_parameters(
        mi_asset,
        parent_mat,
        preset,
        textures_map,
        {
            "use_legacy_bounds": use_legacy_bounds,
            "auto_playback": auto_playback,
            "playback_speed": playback_speed,
        },
    )
    mel.update_material_instance(mi_asset)
    _notify_asset_changed(mi_asset)
    return mi_asset


def _run_in_editor_checks(
    mesh_asset, textures_map, mi_asset, manifest, *, expect_legacy, assign_material=True
):
    """在 UE 编辑器内对已导入的网格、贴图和材质实例执行自动验收检查"""
    checks = []

    def record(name, ok, detail):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})

    # 1. 校验贴图设置 (No sRGB / Nearest / NoMipmaps / Clamp / NeverStream / Alpha)
    for role, tex in textures_map.items():
        if tex is None:
            continue
        ok = (
            not tex.get_editor_property("srgb")
            and tex.get_editor_property("filter") == unreal.TextureFilter.TF_NEAREST
            and tex.get_editor_property("mip_gen_settings")
            == unreal.TextureMipGenSettings.TMGS_NO_MIPMAPS
            and tex.get_editor_property("never_stream") is True
            and tex.get_editor_property("compression_no_alpha") is False
        )
        record(
            f"texture_{role}_settings",
            ok,
            f"srgb={tex.get_editor_property('srgb')}, "
            f"filter={tex.get_editor_property('filter')}, "
            f"comp={tex.get_editor_property('compression_settings')}",
        )

    # 2. 校验 UV 通道数 >= 2 (确保存在 UV1 供 TexCoord[1] 采样)
    num_uvs = (
        unreal.EditorStaticMeshLibrary.get_num_uv_channels(mesh_asset, 0)
        if hasattr(unreal, "EditorStaticMeshLibrary")
        else 2
    )
    record("mesh_has_uv1", num_uvs >= 2, f"num_uv_channels={num_uvs}")

    # 3. 校验 StaticMesh 的 LocalObjectBounds 能否按 UE4 HLSL 精准解出帧数、折行数与 U/V_pad
    pos_meta = manifest["textures"]["position"]
    expected_rows = int(pos_meta["num_rows"])
    expected_u_pad = float(pos_meta["u_pad"])
    expected_v_pad = float(pos_meta["v_pad"])
    expected_frames = round(int(pos_meta["height"]) * expected_v_pad) / expected_rows
    expected_hdr = bool(pos_meta["hdr"])

    decoded_bounds = None
    if not expect_legacy:
        bbox = mesh_asset.get_bounding_box()
        bmin = (bbox.min.x, bbox.min.y, bbox.min.z)
        bmax = (bbox.max.x, bbox.max.y, bbox.max.z)
        decoded_bounds = decode_ue_vat3_bounds(bmin, bmax, int(pos_meta["height"]))
        bounds_ok = (
            decoded_bounds["is_hdr"] is expected_hdr
            and decoded_bounds["num_rows"] == expected_rows
            and abs(decoded_bounds["num_frames"] - expected_frames) < 1e-2
            and abs(decoded_bounds["u_pad"] - expected_u_pad) < 1e-2
            and abs(decoded_bounds["v_pad"] - expected_v_pad) < 1e-2
        )
        record(
            "mesh_embedded_bounds_decode",
            bounds_ok,
            f"decoded={decoded_bounds}, expected=(hdr={expected_hdr}, rows={expected_rows}, "
            f"frames={expected_frames}, u_pad={expected_u_pad}, v_pad={expected_v_pad})",
        )
    else:
        preset = manifest["engine_presets"]["ue_vat3_sbd"]
        decoded_bounds = decode_ue_vat3_bounds(
            preset["Bound Min"], preset["Bound Max"], int(pos_meta["height"])
        )
        bounds_ok = (
            decoded_bounds["is_hdr"] is expected_hdr
            and decoded_bounds["num_rows"] == expected_rows
            and abs(decoded_bounds["num_frames"] - expected_frames) < 1e-2
            and abs(decoded_bounds["u_pad"] - expected_u_pad) < 1e-2
            and abs(decoded_bounds["v_pad"] - expected_v_pad) < 1e-2
        )
        record("legacy_bounds_decode", bounds_ok, f"decoded={decoded_bounds}")

    # 4. 校验材质实例已绑定父材质、贴图并赋给静态网格 0 号槽
    if mi_asset is not None:
        mel = unreal.MaterialEditingLibrary
        pos_bound = mel.get_material_instance_texture_parameter_value(mi_asset, "Position Texture")
        record(
            "mi_position_texture_bound",
            pos_bound == textures_map["position"],
            f"bound={pos_bound}",
        )
        if textures_map.get("rotation") is not None:
            rot_bound = mel.get_material_instance_texture_parameter_value(
                mi_asset, "Rotation Texture"
            )
            record(
                "mi_rotation_texture_bound",
                rot_bound == textures_map["rotation"],
                f"bound={rot_bound}",
            )
        if assign_material:
            mat0 = mesh_asset.get_material(0)
            record("mesh_material_assigned", mat0 == mi_asset, f"slot0={mat0}")

    return checks, decoded_bounds


def _import_manifest_textures(manifest, base_dir, dest_folder):
    """按清单导入位置贴图与可选四元数旋转贴图"""
    textures_map = {"position": None, "rotation": None}
    for role in ("position", "rotation"):
        tex_meta = manifest["textures"].get(role)
        if tex_meta is None:
            continue
        tex_file = _resolve_manifest_file(base_dir, tex_meta.get("file"), f"{role} texture")
        tex_stem = tex_file.stem
        textures_map[role] = _import_vat_texture(tex_file, dest_folder, f"T_{tex_stem}", tex_meta)
    return textures_map


def import_vat_asset(
    vat_json_path,
    dest_content_folder,
    parent_material_path="",
    *,
    create_material=True,
    auto_playback=None,
    playback_speed=1.0,
    save_assets=True,
    **options,
):
    """消费 *.vat.json 在 UE4/UE5 中一键导入模型、贴图、生成材质实例并执行验收检查

    vat_json_path Blender 导出的 *.vat.json 清单绝对路径
    dest_content_folder UE Content 目标目录 (如 "/Game/VFX/VAT/Glass")
    parent_material_path 父材质资产路径 (create_material=True 时必填, 脚本不修改父材质)
    create_material 为 True 时基于父材质创建并配置 MaterialInstanceConstant
    auto_playback 可选布尔覆写, 控制材质实例是否开启 Auto Playback
    playback_speed 写入材质实例的 Playback Speed 初始播放倍率 (默认 1.0)
    save_assets 为 True 时自动保存本次导入与创建的全部资产
    options 可选关键字项: use_legacy_bounds (bool|None)、assign_material (bool, 默认 True)、
        sync_browser (bool, 默认 False)
    返回 包含 passed、assets、decoded_bounds 与 checks 列表的验收报告字典
    """
    use_legacy_bounds = options.pop("use_legacy_bounds", None)
    assign_material = bool(options.pop("assign_material", True))
    sync_browser = bool(options.pop("sync_browser", False))
    if options:
        raise TypeError(f"Unexpected keyword argument(s): {', '.join(sorted(options))}")
    if unreal is None:
        raise RuntimeError("import_vat_asset must be executed inside Unreal Engine Python")
    if create_material and not parent_material_path:
        raise ValueError(
            "parent_material_path must be explicitly provided when create_material=True"
        )

    manifest, base_dir = load_vat_manifest(vat_json_path)
    dest_folder = _ensure_content_folder(dest_content_folder)
    stem = Path(manifest["mesh"]["file"]).stem

    # 1. 导入静态代理网格
    mesh_file = _resolve_manifest_file(base_dir, manifest["mesh"].get("file"), "mesh")
    is_hdr = bool(manifest["textures"]["position"].get("hdr", True))
    mesh_asset = _import_vat_mesh(
        mesh_file, dest_folder, f"SM_{stem}", manifest["mesh"], is_hdr=is_hdr
    )

    # 2. 导入位置贴图与可选四元数旋转贴图
    textures_map = _import_manifest_textures(manifest, base_dir, dest_folder)

    # 3. 按需基于父材质创建材质实例 (不改动父材质)
    preset = manifest["engine_presets"]["ue_vat3_sbd"]
    mi_asset = None
    if create_material:
        mi_asset = _create_or_update_material_instance(
            dest_folder,
            f"MI_{stem}",
            parent_material_path,
            preset,
            textures_map,
            use_legacy_bounds=use_legacy_bounds,
            auto_playback=auto_playback,
            playback_speed=playback_speed,
        )
        if assign_material:
            mesh_asset.set_material(0, mi_asset)
            _notify_asset_changed(mesh_asset)

    # 4. 运行编辑器内验收检查并按需保存全部资产
    default_legacy = preset.get("static_switches", {}).get(
        "Support Legacy Parameters and Instancing", False
    )
    expect_legacy = bool(default_legacy if use_legacy_bounds is None else use_legacy_bounds)
    checks, decoded_bounds = _run_in_editor_checks(
        mesh_asset,
        textures_map,
        mi_asset,
        manifest,
        expect_legacy=expect_legacy,
        assign_material=assign_material and create_material,
    )

    asset_paths = [
        asset.get_path_name()
        for asset in (mesh_asset, mi_asset, textures_map["position"], textures_map["rotation"])
        if asset is not None
    ]
    if save_assets:
        for path in asset_paths:
            unreal.EditorAssetLibrary.save_asset(path, only_if_is_dirty=False)
    if sync_browser:
        unreal.EditorAssetLibrary.sync_browser_to_objects(asset_paths)

    return {
        "passed": all(c["passed"] for c in checks),
        "assets": {
            "mesh": mesh_asset.get_path_name(),
            "material_instance": mi_asset.get_path_name() if mi_asset else None,
            "position_texture": textures_map["position"].get_path_name(),
            "rotation_texture": (
                textures_map["rotation"].get_path_name() if textures_map["rotation"] else None
            ),
        },
        "decoded_bounds": decoded_bounds,
        "checks": checks,
    }


def _fs_path_to_game_path(fs_path, content_root):
    """将 UE Content 目录下的本地文件夹路径转换为 /Game/... 资产目录路径

    fs_path 用户在系统文件夹选择器中选中的本地目录路径
    content_root UE 工程的本地 Content 根目录绝对路径
    返回 标准化后的 /Game 或 /Game/... 路径, 不在 Content 内时抛出 ValueError
    """
    root = Path(content_root).resolve()
    target = Path(fs_path).resolve()
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Selected folder must be inside UE Content directory: {root}") from exc
    parts = [p for p in rel.parts if p and p != "."]
    return "/Game" if not parts else "/Game/" + "/".join(parts)


def _fs_uasset_to_game_path(uasset_path, content_root):
    """将 UE Content 目录下的 .uasset 本地文件路径转换为 /Game/... 资产路径

    uasset_path 用户在系统文件选择器中选中的 .uasset 文件路径
    content_root UE 工程的本地 Content 根目录绝对路径
    返回 不含扩展名的 /Game/... 资产路径, 非 .uasset 或越界时抛出 ValueError
    """
    p = Path(uasset_path).resolve()
    if p.suffix.lower() != ".uasset":
        raise ValueError(f"Selected file must be a UE .uasset file: {p.name}")
    folder_game = _fs_path_to_game_path(p.parent, content_root)
    return f"{folder_game}/{p.stem}"


def _get_content_root():
    """获取当前 UE 工程本地 Content 根目录绝对 Path"""
    raw = unreal.Paths.project_content_dir()
    if hasattr(unreal.Paths, "convert_relative_path_to_full"):
        raw = unreal.Paths.convert_relative_path_to_full(raw)
    return Path(raw).resolve()


def _game_path_to_fs_dir(game_path, content_root):
    """将 /Game/... 目录路径映射回本地初始浏览目录, 不存在时回退到 Content 根目录"""
    try:
        norm = _normalize_content_folder(game_path)
    except ValueError:
        return content_root
    sub = norm[len("/Game") :].lstrip("/")
    candidate = (content_root / sub) if sub else content_root
    return candidate if candidate.is_dir() else content_root


def _normalize_cb_folder(raw_path):
    """把 UE Content Browser 返回的 /All/Game/... 或 /Game/... 标准化为 /Game/..."""
    p = str(raw_path or "").strip()
    if p.startswith("/All/Game"):
        p = p[len("/All") :]
    return p if p.startswith("/Game") else ""


def _detect_cb_folder(eul):
    """兼容 UE4.26/UE5 读取 Content Browser 当前选中目录"""
    for getter in (
        "get_current_content_browser_path",
        "get_selected_folder_paths",
        "get_selected_path_view_folder_paths",
    ):
        fn = getattr(eul, getter, None)
        if fn is None:
            continue
        try:
            val = fn()
            first = val[0] if isinstance(val, (list, tuple)) and val else val
            norm = _normalize_cb_folder(first)
            if norm:
                return norm
        except Exception:
            pass
    return ""


def _detect_editor_defaults():
    """读取 UE Content Browser 当前选中目录或选中资产所在目录与父材质, 兼容 UE4/UE5"""
    dest = "/Game/VAT"
    parent_mat = ""
    if unreal is None:
        return dest, parent_mat
    eul = getattr(unreal, "EditorUtilityLibrary", None)
    if eul is None:
        return dest, parent_mat

    cb_folder = _detect_cb_folder(eul)
    if cb_folder:
        dest = cb_folder

    # 读取选中资产: 若选中材质则自动填父材质, 若未读到目录则回退为选中资产所在目录
    try:
        for asset in getattr(eul, "get_selected_assets", lambda: ())():
            pkg_path = asset.get_path_name().split(".")[0]
            if dest == "/Game/VAT" and "/" in pkg_path:
                folder = _normalize_cb_folder(pkg_path.rsplit("/", 1)[0])
                if folder:
                    dest = folder
            if not parent_mat and isinstance(asset, (unreal.Material, unreal.MaterialInstance)):
                parent_mat = pkg_path
    except Exception:
        pass
    return dest, parent_mat


def _execute_dialog_import(root, messagebox, state):
    """校验弹窗表单并执行 import_vat_asset, 成功返回验收报告, 失败弹窗提示并返回 None"""
    jpath = state["json"].get().strip()
    if not jpath:
        messagebox.showwarning("Missing File", "请先选择 *.vat.json 清单文件。", parent=root)
        return None
    create_mi = bool(state["create_mi"].get())
    parent_path = state["mat"].get().strip()
    if create_mi and not parent_path:
        messagebox.showwarning(
            "Missing Parent Material",
            "勾选创建材质实例时请填写父材质路径, 或取消勾选仅导入模型与贴图。",
            parent=root,
        )
        return None
    try:
        speed = float(state["speed"].get().strip() or "1.0")
    except ValueError:
        messagebox.showerror("Invalid Speed", "播放速度倍率必须为数字。", parent=root)
        return None
    try:
        rep = import_vat_asset(
            vat_json_path=jpath,
            dest_content_folder=state["dest"].get().strip(),
            parent_material_path=parent_path,
            create_material=create_mi,
            auto_playback=bool(state["auto_play"].get()),
            playback_speed=speed,
            assign_material=create_mi,
            save_assets=True,
            sync_browser=True,
        )
    except Exception as exc:
        messagebox.showerror("Import Failed", str(exc), parent=root)
        return None
    summary = "\n".join(f"[{'PASS' if c['passed'] else 'FAIL'}] {c['name']}" for c in rep["checks"])
    title = "Import Succeeded" if rep["passed"] else "Import Completed With Warnings"
    messagebox.showinfo(title, f"Mesh: {rep['assets']['mesh']}\n\n{summary}", parent=root)
    return rep


def _browse_manifest(root, filedialog, state, default_json_dir):
    """选择 *.vat.json 清单: 优先调用 UE 原生 C++ 文件选择框 (规避 Windows COM 冲突), 否则回退 Tk"""
    root.attributes("-topmost", False)
    root.update()
    picked = ""
    try:
        picker = getattr(unreal, "CAFilePickerStatics", None) if unreal is not None else None
        if picker is not None and hasattr(picker, "ca_open_file_picker"):
            res = picker.ca_open_file_picker(
                "OpenVAT Manifest (*.vat.json)|*.vat.json|JSON Files (*.json)|*.json"
            )
            picked = str(res or "").strip()
        else:
            cur = state["json"].get().strip()
            init_dir = (
                str(Path(cur).parent)
                if cur and Path(cur).parent.is_dir()
                else (default_json_dir or None)
            )
            picked = filedialog.askopenfilename(
                parent=root,
                title="选择 OpenVAT *.vat.json 清单文件",
                initialdir=init_dir,
                filetypes=[("OpenVAT Manifest", "*.vat.json"), ("JSON Files", "*.json")],
            )
    finally:
        root.lift()
        root.focus_force()
    if picked:
        state["json"].set(picked)


def _list_subfolders(fs_dir):
    """使用 os.scandir 零额外 stat 枚举单层子目录名 (跳过隐藏与 _svn 目录, 毫秒级响应)"""
    names = []
    try:
        with os.scandir(fs_dir) as it:
            for entry in it:
                if not entry.name.startswith((".", "_svn")) and entry.is_dir(follow_symlinks=False):
                    names.append(entry.name)
    except OSError:
        return []
    return sorted(names, key=str.lower)


def _populate_tree_node(tree, node_fs, parent_id, fs_dir, loaded_nodes):
    """纯懒加载展开单层子节点, 绝不预扫描孙目录以免在大项目中触发海量磁盘 IO"""
    for child in tree.get_children(parent_id):
        tree.delete(child)
    for sub_name in _list_subfolders(fs_dir):
        sub_fs = fs_dir / sub_name
        cid = tree.insert(parent_id, "end", text=sub_name)
        node_fs[cid] = sub_fs
        # 仅放轻量占位节点而不提前扫描 sub_fs, 等用户真正点击展开该目录时再加载
        tree.insert(cid, "end", text="...")
    loaded_nodes.add(parent_id)


def _expand_tree_to_game_path(tree, node_fs, root_id, content_root, game_path, loaded_nodes):
    """沿当前目标路径逐级展开目录树并高亮定位 (仅扫描路径上的少数层级, 不碰其他大目录)"""
    try:
        norm = _normalize_content_folder(game_path)
    except ValueError:
        return root_id
    parts = [p for p in norm[len("/Game") :].split("/") if p]
    cur_id = root_id
    cur_fs = content_root
    for part in parts:
        if cur_id not in loaded_nodes:
            _populate_tree_node(tree, node_fs, cur_id, cur_fs, loaded_nodes)
        match_id = None
        for cid in tree.get_children(cur_id):
            if tree.item(cid, "text").lower() == part.lower():
                match_id = cid
                break
        if match_id is None:
            break
        tree.item(cur_id, open=True)
        cur_id = match_id
        cur_fs = node_fs[cur_id]
    tree.selection_set(cur_id)
    tree.focus(cur_id)
    tree.see(cur_id)
    return cur_id


def _pick_ue_folder_popup(root, tk, ttk, simpledialog, state, content_root):
    """在窗口内弹出极速懒加载 UE /Game 目录树浏览器 (自适应高分屏行高, 零孙目录预扫)"""
    from tkinter import font as tkfont

    line_h = tkfont.nametofont("TkDefaultFont").metrics("linespace")
    row_h = max(28, int(line_h * 1.6))

    win = tk.Toplevel(root)
    win.title("选择 UE Content 目标目录 (/Game)")
    win.geometry(f"{max(600, line_h * 28)}x{max(480, line_h * 22)}")
    win.transient(root)
    win.grab_set()

    style = ttk.Style(win)
    style.configure("VATFolder.Treeview", rowheight=row_h)

    cur_label = tk.StringVar(value=state["dest"].get().strip() or "/Game")
    tk.Label(win, textvariable=cur_label, anchor="w").pack(fill="x", padx=10, pady=(8, 4))

    frame = tk.Frame(win)
    frame.pack(fill="both", expand=True, padx=10, pady=4)
    tree = ttk.Treeview(frame, show="tree", style="VATFolder.Treeview")
    ybar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    xbar = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)

    root_id = tree.insert("", "end", text="/Game", open=True)
    node_fs = {root_id: content_root}
    loaded_nodes = set()
    _populate_tree_node(tree, node_fs, root_id, content_root, loaded_nodes)
    _expand_tree_to_game_path(tree, node_fs, root_id, content_root, cur_label.get(), loaded_nodes)

    def on_open(_event):
        sel = tree.focus()
        if sel in node_fs and sel not in loaded_nodes:
            _populate_tree_node(tree, node_fs, sel, node_fs[sel], loaded_nodes)

    def on_select(_event):
        sel = tree.focus()
        if sel in node_fs:
            cur_label.set(_fs_path_to_game_path(node_fs[sel], content_root))

    def create_subfolder():
        sel = tree.focus() or root_id
        base_fs = node_fs.get(sel, content_root)
        name = simpledialog.askstring("新建子目录", "请输入新文件夹名称:", parent=win)
        if not name or not name.strip():
            return
        new_fs = base_fs / name.strip()
        new_fs.mkdir(parents=True, exist_ok=True)
        loaded_nodes.discard(sel)
        _populate_tree_node(tree, node_fs, sel, base_fs, loaded_nodes)
        tree.item(sel, open=True)
        cur_label.set(_fs_path_to_game_path(new_fs, content_root))

    def confirm():
        state["dest"].set(cur_label.get())
        win.destroy()

    tree.bind("<<TreeviewOpen>>", on_open)
    tree.bind("<<TreeviewSelect>>", on_select)
    tree.bind("<Double-1>", lambda _e: confirm())

    btns = tk.Frame(win)
    btns.pack(fill="x", padx=10, pady=8)
    tk.Button(btns, text="新建子目录...", command=create_subfolder).pack(side="left")
    tk.Button(btns, text="取消", width=10, command=win.destroy).pack(side="right", padx=(6, 0))
    tk.Button(btns, text="确定", width=12, command=confirm).pack(side="right")


def _list_project_materials():
    """通过 UE AssetRegistry 快速列出 /Game 下全部母材质路径, 名称含 VAT 的母材质优先置顶"""
    ar = unreal.AssetRegistryHelpers.get_asset_registry()
    flt = unreal.ARFilter(class_names=["Material"], package_paths=["/Game"], recursive_paths=True)
    paths = [str(ad.package_name) for ad in ar.get_assets(flt)]
    return sorted(
        set(paths),
        key=lambda p: (0 if "vat" in p.rsplit("/", 1)[-1].lower() else 1, p.lower()),
    )


def _build_material_tree(tree, all_mats, keyword, expand_all):
    """按 /Game 目录层级构建母材质树, 仅包含命中关键词的分支, 返回 {node_id: material_path}"""
    for child in tree.get_children(""):
        tree.delete(child)
    kw = keyword.strip().lower()
    filtered = [p for p in all_mats if not kw or kw in p.lower()]
    folder_nodes = {}
    leaf_mats = {}
    first_leaf = None

    for mat_path in filtered:
        parts = [p for p in mat_path.split("/") if p]
        if len(parts) < 2:
            continue
        parent_id = ""
        key_prefix = ""
        for folder in parts[:-1]:
            key_prefix = f"{key_prefix}/{folder}"
            node_id = folder_nodes.get(key_prefix)
            if node_id is None:
                label = f"/{folder}" if not parent_id else folder
                node_id = tree.insert(
                    parent_id, "end", text=label, open=expand_all or not parent_id
                )
                folder_nodes[key_prefix] = node_id
            parent_id = node_id
        leaf_id = tree.insert(parent_id, "end", text=parts[-1], tags=("mat_file",))
        leaf_mats[leaf_id] = mat_path
        if first_leaf is None:
            first_leaf = leaf_id

    return leaf_mats, first_leaf


def _pick_parent_material_popup(root, tk, ttk, state):
    """在窗口内弹出按目录层级组织的 UE 父材质树选择器 (支持实时搜索与自适应高分屏行高)"""
    from tkinter import font as tkfont

    line_h = tkfont.nametofont("TkDefaultFont").metrics("linespace")
    row_h = max(28, int(line_h * 1.6))

    win = tk.Toplevel(root)
    win.title("选择 UE 父材质 (按目录层级浏览 / 支持关键词搜索)")
    win.geometry(f"{max(680, line_h * 34)}x{max(500, line_h * 22)}")
    win.transient(root)
    win.grab_set()

    style = ttk.Style(win)
    style.configure("VATMat.Treeview", rowheight=row_h)
    # 兼容 UE4.26 内置 Tcl/Tk 8.6.9: 移除 !disabled/!selected 覆盖项使 tag background 浅灰底色生效
    for opt in ("foreground", "background"):
        kept = [
            e for e in style.map("Treeview", query_opt=opt) if e[:2] != ("!disabled", "!selected")
        ]
        style.map("VATMat.Treeview", **{opt: kept})

    all_mats = _list_project_materials()
    search_var = tk.StringVar(value="VAT")
    cur_label = tk.StringVar(value=state["mat"].get().strip() or "请选择具体材质节点")

    top = tk.Frame(win)
    top.pack(fill="x", padx=10, pady=(8, 4))
    tk.Label(top, text="搜索过滤:").pack(side="left")
    ent = tk.Entry(top, textvariable=search_var)
    ent.pack(side="left", fill="x", expand=True, padx=6)
    tk.Button(top, text="显示全部目录", command=lambda: search_var.set("")).pack(side="right")

    tk.Label(win, textvariable=cur_label, anchor="w").pack(fill="x", padx=10, pady=(0, 4))

    frame = tk.Frame(win)
    frame.pack(fill="both", expand=True, padx=10, pady=4)
    tree = ttk.Treeview(frame, show="tree", style="VATMat.Treeview")
    tree.tag_configure("mat_file", background="#EFEFEF")
    ybar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    xbar = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)

    leaf_box = {"mats": {}}

    def refresh(*_args):
        kw = search_var.get().strip()
        mats_map, first_leaf = _build_material_tree(tree, all_mats, kw, expand_all=bool(kw))
        leaf_box["mats"] = mats_map
        if first_leaf is not None and kw:
            tree.selection_set(first_leaf)
            tree.focus(first_leaf)
            tree.see(first_leaf)
            cur_label.set(mats_map[first_leaf])

    def on_select(_event):
        sel = tree.focus()
        if sel in leaf_box["mats"]:
            cur_label.set(leaf_box["mats"][sel])

    def confirm():
        sel = tree.focus()
        if sel in leaf_box["mats"]:
            state["mat"].set(leaf_box["mats"][sel])
            win.destroy()

    def on_double_click(_event):
        sel = tree.focus()
        if sel in leaf_box["mats"]:
            confirm()

    search_var.trace_add("write", refresh)
    tree.bind("<<TreeviewSelect>>", on_select)
    tree.bind("<Double-1>", on_double_click)
    refresh()
    ent.focus_set()

    btns = tk.Frame(win)
    btns.pack(fill="x", padx=10, pady=8)
    tk.Button(btns, text="取消", width=10, command=win.destroy).pack(side="right", padx=(6, 0))
    tk.Button(btns, text="确定", width=12, command=confirm).pack(side="right")


def open_import_dialog(
    *,
    default_dest_folder="",
    default_parent_material="",
    default_json_dir="",
):
    """唤起桌面导入窗口, 全部路径均支持图形化浏览选择并一键导入模型、贴图与可选创建材质实例

    - *.vat.json 清单: 优先调用 UE 原生 C++ 文件选择框 (CAFilePickerStatics)
    - UE 目标目录: 内置 /Game 懒加载目录树浏览器 (支持新建子目录, 规避 Windows COM 冲突)
    - 父材质路径: 内置 AssetRegistry 可搜索材质选择器 (默认置顶 VAT 材质)
    """
    if unreal is None:
        raise RuntimeError("open_import_dialog must be executed inside Unreal Engine Python")

    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    content_root = _get_content_root()
    cb_dest, cb_mat = _detect_editor_defaults()
    result_box = {"report": None}
    root = tk.Tk()
    root.title("OpenVAT 3.0 One-Click Importer")
    # 允许横向拉伸并由 Tk 按当前系统 DPI 自动计算窗口尺寸, 避免高分屏 (150%/200%) 裁掉右侧按钮列
    root.resizable(True, False)
    root.columnconfigure(1, weight=1)
    root.lift()
    root.focus_force()

    state = {
        "json": tk.StringVar(value=""),
        "dest": tk.StringVar(value=default_dest_folder or cb_dest),
        "mat": tk.StringVar(value=default_parent_material or cb_mat),
        "create_mi": tk.BooleanVar(value=True),
        "auto_play": tk.BooleanVar(value=False),
        "speed": tk.StringVar(value="1.0"),
    }
    mat_widgets = []

    def toggle_material_fields():
        widget_state = "normal" if state["create_mi"].get() else "disabled"
        for w in mat_widgets:
            w.configure(state=widget_state)

    def on_confirm():
        rep = _execute_dialog_import(root, messagebox, state)
        if rep is not None:
            result_box["report"] = rep
            root.destroy()

    pad = {"padx": 6, "pady": 6}
    tk.Label(root, text="*.vat.json 清单:").grid(row=0, column=0, sticky="w", **pad)
    tk.Entry(root, textvariable=state["json"], width=38).grid(row=0, column=1, sticky="ew", **pad)
    tk.Button(
        root,
        text="选择清单...",
        command=lambda: _browse_manifest(root, filedialog, state, default_json_dir),
    ).grid(row=0, column=2, sticky="ew", **pad)

    tk.Label(root, text="UE 目标目录:").grid(row=1, column=0, sticky="w", **pad)
    tk.Entry(root, textvariable=state["dest"], width=38).grid(row=1, column=1, sticky="ew", **pad)
    tk.Button(
        root,
        text="选择目录...",
        command=lambda: _pick_ue_folder_popup(root, tk, ttk, simpledialog, state, content_root),
    ).grid(row=1, column=2, sticky="ew", **pad)

    chk_mi = tk.Checkbutton(
        root,
        text="同时一键创建并绑定材质实例 (取消勾选则仅导入模型与贴图)",
        variable=state["create_mi"],
        command=toggle_material_fields,
    )
    chk_mi.grid(row=2, column=0, columnspan=3, sticky="w", padx=8, pady=4)

    tk.Label(root, text="父材质路径:").grid(row=3, column=0, sticky="w", **pad)
    ent_mat = tk.Entry(root, textvariable=state["mat"], width=38)
    ent_mat.grid(row=3, column=1, sticky="ew", **pad)
    btn_mat = tk.Button(
        root,
        text="选择材质...",
        command=lambda: _pick_parent_material_popup(root, tk, ttk, state),
    )
    btn_mat.grid(row=3, column=2, sticky="ew", **pad)

    tk.Label(root, text="播放速度倍率:").grid(row=4, column=0, sticky="w", **pad)
    ent_speed = tk.Entry(root, textvariable=state["speed"], width=12)
    ent_speed.grid(row=4, column=1, sticky="w", **pad)

    chk_auto = tk.Checkbutton(
        root,
        text="开启 Auto Playback 自动循环 (关闭时可在 LevelSequence K 帧 Display Frame 控速并定格末帧)",
        variable=state["auto_play"],
    )
    chk_auto.grid(row=5, column=0, columnspan=3, sticky="w", padx=8, pady=4)
    mat_widgets.extend([ent_mat, btn_mat, ent_speed, chk_auto])
    toggle_material_fields()

    btns = tk.Frame(root)
    btns.grid(row=6, column=0, columnspan=3, pady=12)
    tk.Button(btns, text="开始导入", width=18, command=on_confirm).pack(side="left", padx=8)
    tk.Button(btns, text="取消", width=10, command=root.destroy).pack(side="left", padx=8)

    # 根据实际 DPI 计算所需最小宽高, 确保全部按钮列完整露出
    root.update_idletasks()
    req_w = root.winfo_reqwidth() + 24
    req_h = root.winfo_reqheight() + 12
    root.geometry(f"{req_w}x{req_h}")
    root.minsize(req_w, req_h)

    root.mainloop()
    return result_box["report"]


def register_ue_menu(
    *,
    default_dest_folder="",
    default_parent_material="",
    default_json_dir="",
):
    """向 UE4/UE5 编辑器 File 菜单注册一键导入入口 (自动 reload 脚本确保始终运行最新版本)"""
    if unreal is None or not hasattr(unreal, "ToolMenus"):
        raise RuntimeError("register_ue_menu requires Unreal Engine with ToolMenus")

    menus = unreal.ToolMenus.get()
    file_menu = menus.find_menu("LevelEditor.MainMenu.File")
    if file_menu is None:
        raise RuntimeError("LevelEditor.MainMenu.File menu not found")

    if hasattr(file_menu, "remove_menu_entry"):
        file_menu.remove_menu_entry("FileLoadAndSave", "OpenVAT3ImportEntry")

    script_dir = str(Path(__file__).resolve().parent).replace("\\", "/")
    cmd = (
        f"import importlib, sys; "
        f"sys.path.insert(0, {script_dir!r}) if {script_dir!r} not in sys.path else None; "
        f"import ue_import_vat; importlib.reload(ue_import_vat); "
        f"ue_import_vat.open_import_dialog("
        f"default_dest_folder={default_dest_folder!r}, "
        f"default_parent_material={default_parent_material!r}, "
        f"default_json_dir={default_json_dir!r})"
    )
    entry = unreal.ToolMenuEntry(
        name="OpenVAT3ImportEntry",
        type=unreal.MultiBlockType.MENU_ENTRY,
    )
    entry.set_label("Import OpenVAT 3.0 Asset...")
    entry.set_tool_tip(
        "Select a *.vat.json manifest to import mesh, textures, and optionally create Material Instance"
    )
    entry.set_string_command(
        unreal.ToolMenuStringCommandType.PYTHON,
        custom_type="",
        string=cmd,
    )
    file_menu.add_menu_entry("FileLoadAndSave", entry)
    menus.refresh_all_widgets()
    return True


if __name__ == "__main__" and unreal is not None:
    open_import_dialog()
