"""The messages of a Feishu long connection: protobuf ``pbbp2.Frame``.

The one message type is small and fixed, so it is written and read here
instead of adding a protobuf dependency::

    message Header { required string key = 1; required string value = 2; }
    message Frame {
      required uint64 SeqID = 1;     required uint64 LogID = 2;
      required int32 service = 3;    required int32 method = 4;
      repeated Header headers = 5;   optional string payload_encoding = 6;
      optional string payload_type = 7;  optional bytes payload = 8;
      optional string LogIDNew = 9;
    }
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

CONTROL = 0
DATA = 1

_VARINT, _FIXED64, _BYTES, _FIXED32 = 0, 1, 2, 5


@dataclass(frozen=True)
class Frame:
    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = CONTROL
    headers: tuple[tuple[str, str], ...] = ()
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def header(self, key: str) -> str:
        return next((value for name, value in self.headers if name == key), "")

    def encode(self) -> bytes:
        out = bytearray()
        for number, value in enumerate((self.seq_id, self.log_id, self.service, self.method), start=1):
            out += _varint(number << 3 | _VARINT) + _varint(value)
        for key, value in self.headers:
            out += _field(5, _field(1, key.encode()) + _field(2, value.encode()))
        for number, data in ((6, self.payload_encoding.encode()), (7, self.payload_type.encode()),
                             (8, self.payload), (9, self.log_id_new.encode())):
            if data:
                out += _field(number, data)
        return bytes(out)

    @classmethod
    def decode(cls, data: bytes) -> "Frame":
        """The frame in ``data``; :class:`ValueError` when it is not one."""
        numbers = {1: 0, 2: 0, 3: 0, 4: 0}
        texts: dict[int, bytes] = {}
        headers = []
        for number, value in _fields(data):
            if number in numbers and isinstance(value, int):
                numbers[number] = value
            elif number == 5 and isinstance(value, bytes):
                pair = {key: part for key, part in _fields(value) if isinstance(part, bytes)}
                headers.append((pair.get(1, b"").decode(), pair.get(2, b"").decode()))
            elif isinstance(value, bytes):
                texts[number] = value
        return cls(*numbers.values(), headers=tuple(headers), payload_encoding=texts.get(6, b"").decode(),
                   payload_type=texts.get(7, b"").decode(), payload=texts.get(8, b""),
                   log_id_new=texts.get(9, b"").decode())


def _varint(value: int) -> bytes:
    value &= (1 << 64) - 1
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field(number: int, data: bytes) -> bytes:
    return _varint(number << 3 | _BYTES) + _varint(len(data)) + data


def _read_varint(data: bytes, at: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if at >= len(data):
            break
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
    raise ValueError("truncated Feishu frame")


def _fields(data: bytes) -> Iterator[tuple[int, int | bytes]]:
    at = 0
    while at < len(data):
        tag, at = _read_varint(data, at)
        number, kind = tag >> 3, tag & 7
        if kind == _VARINT:
            value, at = _read_varint(data, at)
            yield number, value
            continue
        if kind == _BYTES:
            length, at = _read_varint(data, at)
        elif kind in (_FIXED64, _FIXED32):
            length = 8 if kind == _FIXED64 else 4
        else:
            raise ValueError("unknown field in a Feishu frame")
        if at + length > len(data):
            raise ValueError("truncated Feishu frame")
        yield number, data[at:at + length]
        at += length


__all__ = ["CONTROL", "DATA", "Frame"]
