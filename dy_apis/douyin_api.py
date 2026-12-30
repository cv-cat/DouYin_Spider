import base64
import hashlib
import json
import os
import pathlib
import re
import time
import traceback
import urllib
import uuid
from tempfile import NamedTemporaryFile

from utils import http_client as requests
requests.packages.urllib3.disable_warnings()
from lxml import html
from loguru import logger
from google.protobuf.json_format import MessageToDict as _message_to_dict


def protobuf_to_dict(message):
    return _message_to_dict(message, preserving_proto_field_name=True)

import static.Response_pb2 as ResponseProto
from builder.auth import DouyinAuth
from builder.header import HeaderBuilder, HeaderType
from builder.params import Params
from builder.proto import ProtoBuilder
from utils.fingerprint import get_profile
from utils.dy_util import splice_url, generate_a_bogus, generate_msToken, trans_cookies, generate_a_bogus_pure
from utils.im_wire import (
    IMWireError,
    as_int,
    as_list,
    as_text,
    build_im_envelope,
    nested,
    parse_chat_message,
    parse_content,
    parse_im_response,
    parse_proto,
    pb_int,
    pb_msg,
    pb_str,
)
from utils.private_images import IMAGE_MESSAGE_TYPE, export_private_images, image_directory
from utils.private_videos import VIDEO_MESSAGE_TYPE, export_private_videos, video_directory

# a_bogus 签名里内嵌 (aid, page_id)，按子域取值，走 live 域的接口必须显式指定
LIVE_HOST = 'live.douyin.com'


class LivePKAPIError(RuntimeError):
    """PK 上下文查询失败；保留上游业务码及原始响应供调用方处理。"""

    def __init__(self, endpoint, response):
        self.endpoint = endpoint
        self.response = response
        self.status_code = response.get('status_code')
        super().__init__(f'{endpoint}: status_code={self.status_code}')


def _live_id(data, name):
    value = data.get(f'{name}_str') or data.get(name)
    return str(value) if value not in (None, '', 0, '0') else None


def _live_web_rid(value):
    value = str(value).strip()
    if value.isascii() and value.isdigit():
        return value
    parsed = urllib.parse.urlparse(value)
    rid = parsed.path.strip('/')
    if (parsed.scheme in ('http', 'https') and parsed.hostname == LIVE_HOST
            and rid.isascii() and rid.isdigit()):
        return rid
    raise ValueError('web_rid 需要直播间号或 https://live.douyin.com/<直播间号>')



def check_risk_response(resp):
    """抖音风控拒绝时返回 HTTP 200 + 空 body 或 HTML 挑战页，原因只在响应头里，
    这里翻译成可读异常。直接 `resp.json()` 只会得到毫无信息量的 JSONDecodeError。
    """
    text = (resp.text or "").lstrip()
    if text.startswith("{") or text.startswith("["):
        return
    bd = resp.headers.get("X-Vc-Bdturing-Parameters")
    if bd:
        subtype = ""
        try:
            info = json.loads(base64.b64decode(bd + "=" * (-len(bd) % 4)))
            subtype = info.get("subtype", "")
        except Exception:
            pass
        raise RuntimeError(
            f"触发人机验证（bdturing {subtype or '未知类型'}）。"
            f"需在浏览器完成验证、或更换 IP / 降低请求频率后重试。logid={resp.headers.get('X-Tt-Logid')}")
    pp = resp.headers.get("X-Tt-Verify-Passport-Decision")
    if pp:
        scene = ""
        try:
            scene = json.loads(pp)["event_params"]["verify_scene"]
        except Exception:
            pass
        raise RuntimeError(
            f"需要二次身份验证（scene={scene or '未知'}）。"
            f"多为缺少 x-tt-session-dtrait 或账号风控所致。logid={resp.headers.get('X-Tt-Logid')}")
    if not text:
        raise RuntimeError(
            f"接口返回空响应（HTTP {resp.status_code}），通常是签名参数不对或被风控拦截。"
            f"logid={resp.headers.get('X-Tt-Logid')}")
    if "__ac_nonce" in text or "_$jsvmprt" in text:
        raise RuntimeError(
            f"命中 acrawler 挑战页（HTTP {resp.status_code}）。需要 __ac_signature，"
            f"该签名尚未纯算实现。logid={resp.headers.get('X-Tt-Logid')}")
    raise RuntimeError(
        f"接口返回非 JSON（HTTP {resp.status_code}），前 120 字：{text[:120]!r}。"
        f"logid={resp.headers.get('X-Tt-Logid')}")


def recent_history_path(output_path, days):
    """生成最近 N 天的独立文件名，保留会话短 ID 后缀。"""
    path = pathlib.Path(output_path)
    name, separator, short_id = path.stem.rpartition('__')
    if separator and short_id:
        return path.with_name(f'{name}__recent_{days}d__{short_id}{path.suffix}')
    return path.with_name(f'{path.stem}__recent_{days}d{path.suffix}')


def parse_aweme_id(url: str):
    """从作品链接里取 aweme_id，并归一化成 /video/ 形式的 referer。

    支持 `/video/<id>`、`/note/<id>`（图文）与带 `modal_id=<id>` 的链接。
    """
    m = re.search(r'/(?:video|note|slides)/(\d+)', url) or re.search(r'modal_id=(\d+)', url)
    if not m:
        raise ValueError(f"无法从链接中解析 aweme_id: {url}")
    aweme_id = m.group(1)
    return aweme_id, f'https://www.douyin.com/video/{aweme_id}'


class DouyinAPI:
    douyin_url = 'https://www.douyin.com'
    live_url = 'https://live.douyin.com'
    creator = "https://creator.douyin.com"

    # Current PC IM business message types (the protobuf field is an integer;
    # payload remains a JSON string).  Keep these public for callers building
    # less common card variants.
    IM_TEXT = 7
    IM_BIG_EMOJI = 5
    IM_STORY_PICTURE = IMAGE_MESSAGE_TYPE
    IM_STORY_VIDEO = VIDEO_MESSAGE_TYPE
    IM_VOICE = 17
    IM_ENCRYPT_VOICE = 109
    IM_SHARE_AWEME = 8
    IM_SHARE_PHOTOS = 77
    IM_SHARE_WEB = 26
    IM_SHARE_USER = 25
    IM_FILE = 6
    IM_SHARE_LIVE = 21
    IM_SHARE_COMMENT = 105
    IM_DYNAMIC_CARD = 110
    IM_SHARE_ARTICLE = 168
    IM_READ_RECEIPT = 50001

    _HISTORY_TYPE_NAMES = {
        IM_BIG_EMOJI: '大表情',
        IM_FILE: '文件',
        IM_TEXT: '文本',
        IM_SHARE_AWEME: '视频分享',
        IM_VOICE: '语音',
        IM_SHARE_LIVE: '直播间分享',
        IM_SHARE_USER: '用户主页分享',
        IM_SHARE_WEB: '网页分享',
        IM_STORY_PICTURE: '图片',
        IM_STORY_VIDEO: '视频',
        IM_SHARE_PHOTOS: '图文分享',
        IM_SHARE_COMMENT: '评论分享',
        IM_ENCRYPT_VOICE: '加密语音',
        IM_DYNAMIC_CARD: '动态卡片',
        IM_SHARE_ARTICLE: '文章分享',
        IM_READ_RECEIPT: '已读通知',
    }
    _WORK_LINK_TYPES = (IM_SHARE_AWEME, IM_SHARE_PHOTOS, IM_SHARE_COMMENT, IM_DYNAMIC_CARD)
    _HISTORY_HEADER_FIELDS = (
        'conversation_id', 'conversation_type', 'server_message_id',
        'index_in_conversation', 'conversation_short_id',
        'message_type', 'message_type_name', 'aweme_url', 'local_image_url', 'local_video_url',
        'sender_uid', 'sender_sec_uid', 'sender_nickname', 'is_self', 'timestamp_ms',
    )

    @staticmethod
    def get_user_all_work_info(auth, user_url: str, **kwargs) -> list:
        """
        获取用户全部作品信息.
        :param auth: DouyinAuth object.
        :param user_url: 用户主页URL.
        :return: 全部作品信息.
        """
        max_cursor = "0"
        work_list = []
        while True:
            res_json = DouyinAPI.get_user_work_info(auth, user_url, max_cursor)
            if "aweme_list" not in res_json.keys():
                break
            works = res_json["aweme_list"]
            max_cursor = str(res_json["max_cursor"])
            work_list.extend(works)
            if res_json["has_more"] != 1:
                break
        return work_list


    @staticmethod
    def get_user_work_info(auth, user_url: str, max_cursor, **kwargs) -> dict:
        """
        获取用户作品信息.
        :param auth: DouyinAuth object.
        :param user_url:  用户主页URL.
        :param max_cursor:  上一次请求的max_cursor.
        :return:
        """
        api = f"/aweme/v1/web/aweme/post/"
        user_id = user_url.split("/")[-1].split("?")[0]
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(user_url)
        headers.with_uifid(auth)
        # 字段与顺序照 2026-08-16 抓包（46 项）。注意几处只能看抓包才知道的细节：
        #   - version_code 是 290100 / 29.1.0，**这个接口特有**，不是主站通用的 170400
        #   - whale_cut_token 是**空值字段**，浏览器确实发（`whale_cut_token=`）。
        #     早先误判成"浏览器不发"并删掉了，根因是 parse_qsl 默认 keep_blank_values=False
        #     会把空值字段整个丢掉，对账脚本因此看不见它 —— 比对 query 一定要开 keep_blank_values
        #   - verifyFp / fp 在 **a_bogus 之后**（aweme/detail 那边却在之前，逐接口不同）
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("sec_user_id", user_id)
        params.add_param("max_cursor", max_cursor)
        params.add_param("locate_query", 'false')
        params.add_param("show_live_replay_strategy", '1')
        params.add_param("need_time_list", '1' if max_cursor == '0' else '0')
        params.add_param("time_list_query", '0')
        params.add_param("whale_cut_token", '')
        params.add_param("cut_version", '1')
        params.add_param("count", '18')
        params.add_param("publish_video_strategy_type", '2')
        # 实录：自己主页发 0、他人主页发 1。写死 0 去爬别人的作品与浏览器不一致，
        # 这里按 sec_user_id 是否是登录者本人来取（拿不到自己的 sec_uid 就按他人算）。
        _own = getattr(auth, 'sec_uid', None) or getattr(auth, '_sec_uid', None)
        params.add_param("from_user_page", '0' if (_own and _own == user_id) else '1')
        params.add_param("update_version_code", '170400')
        params.add_param("pc_client_type", '1')
        params.add_param("pc_libra_divert", 'Windows')
        params.add_param("support_h265", '1')
        params.add_param("support_dash", '1')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("version_code", '290100')
        params.add_param("version_name", '29.1.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        params.add_param("round_trip_time", '0')
        params.with_web_id(auth, user_url)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.with_verify_fp(auth)
        # 这个接口在 secsdk 的 webSign 策略表里，末尾还要带 timestamp + 签名
        resp = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                            headers=headers.get(), cookies=auth.cookie, verify=False)
        check_risk_response(resp)
        result = resp.json()
        if hasattr(auth, "main_read_verified"):
            auth.main_read_verified = True
        return result

    @staticmethod
    def get_work_info(auth, url: str) -> dict:
        """
        获取作品信息.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :return: JSON.
        """
        api = f"/aweme/v1/web/aweme/detail/"
        aweme_id, url = parse_aweme_id(url)
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(url)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("aweme_id", aweme_id)
        # 实录里 aweme_id 之后紧跟这两个，缺了会少字段（2026-08-16 抓包）
        params.add_param("request_source", "600")
        params.add_param("origin_type", "video_page")
        # 公共组用 with_platform()：字段/顺序与浏览器同源接口一致，
        # 手写那版缺 pc_libra_divert / support_* ，会触发风控。
        # 但 version_code 必须回到 190500/19.5.0 —— 实录里 aweme/detail 就是这个值
        # （2026-08-22 用 browser_capture.json 做值层面对账时发现：上一轮换
        #  with_platform() 时把它一起降成了通用的 170400，属于自己引入的回退）。
        # version_code 是**按接口**取值的，不是全站一个常量：实录 63 条里
        # 59 条是 170400，但 aweme/detail=190500、aweme/post=290100、
        # general/search/single=190600，各自前端模块自带版本号。
        params.with_platform(round_trip_time='50', version_code='190500',
                             version_name='19.5.0')
        params.with_web_id(auth, url)
        params.with_uifid(auth)
        # 这个接口的 verifyFp / fp 在 msToken **之前**（各接口位置不同，以抓包为准）
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 这个接口在 secsdk 的 webSign 策略表里，末尾还要带 timestamp + 签名
        resp = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                            headers=headers.get(), cookies=auth.cookie, verify=False)
        check_risk_response(resp)
        result = resp.json()
        if hasattr(auth, "main_read_verified"):
            auth.main_read_verified = True
        return result

    @staticmethod
    def get_work_out_comment(auth, url: str, cursor: str = '0', **kwargs) -> dict:
        """
        获取作品的全部一级评论.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :param cursor: 评论游标.
        :return: JSON.
        """
        api = f"/aweme/v1/web/comment/list/"
        aweme_id, url = parse_aweme_id(url)
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(url)
        headers.with_uifid(auth)
        # 浏览器在这个接口上**带 bd-ticket-guard 全套**（2026-08-16 实录 headers_wire 确认）
        headers.with_bd_readonly(auth)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("aweme_id", aweme_id)
        params.add_param("cursor", cursor)
        params.add_param("count", "5")
        params.add_param("item_type", "0")
        # whale_cut_token / rcFT 是**空值字段**，浏览器确实发（`whale_cut_token=&...&rcFT=`）。
        # 别再用 parse_qsl 的默认行为去判断"浏览器发没发"——它会静默丢掉空值字段。
        params.add_param("whale_cut_token", "")
        params.add_param("cut_version", "1")
        params.add_param("rcFT", "")
        # 公共组改用 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, url)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        check_risk_response(resp)
        resp_json = resp.json()
        return resp_json

    @staticmethod
    def get_work_all_out_comment(auth, url: str, **kwargs) -> list:
        """
        获取作品全部一级评论.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :return:
        """
        cursor = "0"
        comment_list = []
        while True:
            res_json = DouyinAPI.get_work_out_comment(auth, url, cursor)
            comments = res_json["comments"]
            cursor = str(res_json["cursor"])
            if comments is None or len(comments) == 0:
                break
            comment_list.extend(comments)
            if res_json["has_more"] != 1:
                break
        return comment_list

    @staticmethod
    def get_work_inner_comment(auth, comment: dict, cursor: str, count: str = '3', **kwargs):
        """
        获取作品评论的二级评论.
        :param count: 要获取的二级评论数量.
        :param auth: DouyinAuth object.
        :param comment: 一级评论信息.
        :param cursor: 评论游标.
        :return:
        """
        api = f"/aweme/v1/web/comment/list/reply/"
        aweme_id = comment['aweme_id']
        comment_id = comment['cid']
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f'https://www.douyin.com/video/{aweme_id}'
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("item_id", aweme_id)
        params.add_param("comment_id", comment_id)
        params.add_param("cut_version", "1")
        params.add_param("cursor", cursor)
        params.add_param("count", count)
        params.add_param("item_type", "0")
        # 这个端点**严格校验 a_bogus**（少数几个之一），签名输入必须和浏览器逐字节一致：
        #   - 公共组用 with_platform()，老的手写参数组缺 pc_libra_divert/support_*
        #   - **不带 uifid**
        #   - verifyFp / fp 放在 a_bogus **之后**，不参与签名
        # 三者错一个就会被判 bdturing（2026-08-16 用浏览器实录逐项比对确认）
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        check_risk_response(resp)
        resp_json = resp.json()
        return resp_json

    @staticmethod
    def get_work_all_inner_comment(auth, comment: dict, **kwargs) -> list:
        """
        获取作品评论的全部二级评论.
        :param auth: DouyinAuth object.
        :param comment: 一级评论信息.
        :return: 二级评论列表.
        """
        cursor = "0"
        count = '5'
        comment_list = []
        while True:
            res_json = DouyinAPI.get_work_inner_comment(auth, comment, cursor, count)
            comments = res_json["comments"]
            cursor = str(res_json["cursor"])
            if type(comments) is list and len(comments) > 0:
                comment_list.extend(comments)
            if res_json["has_more"] != 1:
                break
        return comment_list

    @staticmethod
    def get_work_all_comment(auth, url: str, **kwargs):
        """
        获取作品全部评论.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :return: 全部评论列表.
        """
        out_comment_list = DouyinAPI.get_work_all_out_comment(auth, url)
        for comment in out_comment_list:
            comment['reply_comment'] = []
            if comment['reply_comment_total'] > 0:
                inner_comment_list = DouyinAPI.get_work_all_inner_comment(auth, comment)
                comment['reply_comment'] = inner_comment_list
        return out_comment_list

    @staticmethod
    def get_user_info(auth, user_url: str, **kwargs) -> dict:
        """
        获取用户信息.
        :param auth: DouyinAuth object.
        :param user_url: 用户主页URL.
        :return: 用户信息.
        """
        api = f"/aweme/v1/web/user/profile/other/"
        user_id = user_url.split("/")[-1].split("?")[0]
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(user_url)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("publish_video_strategy_type", '2')
        params.add_param("source", 'channel_pc_web')
        params.add_param("sec_user_id", user_id)
        params.add_param("personal_center_strategy", '1')
        # 2026-08-16 用户真实 Chrome 实录：personal_center_strategy 之后还有这两个，以前全漏了
        params.add_param("profile_other_record_enable", '1')
        params.add_param("land_to", '1')
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash，
        # 且 round_trip_time 写死 100（实录是 0）
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, user_url)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 实录里 verifyFp / fp 在 a_bogus **之后**
        params.with_verify_fp(auth)
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        check_risk_response(resp)
        return resp.json()

    @staticmethod
    def search_general_work(auth, query: str, sort_type: str = '0', publish_time: str = '0', offset: str = '0',
                            filter_duration="", search_range="", content_type="", **kwargs):
        """
        搜索综合频道作品.
        :param auth: DouyinAuth object.
        :param query: 搜索关键字.
        :param sort_type: 排序方式 0 综合排序, 1 最多点赞, 2 最新发布.
        :param publish_time: 发布时间 0 不限, 1 一天内, 7 一周内, 180 半年内.
        :param offset: 搜索结果偏移量.
        :param filter_duration: 视频时长 空字符串 不限, 0-1 一分钟内, 1-5 1-5分钟内, 5-10000 5分钟以上
        :param search_range: 搜索范围 0 不限, 1 最近看过, 2 还未看过, 3 关注的人
        :param content_type: 内容形式 0 不限, 1 视频, 2 图文
        :return: JSON数据.
        """
        api = f"/aweme/v1/web/general/search/single/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f'https://www.douyin.com/search/{urllib.parse.quote(query)}?aid={uuid.uuid4()}&type=general'
        headers.set_referer(refer)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("search_channel", "aweme_general")
        params.add_param("enable_history", "1")
        # 综合频道的后端不会从 is_filter_search 反推出具体条件；五个值
        # 必须作为 JSON 一起传递，否则排序/发布时间等筛选只显示为已筛选，
        # 实际结果仍按默认条件返回。
        filter_selected = json.dumps({
            "sort_type": str(sort_type),
            "publish_time": str(publish_time),
            "filter_duration": str(filter_duration),
            "search_range": str(search_range),
            "content_type": str(content_type),
        }, ensure_ascii=False, separators=(",", ":"))
        params.add_param("filter_selected", filter_selected)
        params.add_param("keyword", query)
        params.add_param("search_source", "tab_search")
        params.add_param("query_correct_type", "1")
        params.add_param("is_filter_search", '0' if not any(
            [sort_type != '0', publish_time != '0', filter_duration, search_range, content_type]) else '1')
        # from_group_id / pc_search_top_1_params / search_id 都是**空值字段**，
        # 浏览器确实发。实录顺序：is_filter_search → from_group_id → disable_rs
        params.add_param("from_group_id", "")
        params.add_param("disable_rs", "0")
        params.add_param("offset", offset)
        params.add_param("count", '15')
        params.add_param("need_filter_settings", '1' if offset == '0' else '0')
        params.add_param("list_type", "single")
        # 搜索页特有的两个：pc_search_top_1_params 是前端埋点上下文，search_id 翻页时才有值
        params.add_param("pc_search_top_1_params", '{"enable_ai_search_top_1":1}')
        params.add_param("search_id", kwargs.get("search_id", ""))
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash
        # 实录：search 系接口 version_code=190600/19.6.0，与主站通用的 170400 不同
        params.with_platform(round_trip_time='0', version_code='190600', version_name='19.6.0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        # 综合搜索风控(antispam_check)只认新算法签名：纯算 a_bogus（Python 原生执行 bdms VMP）
        params.add_param('a_bogus', generate_a_bogus_pure(api, splice_url(params.get())))
        # 搜索接口的 verifyFp / fp 在 a_bogus **之后**（与评论接口相反，以抓包为准）
        params.with_verify_fp(auth)
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        check_risk_response(resp)
        return resp.json()

    @staticmethod
    def search_some_general_work(auth, query: str, num: int, sort_type: str, publish_time: str, filter_duration="", search_range="", content_type="", **kwargs) -> list:
        """
        搜索指定数量综合频道作品.
        :param auth: DouyinAuth object.
        :param query: 搜索关键字.
        :param num: 搜索结果数量.
        :param sort_type: 排序方式 0 综合排序, 1 最多点赞, 2 最新发布.
        :param publish_time: 发布时间 0 不限, 1 一天内, 7 一周内, 180 半年内.
        :param filter_duration: 视频时长 空字符串 不限, 0-1 一分钟内, 1-5 1-5分钟内, 5-10000 5分钟以上
        :param search_range: 搜索范围 0 不限, 1 最近看过, 2 还未看过, 3 关注的人
        :param content_type: 内容形式 0 不限, 1 视频, 2 图文
        :return: 作品列表.
        """
        offset = "0"
        work_list = []
        while True:
            res_json = DouyinAPI.search_general_work(auth, query, sort_type, publish_time, offset,
                                                     filter_duration, search_range, content_type)
            works = [w for w in res_json["data"] if w.get("aweme_info")]
            work_list.extend(works)
            if res_json["has_more"] != 1 or len(work_list) >= num:
                break
            offset = str(int(offset) + len(res_json["data"]))
        if len(work_list) > num:
            work_list = work_list[:num]
        return work_list

    @staticmethod
    def search_some_user(auth, query: str, num: int, **kwargs) -> list:
        """
        搜索指定数量用户.
        :param auth: DouyinAuth object.
        :param query: 搜索关键字.
        :param num: 搜索结果数量.
        :return: 用户列表.
        """
        offset = "0"
        count = "25"
        user_list = []
        while True:
            res_json = DouyinAPI.search_user(auth, query, offset, count)
            users = res_json["user_list"]
            user_list.extend(users)
            if res_json["has_more"] != 1 or len(user_list) >= num:
                break
            offset = str(int(offset) + int(count))
        if len(user_list) > num:
            user_list = user_list[:num]
        return user_list


    @staticmethod
    def search_user(auth, query: str, offset: str = '0', num: str = '25', douyin_user_fans="", douyin_user_type="", **kwargs):
        """
        搜索用户.
        :param auth: DouyinAuth object.
        :param query:  搜索关键字.
        :param offset:  搜索结果偏移量.
        :param num:  搜索结果数量.
        :param douyin_user_fans: 粉丝数量 空字符串 (0_1k 1000以下) (1k_1w 1000-10000) (1w_10w 10000-100000) (10w_100w 10w-100w粉丝) (100w_ 100w以上)
        :param douyin_user_type: 用户类型 空字符串 不限 common_user 普通用户 enterprise_user 企业用户 personal_user 个人认证用户
        :return: JSON数据.
        """
        # 结尾斜杠不能少，浏览器实测就是 /search/
        api = "/aweme/v1/web/discover/search/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f'https://www.douyin.com/search/{urllib.parse.quote(query)}?type=user'
        headers.set_referer(refer)
        uifid = auth.cookie.get('UIFID', '')
        if uifid:
            headers.set_header("uifid", uifid)
        has_filter = bool(douyin_user_fans or douyin_user_type)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("search_channel", 'aweme_user_web')
        if has_filter:
            params.add_param("search_filter_value",
                             r'{"douyin_user_fans":["%s"],"douyin_user_type":["%s"]}'
                             % (douyin_user_fans, douyin_user_type))
        params.add_param("keyword", query)
        params.add_param("search_source", 'normal_search')
        params.add_param("query_correct_type", '1')
        params.add_param("is_filter_search", '1' if has_filter else '0')
        params.add_param("from_group_id", '')
        params.add_param("disable_rs", '0')
        params.add_param("offset", offset)
        params.add_param("count", num)
        params.add_param("need_filter_settings", '1' if offset == '0' else '0')
        params.add_param("list_type", 'single')
        params.add_param("pc_search_top_1_params", '{"enable_ai_search_top_1":1}')
        params.add_param("update_version_code", '170400')
        params.add_param("pc_client_type", '1')
        params.add_param("pc_libra_divert", 'Windows')
        params.add_param("support_h265", '1')
        params.add_param("support_dash", '1')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("version_code", '170400')
        params.add_param("version_name", '17.4.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        params.add_param("round_trip_time", '50')
        params.with_web_id(auth, refer)
        if uifid:
            params.add_param("uifid", uifid)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 搜索接口的 verifyFp / fp 在 a_bogus 之后，与评论接口相反
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        check_risk_response(resp)
        return resp.json()

    @staticmethod
    def search_live(auth, query: str, offset: str = '0', num: str = '15', **kwargs):
        """
        搜索直播.
        :param auth: DouyinAuth object.
        :param query:  搜索关键字.
        :param offset:  搜索结果偏移量.
        :param num:  搜索数量.
        :return: JSON数据.
        """
        api = "/aweme/v1/web/live/search/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f'https://www.douyin.com/search/{urllib.parse.quote(query)}?aid={uuid.uuid4()}&type=live'
        headers.set_referer(refer)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("search_channel", 'aweme_live')
        params.add_param("keyword", query)
        params.add_param("search_source", 'normal_search')
        params.add_param("query_correct_type", '1')
        params.add_param("is_filter_search", '0')
        params.add_param("from_group_id", '')
        params.add_param("disable_rs", '0')
        params.add_param("offset", offset)
        params.add_param("count", num)
        params.add_param("need_filter_settings", '1' if offset == '0' else '0')
        params.add_param("list_type", 'single')
        # 实录：list_type 之后是 pc_search_top_1_params（空值），再进公共组
        params.add_param("pc_search_top_1_params", '{"enable_ai_search_top_1":1}')
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 实录里 verifyFp / fp 在 a_bogus 之后
        params.with_verify_fp(auth)
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        check_risk_response(resp)
        return resp.json()

    @staticmethod
    def search_some_live(auth, query: str, num: int, **kwargs) -> list:
        """
        搜索指定数量直播.
        :param auth: DouyinAuth object.
        :param query:  搜索关键字.
        :param num:  搜索数量.
        :return: 直播列表.
        """
        offset = "0"
        count = "15"
        live_list = []
        while True:
            res_json = DouyinAPI.search_live(auth, query, offset, count)
            lives = res_json["data"]
            live_list.extend(lives)
            if res_json["has_more"] != 1 or len(live_list) >= num:
                break
            offset = str(int(offset) + int(count))
        if len(live_list) > num:
            live_list = live_list[:num]
        return live_list

    @staticmethod
    def get_user_favorite(auth, sec_id: str, max_cursor: str = '0', num: str = '18', **kwargs):
        """
        获取用户收藏.
        :param auth: DouyinAuth object.
        :param sec_id:  用户SECID.
        :param max_cursor:  翻页游标.
        :param num: 要获取的收藏数量.
        :return: JSON.
        """
        headers = HeaderBuilder.build(HeaderType.GET)
        refer = f"https://www.douyin.com/user/{sec_id}?showTab=like"
        headers.set_referer(refer)
        headers.with_uifid(auth)
        # 实录 headers_wire 里这个接口带 bd-ticket-guard 全套
        headers.with_bd_readonly(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        # 以前这里写死了别人的 sec_user_id，收藏页取的根本不是入参那个用户
        params.add_param("sec_user_id", sec_id)
        params.add_param("max_cursor", max_cursor)
        params.add_param("min_cursor", '0')
        # whale_cut_token 是空值字段，浏览器确实发（`whale_cut_token=`）
        params.add_param("whale_cut_token", '')
        params.add_param("cut_version", '1')
        params.add_param("count", num)
        params.add_param("publish_video_strategy_type", '2')
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth=auth, url=refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        # 实录里这个接口 **不带 msToken**（a_bogus 之后直接是 timestamp）
        params.with_a_bogus()
        response = requests.get(
            params.signed_url('https://www.douyin.com/aweme/v1/web/aweme/favorite/', auth),
            headers=headers.get(), cookies=auth.cookie, verify=False)
        check_risk_response(response)
        return response.json()


    @staticmethod
    def get_my_uid(auth, **kwargs) -> int:
        """
        获取自己的用户ID.
        :param auth: DouyinAuth object.
        :return: 用户ID.
        """
        url = 'https://www.douyin.com/aweme/v1/web/query/user/'
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = 'https://www.douyin.com/'
        headers.set_header('referer', refer)
        headers.with_uifid(auth)
        params = Params()
        params.add_param('publish_video_strategy_type', '2')
        params.with_platform()
        params.with_uifid(auth)
        params.with_web_id(auth, refer)
        params.add_param('verifyFp', auth.cookie['s_v_web_id'])
        params.add_param('fp', auth.cookie['s_v_web_id'])
        params.with_a_bogus()
        resp = requests.get(url, params=params.get(), verify=False, headers=headers.get(), cookies=auth.cookie)
        check_risk_response(resp)
        resp_json = resp.json()
        return int(resp_json['user_uid'])

    @staticmethod
    def get_my_sec_uid(auth, **kwargs) -> str:
        """
        获取自己的SECID.

        主站 `/user/self` 已改成客户端渲染，HTML 里不再有 secUid（2026-08-16 复核），
        所以走创作者中心的 user/info 拿（同一套 cookie），HTML 仅作兜底。
        :param auth: DouyinAuth object.
        :return: SECID.
        """
        try:
            resp = requests.get(
                "https://creator.douyin.com/web/api/media/user/info/",
                headers={
                    "accept": "application/json, text/plain, */*",
                    "accept-language": HeaderBuilder.accept_language,
                    "referer": "https://creator.douyin.com/creator-micro/home",
                    "user-agent": HeaderBuilder.ua,
                },
                cookies=auth.cookie, verify=False, timeout=20,
            )
            sec_uid = ((resp.json() or {}).get("user") or {}).get("sec_uid")
            if sec_uid:
                return sec_uid
        except Exception:
            pass

        headers = HeaderBuilder().build(HeaderType.GET)
        response = requests.get("https://www.douyin.com/user/self", headers=headers.get(),
                                cookies=auth.cookie, params={"from_tab_name": "main"})
        found = re.findall(r'\\"secUid\\":\\"(.*?)\\"', response.text)
        if not found:
            raise RuntimeError("未取到 sec_uid：创作者接口与主站 HTML 都没拿到，请检查登录态")
        return found[0]


    @staticmethod
    def get_live_info(auth: DouyinAuth, live_id, **kwargs) -> tuple[dict, dict]:
        """
        获取直播间信息.
        :param live_id: 直播间ID
        :return: 直播间ID, 用户ID, ttwid
        """
        url = "https://live.douyin.com/" + live_id
        headers = {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
            "accept-language": "zh-CN,zh;q=0.9,zh-TW;q=0.8,en;q=0.7,ja;q=0.6",
            "cache-control": "no-cache",
            "pragma": "no-cache",
            "priority": "u=0, i",
            "referer": "https://live.douyin.com/?from_nav=1",
            "sec-ch-ua": "\"Not)A;Brand\";v=\"8\", \"Chromium\";v=\"138\", \"Google Chrome\";v=\"138\"",
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": "\"Windows\"",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "same-origin",
            "upgrade-insecure-requests": "1",
            "user-agent": get_profile()["ua"]
        }
        kwargs.setdefault("timeout", 30)
        # Use the same persistent Auth transport as the main-site calls.  The
        # live landing page may rotate ``ttwid``; absorbing that Set-Cookie is
        # required before the following REST/WebSocket handshake.  Older code
        # indexed the response cookie directly and crashed when an edge did
        # not rotate it on every visit.
        resp = auth.request("GET", url, headers=headers, verify=False, **kwargs)
        try:
            from utils.passport import merge_set_cookies
            merge_set_cookies(auth, resp.cookies.get_dict())
        except Exception:
            logger.debug("Error ignored while merging cookies: ", traceback.format_exc())
            pass
    
        ttwid = resp.cookies.get("ttwid") or getattr(auth, "cookie", {}).get("ttwid", "")

        def parse_response(text: str) -> tuple[dict, dict]:
            # pathlib.Path(f'html1').write_text(text)

            scripts: list[str] = html.fromstring(text).xpath('//script/text()')

            for i,s in enumerate(filter(lambda s: 'roomId' in s, scripts)):
                data = {} # try pasing the payload json. failures are ok
                try:
                    data = json.loads(s.split('(', 1)[1].rsplit(')', 1)[0])  # s = __pace.push([1,"...<escaped json>..."])
                    data = json.loads(re.split(r'^\w+:', data[1], 1)[1])  # data[1] = "d:[...<escaped json>...]"
                    # pathlib.Path(f'script1.{i}').write_text(s)
                    # pathlib.Path(f'json1.{i}').write_text(json.dumps(data, ensure_ascii=False, indent=4))
                    if "state" not in data[-1]:
                        continue
                    data = data[-1]["state"] # ["$","$L12",null,{"state":...}]
                    roomInfo = data["roomStore"]["roomInfo"]
                    odin = data["userStore"]["odin"]

                    if 'roomId' not in roomInfo: # 刚下播时可能为空
                        errorPrompts = data.get("detailExtra", {}).get("errorPrompts")
                        if errorPrompts:
                            logger.info(errorPrompts)
                        else:
                            logger.debug('Not found roomId in data: ' + json.dumps(data, ensure_ascii=False))
                        return {}, {}

                    return {
                        "room_id": roomInfo["roomId"],
                        "anchor_id": roomInfo["anchor"]["id_str"],
                        "sec_uid": roomInfo["anchor"]["sec_uid"],
                        # 2 是直播中 4 是未开播
                        "room_status": roomInfo["room"]["status"],
                        "room_title": roomInfo["room"]["title"],
                        "ttwid": ttwid,
                        "user_id": odin["user_unique_id"], # of the cookie user
                        "user_unique_id": odin["user_unique_id"],
                    }, data
                except Exception as e:
                    logger.debug(traceback.format_exc())

            logger.debug("Unable to parse payload script as JSON.")

            if "roomId" in text:
                text_ = text.replace(r'\"', '"') # remove messy escapes
                def _first(pattern):
                    match = re.search(pattern, text_)
                    return match.groups() if match else [""]
                try:
                    room_id = _first(r'"roomId": *"(\d+)"')[0]
                    user_id = _first(r'"user_unique_id": *"(\d+)"')[0]
                    anchor_id = _first(r'"anchor": *\{[^{}]*?"id_str": *"(\d+)"')[0]
                    sec_uid = _first(r'"sec_uid": *"([^\"]+)"')[0]
                    room_info = _first(r'"roomInfo":\{"room":\{"id_str":".*?","status":(.*?),"status_str":".*?","title":"(.*?)"')

                    if room_id and user_id:
                        return {
                            "room_id": room_id,
                            "anchor_id": anchor_id,
                            "sec_uid": sec_uid,
                            "room_status": room_info[0],
                            "room_title": room_info[1] if len(room_info)==2 else "",
                            "ttwid": ttwid,
                            "user_id": user_id,
                            "user_unique_id": user_id,
                        }, {}
                    else:
                        raise Exception(None)
                except Exception:
                    logger.debug(f"Can't parse room info from reponse text. {traceback.format_exc()}")
            else:
                logger.debug("Not found roomId in response text.")

            return {}, {}

        result, data = parse_response(resp.text)
        if result:
            # A parsed room page is the first concrete live-REST
            # verification point.  Construction of a shared Auth
            # alone does not imply this flag.
            auth.live_rest_verified = True
        logger.debug(result)
        return result, data

    @staticmethod
    def _live_ecom_headers(url):
        """live.douyin.com 上电商接口的请求头。

        实录（2026-08-17 `/live/promotions/pop/v3/` 的 wire dump）里只有
        `uifid` / `referer` / `user-agent` / `accept` 四个业务头，
        **不发 `sec-ch-ua` 三兄弟** —— 这点和主站 aweme XHR 相反（那边要发），
        和 creator 域一致。
        """
        headers = HeaderBuilder.build(HeaderType.GET)
        headers.set_referer(url)
        for key in ("sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"):
            headers.remove_header(key)
        return headers

    @staticmethod
    def get_live_production(auth, url: str, room_id: str, author_id: str, offset: str = '0',
                            ecom_scene_id: str = '1001', **kwargs):
        """
        获取直播间正在讲解的商品（小黄车弹窗卡）。
        :param auth: DouyinAuth object.
        :param url: 直播间链接.
        :param room_id: 直播间ID
        :param author_id: 主播ID
        :param offset: 兼容旧签名，本端点一次给全，不分页（忽略）。
        :return: JSON，`promotions` 是商品列表，每项含 promotion_id / product_id /
            title / min_price / max_price（单位：分）/ cover / detail_url / shop_id /
            status / in_stock 等。

        2026-08-17 换端点的原因（拿真带货直播间实测，room 7674681830785321762）：
        原实现打的 `/live/promotions/page/`（「全部商品」面板）在服务端已经坏了，
        判据是**真实浏览器**发同样的请求也是 HTTP 200 + 空 body，页面上直接显示
        「服务异常，重新刷新试试」；`/live/promotions/page/top/` 则返回
        `status_code=100111 系统开小差了`。与登录态无关，也与电商授权无关
        （`getUserAuth` 已确认 `auth_flag=1` 仍然是空）。
        当前 PC 直播间真正在用、且能拿到数据的是这个 `pop/v3`。
        """
        api = "/live/promotions/pop/v3/"
        headers = DouyinAPI._live_ecom_headers(url)
        headers.with_uifid(auth)
        # entrance_info 是 JSON 串且**发出去时要整体 URL 编码**（实录如此）
        entrance_info = json.dumps({
            "room_id": room_id,
            "anchor_id": author_id,
            "carrier_type": "live_popup_card",
            "ecom_scene_id": ecom_scene_id,
        }, separators=(",", ":"))
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("room_id", room_id)
        params.add_param("author_id", author_id)
        params.add_param("live_scene_id", "0")
        params.add_param("entrance_info", urllib.parse.quote(entrance_info, safe=""))
        params.with_live_platform()
        params.with_web_id(auth, url)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus(host=LIVE_HOST)
        res = requests.get(f'{DouyinAPI.live_url}{api}', headers=headers.get(), cookies=auth.cookie,
                           params=params.get(), verify=False)
        if not res.content:
            # 该房间没有挂商品时也是空响应，不能当签名错误
            logger.info(f"直播间商品接口返回空响应（多为该直播间未挂商品），room_id={room_id}")
            return {"promotions": []}
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_all_live_production(auth, url: str, **kwargs):
        """
        获取直播间的商品列表.
        :param auth: DouyinAuth object.
        :param url: 直播间链接.
        :return: 商品列表（list）。

        `pop/v3` 一次返回整个轮播列表，没有游标，所以这里不再翻页。
        「全部商品」那个分页端点已经服务端不可用，见 `get_live_production`。
        """
        room_info, _ = DouyinAPI.get_live_info(auth, url.split("/")[-1].split("?")[0])
        if not room_info:
            raise RuntimeError(f"未能解析直播间信息: {url}")
        room_id = room_info["room_id"]
        # get_live_info 返回的主播 ID 字段名是 anchor_id
        author_id = room_info["anchor_id"]
        res_json = DouyinAPI.get_live_production(auth, url, room_id, author_id)
        return res_json.get("promotions") or []

    @staticmethod
    def get_live_production_detail(auth, url, promotion_id, origin_type: str = '638303', **kwargs):
        """
        获取商品详情（详情图 / 规格 / 详情页跳转链接）。
        :param auth: DouyinAuth object.
        :param url: 来源页链接（直播间链接即可，作 referer）。
        :param promotion_id: 商品ID，取 `get_live_production` 返回的 `promotion_id`。
        :param origin_type: 来源标识，直播间取 `638303`（商品 `detail_url` 里带的就是它）。
        :return: JSON，`detail_info` 含 detail_imgs / detail_imgs_new / title_image /
            product_format / jump_url。

        2026-08-17 换端点：原实现打 `/ecom/product/detail/saas/pc/`，实测恒返回
        `status_code=0` 但 `promotions: null`（三种 origin_type 都试过），
        和「全部商品」面板一起坏在服务端。前端 bundle 里同一模块还有
        `/aweme/v2/shop/promotion/pack/detail/`，这条是活的。
        参数形状照前端原文：query 只有 `is_h5` + `origin_type`，其余进 body。
        """
        api = "/aweme/v2/shop/promotion/pack/detail/"
        headers = HeaderBuilder.build(HeaderType.FORM)
        headers.set_header("origin", DouyinAPI.live_url)
        headers.set_referer(url)
        headers.with_csrf(auth.cookie_str)
        headers.with_uifid(auth)
        for key in ("sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"):
            headers.remove_header(key)
        params = Params()
        params.add_param("is_h5", "1")
        params.add_param("origin_type", origin_type)
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.with_live_platform()
        params.with_web_id(auth, url)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        data = {
            "is_h5": "1",
            "bff_type": "2",
            "origin_type": origin_type,
            "promotion_id": promotion_id,
        }
        params.with_a_bogus(data, host=LIVE_HOST)
        res = requests.post(f'{DouyinAPI.live_url}{api}', headers=headers.get(), params=params.get(),
                            cookies=auth.cookie, data=data, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_product_comments(auth, product_id: str, shop_id: str, cursor: str = '0',
                             count: str = '10', sort_type: str = '0', tag_id: str = '',
                             stat_id: str = '', **kwargs):
        """
        获取商品评价.
        :param auth: DouyinAuth object.
        :param product_id: 商品ID（= `get_live_production` 里的 product_id）。
        :param shop_id: 店铺ID，同一条商品数据里的 `shop_id`。
        :param cursor: 翻页游标.
        :param count: 每页条数.
        :return: JSON，`data.Comments` / `data.Count` / `data.HasMore`（注意是大写驼峰）。
        """
        api = "/aweme/v1/web/ecom/product/comments/"
        refer = f"{DouyinAPI.douyin_url}/"
        headers = HeaderBuilder.build(HeaderType.GET)
        headers.set_referer(refer)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("product_id", product_id)
        params.add_param("shop_id", shop_id)
        params.add_param("cursor", cursor)
        params.add_param("count", count)
        params.add_param("stat_id", stat_id)
        params.add_param("tag_id", tag_id)
        params.add_param("sort_type", sort_type)
        params.with_platform(round_trip_time='0', auth=auth, url=refer)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(),
                           cookies=auth.cookie, params=params.get(), verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_product_comment_counter(auth, product_id: str, shop_id: str, stat_id: str = '',
                                    **kwargs):
        """
        获取商品评价的分类计数（好评 / 差评 / 带图等标签）。
        :return: JSON，`counter_info`。
        """
        api = "/aweme/v1/web/ecom/product/comment/counter/"
        refer = f"{DouyinAPI.douyin_url}/"
        headers = HeaderBuilder.build(HeaderType.GET)
        headers.set_referer(refer)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("product_id", product_id)
        params.add_param("shop_id", shop_id)
        params.add_param("stat_id", stat_id)
        params.with_platform(round_trip_time='0', auth=auth, url=refer)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(),
                           cookies=auth.cookie, params=params.get(), verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def collect_aweme(auth, aweme_id: str, action: str = '1', **kwargs):
        """
        收藏或取消收藏视频.
        :param auth: DouyinAuth object.
        :param aweme_id: 视频ID.
        :param action: 1: 收藏, 0: 取消收藏.
        :return: 响应JSON.
        """
        api = '/aweme/v1/web/aweme/collect/'
        headers = HeaderBuilder().build(HeaderType.FORM)
        refer = "https://www.douyin.com/?recommend=1"
        headers.set_referer(refer)
        headers.with_bd_readonly(auth)
        # 收藏是写接口，当前风控要求与 digg 一样带 path 绑定的 dtrait。
        headers.with_session_dtrait(api, auth)
        headers.with_csrf(auth.cookie_str)
        headers.with_uifid(auth)
        headers.set_header("origin", DouyinAPI.douyin_url)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("pc_client_type", "1")
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        data = {
            "action": action,
            "aweme_id": aweme_id,
            "aweme_type": "0",
        }
        params.with_a_bogus(data)
        # 实录 query 末尾还有 uid = md5(登录用户数字 ID)，不参与签名
        params.add_param("uid", DouyinAPI._comment_uid(auth))
        res = requests.post(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                            cookies=auth.cookie, data=data, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def move_collect_aweme(auth, aweme_id: str, collect_name: str, collect_id: str, **kwargs):
        """
        移动视频到指定收藏夹（需要先收藏视频）
        :param collect_name: 收藏夹名称
        :param collect_id: 收藏夹ID
        :param auth: DouyinAuth object.
        :param aweme_id: 视频ID.
        :return: 响应JSON.
        """
        api = '/aweme/v1/web/collects/video/move/'
        headers = HeaderBuilder().build(HeaderType.FORM)
        refer = "https://www.douyin.com/?recommend=1"
        headers.set_referer(refer)
        headers.with_bd_readonly(auth)
        headers.with_session_dtrait(api, auth)
        headers.with_csrf(auth.cookie_str)
        headers.with_uifid(auth)
        headers.set_header("origin", DouyinAPI.douyin_url)
        params = Params()
        params.add_param("aid", "6383")
        params.add_param("browser_language", "zh-CN")
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_online", "true")
        params.add_param("browser_platform", get_profile()["platform"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("channel", "channel_pc_web")
        params.add_param("collects_name", collect_name)
        params.add_param("cookie_enabled", "true")
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("device_platform", "webapp")
        params.add_param("downlink", "10")
        params.add_param("effective_type", "4g")
        params.add_param("engine_name", "Blink")
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("item_ids", aweme_id)
        params.add_param("item_type", "2")
        params.add_param("move_collects_list", collect_id)
        params.add_param("os_name", "Windows")
        params.add_param("os_version", get_profile()["os_version"])
        params.add_param("pc_client_type", "1")
        params.add_param("platform", "PC")
        params.add_param("round_trip_time", "50")
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("to_collects_id", collect_id)
        params.add_param("update_collects_sort", "true")
        params.add_param("update_version_code", "170400")
        params.add_param("version_code", "170400")
        params.add_param("version_name", "17.4.0")
        params.with_web_id(auth, refer)
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.post(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                            cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def remove_collect_aweme(auth, aweme_id: str, collect_name: str, collect_id: str, **kwargs):
        """
        从指定收藏夹中移除视频（需要先收藏视频）
        :param collect_name: 收藏夹名称
        :param collect_id: 收藏夹ID
        :param auth: DouyinAuth object.
        :param aweme_id: 视频ID.
        :return: 响应JSON.
        """
        api = '/aweme/v1/web/collects/video/move/'
        headers = HeaderBuilder().build(HeaderType.FORM)
        refer = "https://www.douyin.com/user/self?showTab=favorite_collection"
        headers.set_referer(refer)
        headers.with_bd_readonly(auth)
        headers.with_session_dtrait(api, auth)
        headers.with_csrf(auth.cookie_str)
        headers.with_uifid(auth)
        headers.set_header("origin", DouyinAPI.douyin_url)
        params = Params()
        params.add_param("aid", "6383")
        params.add_param("browser_language", "zh-CN")
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_online", "true")
        params.add_param("browser_platform", get_profile()["platform"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("channel", "channel_pc_web")
        params.add_param("collects_name", collect_name)
        params.add_param("cookie_enabled", "true")
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("device_platform", "webapp")
        params.add_param("downlink", "10")
        params.add_param("effective_type", "4g")
        params.add_param("engine_name", "Blink")
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("from_collects_id", collect_id)
        params.add_param("item_ids", aweme_id)
        params.add_param("item_type", "2")
        params.add_param("os_name", "Windows")
        params.add_param("os_version", get_profile()["os_version"])
        params.add_param("pc_client_type", "1")
        params.add_param("platform", "PC")
        params.add_param("round_trip_time", "50")
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("update_version_code", "170400")
        params.add_param("version_code", "170400")
        params.add_param("version_name", "17.4.0")
        params.with_web_id(auth, refer)
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.post(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                            cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_collect_list(auth, **kwargs):
        """
        获取我的收藏夹列表
        :param auth: DouyinAuth object.
        :return: JSON.
        """
        api = "/aweme/v1/web/collects/list/"
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.with_uifid(auth)
        refer = "https://www.douyin.com/?recommend=1"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("cursor", "0")
        params.add_param("count", "20")
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash，
        # 且 downlink 写死 5.95、round_trip_time 写死 200（实录是 10 / 0）
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                           headers=headers.get(),
                           cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_user_follower_list(auth, user_id: str, sec_id: str, max_time: str = None, count: str = '20', **kwargs):
        """
        获取用户的粉丝列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param max_time: 最大时间戳.
        :param count: 数量.
        :return:  JSON.
        """
        # 实录 curl：max_time 传**当前秒级时间戳**、source_type=1 才返回粉丝；
        # 传 max_time=0 时服务端走另一条分支，返回 followers=[]（total 也是 0）
        if not max_time or max_time == '0':
            max_time = str(int(time.time()))
        # 实录 curl：max_time 传当前秒级时间戳、source_type=1 才返回粉丝；
        # 传 0 服务端走另一分支返回空列表（status_code 仍是 0，别被骗）
        if not max_time or max_time == '0':
            max_time = str(int(time.time()))
        api = "/aweme/v1/web/user/follower/list/"
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.with_uifid(auth)
        refer = f"https://www.douyin.com/user/{sec_id}"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("user_id", user_id)
        params.add_param("sec_user_id", sec_id)
        params.add_param("offset", '0')
        params.add_param("min_time", '0')
        params.add_param("max_time", max_time)
        params.add_param("count", count)
        params.add_param("source_type", '2' if max_time == '0' else '1')
        params.add_param("gps_access", '0')
        params.add_param("address_book_access", '0')
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_some_user_follower_list(auth, user_id: str, sec_id: str, num: int, **kwargs) -> list:
        """
        获取用户的前num个粉丝列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param num: 要获取的数量
        :return: 粉丝列表.
        """
        max_time = "0"
        count = "20"
        follower_list = []
        while True:
            res_json = DouyinAPI.get_user_follower_list(auth, user_id, sec_id, max_time, count)
            # 用户隐私受限（status_code=2096）时 followers 为 null 且无 has_more 字段，防空值崩溃
            followers = res_json["followers"] or []
            follower_list.extend(followers)
            if res_json.get("has_more") != 1 or len(follower_list) >= num:
                break
            max_time = res_json["min_time"]
        if len(follower_list) > num:
            follower_list = follower_list[:num]
        return follower_list

    @staticmethod
    def get_user_following_list(auth, user_id: str, sec_id: str, max_time: str = None, count: str = '20', **kwargs):
        """
        获取用户的关注列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param max_time: 最大时间戳.
        :param count: 数量.
        :return:
        """
        # 同 follower/list：max_time 传**当前秒级时间戳**、source_type=1 才返回 followings；
        # 传 max_time=0 时服务端走推荐分支，返回 followings=[]（total 也是 0，status_code 仍是 0，别被骗）
        if not max_time or max_time == '0':
            max_time = str(int(time.time()))
        api = "/aweme/v1/web/user/following/list/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f"https://www.douyin.com/user/{sec_id}"
        headers.set_referer(refer)
        # 实录 headers_wire 里带 bd-ticket-guard 全套
        headers.with_bd_readonly(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("user_id", user_id)
        params.add_param("sec_user_id", sec_id)
        params.add_param("offset", '0')
        params.add_param("min_time", '0')
        params.add_param("max_time", max_time)
        params.add_param("count", count)
        params.add_param("source_type", '2' if max_time == '0' else '1')
        params.add_param("gps_access", '0')
        params.add_param("address_book_access", '0')
        params.add_param("is_top", '1')
        params.add_param("pc_client_type", '1')
        # 实录里这个接口特有两个 webcast 字段，位置在 pc_client_type 之后
        params.add_param("pc_libra_divert", 'Windows')
        params.add_param("support_h265", '1')
        params.add_param("support_dash", '1')
        params.add_param("webcast_sdk_version", '170400')
        params.add_param("webcast_version_code", '170400')
        params.add_param("version_code", '170400')
        params.add_param("version_name", '17.4.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        params.add_param("round_trip_time", '0')
        params.with_web_id(auth, refer)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # collects/list 在 secsdk webSign 策略表里，缺签名会被 ArgusSecurityPlugin 403
        res = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                           headers=headers.get(),
                           cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_some_user_following_list(auth, user_id: str, sec_id: str, num: int, **kwargs) -> list:
        """
        获取用户的前num个关注列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param num: 要获取的数量
        :return: 关注列表.
        """
        max_time = "0"
        count = "20"
        following_list = []
        while True:
            res_json = DouyinAPI.get_user_following_list(auth, user_id, sec_id, max_time, count)
            # 用户隐私受限（status_code=2096）时 followings 为 null 且无 has_more 字段，防空值崩溃
            followings = res_json["followings"] or []
            following_list.extend(followings)
            if res_json.get("has_more") != 1 or len(following_list) >= num:
                break
            max_time = res_json["min_time"]
        if len(following_list) > num:
            following_list = following_list[:num]
        return following_list

    @staticmethod
    def get_notice_list(auth, min_time='0', max_time='0', count='10', notice_group='960', **kwargs):
        """
        获得通知
        :param auth: DouyinAuth object.
        :param min_time: 最小时间戳.
        :param max_time: 最大时间戳.
        :param count: 数量.
        :param notice_group: 消息类型 700 全部消息 401 粉丝 601 @我的 2 评论 3 点赞 520 弹幕
        :return: JSON.
        """
        api = "/aweme/v1/web/notice/"
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.with_uifid(auth)
        refer = "https://www.douyin.com/?recommend=1"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("is_new_notice", '1')
        params.add_param("is_mark_read", '1')
        params.add_param("notice_group", notice_group)
        params.add_param("count", count)
        params.add_param("min_time", min_time)
        params.add_param("max_time", max_time)
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie, verify=False)
        check_risk_response(res)
        res_json = res.json()
        # 服务端把通知放在 notice_list_v2；旧的 notice_list 恒为 []。
        # 只看 status_code 会以为正常（sc=0），实际一条数据都没取到。
        # 这里回填一份到 notice_list，保证两个字段都能用。
        if not res_json.get("notice_list") and res_json.get("notice_list_v2"):
            res_json["notice_list"] = res_json["notice_list_v2"]
        return res_json

    @staticmethod
    def get_some_notice_list(auth, num: int = 20, notice_group='960', **kwargs) -> list:
        """
        获得前num条通知
        :param auth: DouyinAuth object.
        :param num: 数量.
        :param notice_group: 消息类型 | 700 全部消息 401 粉丝 601 @我的 2 评论 3 点赞 520 弹幕
        :return:
        """
        min_time = "0"
        max_time = "0"
        count = "10"
        notice_list = []
        while True:
            res_json = DouyinAPI.get_notice_list(auth, min_time, max_time, count, notice_group)
            notices = res_json["notice_list_v2"]
            notice_list.extend(notices)
            if res_json["has_more"] != 1 or len(notice_list) >= num:
                break
            min_time = res_json["min_time"]
            max_time = res_json["max_time"]
        if len(notice_list) > num:
            notice_list = notice_list[:num]
        return notice_list

    @staticmethod
    def get_feed(auth, count='20', refresh_index='2', **kwargs):
        """
        获取首页推荐视频
        :param auth: DouyinAuth object.
        :param count: 数量.
        :param refresh_index: 刷新索引.
        :return: JSON.
        """
        api = "/aweme/v1/web/module/feed/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = "https://www.douyin.com/"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("module_id", '3003101')
        params.add_param("count", count)
        params.add_param("filterGids", '')
        params.add_param("presented_ids", '')
        params.add_param("refresh_index", refresh_index)
        params.add_param("refer_id", '')
        params.add_param("refer_type", '10')
        params.add_param("awemePcRecRawData", '{"is_client":false}')
        params.add_param("Seo-Flag", '0')
        params.add_param("install_time", '1715480185')
        params.add_param("pc_client_type", '1')
        params.add_param("update_version_code", '170400')
        params.add_param("version_code", '170400')
        params.add_param("version_name", '17.4.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        params.add_param("round_trip_time", '100')
        params.with_web_id(auth, refer)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])

        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()



    @staticmethod
    def _get_live_rank(auth, api: str, room_id: str, endpoint_params,
                       web_rid: str = '', enter_from: str = 'web_live', **kwargs):
        """请求直播间榜单接口，并保持 query 字段顺序与 PC Web 实录一致。"""
        return DouyinAPI._get_live_web(
            auth, api,
            (('webcast_sdk_version', '2450'), ('room_id', str(room_id)),
             *endpoint_params),
            web_rid=web_rid, enter_from=enter_from, **kwargs,
        )

    @staticmethod
    def _get_live_web(auth, api: str, endpoint_params, web_rid: str = '',
                      enter_from: str = 'link_share', **kwargs):
        """直播 GET 公共参数；签名、登录会话与其他直播接口共用。"""
        headers = HeaderBuilder().build(HeaderType.GET)
        referer = f'{DouyinAPI.live_url}/{web_rid}' if web_rid else DouyinAPI.live_url
        headers.set_referer(referer)

        profile = get_profile()
        params = Params()
        for key, value in (
            ('aid', '6383'),
            ('app_name', 'douyin_web'),
            ('live_id', '1'),
            ('device_platform', 'web'),
            ('language', 'zh-CN'),
            ('enter_from', enter_from),
            ('cookie_enabled', 'true'),
            ('screen_width', profile['screen_width']),
            ('screen_height', profile['screen_height']),
            ('browser_language', 'zh-CN'),
            ('browser_platform', profile['platform']),
            ('browser_name', profile['browser_name']),
            ('browser_version', profile['browser_version']),
            ('os_name', 'Windows'),
            ('os_version', '10'),
        ):
            params.add_param(key, value)
        for key, value in endpoint_params:
            if value is not None:
                params.add_param(key, value)
        params.add_param('msToken', auth.msToken)
        params.with_a_bogus(host=LIVE_HOST)

        url = f'{DouyinAPI.live_url}{api}'
        request_kwargs = {
            'headers': headers.get(),
            'params': params.get(),
            'verify': False,
            'timeout': kwargs.get('timeout', 30),
        }
        if kwargs.get('proxies') is not None:
            request_kwargs['proxies'] = kwargs['proxies']
        if hasattr(auth, 'request'):
            response = auth.request('GET', url, **request_kwargs)
        else:
            response = requests.get(url, cookies=auth.cookie, **request_kwargs)

        check_risk_response(response)
        return response.json()

    @staticmethod
    def get_live_room_enter(auth, web_rid: str, **kwargs):
        """房间资料原始响应，包含真实 room_id、owner 和 linker_map。"""
        web_rid = _live_web_rid(web_rid)
        return DouyinAPI._get_live_web(
            auth, '/webcast/room/web/enter/', (('web_rid', web_rid),),
            web_rid=web_rid, **kwargs,
        )

    @staticmethod
    def get_live_linkmic_list(auth, room_id: str, channel_id: str,
                              anchor_id: str, web_rid: str = '', **kwargs):
        """连麦快照原始响应；没有 battle_stats 时表示当前没有可用 PK 快照。"""
        return DouyinAPI._get_live_web(
            auth, '/webcast/linkmic/list/',
            (('room_id', str(room_id)), ('channel_id', str(channel_id)),
             ('offset', '0'), ('count', '50'), ('link_status', '4'),
             ('scene', '1'), ('request_source', 'audience_enter_room'),
             ('anchor_id', str(anchor_id))),
            web_rid=web_rid, **kwargs,
        )

    @staticmethod
    def get_live_pk_contribution_rank(auth, channel_id: str, anchor_id: str,
                                       web_rid: str = '', **kwargs):
        """本频道当前 PK 的单侧贡献榜，返回上游 JSON（包括业务错误码）。

        不是直播间常规贡献榜。接口没有 battle_id 或已验证的翻页参数。
        users[].score=0 可能是接口未提供有效分数，不代表用户没有贡献。
        """
        return DouyinAPI._get_live_web(
            auth, '/webcast/linkmic/battle/ranklist_armies/',
            (('channel_id', str(channel_id)), ('anchor_id', str(anchor_id))),
            web_rid=web_rid, **kwargs,
        )

    @staticmethod
    def get_live_pk_context(auth, web_rid: str, channel_id: str = None, **kwargs):
        """自动发现双人 PK 上下文；其他模式可显式提供 channel_id。

        battle_id=None 表示没有可用的 PK 上下文。上游失败抛出
        LivePKAPIError，response 属性保留原始 JSON，不把登录失败当作无 PK。
        finished 只保留服务端值，结束后仍可能返回最后一局快照。
        """
        web_rid = _live_web_rid(web_rid)
        room_response = DouyinAPI.get_live_room_enter(auth, web_rid, **kwargs)
        if room_response.get('status_code') != 0:
            raise LivePKAPIError('room/web/enter', room_response)
        rooms = (room_response.get('data') or {}).get('data') or []
        room = rooms[0] if rooms else {}
        room_id = _live_id(room, 'id')
        anchor_id = _live_id(room.get('owner') or {}, 'id')
        channel_id = (str(channel_id) if channel_id is not None else
                      _live_id(room.get('linker_map') or {}, '1'))
        context = {
            'web_rid': web_rid, 'room_id': room_id, 'anchor_id': anchor_id,
            'channel_id': channel_id, 'battle_id': None, 'finished': None,
            'anchors': [], 'battle_stats': {},
        }
        if not room_id or not anchor_id or not channel_id:
            return context
        snapshot = DouyinAPI.get_live_linkmic_list(
            auth, room_id, channel_id, anchor_id, web_rid=web_rid, **kwargs,
        )
        if snapshot.get('status_code') != 0:
            raise LivePKAPIError('linkmic/list', snapshot)
        stats = (snapshot.get('data') or {}).get('battle_stats') or {}
        settings = stats.get('battle_settings') or {}
        context.update(
            battle_id=_live_id(settings, 'battle_id'),
            channel_id=_live_id(settings, 'channel_id') or channel_id,
            finished=settings.get('finished'), battle_stats=stats,
        )
        anchors = {anchor_id: {
            'anchor_id': anchor_id, 'nickname': (room.get('owner') or {}).get('nickname', ''),
            'room_id': room_id,
        }}
        for uid, info in (stats.get('user_infos') or {}).items():
            user = info.get('user') or {}
            uid = _live_id(user, 'user_id') or _live_id(user, 'id') or str(uid)
            anchors[uid] = {
                'anchor_id': uid, 'nickname': user.get('nick_name') or user.get('nickname', ''),
                'room_id': _live_id(info, 'room_id'),
            }
        # Some modes omit user_infos but still identify sides in scores/armies.
        for row in (stats.get('battle_scores') or []) + (stats.get('battle_armies') or []):
            uid = _live_id(row, 'user_id') or _live_id(row, 'anchor_id')
            if uid:
                anchors.setdefault(uid, {'anchor_id': uid, 'nickname': '', 'room_id': None})
        context['anchors'] = list(anchors.values())
        return context

    @staticmethod
    def get_live_pk_rank(auth, web_rid: str, side: str = 'current',
                         channel_id: str = None, **kwargs):
        """只传房间号/URL 查询 PK 榜；side 为 current 或 both，不自动轮询。

        返回 state、context、context_after、ranks（主播 UID → 原始响应）。
        state=ok 时查询前后局号一致，仍非服务端原子快照；context_changed
        的 ranks 不可归档到旧局。api_error 时检查各榜的 status_code。
        没有可用上下文返回 not_in_pk。上下文请求错误抛 LivePKAPIError。
        """
        if side not in ('current', 'both'):
            raise ValueError("side 只支持 'current' 或 'both'")
        before = DouyinAPI.get_live_pk_context(auth, web_rid, channel_id, **kwargs)
        result = {'state': 'not_in_pk', 'context': before,
                  'context_after': None, 'ranks': {}}
        if not before['battle_id']:
            return result
        anchor_ids = ([before['anchor_id']] if side == 'current' else
                      [item['anchor_id'] for item in before['anchors']])
        for anchor_id in anchor_ids:
            result['ranks'][anchor_id] = DouyinAPI.get_live_pk_contribution_rank(
                auth, before['channel_id'], anchor_id,
                web_rid=before['web_rid'], **kwargs,
            )
        after = DouyinAPI.get_live_pk_context(auth, web_rid, channel_id, **kwargs)
        result['context_after'] = after
        identity = ('room_id', 'anchor_id', 'channel_id', 'battle_id')
        if any(before[key] != after[key] for key in identity):
            result['state'] = 'context_changed'
        elif any(value.get('status_code') != 0 for value in result['ranks'].values()):
            result['state'] = 'api_error'
        else:
            result['state'] = 'ok'
        return result

    @staticmethod
    def get_live_contribution_rank(auth, room_id: str, anchor_id: str,
                                   sec_anchor_id: str, web_rid: str = '',
                                   ignore_toast: bool = True,
                                   rank_type: str = '30',
                                   update_scene: str = None, **kwargs):
        """获取直播间贡献榜。

        ``room_id`` / ``anchor_id`` / ``sec_anchor_id`` 可由
        :meth:`get_live_info` 返回；传入 ``web_rid`` 时会生成与浏览器一致的
        直播间 Referer。``update_scene`` 仅为兼容旧调用保留，当前 PC Web
        请求默认不再发送该字段。
        """
        ignore_toast = str(ignore_toast).lower() if isinstance(ignore_toast, bool) \
            else str(ignore_toast)
        return DouyinAPI._get_live_rank(
            auth,
            '/webcast/ranklist/audience/',
            room_id,
            (
                ('anchor_id', str(anchor_id)),
                ('sec_anchor_id', sec_anchor_id),
                ('ignoreToast', ignore_toast),
                ('rank_type', str(rank_type)),
                ('update_scene', update_scene),
            ),
            web_rid=web_rid,
            **kwargs,
        )

    @staticmethod
    def get_live_thousand_ticket_rank(auth, room_id: str, web_rid: str = '',
                                      seats_type: str = '2', **kwargs):
        """获取直播间千票榜（页面中的“1000贡献用户”列表）。

        该接口要求完整登录态；若返回 ``status_code=20003``，需从
        ``live.douyin.com`` 的已登录请求中刷新 ``DY_COOKIES``。
        """
        return DouyinAPI._get_live_rank(
            auth,
            '/webcast/ranklist/paygrade_seats/',
            room_id,
            (('seats_type', str(seats_type)),),
            web_rid=web_rid,
            **kwargs,
        )

    @staticmethod
    def get_rank_list(auth, room_id: str, anchor_id: str, sec_anchor_id: str,
                      **kwargs):
        """兼容旧版本：等价于 :meth:`get_live_contribution_rank`。"""
        return DouyinAPI.get_live_contribution_rank(
            auth, room_id, anchor_id, sec_anchor_id, **kwargs
        )

    @staticmethod
    def get_webcast_detail(auth: DouyinAuth, user_id: str, room_id: str, url: str):
        api = f"/webcast/im/fetch/"
        headers = HeaderBuilder().build(HeaderType.FORM)
        headers.set_header("origin", DouyinAPI.live_url)
        headers.set_referer(url)
        headers.with_csrf(auth.cookie_str)
        params = Params()
        params.add_param("resp_content_type", "protobuf")
        params.add_param("did_rule", "3")
        params.add_param("device_id", "")
        params.add_param("app_name", "douyin_web")
        params.add_param("endpoint", "live_pc")
        params.add_param("support_wrds", "1")
        params.add_param("user_unique_id", str(user_id))
        params.add_param("identity", "audience")
        params.add_param("need_persist_msg_count", "15")
        params.add_param("insert_task_id", "")
        params.add_param("live_reason", "")
        params.add_param("room_id", room_id)
        params.add_param("version_code", "180800")
        params.add_param("last_rtt", "0")
        params.add_param("live_id", "1")
        params.add_param("aid", "6383")
        params.add_param("fetch_rule", "1")
        params.add_param("cursor", "")
        params.add_param("internal_ext", "")
        params.add_param("device_platform", "web")
        params.add_param("cookie_enabled", "true")
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", "zh-CN")
        params.add_param("browser_platform", get_profile()["platform"])
        # webcast 这一路的 browser_version 传的是 navigator.appVersion（UA 去掉 Mozilla/ 前缀）
        params.add_param("browser_name", "Mozilla")
        params.add_param("browser_version", get_profile()["ua"].replace("Mozilla/", "", 1))
        params.add_param("browser_online", "true")
        params.add_param("tz_name", "Asia/Shanghai")
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus(host=LIVE_HOST)
        res = requests.get(f'{DouyinAPI.live_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie, verify=False)
        return res.content

    @staticmethod
    def diggLiveRoom(auth, room_id: str, count: str = '1'):
        api = "/webcast/room/like/"
        headers = HeaderBuilder().build(HeaderType.FORM)
        refer = f"https://live.douyin.com/{room_id}"
        headers.set_header("origin", DouyinAPI.douyin_url)
        headers.with_csrf(auth.cookie_str)
        headers.set_referer(refer)
        params = Params()
        params.add_param("aid", '6383')
        params.add_param("app_name", 'douyin_web')
        params.add_param("live_id", '1')
        params.add_param("device_platform", 'web')
        params.add_param("language", 'zh-CN')
        params.add_param("enter_from", 'web_live')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("room_id", room_id)
        params.add_param("count", count)
        params.add_param("msToken", auth.msToken)
        data = {
        }
        params.with_a_bogus(data)
        res = requests.post(f'{DouyinAPI.live_url}{api}', headers=headers.get(), params=params.get(),
                            cookies=auth.cookie, data=data, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def sendMsgInRoom(auth, room_id: str, content: str = '', **kwargs):
        """发送直播间评论。

        直播前端调用 ``/webcast/room/chat/`` 的 GET 接口，房间参数名仍是
        ``room_id``（值来自前端的 ``room_id_str``）。直播域的 Origin 和
        bd-ticket 证书也必须按 ``live.douyin.com`` 生成；沿用主站 Origin
        会得到空响应或业务失败。
        """
        api = "/webcast/room/chat/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = kwargs.get('referer') or f"{DouyinAPI.live_url}/{kwargs.get('web_rid', room_id)}"
        headers.set_header("Origin", DouyinAPI.live_url)
        headers.with_bd(api, auth, origin=DouyinAPI.live_url)
        headers.with_csrf(auth.cookie_str)
        headers.set_referer(refer)
        params = Params()
        params.add_param("aid", '6383')
        params.add_param("app_name", 'douyin_web')
        params.add_param("live_id", '1')
        params.add_param("device_platform", 'web')
        params.add_param("language", 'zh-CN')
        params.add_param("enter_from", kwargs.get('enter_from', 'link_share'))
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("room_id", str(room_id))
        params.add_param("content", content)
        params.add_param("type", str(kwargs.get('type', '0')))
        for key in ('episode_info_str', 'flow_time', 'team_id', 'camera_id',
                    'emoji_id', 'rtf_content', 'paste_edit_method'):
            value = kwargs.get(key)
            if value not in (None, ''):
                params.add_param(key, value)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus(host=LIVE_HOST)
        res = requests.get(f'{DouyinAPI.live_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie, verify=False)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def publish_comment(auth, aweme_id: str, content: str = '', reply_id="", **kwargs):
        """
        发布评论
        :param auth: DouyinAuth object.
        :param aweme_id: 作品ID，或作品链接（同项目其它接口都收链接，这里两种都接受）.
        :param content: 评论内容.
        :param reply_id: 回复评论ID.
        :return: JSON.
        """
        api = "/aweme/v1/web/comment/publish"
        # 评论发布是 bd-ticket-guard 的强校验写接口。调用方从同一个
        # 浏览器会话抓到的短时凭据可以通过 kwargs 显式传入；之前这些
        # 参数被静默忽略，导致请求沿用旧 `.env` 或缺少 dtrait，最终被
        # 服务端以二次验证/空响应拒绝。
        for name in (
                'ticket', 'ts_sign', 'client_cert', 'private_key',
                'dtrait_blob', 'dtrait_profile', 'session_dtrait'):
            value = kwargs.get(name)
            if value is not None:
                setattr(auth, name, value)
        if not auth.ticket_matches_session():
            raise RuntimeError(
                '评论发布需要与当前 Cookie 同会话的 ticket/ts_sign；'
                '请重新导出配套浏览器凭据，不能混用旧 .env。'
            )
        if not (getattr(auth, 'dtrait_blob', None)
                or getattr(auth, 'dtrait_profile', None)):
            raise RuntimeError(
                '评论发布需要同一浏览器会话的 dtrait_blob/profile；'
                '静态 session_dtrait 不能按当前 path 重算。'
            )
        # 传链接进来时先解析成数字 ID：否则会把整条 URL 塞进 body 的 aweme_id，
        # 服务端直接返回 status_code=5，且报错完全看不出是参数错
        if "://" in str(aweme_id):
            aweme_id, _url = parse_aweme_id(aweme_id)
        refer = f"https://www.douyin.com/video/{aweme_id}"
        headers = HeaderBuilder().build(HeaderType.FORM)
        headers.set_header("origin", DouyinAPI.douyin_url)
        headers.set_referer(refer)
        headers.with_bd(api, auth, require_dtrait=True)
        headers.with_csrf(auth.cookie_str)
        # uifid 既在 query 也在头里，取自 UIFID Cookie
        uifid = auth.cookie.get('UIFID', '')
        if uifid:
            headers.set_header("uifid", uifid)
        # 顺序与浏览器实测一致：verifyFp/fp 在 msToken 之前，a_bogus 之后只跟 uid
        params = Params()
        params.add_param("app_name", 'aweme')
        params.add_param("enter_from", 'video_detail')
        params.add_param("previous_page", 'video_detail')
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("pc_client_type", '1')
        params.add_param("pc_libra_divert", 'Windows')
        params.add_param("update_version_code", '170400')
        params.add_param("support_h265", '1')
        params.add_param("support_dash", '1')
        params.add_param("version_code", '170400')
        params.add_param("version_name", '17.4.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        # 实录 comment/publish 是 50；原来写死 200 是从老代码继承的孤例
        # （全项目只有这里和 get_feed 不是 0/50，2026-08-22 值对账时发现）
        params.add_param("round_trip_time", '50')
        params.with_web_id(auth, refer)
        if uifid:
            params.add_param("uifid", uifid)
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        params.add_param("msToken", auth.msToken)
        data = {
            "aweme_id": aweme_id,
        }
        if reply_id != "":
            data["reply_id"] = reply_id
        reply_to_reply_id = kwargs.get('reply_to_reply_id', '')
        if reply_to_reply_id != "":
            data["reply_to_reply_id"] = reply_to_reply_id
        # PC Web 的发送函数默认传 0；随机值是旧版脚本遗留，会让服务端
        # 把评论当成播放器内操作，导致发布接口偶发业务失败。
        data["comment_send_celltime"] = kwargs.get('comment_send_celltime', 0)
        data["comment_video_celltime"] = kwargs.get('comment_video_celltime', 0)
        data["one_level_comment_rank"] = kwargs.get('one_level_comment_rank', -1)
        data["paste_edit_method"] = kwargs.get('paste_edit_method', "non_paste")
        data["text"] = content
        # 前端发送 JSON.stringify(textExtra)，不能把 list 直接交给
        # requests，否则签名 body 与实际表单编码会不一致。
        text_extra = kwargs.get('text_extra', [])
        data["text_extra"] = (text_extra if isinstance(text_extra, str) else
                               json.dumps(text_extra, ensure_ascii=False,
                                          separators=(',', ':')))
        params.with_a_bogus(data)
        # uid 在 a_bogus 之后追加，不参与签名
        uid = DouyinAPI._comment_uid(auth)
        if uid:
            params.add_param("uid", uid)
        if hasattr(auth, "publish_attempted"):
            auth.publish_attempted = True
        res = requests.post(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                            cookies=auth.cookie, data=data, verify=False)
        check_risk_response(res)
        result = res.json()
        if (result.get('status_code') == 0
                and hasattr(auth, "publish_server_verified")):
            auth.publish_server_verified = True
        return result

    @staticmethod
    def _comment_uid(auth):
        """评论接口 query 里的 uid = md5(登录用户数字 ID)。"""
        try:
            return hashlib.md5(str(auth.get_uid()).encode()).hexdigest()
        except Exception:
            return ""

    @staticmethod
    def create_conversation(auth, to_user_id: int, **kwargs):
        """
        创建私信对话.
        :param auth: DouyinAuth object.
        :param to_user_id: 私信对话接收者ID.
        :return: 私信对话ID.
        """
        url = "https://imapi.douyin.com/v2/conversation/create"
        requestProto = ProtoBuilder.build_create_conversation_request(auth, to_user_id, auth.get_uid())
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/')

        resp = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=requestProto.SerializeToString(),
            verify=False
        )
        responseProto = ResponseProto.Response()
        responseProto.ParseFromString(resp.content)
        resp_json = protobuf_to_dict(responseProto)
        conversation = resp_json['body']['create_conversation_v2_body']['conversation_info_list'][0]
        conversation_id = conversation['conversation_id']
        conversation_short_id, ticket = int(conversation['conversation_short_id']), conversation['ticket']
        return conversation_id, conversation_short_id, ticket

    @staticmethod
    def get_conversation_list(auth, to_user_id: int, conversation_short_id: int, **kwargs) -> dict:
        """
        取一个私信会话的信息。

        名字里的 list 是历史遗留：接口 `conversation/get_info_list` 一次只查一个会话，
        返回的是这个会话本身的信息。旧实现只抽了 `6.610.1.50.13` 一个字段就返回，
        且注释说是对方的 sec_uid —— 实测那是**会话属主（也就是自己）**的 sec_uid。

        :return: {"conversation_id","conversation_short_id","owner_uid","owner_sec_uid"}，
                 解析失败返回 None。
        """
        import blackboxprotobuf
        url = "https://imapi.douyin.com/v2/conversation/get_info_list"
        requestProto = ProtoBuilder.build_get_conversation_list_info_request(auth, to_user_id, auth.get_uid(), conversation_short_id)
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/')

        resp = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=requestProto.SerializeToString(),
            verify=False
        )
        try:
            # 字段名是 blackboxprotobuf 自动推断出来的编号，没有 proto 定义可依
            data, _message_type = blackboxprotobuf.decode_message(resp.content)
            conv = data['6']['610']['1']
            core = conv['50']

            def text(node):
                return node.decode('utf-8') if isinstance(node, bytes) else node

            return {
                "conversation_id": text(conv.get('1')),
                "conversation_short_id": text(conv.get('2')),
                "owner_uid": text(core.get('12')),
                "owner_sec_uid": text(core.get('13')),
            }
        except Exception:
            return None

    @staticmethod
    def _private_name_cache_path(cache_path=None) -> pathlib.Path:
        """返回私聊昵称缓存文件路径。"""
        if cache_path:
            return pathlib.Path(cache_path).expanduser()
        return pathlib.Path(__file__).resolve().parents[1] / 'datas' / 'private_user_names.json'

    @staticmethod
    def _load_private_name_cache(cache_path=None) -> dict[str, str]:
        """读取 sec_uid 到昵称的本地缓存。"""
        path = DouyinAPI._private_name_cache_path(cache_path)
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (FileNotFoundError, OSError, TypeError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            str(sec_uid): str(nickname).strip()
            for sec_uid, nickname in payload.items()
            if sec_uid.strip() and isinstance(nickname, str) and nickname.strip()
        }

    @staticmethod
    def _save_private_name_cache(name_cache, cache_path=None):
        """原子写入 sec_uid 到昵称的本地缓存。"""
        path = DouyinAPI._private_name_cache_path(cache_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f'{path.name}.tmp')
            temporary.write_text(
                json.dumps(name_cache, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8',
            )
            temporary.replace(path)
        except OSError as exc:
            logger.debug('保存私聊昵称缓存失败：{}', exc)

    @staticmethod
    def get_im_user_info(auth, sec_uids, **kwargs) -> dict[str, dict]:
        """批量获取私信用户公开资料，只读返回 sec_uid 到资料的映射。"""
        unique_sec_uids = []
        seen = set()
        for sec_uid in sec_uids or []:
            sec_uid = str(sec_uid or '').strip()
            if sec_uid and sec_uid not in seen:
                seen.add(sec_uid)
                unique_sec_uids.append(sec_uid)
        if not unique_sec_uids:
            return {}

        url = "https://www.douyin.com/aweme/v1/web/im/user/info/"
        headers = HeaderBuilder().build(HeaderType.FORM)
        headers.set_referer('https://www.douyin.com/chat?isPopup=1')
        headers.set_header('origin', 'https://www.douyin.com')
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data={'sec_user_ids': json.dumps(unique_sec_uids, ensure_ascii=False)},
            verify=False,
            timeout=kwargs.get('timeout', 30),
        )
        if response.status_code != 200:
            raise RuntimeError(f'获取私信用户资料失败: HTTP {response.status_code}')
        check_risk_response(response)
        payload = response.json()
        if payload.get('status_code', 0):
            raise RuntimeError(
                f"获取私信用户资料失败: {payload.get('status_code')} {payload.get('status_msg', '')}".strip()
            )
        result = {}
        for user in payload.get('data') or []:
            if isinstance(user, dict) and user.get('sec_uid'):
                result[str(user['sec_uid'])] = user
        return result

    @staticmethod
    def _resolve_private_names(auth, sec_uids, *, name_cache_path=None, timeout=30):
        """私聊列表和历史导出共享昵称缓存；按批补齐缺失的用户。"""
        unique = dict.fromkeys(uid for uid in sec_uids if uid)
        if not unique:
            return {}
        names = DouyinAPI._load_private_name_cache(name_cache_path)
        missing = [uid for uid in unique if uid not in names]
        updated = False
        for start in range(0, len(missing), 50):
            batch = missing[start:start + 50]
            try:
                profiles = DouyinAPI.get_im_user_info(auth, batch, timeout=timeout)
            except Exception as exc:
                logger.debug('批量获取私信昵称失败：{}', type(exc).__name__)
                continue
            for uid in batch:
                nickname = str(profiles.get(uid, {}).get('nickname') or '').strip()
                if nickname:
                    names[uid] = nickname
                    updated = True
        if updated:
            DouyinAPI._save_private_name_cache(names, name_cache_path)
        return names

    @staticmethod
    def _private_own_uid(auth):
        try:
            uid = int(auth.get_uid() or 0)
        except Exception:
            return None
        return uid if uid > 0 else None

    @staticmethod
    def list_private_conversations(auth, **kwargs) -> list[dict]:
        """获取当前账号的私信会话列表，只读，不标记已读。"""
        url = "https://imapi.douyin.com/v1/message/get_message_by_init"
        request_body = pb_int(2, 0, always=True)
        payload = build_im_envelope(2043, 1, request_body)
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/')
        headers.set_header('origin', 'https://www.douyin.com')
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=payload,
            verify=False,
            timeout=kwargs.get('timeout', 60),
        )
        if response.status_code != 200:
            raise RuntimeError(f'获取私信会话列表失败: HTTP {response.status_code}')
        try:
            body = parse_im_response(response.content, 2043)
        except IMWireError as exc:
            raise RuntimeError(f'获取私信会话列表失败: {exc}') from exc

        conversations = []
        resolve_names = kwargs.get('resolve_names', True)
        own_uid = DouyinAPI._private_own_uid(auth)
        for raw_entry in as_list(body.get(1)):
            if not isinstance(raw_entry, bytes):
                continue
            try:
                entry = parse_proto(raw_entry)
            except IMWireError:
                continue
            core = nested(entry, 1)
            if core is None:
                continue
            conversation = {
                'conversation_id': as_text(core, 1),
                'conversation_short_id': as_int(core, 2),
                'conversation_type': as_int(core, 3),
                'ticket': as_text(core, 4),
                'name': as_text(core, 5),
                'owner_uid': 0,
                'owner_sec_uid': '',
                'peer_sec_uid': '',
                'nickname': '',
                'participants': [],
                'last_messages': [],
            }
            # 私聊的字段 6 是嵌套的参与者列表，不能直接按 UTF-8 文本读取。
            # 每个参与者对象的字段 1 是数字 uid，字段 5 是 sec_uid。
            participant_block = nested(core, 6)
            if participant_block is not None:
                for raw_participant in as_list(participant_block.get(1)):
                    if not isinstance(raw_participant, bytes):
                        continue
                    try:
                        participant = parse_proto(raw_participant)
                    except IMWireError:
                        continue
                    conversation['participants'].append({
                        'uid': as_int(participant, 1),
                        'sec_uid': as_text(participant, 5),
                    })
            metadata = nested(core, 50)
            if metadata is not None:
                conversation['name'] = (
                    as_text(metadata, 5)
                    or as_text(metadata, 6)
                    or conversation['name']
                )
                conversation['owner_uid'] = as_int(metadata, 12)
                conversation['owner_sec_uid'] = as_text(metadata, 13)
            if conversation['conversation_type'] == 1:
                # 单聊字段里通常没有直接可显示的昵称。先排除会话属主，
                # 再用对方 sec_uid 请求公开用户资料，读取 nickname。
                if own_uid:
                    # 私聊参与者中，uid 不等于当前账号 uid 的对象才是对方。
                    peer_candidates = [
                        participant['sec_uid']
                        for participant in conversation['participants']
                        if participant['uid'] != own_uid and participant['sec_uid']
                    ]
                else:
                    # 无法读取当前账号 uid 时，metadata 中的 owner_sec_uid 通常就是对方。
                    peer_candidates = [conversation['owner_sec_uid']] if conversation['owner_sec_uid'] else []
                    if not peer_candidates:
                        peer_candidates = [
                            participant['sec_uid']
                            for participant in conversation['participants']
                            if participant['sec_uid']
                        ]
                peer_sec_uid = peer_candidates[0] if peer_candidates else ''
                conversation['peer_sec_uid'] = peer_sec_uid
                # 名称稍后通过私信专用批量接口一次性补齐，避免逐个请求触发风控。
                conversation['nickname'] = ''
                name = conversation['name']
                if not name or '\ufffd' in name or '\x08' in name:
                    conversation['name'] = f'私聊用户 {peer_sec_uid}' if peer_sec_uid else '私聊用户'
            for raw_message in as_list(entry.get(2)):
                if isinstance(raw_message, bytes):
                    try:
                        conversation['last_messages'].append(parse_chat_message(raw_message))
                    except IMWireError:
                        continue
            conversations.append(conversation)

        if resolve_names:
            peer_sec_uids = [
                conversation['peer_sec_uid']
                for conversation in conversations
                if conversation.get('conversation_type') == 1 and conversation.get('peer_sec_uid')
            ]
            name_cache = DouyinAPI._resolve_private_names(
                auth, peer_sec_uids, name_cache_path=kwargs.get('name_cache_path'),
                timeout=kwargs.get('timeout', 30),
            )
            for conversation in conversations:
                peer_sec_uid = conversation.get('peer_sec_uid', '')
                nickname = name_cache.get(peer_sec_uid, '')
                conversation['nickname'] = nickname
                if nickname:
                    conversation['name'] = nickname
        return conversations

    @staticmethod
    def get_private_history(
        auth,
        conversation_id: str,
        conversation_short_id: int,
        conversation_type: int = 1,
        cursor: int = 0,
        count: int = 50,
        **kwargs,
    ) -> tuple[list[dict], int]:
        """获取指定私信会话的一页历史消息，只读，不标记已读。"""
        count = max(1, min(int(count), 50))
        request_body = b''.join((
            pb_str(1, conversation_id),
            pb_int(2, conversation_type, always=True),
            pb_int(3, conversation_short_id, always=True),
            pb_int(4, 1, always=True),
            pb_int(5, cursor, always=True),
            pb_int(6, count, always=True),
        ))
        url = "https://imapi.douyin.com/v1/message/get_by_conversation"
        payload = build_im_envelope(301, 0, request_body)
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/chat?isPopup=1')
        headers.set_header('origin', 'https://www.douyin.com')
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=payload,
            verify=False,
            timeout=kwargs.get('timeout', 30),
        )
        if response.status_code != 200:
            raise RuntimeError(f'获取私信历史记录失败: HTTP {response.status_code}')
        try:
            body = parse_im_response(response.content, 301)
        except IMWireError as exc:
            raise RuntimeError(f'获取私信历史记录失败: {exc}') from exc
        messages = []
        for raw_message in as_list(body.get(1)):
            if isinstance(raw_message, bytes):
                try:
                    messages.append(parse_chat_message(raw_message))
                except IMWireError:
                    continue
        return messages, as_int(body, 2)

    @staticmethod
    def _history_message(message):
        """导出和去重使用同一结构；兼容仅有原始正文的旧记录。"""
        message = message.copy()
        if 'content_raw' not in message:
            return message
        raw = message.pop('content_raw')
        if 'content' not in message:
            message['content'] = parse_content(raw)
        return message

    @staticmethod
    def _private_message_key(conversation_id, message):
        """生成私信消息的稳定去重键。"""
        server_message_id = message.get('server_message_id')
        index_in_conversation = message.get('index_in_conversation')
        if server_message_id or index_in_conversation:
            return (
                'message',
                str(conversation_id),
                server_message_id,
                index_in_conversation,
            )
        # 本地补充的链接和发送者信息不参与去重。
        local_fields = (
            'video_url', 'aweme_url', 'message_type_name', 'local_image_url', 'local_video_url',
            'sender_nickname', 'is_self',
        )
        original = {k: v for k, v in message.items() if k not in local_fields}
        return (
            'content',
            json.dumps(original, ensure_ascii=False, sort_keys=True, default=str),
        )

    @classmethod
    def _add_private_aweme_url(cls, message):
        """为视频、图文、评论和其他作品分享卡片补充作品页链接。"""
        content = message.get('content')
        message_type = message.get('message_type')
        if not isinstance(content, dict) or message_type not in cls._WORK_LINK_TYPES:
            return

        item_id = content.get('itemId')
        if message_type == cls.IM_DYNAMIC_CARD:
            item_id = content.get('item_id')
            aweme_info = content.get('aweme_info')
            if not item_id and isinstance(aweme_info, dict):
                item_id = aweme_info.get('item_id')
        item_id = str(item_id).strip()
        if not re.fullmatch(r'[1-9][0-9]*', item_id):
            return

        # 评论卡片的 media_type 指向原作品；类型不明时使用通用详情页。
        media_type = str(content.get('media_type')) if message_type == cls.IM_SHARE_COMMENT else None
        if message_type == cls.IM_SHARE_AWEME or media_type == '1':
            path = f'video/{item_id}'
        elif message_type == cls.IM_SHARE_PHOTOS or media_type == '2':
            path = f'note/{item_id}'
        else:
            path = f'discover?modal_id={item_id}'
        message['aweme_url'] = f'{cls.douyin_url}/{path}'
        message.pop('video_url', None)

    @classmethod
    def _format_history_message(cls, message):
        """固定消息头的顺序，保留未知字段和原始附件，把正文放在最后。"""
        kind = message.get('message_type')
        message['message_type_name'] = cls._HISTORY_TYPE_NAMES.get(kind) if isinstance(kind, int) else None
        if kind == cls.IM_STORY_PICTURE:
            message.setdefault('local_image_url', None)
        elif kind == cls.IM_STORY_VIDEO:
            message.setdefault('local_video_url', None)
        ordered = {key: message[key] for key in cls._HISTORY_HEADER_FIELDS if key in message}
        ordered.update(message)
        if 'content' in ordered:
            ordered['content'] = ordered.pop('content')
        return ordered

    @staticmethod
    def _private_message_sort_key(message):
        """生成私信消息的时间排序键。"""
        return (
            message.get('timestamp_ms')
            if isinstance(message.get('timestamp_ms'), (int, float))
            else float('inf'),
            message.get('index_in_conversation')
            if isinstance(message.get('index_in_conversation'), (int, float))
            else float('inf'),
            message.get('server_message_id')
            if isinstance(message.get('server_message_id'), (int, float))
            else float('inf'),
        )

    @staticmethod
    def _load_private_history(output_path):
        """只有文件不存在时才从空历史开始，读取失败时禁止覆盖。"""
        try:
            with open(output_path, encoding='utf-8') as file:
                messages = json.load(file)
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise ValueError(f'无法读取累计历史，已停止导出，请检查文件 {output_path}') from exc
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError(f'累计历史必须是消息对象数组，已停止导出，请检查文件 {output_path}')
        return messages

    @staticmethod
    def _write_private_history(output_path, messages):
        """在目标目录写完临时文件后原子替换，失败时保留原文件。"""
        path = pathlib.Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
                temporary = pathlib.Path(file.name)
                json.dump(messages, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def export_private_history(
        auth,
        conversation_id: str,
        conversation_short_id: int,
        output_path: str,
        conversation_type: int = 1,
        max_pages: int = 20,
        count: int = 50,
        days: int | None = None,
        recent_output_path: str | None = None,
        *,
        download_images: bool = False,
        image_counts: dict | None = None,
        download_videos: bool = False,
        video_counts: dict | None = None,
        **kwargs,
    ) -> list[dict]:
        """增量导出指定会话历史消息，可分别启用所选时段的原图和原视频下载。"""
        if days is not None:
            days = int(days)
            if days < 1:
                raise ValueError('days 必须是大于等于 1 的整数')
            cutoff_ms = int((time.time() - days * 24 * 60 * 60) * 1000)
        else:
            cutoff_ms = None

        output = pathlib.Path(output_path).absolute()
        history = [DouyinAPI._history_message(m) for m in DouyinAPI._load_private_history(output)]
        had_history = bool(history)
        known_keys = {DouyinAPI._private_message_key(conversation_id, m) for m in history}
        cursor = 0

        for _ in range(max(1, int(max_pages))):
            page, next_cursor = DouyinAPI.get_private_history(
                auth,
                conversation_id,
                conversation_short_id,
                conversation_type=conversation_type,
                cursor=cursor,
                count=count,
                **kwargs,
            )
            before = len(history)
            for message in page:
                if not isinstance(message, dict):
                    continue
                message = DouyinAPI._history_message(message)
                message_key = DouyinAPI._private_message_key(conversation_id, message)
                if message_key not in known_keys:
                    known_keys.add(message_key)
                    history.append(message)

            # 仅增量同步时遇到整页重复才提前停止，首次导出仍继续向前翻页。
            if had_history and len(history) == before:
                break
            if not page or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        names = {}
        if kwargs.get('resolve_names', True):
            names = DouyinAPI._resolve_private_names(
                auth, (m.get('sender_sec_uid') for m in history if not m.get('sender_nickname')),
                name_cache_path=kwargs.get('name_cache_path'), timeout=kwargs.get('timeout', 30),
            )
        own_uid = DouyinAPI._private_own_uid(auth) if history else None
        for i, message in enumerate(history):
            if not message.get('sender_nickname'):
                message['sender_nickname'] = names.get(message.get('sender_sec_uid'))
            sender_uid = str(message.get('sender_uid') or '')
            if own_uid and sender_uid.isdecimal() and int(sender_uid) > 0:
                message['is_self'] = int(sender_uid) == own_uid
            else:
                message.setdefault('is_self', None)
            DouyinAPI._add_private_aweme_url(message)
            history[i] = DouyinAPI._format_history_message(message)
        history.sort(key=DouyinAPI._private_message_sort_key)

        selected = history
        if cutoff_ms is not None:
            selected = [
                m for m in history
                if isinstance(m.get('timestamp_ms'), (int, float)) and m['timestamp_ms'] >= cutoff_ms
            ]

        # 筛选结果和累计历史共用消息对象，保存成功后两份 JSON 都能读到本地链接。
        if download_images:
            export_private_images(selected, image_directory(output), counts=image_counts)
        if download_videos:
            export_private_videos(selected, auth, video_directory(output), counts=video_counts)

        DouyinAPI._write_private_history(output, history)
        if cutoff_ms is not None:
            recent = recent_output_path or recent_history_path(output, days)
            DouyinAPI._write_private_history(recent, selected)
        return selected

    @staticmethod
    def get_identity_security_token(auth, force=False, **kwargs):
        """Fetch the short-lived identity token required by PC IM sends.

        The web IM bundle started calling ``/passport/safe/get_identity_security_token/``
        before ``imapi/v1/message/send`` in the 2026 rollout.  The returned
        token is not a Cookie and is instead copied into the protobuf header
        map together with the returned device id.  It is tied to the current
        ticket/dtrait session, so never synthesize it or carry it across Auth
        instances.
        """
        now = time.time()
        cached = str(getattr(auth, 'identity_security_token', '') or '')
        cached_ts = float(getattr(auth, 'identity_security_token_ts', 0) or 0)
        if cached and not force and now - cached_ts < 240:
            return cached, str(getattr(auth, 'identity_security_device_id', '') or '')

        api = '/passport/safe/get_identity_security_token/'
        referer = kwargs.get('referer') or 'https://www.douyin.com/chat?isPopup=1'
        trace_id = uuid.uuid4().hex[:8]
        params = {
            'passport_jssdk_version': '4.2.3',
            'passport_jssdk_type': 'lite',
            'is_from_ttaccountsdk': '1',
            'aid': '6383',
            'language': 'zh',
            'scene': 'web_im',
            'auto_retry_req': '0',
            'skip_verify': 'false',
            'identity_token_force_get_tag': '0',
            'biz_trace_id': trace_id,
            'id_token_version': '1.2.10',
            'msToken': auth.msToken,
        }
        # The browser signs the query before appending a_bogus itself; no
        # verifyFp/fp fields are present on this passport endpoint.
        params['a_bogus'] = generate_a_bogus(
            splice_url(params), host='www.douyin.com'
        )

        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(referer)
        headers.set_header('accept', 'application/json, text/javascript')
        headers.set_header(
            'x-tt-passport-csrf-token',
            (auth.cookie or {}).get('passport_csrf_token', '')
            or (auth.cookie or {}).get('passport_csrf_token_default', ''),
        )
        headers.set_header('x-tt-passport-trace-id', trace_id)
        # This is a write-adjacent, ticket-protected passport call.  Use the
        # same bd-ticket-guard client-data and dtrait generation as the send
        # request so both requests belong to one security session.
        headers.with_bd(api, auth)

        resp = requests.get(
            f'{DouyinAPI.douyin_url}{api}', params=params,
            headers=headers.get(), cookies=auth.cookie, verify=False,
        )
        check_risk_response(resp)
        try:
            payload = resp.json()
        except Exception as exc:
            raise RuntimeError('身份安全 token 接口返回不可解析响应') from exc
        data = payload.get('data') or {}
        token = str(data.get('identity_security_token') or '')
        device_id = str(data.get('device_id') or '')
        if payload.get('message') not in (None, 'success') or not token:
            error_code = data.get('error_code')
            missing_cookie_hints = [
                name for name in (
                    'UIFID', 'passport_mfa_token', 'x_tt_token',
                    'passport_csrf_token',
                ) if not (auth.cookie or {}).get(name)
            ]
            hint = (
                f'; 当前会话缺少/未同步的浏览器 Cookie: {", ".join(missing_cookie_hints)}'
                if error_code == 3 and missing_cookie_hints else ''
            )
            raise RuntimeError(
                f'身份安全 token 获取失败: {payload!r}{hint}'
            )
        auth.identity_security_token = token
        auth.identity_security_device_id = device_id
        auth.identity_security_token_ts = now
        return token, device_id

    @staticmethod
    def _send_message_raw(auth, conversation_id, conversation_short_id, ticket,
                          message_type, content, *, ext=None,
                          mentioned_users=None, client_message_id=None,
                          **kwargs) -> bool:
        """Send one already-built PC IM message payload.

        Rich-media helpers upload first and call this method with the message
        type/content returned by :class:`DouyinIMMedia`. Keeping one raw send
        path ensures all message types receive the same current ticket-guard,
        identity-security and a_bogus parameters.
        """
        url = 'https://imapi.douyin.com/v1/message/send'
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/')
        headers.with_bd('/v1/message/send', auth)
        identity_token, identity_device_id = DouyinAPI.get_identity_security_token(auth)
        requestProto = ProtoBuilder.build_send_message_request(
            auth, conversation_id, conversation_short_id, ticket,
            content=content, message_type=message_type, ext=ext,
            mentioned_users=mentioned_users, client_message_id=client_message_id,
            identity_security_token=identity_token,
            identity_security_device_id=identity_device_id,
        )
        # Browser order is msToken -> a_bogus -> verifyFp -> fp.  Only the
        # first field participates in the a_bogus input for this endpoint.
        params = {'msToken': auth.msToken}
        params['a_bogus'] = generate_a_bogus(
            splice_url(params), host='www.douyin.com'
        )
        params['verifyFp'] = auth.cookie['s_v_web_id']
        params['fp'] = auth.cookie['s_v_web_id']
        resp = requests.post(url, params=params, headers=headers.get(), verify=False, cookies=auth.cookie,
                             data=requestProto.SerializeToString())
        responseProto = ResponseProto.Response()
        responseProto.ParseFromString(resp.content)
        resp_json = protobuf_to_dict(responseProto)
        success = resp_json.get('message') == 'OK'
        if success:
            logger.info(f'私信发送成功 conversation_id={conversation_id}')
        else:
            logger.error(f'私信发送失败 {resp_json}')
        return success

    @staticmethod
    def send_msg(auth, conversation_id, conversation_short_id, ticket,
                 content: str, **kwargs) -> bool:
        """发送文本私信（兼容旧调用）。"""
        if isinstance(content, dict):
            payload = content
        else:
            payload = {
                "aweType": 700,
                "type": 0,
                "richTextInfos": [],
                "text": str(content),
            }
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_TEXT, payload,
            **kwargs,
        )

    send_text = send_msg

    @staticmethod
    def send_image(auth, conversation_id, conversation_short_id, ticket,
                   image, **kwargs) -> bool:
        """Upload and send one image attachment (message type 27)."""
        from dy_apis.douyin_im_media import DouyinIMMedia
        upload_kwargs = {
            key: kwargs.pop(key) for key in ("user_id", "gif", "proxies")
            if key in kwargs
        }
        payload = DouyinIMMedia.upload_image(auth, image, **upload_kwargs)
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_STORY_PICTURE, payload,
            **kwargs,
        )

    @staticmethod
    def send_video(auth, conversation_id, conversation_short_id, ticket,
                   video, *, thumb=None, **kwargs) -> bool:
        """Upload and send one video attachment (message type 30)."""
        from dy_apis.douyin_im_media import DouyinIMMedia
        upload_kwargs = {
            key: kwargs.pop(key) for key in ("user_id", "proxies")
            if key in kwargs
        }
        payload = DouyinIMMedia.upload_video(auth, video, thumb=thumb, **upload_kwargs)
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_STORY_VIDEO, payload,
            **kwargs,
        )

    @staticmethod
    def send_audio(auth, conversation_id, conversation_short_id, ticket,
                   audio, *, encrypted=True, content=None, **kwargs) -> bool:
        """Upload and send a voice message.

        ``content`` can be supplied when a captured client-specific voice
        payload is available.  Otherwise the uploader's generic encrypted
        voice payload is used (type 109); server acceptance can vary by account
        experiment, so callers should handle a False return value.
        """
        if content is None:
            raise NotImplementedError(
                "当前 PC IM 网页端没有语音录制/上传协议；"
                "请传入兼容客户端捕获的 voice content dict（content=...）"
            )
        message_type = DouyinAPI.IM_ENCRYPT_VOICE if encrypted else DouyinAPI.IM_VOICE
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket,
            message_type, content, **kwargs,
        )

    @staticmethod
    def send_file(auth, conversation_id, conversation_short_id, ticket,
                  file, **kwargs) -> bool:
        """Upload and send a generic file attachment (legacy type 6)."""
        from dy_apis.douyin_im_media import DouyinIMMedia
        upload_kwargs = {
            key: kwargs.pop(key) for key in ("user_id", "proxies")
            if key in kwargs
        }
        payload = DouyinIMMedia.upload_file(auth, file, **upload_kwargs)
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_FILE, payload,
            **kwargs,
        )

    @staticmethod
    def send_sticker(auth, conversation_id, conversation_short_id, ticket,
                     sticker=None, **kwargs) -> bool:
        """Send a BIG_EMOJI payload (type 5).

        ``sticker`` should be the complete CDN metadata dict.  For convenience
        callers may pass ``image_id``/``uri`` and the helper will construct the
        browser-compatible envelope; arbitrary local images are not silently
        mislabeled as platform stickers.
        """
        from dy_apis.douyin_im_media import DouyinIMMedia
        if sticker is None:
            sticker = DouyinIMMedia.sticker_content(
                image_id=kwargs.pop("image_id"), uri=kwargs.pop("uri"),
                display_name=kwargs.pop("display_name", ""),
                image_type=kwargs.pop("image_type", "gif"),
                width=kwargs.pop("width", 0), height=kwargs.pop("height", 0),
                package_id=kwargs.pop("package_id", 0),
                url_list=kwargs.pop("url_list", None),
            )
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_BIG_EMOJI, sticker,
            **kwargs,
        )

    send_emoji = send_sticker

    @staticmethod
    def send_card(auth, conversation_id, conversation_short_id, ticket,
                  message_type, content, **kwargs) -> bool:
        """Send a caller-supplied share/card payload with an explicit type."""
        return DouyinAPI._send_message_raw(
            auth, conversation_id, conversation_short_id, ticket,
            int(message_type), content, **kwargs,
        )

    @staticmethod
    def _share_detail(auth, content):
        """Resolve a URL to an aweme detail while retaining dict payloads."""
        if isinstance(content, str):
            value = content.strip()
            if value.startswith(("http://", "https://")):
                response = DouyinAPI.get_work_info(auth, value)
                detail = response.get("aweme_detail") if isinstance(response, dict) else None
                if isinstance(detail, dict):
                    return detail
                if isinstance(response, dict):
                    return response
                raise RuntimeError("作品详情接口返回了不可用的数据")
        return content

    @staticmethod
    def _share_uid(auth):
        try:
            return str(auth.get_uid() or "")
        except Exception:
            return ""

    @staticmethod
    def send_share_aweme(auth, conversation_id, conversation_short_id, ticket,
                         content, **kwargs) -> bool:
        from dy_apis.douyin_im_media import DouyinIMMedia
        card_kwargs = {
            key: kwargs.pop(key) for key in ("uid", "sec_uid", "name", "title",
                                             "item_id", "share_id", "timestamp")
            if key in kwargs
        }
        if "uid" not in card_kwargs:
            card_kwargs["uid"] = DouyinAPI._share_uid(auth)
        payload = DouyinIMMedia.build_share_aweme_content(
            DouyinAPI._share_detail(auth, content), **card_kwargs,
        )
        return DouyinAPI.send_card(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_SHARE_AWEME, payload,
            **kwargs,
        )

    @staticmethod
    def send_share_photos(auth, conversation_id, conversation_short_id, ticket,
                          content, **kwargs) -> bool:
        from dy_apis.douyin_im_media import DouyinIMMedia
        card_kwargs = {
            key: kwargs.pop(key) for key in ("uid", "sec_uid", "name", "title",
                                             "item_id", "share_id", "timestamp",
                                             "image_count", "image_index")
            if key in kwargs
        }
        if "uid" not in card_kwargs:
            card_kwargs["uid"] = DouyinAPI._share_uid(auth)
        payload = DouyinIMMedia.build_share_photos_content(
            DouyinAPI._share_detail(auth, content), **card_kwargs,
        )
        return DouyinAPI.send_card(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_SHARE_PHOTOS, payload,
            **kwargs,
        )

    @staticmethod
    def send_share_web(auth, conversation_id, conversation_short_id, ticket,
                       content, **kwargs) -> bool:
        from dy_apis.douyin_im_media import DouyinIMMedia
        card_kwargs = {
            key: kwargs.pop(key) for key in ("title", "desc", "cover_url", "link_url")
            if key in kwargs
        }
        payload = DouyinIMMedia.build_share_web_content(content, **card_kwargs)
        return DouyinAPI.send_card(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_SHARE_WEB, payload,
            **kwargs,
        )

    @staticmethod
    def send_user_card(auth, conversation_id, conversation_short_id, ticket,
                       content, **kwargs) -> bool:
        from dy_apis.douyin_im_media import DouyinIMMedia
        card_kwargs = {
            key: kwargs.pop(key) for key in ("uid", "sec_uid", "name", "avatar",
                                             "cover_items", "cover_url")
            if key in kwargs
        }
        payload = DouyinIMMedia.build_user_card_content(content, **card_kwargs)
        return DouyinAPI.send_card(
            auth, conversation_id, conversation_short_id, ticket, DouyinAPI.IM_SHARE_USER, payload,
            **kwargs,
        )

    @staticmethod
    def get_device_id(auth, **kwargs) -> str:
        """
        获取设备ID.
        :param auth: DouyinAuth object.
        :return: 设备ID.
        """
        url = "https://www.douyin.com/aweme/v1/web/query/user"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = "https://www.douyin.com/discover"
        headers.set_header("referer", refer)
        headers.with_uifid(auth)
        params = Params()
        (params
         .with_platform()
         .add_param("publish_video_strategy_type", "2")
         .with_web_id(auth, refer)
         .with_ms_token()
         .add_param('verifyFp', auth.cookie['s_v_web_id'])
         .add_param('fp', auth.cookie['s_v_web_id'])
         .with_a_bogus()
         )
        resp = requests.get(url, params=params.get(), verify=False, headers=headers.get(), cookies=auth.cookie)
        check_risk_response(resp)
        resp_json = resp.json()
        return resp_json['id']

    @staticmethod
    def digg(auth, aweme_id: str, digg_type: str = '1', **kwargs) -> bool:
        """
        点赞视频.
        :param auth: DouyinAuth object.
        :param aweme_id: 作品ID，或作品链接.
        :param digg_type: 点赞类型, 1: 点赞, 0: 取消点赞.
        :return: 操作是否成功.
        """
        api = '/aweme/v1/web/commit/item/digg/'
        if "://" in str(aweme_id):
            aweme_id, _url = parse_aweme_id(aweme_id)
        url = f'{DouyinAPI.douyin_url}{api}'
        refer = f'{DouyinAPI.douyin_url}/discover?modal_id={aweme_id}'
        headers = HeaderBuilder.build(HeaderType.FORM)
        # 实录：digg 不带 Host，bd 是只读 4 个头（无 client-data），带 x-tt-session-dtrait
        headers.with_bd_readonly(auth)
        # 实录 digg 带 x-tt-session-dtrait（写接口的风控头），只读 bd 头不含它
        _dt = auth.session_dtrait_header(api)
        if _dt:
            headers.set_header('x-tt-session-dtrait', _dt)
        headers.with_csrf(auth.cookie_str)
        headers.with_uifid(auth)
        headers.set_header("origin", DouyinAPI.douyin_url)
        headers.set_header("referer", refer)
        params = Params()
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 实录 query 末尾还有 uid（登录用户的数字 uid）
        # 实录 uid = md5(登录用户数字 ID)，与评论接口同一套
        params.add_param("uid", DouyinAPI._comment_uid(auth))
        data = {
            'aweme_id': aweme_id,
            'item_type': '0',
            'type': digg_type,
        }
        resp = requests.post(url, params=params.get(), headers=headers.get(), cookies=auth.cookie, data=data,
                             verify=False)
        check_risk_response(resp)
        resp_json = resp.json()
        # 响应里的 is_digg 是**操作前**的状态（点赞后回 0、取消后回 1），
        # 拿它当返回值只有点赞方向碰巧是对的，取消永远返回 False。以 status_code 为准。
        return resp_json.get('status_code') == 0

    @staticmethod
    def search_some_video_work(auth, query: str, num: int = 16, sort_type: str = '0', publish_time: str = '0',
                               filter_duration="", search_range="0", **kwargs) -> tuple:
        """
        搜索视频频道作品.
        :param auth: DouyinAuth object.
        :param query: 搜索关键字.
        :param num: 搜索结果数量.
        :param sort_type: 排序方式 0 综合排序 1 最多点赞 2 最新发布.
        :param publish_time: 发布时间 0 不限 1 一天内 7 一周内 180 半年内.
        :param filter_duration: 视频时长 空字符串 不限 0-1 一分钟内 1-5 1-5分钟内 5-10000 5分钟以上
        :param search_range: 搜索范围 0 不限 3 关注的人 1 最近看过 2 还未看过
        :return: 作品列表, 引导词.
        """
        offset = "0"
        count = "25"
        search_id = ""
        video_work_list = []
        while True:
            search_id, guide_search_words, res_json = DouyinAPI.search_video_work(auth, query, offset, count, sort_type,
                                                                                  publish_time, filter_duration,
                                                                                  search_range, search_id)
            video_works = res_json["data"]
            video_work_list.extend(video_works)
            if res_json["has_more"] != 1 or len(video_work_list) >= num:
                break
            offset = str(int(offset) + int(count))
        if len(video_work_list) > num:
            video_work_list = video_work_list[:num]
        return video_work_list, guide_search_words

    @staticmethod
    def search_video_work(auth, query: str, offset: str = '0', count: str = '16', sort_type: str = '0',
                          publish_time: str = '0', filter_duration="", search_range="0", search_id="", **kwargs):
        """
        搜索视频频道作品.
        :param auth: DouyinAuth object.
        :param query: 搜索关键字.
        :param offset: 搜索结果偏移量.
        :param count: 搜索结果数量.
        :param sort_type: 排序方式 0 综合排序 1 最多点赞 2 最新发布.
        :param publish_time: 发布时间 0 不限 1 一天内 7 一周内 180 半年内.
        :param filter_duration: 视频时长 空字符串 不限 0-1 一分钟内 1-5 1-5分钟内 5-10000 5分钟以上
        :param search_range: 搜索范围 0 不限 3 关注的人 1 最近看过 2 还未看过
        :return: 下个搜索ID, 引导词, JSON数据.
        """
        api = "/aweme/v1/web/search/item/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f'https://www.douyin.com/search/{urllib.parse.quote(query)}?aid={uuid.uuid4()}&type=video'
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("search_channel", 'aweme_video_web')
        params.add_param("enable_history", '1')
        params.add_param("sort_type", sort_type)
        params.add_param("publish_time", publish_time)
        params.add_param("filter_duration", filter_duration)
        params.add_param("search_range", search_range)
        params.add_param("keyword", query)
        params.add_param("search_source", 'normal_search')
        params.add_param("query_correct_type", '1')
        params.add_param("is_filter_search", '1')
        params.add_param("from_group_id", '')
        params.add_param("offset", offset)
        params.add_param("count", count)
        params.add_param("need_filter_settings", '1' if offset == '0' else '0')
        if search_id != "":
            params.add_param("search_id", search_id)
        params.add_param("list_type", 'single')
        # 实录：list_type 之后是 pc_search_top_1_params（空值），再进公共组
        params.add_param("pc_search_top_1_params", '')
        # with_platform() 里已经有 effective_type / round_trip_time，
        # 原来后面又 add_param 覆盖一遍（0 被改成 50），读代码时极易误判实际值。
        # 直接把想要的值作为参数传进去。
        params.with_platform(round_trip_time='50')
        params.with_web_id(auth, refer)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get(), verify=False)
        search_id = resp.headers["X-Tt-Logid"]
        check_risk_response(resp)
        json_data = resp.json()
        return search_id, json_data["guide_search_words"], json_data


if __name__ == '__main__':
    web_protect_str = r''
    keys_str = r''
    cookies_str = ''



    from builder.auth import DouyinAuth
    auth_ = DouyinAuth()
    auth_.perepare_auth(cookies_str, web_protect_str, keys_str)

    live_url = "https://live.douyin.com/852953608964"
    live_id = "852953608964"
    res, _ = DouyinAPI.get_live_info(auth_, live_id)
    print(res)

    room_id = res['room_id']
    anchor_id = res['anchor_id']
    sec_anchor_id = res['sec_uid']
    DouyinAPI.get_rank_list(auth_, room_id, anchor_id, sec_anchor_id)



    # res = DouyinAPI.search_live(auth_, "三角洲")
    # # print(res)
    # for i in res['data']:
    #     print(i['lives']['author']['nickname'])
    #     live_id = re.findall(r'"web_rid":"(.*?)",', str(i['lives']))[0]
    #     live_url = f'https://live.douyin.com/{live_id}'
    #     print(live_url)

    # my_uid = DouyinAPI.get_my_uid(auth_)
    # print(my_uid)
    # my_sec_uid = DouyinAPI.get_my_sec_uid(auth_)
    # print(my_sec_uid)
    # work_url = r'https://www.douyin.com/video/7433523124836060416'
    # print(DouyinAPI.get_user_info(auth_, "https://www.douyin.com/user/MS4wLjABAAAA7BDbZk0LjnEMcDDsLag5mDrMc157hD3x0SMhH1HaCM8"))
    # print(DouyinAPI.digg(auth_, "7433523124836060416", "1"))
    # print(DouyinAPI.digg(auth_, "7212619184386182435", "1"))
    # user_info = DouyinAPI.get_user_info(auth_, "https://www.douyin.com/user/MS4wLjABAAAAHXtdycTLMSe5Ld_468-9HKR1HUUrk4ywq-xMCM-E9w_cDIrhmynrQUalv061ZSpn?from_tab_name=main")
    # to_user_id = user_info['user']['uid']
    # conversation_id, conversation_short_id, ticket = DouyinAPI.create_conversation(auth_, to_user_id)
    # content = r'有份长期通告寻求合作，你通过了前期筛选，我是项目负责人，期待你与我联系：ncyj12'
    # DouyinAPI.send_msg(auth_, conversation_id, conversation_short_id, ticket, content)
    # print(DouyinAPI.get_user_all_work_info(auth_,"https://www.douyin.com/user/MS4wLjABAAAA8nC7nKxMrRtBwEqFzRgRBSxhBcw89VL0ysN-IXvhlKU?vid=7378825215213718818"))
    # print(DouyinAPI.get_work_info(auth_, "https://www.douyin.com/video/7212619184386182435"))
    # print(DouyinAPI.get_work_all_out_comment(auth_, "https://www.douyin.com/video/7212619184386182435"))
    # print(DouyinAPI.get_work_inner_comment(auth_, {
    #     "aweme_id": "7212619184386182435",
    #     "cid": "7327990109411902208"
    # }, "0"))
    # print(DouyinAPI.get_work_all_inner_comment(auth_, {
    #     "aweme_id": "7212619184386182435",
    #     "cid": "7327990109411902208"
    # }))
    # print(DouyinAPI.get_work_all_comment(auth_, "https://www.douyin.com/video/7212619184386182435"))
    # print(DouyinAPI.search_general_work(auth_, "美女", sort_type='2'))
    # print(DouyinAPI.search_some_general_work(auth_, "美女", sort_type='2', publish_time='0', num=30))
    # print(DouyinAPI.get_all_live_production(auth_, "https://live.douyin.com/84255891276"))
    # 60503986163 289606013148 91819894158
    # room_info = DouyinAPI.get_live_info(auth_, '60503986163')
    # print(room_info)
    # print(DouyinAPI.get_live_production(auth_, "https://live.douyin.com/84255891276", room_id, author_id, '0'))
    # print(DouyinAPI.collect_aweme(auth_, "7377676120549772554", '1'))
    # print(DouyinAPI.move_collect_aweme(auth_, "7207861673711930656", "tt", "7379252593215919891"))
    # print(DouyinAPI.remove_collect_aweme(auth_, "7376244589235113250", "tt", "7379252593215919891"))
    # print(DouyinAPI.get_live_production_detail(auth_, "https://live.douyin.com/552370739330", "3622058069401408240", "MS4wLjABAAAATfhR-kvE-AWqZaNaomCLFqgDKzvBwMS87FUGVjS_u7Y", "7379220637308504843"))
    # print(DouyinAPI.get_collect_list(auth_))
    # print(DouyinAPI.search_user(auth_, "巴旦木公主"))
    # print(DouyinAPI.search_some_user(auth_, "巴旦木公主", 30))
    # print(DouyinAPI.search_live(auth_, "馨馨baby😐ᵇᵃᵇʸ"))
    # print(DouyinAPI.get_user_favorite(auth_, "MS4wLjABAAAA99bTJ_GOw3odYmsXOe7i7xuEv0iQf2X_Kg_VUyVP0U8"))
    # print(DouyinAPI.get_some_user_follower_list(auth_, "3074704605975950", "MS4wLjABAAAA0L4jpkJDeuFO9AM-dQK1B649tmr7GIw-sQtyPasP_Z45QnUjIQgUOLIs8Kw8Gp-u", 40))
    # print(DouyinAPI.get_some_user_following_list(auth_, "3074704605975950", "MS4wLjABAAAA0L4jpkJDeuFO9AM-dQK1B649tmr7GIw-sQtyPasP_Z45QnUjIQgUOLIs8Kw8Gp-u", 40))
    # print(DouyinAPI.search_some_video_work(auth_, "巴旦木公主", 32))
    # print(DouyinAPI.get_feed(auth_))
    # print(DouyinAPI.publish_comment(auth_, "7356193166732709139"))
    # print(DouyinAPI.get_upload_auth_key(auth_))

    # while True:
    #     print(DouyinAPI.sendMsgInRoom(auth_, room_id, "666"))
    #     time.sleep(3)
    # #
    # while True:
    #     print(DouyinAPI.diggLiveRoom(auth_, room_id, '10'))
    #     time.sleep(1)
