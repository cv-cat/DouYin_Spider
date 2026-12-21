import json
import time
from unittest.mock import patch

from dy_apis.douyin_api import DouyinAPI
from private_history import conversation_output_path, recent_output_path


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
        side_effect=[(newest_page, 1), (overlap_page, 0)],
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
    assert json.loads(output.read_text(encoding='utf-8')) == page[::-1]
    assert json.loads(recent.read_text(encoding='utf-8')) == messages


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
            {**old, 'aweme_url': 'https://www.douyin.com/video/123'},
            {**new, 'aweme_url': 'https://www.douyin.com/note/456'},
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
