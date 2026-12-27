"""使用合成数据验证私信图片导出，不读取本地聊天或登录凭据。"""

import base64
import hashlib
import json
import os
import sys
import time
from urllib.request import urlopen
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import private_history
from utils.private_images import export_private_images


URL = 'https://p1-sign.douyinpic.com/test.image?signature=private'
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


def image_message():
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    blob = nonce + AESGCM(key).encrypt(nonce, PNG, None)
    resource = {
        'skey': key.hex(), 'md5': hashlib.md5(blob, usedforsecurity=False).hexdigest(),
        'data_size': len(PNG), 'origin_url_list': [URL],
    }
    return {'message_type': 27, 'server_message_id': 123, 'content': {'resource_url': resource}}, blob


def response(data, status=200):
    context = MagicMock()
    result = context.__enter__.return_value
    result.status_code = status
    result.iter_content.return_value = [data[:5], data[5:]]
    return context


def test_authenticated_image_export_and_reuse(tmp_path):
    message, blob = image_message()
    with patch('utils.private_images.requests.get', return_value=response(blob)) as get:
        assert export_private_images([message], tmp_path) == {'saved': 1}
        assert export_private_images([message], tmp_path) == {'existing': 1}
        get.assert_called_once_with(URL, stream=True, allow_redirects=False, timeout=20)
    assert (tmp_path / '123_original.png').read_bytes() == PNG


@pytest.mark.parametrize('bad', ['tag', 'size', 'md5', 'key', 'expired'])
def test_bad_image_does_not_block_other_messages(tmp_path, capsys, bad):
    first, blob = image_message()
    second, other = image_message()
    second['server_message_id'] = 456
    resource = first['content']['resource_url']
    if bad == 'tag':
        blob = blob[:-1] + bytes([blob[-1] ^ 1])
        resource.pop('md5')
    elif bad == 'size':
        resource['data_size'] += 1
    elif bad == 'md5':
        resource['md5'] = '0' * 32
    elif bad == 'key':
        resource['skey'] = ''
    replies = [response(blob, 403 if bad == 'expired' else 200), response(other)]
    with patch('utils.private_images.requests.get', side_effect=replies):
        assert export_private_images([first, second], tmp_path) == {'failed': 1, 'saved': 1}
    assert [p.name for p in tmp_path.iterdir()] == ['456_original.png']
    assert first['local_image_url'] is None
    assert second['local_image_url'] == (tmp_path / '456_original.png').as_uri()
    error = capsys.readouterr().err
    assert '123_original' in error and URL not in error
    assert not resource['skey'] or resource['skey'] not in error


def test_cdn_restrictions_and_alternate_url(tmp_path):
    message, blob = image_message()
    message['content']['resource_url']['origin_url_list'] = [
        'http://localhost/', 'https://bad.douyinpic.com@localhost/', 'https://example.com/', URL, URL,
    ]
    with patch('utils.private_images.requests.get', side_effect=[response(b'', 302), response(blob)]) as get:
        assert export_private_images([message], tmp_path) == {'saved': 1}
    assert [call.args[0] for call in get.call_args_list] == [URL, URL]


def test_missing_original_does_not_fall_back_to_other_sizes(tmp_path):
    message, _ = image_message()
    content = message['content']
    content['resource_url'].pop('origin_url_list')
    content['resource_url']['large_url_list'] = [URL]
    content['inline_pic'] = base64.b64encode(PNG).decode()
    with patch('utils.private_images.requests.get', side_effect=AssertionError('unexpected download')):
        assert export_private_images([message], tmp_path) == {'failed': 1}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('download', [False, True])
def test_interactive_sync_downloads_originals_only_with_images_flag(tmp_path, monkeypatch, download):
    monkeypatch.chdir(tmp_path)
    message, blob = image_message()
    shared = {'message_type': 8, 'content': message['content'], 'server_message_id': 456}
    chat = {'conversation_id': 'chat', 'conversation_short_id': 1, 'name': 'chat'}
    argv = ['private_history.py', '--images'] if download else ['private_history.py']
    with patch.object(sys, 'argv', argv), patch('private_history.load_env'), \
            patch('builtins.input', side_effect=['1', '']), \
            patch.object(private_history.DouyinAPI, 'list_private_conversations', return_value=[chat]), \
            patch.object(private_history.DouyinAPI, 'get_private_history', return_value=([message, shared], 0)), \
            patch('utils.private_images.requests.get', return_value=response(blob)) as get:
        private_history.main()
    directory = tmp_path / 'datas/private_history'
    history = json.loads((directory / 'chat__1.json').read_text(encoding='utf-8'))
    assert [m['message_type'] for m in history] == [27, 8]
    assert 'local_image_url' not in history[1]
    assert 'local_image_url' not in message
    if download:
        assert history[0]['local_image_url'] == (directory / 'chat__1__images/123_original.png').as_uri()
        get.assert_called_once()
        assert (directory / 'chat__1__images/123_original.png').read_bytes() == PNG
    else:
        assert history[0]['local_image_url'] is None
        get.assert_not_called()
        assert not (directory / 'chat__1__images').exists()


def test_sync_only_downloads_recent_images_and_links_both_files(tmp_path):
    path = tmp_path / '聊天 👁️ #1__123.json'
    directory = tmp_path / '聊天 👁️ #1__123__images'
    directory.mkdir()
    saved = directory / '100_original.png'
    saved.write_bytes(PNG)
    message, blob = image_message()
    now = int(time.time() * 1000)
    message['timestamp_ms'] = now
    old = {**message, 'timestamp_ms': now - 9 * 86400000, 'server_message_id': 100}
    missing = {**old, 'server_message_id': 101, 'local_image_url': 'file:///stale.png'}
    path.write_text(json.dumps([old, missing]), encoding='utf-8')
    with patch.object(sys, 'argv', ['private_history.py', '--images', '--days', '7',
                                    '--conversation-id', 'chat', '--short-id', '123', '--output', str(path)]), \
            patch('private_history.load_env'), \
            patch.object(private_history.DouyinAPI, 'get_private_history', return_value=([message], 0)), \
            patch('utils.private_images.requests.get', return_value=response(blob)) as get:
        private_history.main()
        private_history.main()
    get.assert_called_once()
    history = json.loads(path.read_text(encoding='utf-8'))
    recent = json.loads(private_history.recent_output_path(path, 7).read_text(encoding='utf-8'))
    assert recent == history[2:]
    assert [m['local_image_url'] for m in history] == [
        None, 'file:///stale.png', (directory / '123_original.png').as_uri(),
    ]
    with urlopen(recent[0]['local_image_url']) as image:
        assert image.read() == PNG
    keys = list(recent[0])
    assert keys.index('local_image_url') == keys.index('message_type_name') + 1
    assert keys[-1] == 'content'


def test_json_only_sync_preserves_links_without_checking_image_directory(tmp_path):
    path = tmp_path / 'chat.json'
    image, _ = image_message()
    image.pop('server_message_id')
    linked = {**image, 'local_image_url': 'file:///old.png'}
    path.write_text(json.dumps([linked]), encoding='utf-8')
    api = private_history.DouyinAPI
    with patch.object(api, 'get_private_history', return_value=([image], 0)), \
            patch('dy_apis.douyin_api.image_directory', side_effect=AssertionError('unexpected directory check')), \
            patch('dy_apis.douyin_api.export_private_images', side_effect=AssertionError('unexpected image export')):
        result, = api.export_private_history(None, 'chat', 1, str(path))
        assert result['local_image_url'] == linked['local_image_url']
        assert json.loads(path.read_text(encoding='utf-8')) == [result]


@pytest.mark.parametrize('download', [False, True])
def test_existing_file_does_not_backfill_missing_link(tmp_path, download):
    path = tmp_path / 'chat.json'
    directory = tmp_path / 'chat__images'
    directory.mkdir()
    (directory / '123_original.png').write_bytes(PNG)
    image, _ = image_message()
    path.write_text(json.dumps([image]), encoding='utf-8')
    api = private_history.DouyinAPI
    counts = {}
    with patch.object(api, 'get_private_history', return_value=([image], 0)), \
            patch('utils.private_images.requests.get', side_effect=AssertionError('unexpected download')):
        result, = api.export_private_history(None, 'chat', 1, str(path), download_images=download, image_counts=counts)
    assert result['local_image_url'] is None
    assert counts == ({'existing': 1} if download else {})
    assert json.loads(path.read_text(encoding='utf-8')) == [result]


def test_download_preserves_original_message_and_preview_fields(tmp_path):
    path = tmp_path / 'history.json'
    image, blob = image_message()
    image.pop('server_message_id')
    content = image['content']
    content['inline_pic'] = 'keep'
    content['inline_sign'] = 'keep'
    for field in ('large_url_list', 'medium_url_list', 'thumb_url_list'):
        content['resource_url'][field] = ['preview']
    original = json.loads(json.dumps(image))
    api = private_history.DouyinAPI
    with patch.object(api, 'get_private_history', return_value=([image], 0)), \
            patch('utils.private_images.requests.get', return_value=response(blob)) as get:
        for _ in range(2):
            result, = api.export_private_history(None, 'chat', 1, path, download_images=True)
            assert result['content'] == original['content']
            assert result['local_image_url'].endswith('_original.png')
    get.assert_called_once_with(URL, stream=True, allow_redirects=False, timeout=20)
    assert image == original


def test_images_can_download_missing_original_from_local_history(tmp_path):
    path = tmp_path / 'history.json'
    image, blob = image_message()
    path.write_text(json.dumps([image]), encoding='utf-8')
    api = private_history.DouyinAPI
    counts = {}
    with patch.object(api, 'get_private_history', return_value=([], 0)), \
            patch('utils.private_images.requests.get', return_value=response(blob)) as get:
        result, = api.export_private_history(None, 'chat', 1, path, download_images=True, image_counts=counts)
    get.assert_called_once()
    assert counts == {'saved': 1}
    assert result['local_image_url'] == (tmp_path / 'history__images/123_original.png').as_uri()


def test_cli_reports_failure_after_saving_history_and_other_images(tmp_path, capsys):
    path = tmp_path / 'history.json'
    failed, _ = image_message()
    saved, blob = image_message()
    saved['server_message_id'] = 456
    argv = ['private_history.py', '--conversation-id', 'chat', '--short-id', '1', '--images', '--output', str(path)]
    with patch.object(sys, 'argv', argv), patch('private_history.load_env'), \
            patch.object(private_history.DouyinAPI, 'get_private_history', return_value=([failed, saved], 0)), \
            patch('utils.private_images.requests.get', side_effect=[response(b'', 403), response(blob)]), \
            pytest.raises(SystemExit) as exit_info:
        private_history.main()
    assert exit_info.value.code == 1
    first, second = json.loads(path.read_text(encoding='utf-8'))
    assert first['local_image_url'] is None
    assert second['local_image_url'] == (tmp_path / 'history__images/456_original.png').as_uri()
    output = capsys.readouterr()
    assert '原图新增 1，已有 0，失败 1' in output.out
    assert URL not in output.err


def test_oversized_image_does_not_create_file(tmp_path):
    message, blob = image_message()
    with patch('utils.private_images._LIMIT', len(blob) - 1), \
            patch('utils.private_images.requests.get', return_value=response(blob)):
        assert export_private_images([message], tmp_path) == {'failed': 1}
    assert not list(tmp_path.iterdir())
