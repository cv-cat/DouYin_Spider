# coding=utf-8
"""只读导出抖音私信历史记录。"""

import argparse
import os
import pathlib
import re

from dy_apis.douyin_api import DouyinAPI
from utils.common_util import load_env


def build_parser():
    parser = argparse.ArgumentParser(description='只读导出抖音私信历史记录')
    parser.add_argument('--conversation-id', help='会话 ID')
    parser.add_argument('--short-id', type=int, help='会话短 ID')
    parser.add_argument('--conversation-type', type=int, default=1, help='会话类型，默认 1')
    parser.add_argument('--max-pages', type=int, default=20, help='最多翻页数，默认 20')
    parser.add_argument('--count', type=int, default=50, help='每页消息数，最多 50')
    parser.add_argument('--days', type=int, help='只导出最近几天的消息；交互选择会话时不指定则运行中询问')
    parser.add_argument(
        '--output',
        help='显式指定 JSON 输出路径；不指定时按会话名称分别保存',
    )
    parser.add_argument(
        '--output-dir',
        default='datas/private_history',
        help='按会话分别保存时的输出目录，默认 datas/private_history',
    )
    return parser


def choose_conversation(conversations):
    if not conversations:
        raise RuntimeError('没有获取到私信会话')
    print('私信会话列表：')
    for index, conversation in enumerate(conversations, start=1):
        name = conversation.get('name') or '(未命名会话)'
        short_id = conversation.get('conversation_short_id')
        print(
            f'{index}. {name} | '
            f'conversation_id={conversation.get("conversation_id")} | '
            f'short_id={short_id}'
        )
    choice = input('请输入要导出的会话序号：').strip()
    try:
        selected = conversations[int(choice) - 1]
    except (ValueError, IndexError) as exc:
        raise RuntimeError('会话序号无效') from exc
    return selected


def safe_filename(name):
    """将会话名称转换为适合本地文件系统的文件名。"""
    name = str(name or '').strip()
    name = re.sub(r'[\\/:*?\"<>|\x00-\x1f]', '_', name)
    name = re.sub(r'\s+', ' ', name).strip(' .')
    return name[:100] or '未命名会话'


def conversation_output_path(conversation, output_dir):
    """按会话名称和稳定 short_id 生成输出路径；同一会话优先复用已有文件。"""
    directory = pathlib.Path(output_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    short_id = str(conversation.get('conversation_short_id') or 'unknown')
    existing = sorted(
        path for path in directory.glob(f'*__{short_id}.json')
        if not re.search(rf'__recent_\d+d__{re.escape(short_id)}\.json$', path.name)
    )
    if existing:
        return existing[0]
    name = safe_filename(conversation.get('name') or conversation.get('nickname') or '未命名会话')
    return directory / f'{name}__{short_id}.json'


def recent_output_path(output_path, days):
    """生成最近天数筛选结果的独立输出路径。"""
    output_path = pathlib.Path(output_path)
    name, separator, short_id = output_path.stem.rpartition('__')
    if separator and short_id:
        filename = f'{name}__recent_{days}d__{short_id}{output_path.suffix}'
    else:
        filename = f'{output_path.stem}__recent_{days}d{output_path.suffix}'
    return output_path.with_name(filename)


def ask_days():
    """交互询问要导出的最近天数；留空表示导出全部历史。"""
    while True:
        value = input('请输入要导出的最近天数（直接回车导出全部）：').strip()
        if not value:
            return None
        try:
            days = int(value)
        except ValueError:
            print('请输入正整数，或直接按回车导出全部历史。')
            continue
        if days < 1:
            print('天数必须是大于等于 1 的整数。')
            continue
        return days


def main():
    parser = build_parser()
    args = parser.parse_args()
    auth = load_env()

    selected = None
    interactive = not args.conversation_id or args.short_id is None
    if interactive:
        conversations = DouyinAPI.list_private_conversations(auth)
        selected = choose_conversation(conversations)
        conversation_id = selected['conversation_id']
        short_id = selected['conversation_short_id']
        conversation_type = selected.get('conversation_type') or args.conversation_type
    else:
        conversation_id = args.conversation_id
        short_id = args.short_id
        conversation_type = args.conversation_type
        if not args.output:
            conversations = DouyinAPI.list_private_conversations(auth)
            selected = next(
                (
                    conversation for conversation in conversations
                    if conversation.get('conversation_id') == conversation_id
                    and int(conversation.get('conversation_short_id') or 0) == short_id
                ),
                None,
            )

    if interactive and args.days is None:
        days = ask_days()
    else:
        days = args.days

    if args.output:
        output_path = pathlib.Path(args.output).expanduser()
    else:
        selected = selected or {
            'name': '私聊会话',
            'conversation_short_id': short_id,
        }
        output_path = conversation_output_path(selected, args.output_dir)

    recent_path = recent_output_path(output_path, days) if days else None
    messages = DouyinAPI.export_private_history(
        auth,
        conversation_id,
        short_id,
        str(output_path),
        conversation_type=conversation_type,
        max_pages=args.max_pages,
        count=args.count,
        days=days,
        recent_output_path=str(recent_path) if recent_path else None,
    )
    if days:
        print(f'已更新完整历史：{os.path.abspath(output_path)}')
        print(f'已导出 {len(messages)} 条最近 {days} 天消息：{os.path.abspath(recent_path)}')
    else:
        print(f'已更新 {len(messages)} 条消息：{os.path.abspath(output_path)}')


if __name__ == '__main__':
    main()
