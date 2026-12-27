"""提取已授权私信中的原图。只使用该条消息随附的链接和密钥。"""

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


IMAGE_MESSAGE_TYPE = 27
_LIMIT = 64 * 1024 * 1024
_EXTENSIONS = ('jpg', 'png', 'gif', 'webp', 'heic', 'avif')


def _extension(data):
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[4:8] == b'ftyp':
        if data[8:12] in (b'heic', b'heix', b'hevc', b'hevx'):
            return 'heic'
        if data[8:12] in (b'avif', b'avis'):
            return 'avif'
    raise ValueError('无法识别图片格式')


def _download(url):
    if not isinstance(url, str):
        raise ValueError('无效链接')
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not re.fullmatch(r'[a-z0-9-]+\.douyinpic\.com', parsed.netloc):
        raise ValueError('非图片 CDN 地址')
    # 只访问签名地址，不携带登录会话，不跟随跳转。
    with requests.get(url, stream=True, allow_redirects=False, timeout=20) as response:
        if response.status_code != 200:
            raise ValueError('图片请求失败')
        data = bytearray()
        for chunk in response.iter_content(64 * 1024):
            if len(data) + len(chunk) > _LIMIT:
                raise ValueError('图片大小异常')
            data.extend(chunk)
        return bytes(data)


def _decode_original(data, resource):
    """校验并读取图片字节。原图的 resource_url.md5 对应下载数据，data_size 对应原文件。"""
    if resource.get('md5'):
        if hashlib.md5(data, usedforsecurity=False).hexdigest() != str(resource['md5']).lower():
            raise ValueError('原图下载校验失败')
    key = resource.get('skey')
    if not isinstance(key, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', key) or len(data) <= 28:
        raise ValueError('缺少图片密钥或资源格式不支持')
    # cipher_v2 的 12 字节 nonce 位于开头，AESGCM 同时验证末尾的认证标签。
    clear = AESGCM(bytes.fromhex(key)).decrypt(data[:12], data[12:], None)
    if resource.get('data_size') and str(len(clear)) != str(resource['data_size']):
        raise ValueError('原图大小不匹配')
    return clear, _extension(clear)


def _read_original(content):
    resource = content.get('resource_url')
    urls = resource.get('origin_url_list') if isinstance(resource, dict) else None
    if not isinstance(urls, list) or not urls:
        raise ValueError('缺少原图地址')
    for url in urls:
        try:
            return _decode_original(_download(url), resource)
        except (OSError, ValueError, InvalidTag):
            continue
    raise ValueError('图片下载、认证或格式检查失败')


def _image_id(message):
    for key, prefix in (('server_message_id', ''), ('index_in_conversation', 'index_')):
        value = str(message.get(key) or '')
        if re.fullmatch(r'[1-9][0-9]{0,24}', value):
            return prefix + value
    raw = json.dumps(message.get('content'), sort_keys=True)
    return 'content_' + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _save(path, data):
    # 写完再发布，避免中断后把半张图片当成已下载文件，也不覆盖同名文件。
    with NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(data)
        tmp.flush()
        os.link(tmp.name, path)


def image_directory(history_path):
    path = Path(history_path)
    return path.with_name(f'{path.stem}__images')


def _export_original(message, directory, stem):
    if any((directory / f'{stem}.{ext}').is_file() for ext in _EXTENSIONS):
        return 'existing'
    content = message.get('content')
    if not isinstance(content, dict):
        raise ValueError('缺少原图信息')
    data, ext = _read_original(content)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f'{stem}.{ext}'
    try:
        _save(path, data)
    except FileExistsError:
        if not path.is_file():
            raise
        return 'existing'
    message['local_image_url'] = path.as_uri()
    return 'saved'


def export_private_images(messages, directory, *, counts=None):
    """仅在本次成功保存原图后写入链接，跳过已有文件。"""
    directory = Path(directory).absolute()
    if counts is None:
        counts = {}
    for message in messages:
        if not isinstance(message, dict) or message.get('message_type') != IMAGE_MESSAGE_TYPE:
            continue
        stem = f'{_image_id(message)}_original'
        try:
            status = _export_original(message, directory, stem)
        except (ValueError, OSError) as exc:
            message['local_image_url'] = None
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            print(f'图片 {stem} 未保存（{reason}）', file=sys.stderr)
            status = 'failed'
        counts[status] = counts.get(status, 0) + 1
    return counts
