"""解密抖音私信中的 CENC 加密 MP4。"""

from dataclasses import dataclass
from io import BytesIO

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


_CONTAINERS = {"moov", "trak", "mdia", "minf", "stbl"}
_ENCRYPTION_BOXES = {"senc", "saiz", "saio", "sgpd", "sbgp"}


@dataclass(frozen=True)
class _Box:
    start: int
    size: int
    type: str
    header: int

    @property
    def payload(self):
        return self.start + self.header

    @property
    def end(self):
        return self.start + self.size


def _boxes(data, start, end):
    position = start
    while position + 8 <= end:
        size = int.from_bytes(data[position:position + 4], "big")
        box_type = data[position + 4:position + 8].decode("latin1")
        header = 8
        if size == 1:
            if position + 16 > end:
                raise ValueError("MP4 box header 不完整")
            size = int.from_bytes(data[position + 8:position + 16], "big")
            header = 16
        elif size == 0:
            size = end - position
        if size < header or position + size > end:
            raise ValueError("MP4 box 大小无效")
        yield _Box(position, size, box_type, header)
        position += size
    if position != end:
        raise ValueError("MP4 box 边界无效")


def _child(data, parent, box_type):
    for box in _boxes(data, parent.payload, parent.end):
        if box.type == box_type:
            return box
    return None


def _stsd_entries(data, stsd):
    if stsd.end - stsd.payload < 8:
        raise ValueError("stsd box 不完整")
    count = int.from_bytes(data[stsd.payload + 4:stsd.payload + 8], "big")
    entries = []
    position = stsd.payload + 8
    for _ in range(count):
        if position + 8 > stsd.end:
            raise ValueError("stsd sample entry 不完整")
        size = int.from_bytes(data[position:position + 4], "big")
        if size < 8 or position + size > stsd.end:
            raise ValueError("stsd sample entry 大小无效")
        entries.append(_Box(position, size, data[position + 4:position + 8].decode("latin1"), 8))
        position += size
    if position != stsd.end:
        raise ValueError("stsd sample entry 边界无效")
    return entries


def _sample_entry_info(data, entry):
    if entry.type not in {"encv", "enca"}:
        return None, 8
    fixed_size = 78 if entry.type == "encv" else 28
    inner = entry.payload + fixed_size
    if inner > entry.end:
        raise ValueError("加密 sample entry 不完整")
    original_type = None
    iv_size = 8
    for child in _boxes(data, inner, entry.end):
        if child.type != "sinf":
            continue
        frma = _child(data, child, "frma")
        if frma is not None:
            original_type = data[frma.payload:frma.payload + 4].decode("latin1")
        schi = _child(data, child, "schi")
        tenc = _child(data, schi, "tenc") if schi is not None else None
        if tenc is not None and tenc.end - tenc.payload >= 8:
            # tenc 的 version/flags 后依次是 reserved、isProtected、IV size。
            iv_size = data[tenc.payload + 7]
    return original_type, iv_size


def _sample_offsets(data, stbl):
    stsz = _child(data, stbl, "stsz")
    stsc = _child(data, stbl, "stsc")
    chunk_offsets_box = _child(data, stbl, "stco") or _child(data, stbl, "co64")
    if not stsz or not stsc or not chunk_offsets_box:
        raise ValueError("MP4 缺少样本偏移信息")

    sample_size = int.from_bytes(data[stsz.payload + 4:stsz.payload + 8], "big")
    sample_count = int.from_bytes(data[stsz.payload + 8:stsz.payload + 12], "big")
    if sample_size:
        sizes = [sample_size] * sample_count
    else:
        sizes = [
            int.from_bytes(data[stsz.payload + 12 + index * 4:stsz.payload + 16 + index * 4], "big")
            for index in range(sample_count)
        ]

    entry_count = int.from_bytes(data[stsc.payload + 4:stsc.payload + 8], "big")
    stsc_entries = []
    for index in range(entry_count):
        offset = stsc.payload + 8 + index * 12
        stsc_entries.append((
            int.from_bytes(data[offset:offset + 4], "big"),
            int.from_bytes(data[offset + 4:offset + 8], "big"),
        ))

    width = 4 if chunk_offsets_box.type == "stco" else 8
    chunk_count = int.from_bytes(data[chunk_offsets_box.payload + 4:chunk_offsets_box.payload + 8], "big")
    chunk_offsets = [
        int.from_bytes(
            data[chunk_offsets_box.payload + 8 + index * width:
                 chunk_offsets_box.payload + 8 + (index + 1) * width],
            "big",
        )
        for index in range(chunk_count)
    ]

    offsets = []
    sample_index = 0
    for chunk_index, chunk_offset in enumerate(chunk_offsets, start=1):
        samples_per_chunk = 0
        for first_chunk, value in stsc_entries:
            if first_chunk <= chunk_index:
                samples_per_chunk = value
            else:
                break
        position = chunk_offset
        for _ in range(samples_per_chunk):
            if sample_index >= len(sizes):
                break
            offsets.append(position)
            position += sizes[sample_index]
            sample_index += 1
    if len(offsets) != len(sizes):
        raise ValueError("MP4 样本偏移数量不匹配")
    return sizes, offsets


def _sample_encryption(data, senc, default_iv_size):
    if not senc:
        return []
    if senc.end - senc.payload < 8:
        raise ValueError("senc box 不完整")
    flags = int.from_bytes(data[senc.payload + 1:senc.payload + 4], "big")
    position = senc.payload + 4
    iv_size = default_iv_size
    if flags & 1:
        if position + 20 > senc.end:
            raise ValueError("senc 覆盖参数不完整")
        position += 3  # algorithm_ID
        iv_size = data[position]
        position += 1 + 16  # IV size 和 KID
    if position + 4 > senc.end:
        raise ValueError("senc sample count 缺失")
    count = int.from_bytes(data[position:position + 4], "big")
    position += 4
    samples = []
    for _ in range(count):
        if position + iv_size > senc.end:
            raise ValueError("senc IV 不完整")
        iv = data[position:position + iv_size]
        position += iv_size
        subsamples = []
        if flags & 2:
            if position + 2 > senc.end:
                raise ValueError("senc 子样本数量缺失")
            subsample_count = int.from_bytes(data[position:position + 2], "big")
            position += 2
            for _ in range(subsample_count):
                if position + 6 > senc.end:
                    raise ValueError("senc 子样本信息不完整")
                clear_size = int.from_bytes(data[position:position + 2], "big")
                protected_size = int.from_bytes(data[position + 2:position + 6], "big")
                position += 6
                subsamples.append((clear_size, protected_size))
        samples.append((iv, subsamples))
    if position != senc.end:
        raise ValueError("senc 数据长度不匹配")
    return samples


def _decrypt_sample(data, key, iv, subsamples):
    if not subsamples:
        protected_ranges = [(0, len(data))]
    else:
        protected_ranges = []
        position = 0
        for clear_size, protected_size in subsamples:
            position += clear_size
            if position + protected_size > len(data):
                raise ValueError("视频子样本范围无效")
            protected_ranges.append((position, protected_size))
            position += protected_size
        if position > len(data):
            raise ValueError("视频子样本总长度无效")

    encrypted = b"".join(data[offset:offset + size] for offset, size in protected_ranges)
    counter = iv + b"\0" * (16 - len(iv))
    decryptor = Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()
    clear = decryptor.update(encrypted) + decryptor.finalize()
    output = bytearray(data)
    position = 0
    for offset, size in protected_ranges:
        output[offset:offset + size] = clear[position:position + size]
        position += size
    return bytes(output)


def _box_bytes(box_type, payload):
    size = len(payload) + 8
    if size >= 0x100000000:
        raise ValueError("MP4 box 过大")
    return size.to_bytes(4, "big") + box_type.encode("latin1") + payload


def _rewrite_box(data, box):
    if box.type in _CONTAINERS:
        parts = []
        for child in _boxes(data, box.payload, box.end):
            if box.type == "stbl" and child.type in _ENCRYPTION_BOXES:
                continue
            parts.append(_rewrite_box(data, child))
        return _box_bytes(box.type, b"".join(parts))

    if box.type == "stsd":
        prefix = data[box.payload:box.payload + 8]
        return _box_bytes(box.type, prefix + b"".join(
            _rewrite_box(data, child) for child in _stsd_entries(data, box)
        ))

    if box.type in {"encv", "enca"}:
        fixed_size = 78 if box.type == "encv" else 28
        inner = box.payload + fixed_size
        original_type = "avc1" if box.type == "encv" else "mp4a"
        for child in _boxes(data, inner, box.end):
            if child.type == "sinf":
                frma = _child(data, child, "frma")
                if frma is not None:
                    original_type = data[frma.payload:frma.payload + 4].decode("latin1")
        fixed = data[box.payload:inner]
        children = [
            _rewrite_box(data, child)
            for child in _boxes(data, inner, box.end)
            if child.type != "sinf"
        ]
        return _box_bytes(original_type, fixed + b"".join(children))

    return data[box.start:box.end]


def decrypt_video(data, skey):
    """解密 CENC MP4，返回可播放的普通 MP4 字节。"""
    if not isinstance(skey, str) or len(skey) % 2 or any(
        character not in "0123456789abcdefABCDEF" for character in skey
    ):
        raise ValueError("视频 skey 格式无效")
    key = bytes.fromhex(skey)
    if len(key) not in {16, 24, 32}:
        raise ValueError("视频 skey 长度无效")
    if len(data) < 12 or data[4:8] != b"ftyp":
        raise ValueError("视频格式无法识别")

    source = data
    top_level = list(_boxes(source, 0, len(source)))
    moov = next((box for box in top_level if box.type == "moov"), None)
    if moov is None:
        raise ValueError("MP4 缺少 moov box")

    output = BytesIO(source)
    encrypted_tracks = 0
    for trak in (box for box in _boxes(source, moov.payload, moov.end) if box.type == "trak"):
        mdia = _child(source, trak, "mdia")
        minf = _child(source, mdia, "minf") if mdia else None
        stbl = _child(source, minf, "stbl") if minf else None
        stsd = _child(source, stbl, "stsd") if stbl else None
        if not stbl or not stsd:
            continue
        entries = _stsd_entries(source, stsd)
        if not entries:
            continue
        entry = entries[0]
        _, iv_size = _sample_entry_info(source, entry)
        if entry.type not in {"encv", "enca"}:
            continue
        sizes, offsets = _sample_offsets(source, stbl)
        encrypted_samples = _sample_encryption(source, _child(source, stbl, "senc"), iv_size)
        if len(encrypted_samples) != len(sizes):
            raise ValueError("MP4 加密样本数量不匹配")
        encrypted_tracks += 1
        for index, (iv, subsamples) in enumerate(encrypted_samples):
            start = offsets[index]
            end = start + sizes[index]
            if end > len(source):
                raise ValueError("MP4 样本范围超出文件")
            output.seek(start)
            output.write(_decrypt_sample(source[start:end], key, iv, subsamples))

    if not encrypted_tracks:
        raise ValueError("MP4 中没有可识别的加密轨道")
    new_moov = _rewrite_box(source, moov)
    # 保持后续 mdat 的位置，避免 faststart 文件的 stco/co64 指向旧位置。
    gap = moov.size - len(new_moov)
    if gap:
        if gap < 8:
            raise ValueError("无法保留 MP4 媒体偏移")
        new_moov += _box_bytes("free", bytes(gap - 8))
    output.seek(moov.start)
    output.write(new_moov)
    return output.getvalue()
