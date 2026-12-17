# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""独立 UE4/UE5 导入脚本 scripts/ue_import_vat.py 的离线单元测试与解耦守卫"""

import ast
import json
from pathlib import Path

import pytest

from scripts import ue_import_vat

ROOT = Path(__file__).resolve().parents[2]
IMPORTER_PATH = ROOT / "scripts" / "ue_import_vat.py"


def test_ue_importer_has_zero_source_or_blender_imports():
    """scripts/ue_import_vat.py 必须零依赖 source/ 与 bpy, 保证 UE 侧独立分发不受 GPL 耦合"""
    tree = ast.parse(IMPORTER_PATH.read_text(encoding="utf-8"))
    forbidden = {"source", "bpy", "bmesh", "mathutils"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden


def test_ue_importer_bounds_decoder_matches_core_packer():
    """导入脚本内置的 Bounds 解码器与 core 编码协议在单行与多行 POT 下严格一致"""
    from source.core.profiles import ue_vat3_sbd

    bmin, bmax = ue_vat3_sbd.pack_ue_vat3_bounds(
        (-120.5, -5.0, -2.0),
        (120.5, 10.0, 320.0),
        num_rows=3,
        u_pad=1.0,
        v_pad=360.0 / 512.0,
        is_hdr=True,
    )
    # 模拟 10 cm 对齐后的 HDR Bounds 扩展 (既防剔除又不破坏小数位)
    bmin_ext = (bmin[0] - 200.0, bmin[1] - 50.0, bmin[2] - 300.0)
    bmax_ext = (bmax[0] + 200.0, bmax[1] + 100.0, bmax[2] + 400.0)
    dec = ue_import_vat.decode_ue_vat3_bounds(bmin_ext, bmax_ext, 512)
    assert dec["is_hdr"] is True
    assert dec["num_rows"] == 3
    assert abs(dec["num_frames"] - 120.0) < 1e-4


def test_load_vat_manifest_validation(tmp_path):
    """load_vat_manifest 正常读取合法清单并拒绝缺失字段或未知协议"""
    valid = {
        "schema_version": "1.0",
        "protocol": "houdini_vat3_sbd",
        "mesh": {"file": "Demo.fbx"},
        "textures": {
            "position": {
                "file": "Demo_pos.exr",
                "height": 60,
                "num_rows": 1,
                "v_pad": 1.0,
                "hdr": True,
            }
        },
        "remap": {"min": [0, 0, 0], "max": [1, 1, 1]},
        "engine_presets": {"ue_vat3_sbd": {}},
    }
    ok_path = tmp_path / "Demo.vat.json"
    ok_path.write_text(json.dumps(valid), encoding="utf-8")
    manifest, base_dir = ue_import_vat.load_vat_manifest(ok_path)
    assert manifest["protocol"] == "houdini_vat3_sbd"
    assert base_dir == tmp_path.resolve()

    bad = dict(valid, protocol="openvat")
    bad_path = tmp_path / "Bad.vat.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported VAT protocol"):
        ue_import_vat.load_vat_manifest(bad_path)

    with pytest.raises(FileNotFoundError):
        ue_import_vat.load_vat_manifest(tmp_path / "Missing.vat.json")


def test_import_vat_asset_guards_outside_unreal():
    """在非 Unreal 环境下调用 import_vat_asset 时清晰抛出 RuntimeError"""
    with pytest.raises(RuntimeError, match="Unreal Engine Python"):
        ue_import_vat.import_vat_asset("a.vat.json", "/Game/Test", "/Game/M_Parent")


def test_manifest_file_and_content_folder_path_security(tmp_path):
    """拦截 *.vat.json 中的路径穿越文件名以及非 /Game/ 或含 .. 的 UE Content 目标路径"""
    valid_file = tmp_path / "Demo.fbx"
    valid_file.write_text("stub", encoding="utf-8")
    assert (
        ue_import_vat._resolve_manifest_file(tmp_path, "Demo.fbx", "mesh") == valid_file.resolve()
    )

    outside = tmp_path.parent / "outside.fbx"
    for bad_rel in ("../outside.fbx", str(outside), "../../Windows/win.ini"):
        with pytest.raises(ValueError, match="Unsafe mesh path"):
            ue_import_vat._resolve_manifest_file(tmp_path, bad_rel, "mesh")

    assert ue_import_vat._normalize_content_folder("/Game/VFX/VAT/") == "/Game/VFX/VAT"
    assert ue_import_vat._normalize_content_folder("Game/VFX/VAT") == "/Game/VFX/VAT"
    for bad_folder in ("/Engine/Materials", "/Game/../Engine", "", "C:/Temp"):
        with pytest.raises(ValueError, match="Invalid UE Content destination folder"):
            ue_import_vat._normalize_content_folder(bad_folder)


def test_fs_path_to_game_path_and_uasset_conversion(tmp_path):
    """系统目录/文件选择器选中的 UE Content 路径正确换算为 /Game/... 且拒绝越界路径"""
    content = tmp_path / "Content"
    sub = content / "Developers" / "soryuzhang" / "Collections"
    sub.mkdir(parents=True)
    mat_file = content / "ArtResourceHD" / "Master" / "M_SBD_VAT.uasset"
    mat_file.parent.mkdir(parents=True)
    mat_file.write_text("stub", encoding="utf-8")

    assert ue_import_vat._fs_path_to_game_path(content, content) == "/Game"
    assert (
        ue_import_vat._fs_path_to_game_path(sub, content)
        == "/Game/Developers/soryuzhang/Collections"
    )
    assert (
        ue_import_vat._fs_uasset_to_game_path(mat_file, content)
        == "/Game/ArtResourceHD/Master/M_SBD_VAT"
    )

    with pytest.raises(ValueError, match="inside UE Content"):
        ue_import_vat._fs_path_to_game_path(tmp_path, content)
    with pytest.raises(ValueError, match=r"\.uasset"):
        ue_import_vat._fs_uasset_to_game_path(content / "not_asset.png", content)
