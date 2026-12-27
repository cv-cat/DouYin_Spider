import json
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import private_history
from dy_apis.douyin_api import DouyinAPI
from private_history import conversation_output_path, recent_output_path
from utils.im_wire import as_int, nested, parse_proto, pb_int, pb_msg, pb_str


def test_incremental_export_merges_and_stops_after_overlap(tmp_path):
    now = int(time.time() * 1000)
    existing = [
        {'server_message_id': 1, 'index_in_conversation': 1, 'timestamp_ms': now - 2000},
        {'server_message_id': 2, 'index_in_conversation': 2, 'timestamp_ms': now - 1000},
    ]
    newest_page = [
        {'server_message_id': 3, 'index_in_conversation': 3, 'timestamp_ms': now},
        existing[1],
    ]
    overlap_page = [existing[1], existing[0]]
    output = tmp_path / 'history.json'
    output.write_text(json.dumps(existing), encoding='utf-8')

    with patch.object(
        DouyinAPI,
        'get_private_history',
        side_effect=[(newest_page, 1), (overlap_page, 2)],
    ) as request:
        messages = DouyinAPI.export_private_history(
            None,
            'conversation',
            1,
            str(output),
            max_pages=5,
            count=2,
        )

    assert [message['server_message_id'] for message in messages] == [1, 2, 3]
    assert request.call_count == 2
    assert json.loads(output.read_text(encoding='utf-8')) == messages


def test_recent_days_export_updates_full_file_and_writes_separate_file(tmp_path):
    now = int(time.time() * 1000)
    page = [
        {'server_message_id': 2, 'index_in_conversation': 2, 'timestamp_ms': now},
        {'server_message_id': 1, 'index_in_conversation': 1, 'timestamp_ms': now - 1000},
    ]
    output = tmp_path / '会话__123.json'
    recent = recent_output_path(output, 1)

    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        messages = DouyinAPI.export_private_history(
            None,
            'conversation',
            123,
            str(output),
            days=1,
        )

    assert output.exists()
    assert recent.exists()
    assert json.loads(output.read_text(encoding='utf-8')) == [
        {**m, 'message_type_name': None, 'sender_nickname': None, 'is_self': None} for m in page[::-1]
    ]
    assert json.loads(recent.read_text(encoding='utf-8')) == messages


def test_history_omits_raw_content_on_export_and_reexport(tmp_path):
    now = int(time.time() * 1000)
    output = tmp_path / '会话__123.json'
    recent = recent_output_path(output, 1)
    old = {'timestamp_ms': now - 1000, 'content_raw': '{"text":"你好"}'}
    output.write_text(json.dumps([old]), encoding='utf-8')
    page = [
        {'timestamp_ms': now, 'content': None, 'content_raw': ''},
        {**old, 'content': {'text': '你好'}},
    ]
    expected = [
        {'timestamp_ms': now - 1000, 'content': {'text': '你好'}, 'message_type_name': None,
         'sender_nickname': None, 'is_self': None},
        {'timestamp_ms': now, 'content': None, 'message_type_name': None, 'sender_nickname': None, 'is_self': None},
    ]
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        for _ in range(2):
            assert DouyinAPI.export_private_history(None, 'conversation', 123, str(output), days=1) == expected
            for path in (output, recent):
                assert json.loads(path.read_text(encoding='utf-8')) == expected
    assert all('content_raw' in m for m in page)


def test_history_resolves_senders_once_and_backfills_cached_and_old_messages(tmp_path):
    auth = Mock()
    auth.get_uid.return_value = 42
    output = tmp_path / 'group.json'
    recent = tmp_path / 'recent.json'
    cache = tmp_path / 'names.json'
    cache.write_text(json.dumps({'a': '甲'}), encoding='utf-8')
    now = int(time.time() * 1000)
    old = {'sender_uid': 1, 'sender_sec_uid': 'a', 'timestamp_ms': now - 1000}
    output.write_text(json.dumps([old]), encoding='utf-8')
    page = [
        {'sender_uid': '42', 'sender_sec_uid': 'b', 'timestamp_ms': now},
        {'sender_uid': 42, 'sender_sec_uid': 'b', 'timestamp_ms': now - 100},
        {'sender_uid': 3, 'sender_sec_uid': 'c', 'timestamp_ms': now - 200},
        old,
    ]
    profiles = {'b': {'nickname': ' 乙 '}, 'c': {'nickname': '丙'}}
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)), \
            patch.object(DouyinAPI, 'get_im_user_info', return_value=profiles) as lookup:
        for _ in range(2):
            messages = DouyinAPI.export_private_history(
                auth, 'group', 1, str(output), conversation_type=2, days=1,
                recent_output_path=str(recent), name_cache_path=cache,
            )
            assert [(m['sender_nickname'], m['is_self']) for m in messages] == [
                ('甲', False), ('丙', False), ('乙', True), ('乙', True),
            ]
            for path in (output, recent):
                assert json.loads(path.read_text(encoding='utf-8')) == messages
        lookup.assert_called_once_with(auth, ['b', 'c'], timeout=30)
    assert json.loads(cache.read_text(encoding='utf-8')) == {'a': '甲', 'b': '乙', 'c': '丙'}


def test_sender_lookup_failure_preserves_export_and_retries_on_overlap(tmp_path):
    auth = Mock()
    auth.get_uid.side_effect = [RuntimeError(), 7]
    output = tmp_path / 'history.json'
    cache = tmp_path / 'names.json'
    page = [{'sender_uid': 7, 'sender_sec_uid': 'a', 'content': {'text': '消息'}}]
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)), \
            patch.object(DouyinAPI, 'get_im_user_info', side_effect=[TimeoutError(), {'a': {'nickname': '甲'}}]):
        first = DouyinAPI.export_private_history(auth, 'chat', 1, str(output), name_cache_path=cache)
        assert first == [{**page[0], 'message_type_name': None, 'sender_nickname': None, 'is_self': None}]
        assert not cache.exists()
        second = DouyinAPI.export_private_history(auth, 'chat', 1, str(output), name_cache_path=cache)
        assert second == [{**page[0], 'message_type_name': None, 'sender_nickname': '甲', 'is_self': True}]


def test_conversation_output_path_ignores_recent_days_file(tmp_path):
    recent = tmp_path / '会话__recent_3d__123.json'
    recent.write_text('[]', encoding='utf-8')

    output = conversation_output_path(
        {'name': '会话', 'conversation_short_id': 123},
        tmp_path,
    )

    assert output == tmp_path / '会话__123.json'


def test_aweme_links_backfill_history_and_survive_incremental_export(tmp_path):
    now = int(time.time() * 1000)
    old = {'message_type': 8, 'content': {'itemId': '123'}, 'timestamp_ms': now - 1000}
    new = {'message_type': 77, 'content': {'itemId': 456}, 'timestamp_ms': now}
    output = tmp_path / 'history.json'
    recent = tmp_path / 'recent.json'
    legacy = {**old, 'video_url': 'https://www.douyin.com/video/123'}
    output.write_text(json.dumps([legacy]), encoding='utf-8')

    with patch.object(DouyinAPI, 'get_private_history', side_effect=[([new, old], 0), ([old], 0)]):
        messages = DouyinAPI.export_private_history(
            None, 'conversation', 1, str(output), days=1, recent_output_path=str(recent),
        )
        assert messages == [
            {**old, 'aweme_url': 'https://www.douyin.com/video/123', 'message_type_name': '视频分享',
             'sender_nickname': None, 'is_self': None},
            {**new, 'aweme_url': 'https://www.douyin.com/note/456', 'message_type_name': '图文分享',
             'sender_nickname': None, 'is_self': None},
        ]
        assert json.loads(recent.read_text(encoding='utf-8')) == messages
        assert DouyinAPI.export_private_history(None, 'conversation', 1, str(output)) == messages
        assert json.loads(output.read_text(encoding='utf-8')) == messages


def test_aweme_links_for_comments_and_other_share_cards():
    for message_type, content, path in [
        (105, {'itemId': '123', 'media_type': 1}, 'video/123'),
        (105, {'itemId': 456, 'media_type': '2'}, 'note/456'),
        (105, {'itemId': 789}, 'discover?modal_id=789'),
        (110, {'item_id': '123'}, 'discover?modal_id=123'),
        (110, {'aweme_info': {'item_id': 456}}, 'discover?modal_id=456'),
    ]:
        message = {'message_type': message_type, 'content': content}
        DouyinAPI._add_private_aweme_url(message)
        assert message['aweme_url'] == f'https://www.douyin.com/{path}'


def test_aweme_links_skip_other_cards_and_invalid_ids():
    for message in [
        {'message_type': 7, 'content': {'itemId': '123'}},
        {'message_type': 77, 'content': {'itemId': 0}},
        {'message_type': 105, 'content': {'comment_id': '123'}},
        {'message_type': 110, 'content': {'aweme_info': None}},
        {'message_type': 8, 'content': 'invalid'},
        {'message_type': 8, 'content': {}},
        {'message_type': 8, 'content': {'itemId': '123/other'}},
    ]:
        DouyinAPI._add_private_aweme_url(message)
        assert 'aweme_url' not in message


def test_history_type_names_and_field_order_on_reexport(tmp_path):
    now = int(time.time() * 1000)
    output = tmp_path / 'history.json'
    recent = tmp_path / 'recent.json'
    card = {'content': {'itemId': '123'}, 'message_type': 77, 'sender_uid': 42,
            'sender_sec_uid': 'a', 'timestamp_ms': now - 1000, 'extra': 'keep'}
    legacy = {**card, 'sender_nickname': '甲', 'is_self': True, 'message_type_name': '旧名称'}
    output.write_text(json.dumps([legacy]), encoding='utf-8')
    page = [card, {'message_type': 7, 'content': {'text': '你好'}, 'timestamp_ms': now},
            {'message_type': 99999, 'content': None, 'timestamp_ms': now}]
    expected_order = ['message_type', 'message_type_name', 'aweme_url', 'sender_uid',
                      'sender_sec_uid', 'sender_nickname', 'is_self', 'timestamp_ms', 'extra', 'content']
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        for _ in range(2):
            messages = DouyinAPI.export_private_history(
                None, 'conversation', 1, str(output), days=1, recent_output_path=str(recent), resolve_names=False,
            )
            assert [(m['message_type'], m['message_type_name']) for m in messages] == [
                (77, '图文分享'), (7, '文本'), (99999, None),
            ]
            assert list(messages[0]) == expected_order
            assert messages[0]['extra'] == 'keep'
            assert 'aweme_url' not in messages[1]
            for path in (output, recent):
                saved = json.loads(path.read_text(encoding='utf-8'))
                assert saved == messages
                assert list(saved[0]) == expected_order
                assert list(saved[1]) == ['message_type', 'message_type_name', 'sender_nickname',
                                          'is_self', 'timestamp_ms', 'content']
    assert all('message_type_name' not in m for m in page)


def test_first_export_continues_past_duplicate_page(tmp_path):
    newest = {'server_message_id': 2}
    oldest = {'server_message_id': 1}
    pages = [([newest], 1), ([newest], 2), ([oldest], 0)]
    with patch.object(DouyinAPI, 'get_private_history', side_effect=pages):
        messages = DouyinAPI.export_private_history(None, 'chat', 1, tmp_path / 'history.json')
    assert [m['server_message_id'] for m in messages] == [1, 2]


def test_known_sender_skips_missing_cache_and_recomputes_is_self(tmp_path):
    path = tmp_path / 'history.json'
    old = {'sender_uid': 42, 'sender_sec_uid': 'a', 'sender_nickname': '甲', 'is_self': False}
    path.write_text(json.dumps([old]), encoding='utf-8')
    auth = Mock()
    auth.get_uid.return_value = 42
    with patch.object(DouyinAPI, 'get_private_history', return_value=([], 0)), \
            patch.object(DouyinAPI, 'get_im_user_info') as lookup:
        message, = DouyinAPI.export_private_history(auth, 'chat', 1, path, name_cache_path=tmp_path / 'names.json')
    lookup.assert_not_called()
    assert message['sender_nickname'] == '甲'
    assert message['is_self'] is True


@pytest.mark.parametrize('choice', ['0', '-1', '3', '', 'abc'])
def test_conversation_choice_rejects_invalid_index(choice):
    with patch('builtins.input', return_value=choice), pytest.raises(RuntimeError, match='会话序号无效'):
        private_history.choose_conversation([{}, {}])


@pytest.mark.parametrize('choice', [1, 2])
def test_conversation_choice_accepts_boundaries(choice):
    chats = [{'name': '甲'}, {'name': '乙'}]
    with patch('builtins.input', return_value=str(choice)):
        assert private_history.choose_conversation(chats) is chats[choice - 1]


def test_cli_uses_conversation_list_only_for_initial_filename(tmp_path):
    recent = tmp_path / 'A__recent_3d__123.json'
    recent.write_text('[{}]', encoding='utf-8')
    chat = {'conversation_id': 'chat', 'conversation_short_id': 123, 'name': 'B'}
    argv = ['private_history.py', '--conversation-id', 'chat', '--short-id', '123',
            '--conversation-type', '2', '--output-dir', str(tmp_path)]
    with patch('sys.argv', argv), patch('private_history.load_env'), \
            patch.object(DouyinAPI, 'list_private_conversations', return_value=[chat]) as listing, \
            patch.object(DouyinAPI, 'get_private_history', return_value=([], 0)) as fetch:
        private_history.main()
        listing.assert_called_once()
        assert (tmp_path / 'B__123.json').read_text(encoding='utf-8') == '[]'
        private_history.main()
        listing.assert_called_once()
        assert fetch.call_count == 2
        assert fetch.call_args.kwargs['conversation_type'] == 2
        assert recent.read_text(encoding='utf-8') == '[{}]'


@pytest.mark.parametrize('broken', [b'[', b'{}', b'[{},null]', b'\xff'])
def test_invalid_history_stops_before_sync_and_preserves_files(tmp_path, broken):
    output = tmp_path / 'history.json'
    recent = recent_output_path(output, 3)
    output.write_bytes(broken)
    recent.write_bytes(b'[]')
    argv = ['private_history.py', '--conversation-id', 'chat', '--short-id', '1',
            '--output', str(output), '--days', '3']
    with patch('sys.argv', argv), patch('private_history.load_env'), \
            patch.object(DouyinAPI, 'get_private_history') as fetch, \
            pytest.raises(SystemExit, match='累计历史.*history.json'):
        private_history.main()
    fetch.assert_not_called()
    assert output.read_bytes() == broken
    assert recent.read_bytes() == b'[]'


@pytest.mark.parametrize('operation', ['json.dump', 'os.fsync', 'os.replace'])
def test_failed_history_write_keeps_original_and_cleans_up(tmp_path, operation):
    path = tmp_path / 'history.json'
    path.write_bytes(b'[]')
    with patch('dy_apis.douyin_api.' + operation, side_effect=OSError('write error')), pytest.raises(OSError):
        DouyinAPI._write_private_history(path, [{'content': 'new'}])
    assert path.read_bytes() == b'[]'
    assert list(tmp_path.iterdir()) == [path]


def test_history_preserves_card_previews_and_image_resources(tmp_path):
    page = [
        {'message_type': 8, 'content': {'itemId': '42', 'cover_url': 'cover',
                                        'anchor_info': {'type': 1002, 'title_tag': '拍同款'}}},
        {'message_type': 27, 'content': {'inline_pic': 'pic', 'inline_sign': 'sign',
                                         'resource_url': {'large_url_list': ['large'],
                                                          'medium_url_list': ['medium'],
                                                          'thumb_url_list': ['thumb']}}},
    ]
    original = json.loads(json.dumps(page))
    output = tmp_path / 'history.json'
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        for _ in range(2):
            history = DouyinAPI.export_private_history(None, 'chat', 1, output)
            assert [m['content'] for m in history] == [m['content'] for m in original]
            assert [m['message_type_name'] for m in history] == ['视频分享', '图片']
    assert page == original


def test_conversation_list_still_contains_last_messages():
    auth = SimpleNamespace(cookie={}, get_uid=lambda: 1)
    core = pb_str(1, 'chat') + pb_int(2, 123) + pb_int(3, 2)
    entry = pb_msg(1, core) + pb_msg(2, pb_int(6, 7) + pb_str(8, 'example'))
    with patch('dy_apis.douyin_api.requests.post') as post:
        post.return_value.status_code = 200
        post.return_value.content = pb_msg(6, pb_msg(2043, pb_msg(1, entry)))
        chat, = DouyinAPI.list_private_conversations(auth)
    last, = chat['last_messages']
    assert last['content_raw'] == 'example'
    assert 'message_type_name' not in last


@pytest.mark.parametrize('requested,expected', [(0, 1), (20, 20), (99, 50)])
def test_single_history_page_limits_count_and_keeps_raw_content(requested, expected):
    auth = SimpleNamespace(cookie={})
    raw = '{"inline_sign":"sign","inline_pic":"image"}'
    entry = pb_int(6, 27) + pb_str(8, raw)
    with patch('dy_apis.douyin_api.requests.post') as post:
        post.return_value.status_code = 200
        post.return_value.content = pb_msg(6, pb_msg(301, pb_msg(1, entry)))
        messages, _ = DouyinAPI.get_private_history(auth, 'chat', 123, count=requested)
    request = parse_proto(post.call_args.kwargs['data'])
    assert as_int(nested(nested(request, 8), 301), 6) == expected
    assert messages[0]['content_raw'] == raw
    assert messages[0]['content']['inline_sign'] == 'sign'
