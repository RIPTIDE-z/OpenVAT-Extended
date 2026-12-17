# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RIPTIDEz

"""VAT 编码协议注册表 - 统一管理 OpenVAT 与 UE VAT 3.0 等可插拔编码协议"""

from . import openvat, ue_vat3_sbd

# 已注册的编码协议映射: 键为 protocol ID, 值为提供 plan_layout 与 encode 的协议模块
PROFILES = {
    "openvat": openvat,
    "ue_vat3_sbd": ue_vat3_sbd,
}


def get_profile(protocol="openvat"):
    """按协议标识查找已注册的编码协议模块

    protocol 协议 ID, 支持 "openvat"、"ue_vat3_sbd"
    返回 对应协议模块, 未知协议时抛 KeyError
    """
    if protocol not in PROFILES:
        raise KeyError(f"Unknown VAT encoding protocol: {protocol!r}")
    return PROFILES[protocol]
