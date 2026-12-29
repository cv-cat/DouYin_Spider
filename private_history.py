# coding=utf-8
"""只读导出抖音私信历史记录。"""

import argparse
import os
import pathlib
import re
from collections import Counter

from dy_apis.douyin_api import DouyinAPI, recent_history_path as recent_output_path
from utils.common_util import load_env
from utils.private_images import image_directory
from utils.private_videos import video_directory


def build_parser():
    parser = argparse.ArgumentParser(description='只读导出抖音私信历史记录')
    parser.add_argument('--conversation-id', help='会话 ID')
    parser.add_argument('--short-id', type=int, help='会话短 ID')
    parser.add_argument('--conversation-type', type=int, default=1, help='会话类型，默认 1')
    parser.add_argument('--max-pages', type=int, default=20, help='最多翻页数，默认 20')
    parser.add_argument('--count', type=int, default=50, help='每页消息数，最多 50')
    parser.add_argument('--days', type=int, help='另存最近 N 天的消息，仅在该时段内下载所选媒体')
    parser.add_argument('--images', action='store_true', help='同步时下载并解密私信原图，默认不下载')
    parser.add_argument('--videos', action='store_true', help='同步时下载并解密私信原视频，默认不下载')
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
        index = int(choice)
    except ValueError as exc:
        raise RuntimeError('会话序号无效') from exc
    if not 1 <= index <= len(conversations):
        raise RuntimeError(f'会话序号无效，请输入 1 到 {len(conversations)} 之间的整数')
    return conversations[index - 1]


def safe_filename(name):
    """将会话名称转换为适合本地文件系统的文件名。"""
    name = str(name or '').strip()
    name = re.sub(r'[\\/:*?\"<>|\x00-\x1f]', '_', name)
    name = re.sub(r'\s+', ' ', name).strip(' .')
    return name[:100] or '未命名会话'


def conversation_output_path(conversation, output_dir, *, auth=None):
    """优先按短 ID 复用累计文件。首次按 ID 导出才需要查询会话名称。"""
    directory = pathlib.Path(output_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    short_id = str(conversation.get('conversation_short_id') or 'unknown')
    for path in sorted(directory.glob(f'*__{short_id}.json')):
        if path.is_file() and not re.search(r'__recent_\d+d$', path.stem.rpartition('__')[0]):
            return path

    if auth is not None:
        for item in DouyinAPI.list_private_conversations(auth):
            if (item.get('conversation_id') == conversation['conversation_id']
                    and str(item.get('conversation_short_id')) == short_id):
                conversation = item
                break
    name = safe_filename(conversation.get('name') or conversation.get('nickname'))
    return directory / f'{name}__{short_id}.json'


def ask_days():
    """交互询问要导出的最近天数；留空不按天数筛选。"""
    while True:
        value = input('请输入要导出的最近天数（直接回车不按天数筛选）：').strip()
        if not value:
            return None
        try:
            days = int(value)
        except ValueError:
            print('请输入正整数，或直接按回车不按天数筛选。')
            continue
        if days < 1:
            print('天数必须是大于等于 1 的整数。')
            continue
        return days


def main():
    parser = build_parser()
    args = parser.parse_args()
    auth = load_env()

    interactive = not args.conversation_id or args.short_id is None
    if interactive:
        conversations = DouyinAPI.list_private_conversations(auth)
        try:
            selected = choose_conversation(conversations)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
    else:
        selected = {
            'conversation_id': args.conversation_id,
            'conversation_short_id': args.short_id,
            'name': '私聊会话',
        }

    days = ask_days() if interactive and args.days is None else args.days
    if args.output:
        output_path = pathlib.Path(args.output).expanduser()
    else:
        output_path = conversation_output_path(selected, args.output_dir, auth=None if interactive else auth)

    recent_path = recent_output_path(output_path, days) if days else None
    image_counts = Counter()
    video_counts = Counter()
    try:
        messages = DouyinAPI.export_private_history(
            auth,
            selected['conversation_id'],
            selected['conversation_short_id'],
            str(output_path),
            conversation_type=selected.get('conversation_type') or args.conversation_type,
            max_pages=args.max_pages,
            count=args.count,
            days=days,
            recent_output_path=str(recent_path) if recent_path else None,
            download_images=args.images,
            image_counts=image_counts,
            download_videos=args.videos,
            video_counts=video_counts,
        )
    except (ValueError, OSError) as exc:
        raise SystemExit(f'私信导出失败：{exc}') from exc
    if days:
        print(f'已更新累计历史：{os.path.abspath(output_path)}')
        print(f'已导出 {len(messages)} 条最近 {days} 天消息：{os.path.abspath(recent_path)}')
    else:
        print(f'已更新 {len(messages)} 条消息：{os.path.abspath(output_path)}')
    if args.images:
        print(f"原图新增 {image_counts['saved']}，已有 {image_counts['existing']}，失败 {image_counts['failed']}，"
              f"目录 {image_directory(output_path).resolve()}")
    if args.videos:
        print(f"视频新增 {video_counts['saved']}，已有 {video_counts['existing']}，失败 {video_counts['failed']}，"
              f"目录 {video_directory(output_path).resolve()}")
    if image_counts['failed'] or video_counts['failed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
