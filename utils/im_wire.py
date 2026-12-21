"""抖音 PC 私信协议的最小 protobuf 编解码工具。"""

from __future__ import annotations

import json
import random
from typing import Any

from utils.fingerprint import get_profile


class IMWireError(RuntimeError):
    """私信协议数据格式错误。"""


def _varint(value: int) -> bytes:
    value = int(value)
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field(field: int, payload: bytes, wire_type: int = 2) -> bytes:
    return _varint((int(field) << 3) | wire_type) + payload


def pb_int(field: int, value: int, *, always: bool = False) -> bytes:
    if not always and int(value) == 0:
        return b""
    return _field(field, _varint(value), 0)


def pb_str(field: int, value: str, *, always: bool = False) -> bytes:
    data = str(value).encode("utf-8")
    if not always and not data:
        return b""
    return _field(field, _varint(len(data)) + data, 2)


def pb_bytes(field: int, value: bytes, *, always: bool = False) -> bytes:
    if not always and not value:
        return b""
    return _field(field, _varint(len(value)) + value, 2)


def pb_msg(field: int, value: bytes) -> bytes:
    return pb_bytes(field, value)


def _header_entry(key: str, value: str) -> bytes:
    return pb_str(1, key) + pb_str(2, value)


def build_im_envelope(command: int, inbox_type: int, body: bytes) -> bytes:
    """构造 PC 私信接口的通用请求包。"""
    profile = get_profile()
    user_agent = profile["ua"]
    headers = [
        ("session_aid", "6383"),
        ("session_did", "0"),
        ("app_name", "douyin_pc"),
        ("priority_region", "cn"),
        ("user_agent", user_agent),
        ("cookie_enabled", "true"),
        ("browser_language", "zh-CN"),
        ("browser_platform", profile["platform"]),
        ("browser_name", "Mozilla"),
        ("browser_version", user_agent.replace("Mozilla/", "", 1)),
        ("browser_online", "true"),
        ("screen_width", str(profile["screen_width"])),
        ("screen_height", str(profile["screen_height"])),
        ("referer", "https://www.douyin.com/jingxuan"),
        ("timezone_name", "Asia/Shanghai"),
        ("deviceId", "0"),
        ("is-retry", "0"),
    ]
    wrapped = pb_msg(command, body)
    parts = [
        pb_int(1, command, always=True),
        pb_int(2, random.randint(10000, 11000), always=True),
        pb_str(3, "0.1.8"),
        pb_int(5, 3, always=True),
        pb_int(6, inbox_type, always=True),
        pb_str(7, "0d50935:feat/pc-im-group"),
        pb_msg(8, wrapped),
        pb_str(9, "0"),
        pb_str(11, "douyin_pc"),
        pb_str(14, "360000"),
        *(pb_msg(15, _header_entry(key, value)) for key, value in headers),
        pb_int(18, 1, always=True),
        pb_str(21, "douyin_web"),
        pb_str(22, "web_sdk"),
    ]
    return b"".join(parts)


def parse_proto(data: bytes) -> dict[int, Any]:
    """将 protobuf 二进制数据解析为字段编号到值的映射。"""
    result: dict[int, Any] = {}
    offset = 0
    size = len(data)
    while offset < size:
        tag, offset = _read_varint(data, offset)
        field = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
        elif wire_type == 1:
            end = offset + 8
            if end > size:
                raise IMWireError("fixed64 数据不完整")
            value = int.from_bytes(data[offset:end], "little")
            offset = end
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            end = offset + length
            if end > size:
                raise IMWireError("length-delimited 数据不完整")
            value = data[offset:end]
            offset = end
        elif wire_type == 5:
            end = offset + 4
            if end > size:
                raise IMWireError("fixed32 数据不完整")
            value = int.from_bytes(data[offset:end], "little")
            offset = end
        else:
            raise IMWireError(f"不支持的 protobuf wire type: {wire_type}")
        previous = result.get(field)
        if previous is None:
            result[field] = value
        elif isinstance(previous, list):
            previous.append(value)
        else:
            result[field] = [previous, value]
    return result


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(data):
        current = data[offset]
        offset += 1
        value |= (current & 0x7F) << shift
        if current < 0x80:
            return value, offset
        shift += 7
        if shift >= 70:
            break
    raise IMWireError("varint 数据不完整")


def first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def nested(message: dict[int, Any], field: int) -> dict[int, Any] | None:
    value = first(message.get(field))
    if not isinstance(value, bytes):
        return None
    try:
        return parse_proto(value)
    except IMWireError:
        return None


def as_int(message: dict[int, Any], field: int, default: int = 0) -> int:
    value = first(message.get(field))
    if isinstance(value, int):
        return value
    if isinstance(value, bytes):
        try:
            return int(value.decode("utf-8"))
        except (TypeError, ValueError, UnicodeDecodeError):
            return default
    return default


def as_text(message: dict[int, Any], field: int, default: str = "") -> str:
    value = first(message.get(field))
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    return default


def parse_content(raw_content: str) -> Any:
    if not raw_content:
        return None
    try:
        return json.loads(raw_content)
    except (TypeError, ValueError, json.JSONDecodeError):
        return raw_content


def parse_im_response(data: bytes, command: int) -> dict[int, Any]:
    """解析通用私信响应，并返回指定 command 的响应体。"""
    envelope = parse_proto(data)
    error_code = as_int(envelope, 3)
    error_message = as_text(envelope, 4)
    if error_code:
        raise IMWireError(f"私信接口错误 {error_code}: {error_message}")
    body = nested(envelope, 6)
    if body is None:
        raise IMWireError("私信响应缺少 body")
    command_body = nested(body, command)
    if command_body is None:
        raise IMWireError(f"私信响应缺少 command={command} 的数据")
    return command_body


def parse_chat_message(raw: bytes) -> dict[str, Any]:
    message = parse_proto(raw)
    raw_content = as_text(message, 8)
    return {
        "conversation_id": as_text(message, 1),
        "conversation_type": as_int(message, 2),
        "server_message_id": as_int(message, 3),
        "index_in_conversation": as_int(message, 4),
        "conversation_short_id": as_int(message, 5),
        "message_type": as_int(message, 6),
        "sender_uid": as_int(message, 7),
        "sender_sec_uid": as_text(message, 14),
        "timestamp_ms": as_int(message, 10),
        "content": parse_content(raw_content),
        "content_raw": raw_content,
    }
