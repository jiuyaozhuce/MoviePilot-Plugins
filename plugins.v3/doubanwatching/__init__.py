import re
import threading
from datetime import datetime
from typing import Dict, Any, Optional, Tuple, List

# MoviePilot V3 SDK 适配（已在 v3.2.6 容器逐项实测，新旧符号均为同一对象）：
# - config / events / logging / media / plugin / network 统一走 app.sdk.* 正式入口；
#   旧路径 app.core.event / app.core.config / app.core.metainfo / app.core.meta /
#   app.helper.cookiecloud / app.utils.http / app.db.plugindata_oper / app.log
#   在 V3 中已无对应源码文件，仅由宿主兼容层以 sys.modules 别名提供。
# - app.chain.media / app.schemas / app.schemas.types / app.db.oper 在 V3 中仍是
#   真实模块，保持原路径；app.plugins.doubanwatching 为插件自身包路径。
# - 注意：app.schemas.MediaInfo 与 app.sdk.media.MediaInfo 并非同一个类，
#   类型标注仍从 app.schemas 取，不要用 SDK 版本替换。
from app.chain.media import MediaChain
from app.schemas import WebhookEventInfo, MediaInfo
from app.schemas.types import EventType, MediaType, MediaSource
from app.sdk.events import eventmanager, Event
from app.sdk.logging import logger
from app.sdk.media import MetaInfo
from app.sdk.plugin import _PluginBase
from app.plugins.doubanwatching.DoubanHelper import DoubanHelper

lock = threading.Lock()


class DouBanWatching(_PluginBase):
    # 插件名称
    plugin_name = "豆瓣书影音档案"
    # 插件描述
    plugin_desc = "将剧集电影的在看、看完状态同步到豆瓣书影音档案。"
    # 插件图标
    plugin_icon = "douban.png"
    # 插件版本
    plugin_version = "v1.9.22"
    # 插件作者
    plugin_author = "honue"
    # 作者主页
    author_url = "https://github.com/honue"
    # 插件配置项ID前缀
    plugin_config_prefix = "doubanwatching_"
    # 加载顺序
    plugin_order = 15
    # 可使用的用户级别
    auth_level = 1

    _enable = False
    _private = True
    _first = True
    _user = ""
    _exclude = ""
    _cookie = ""

    _pc_month = None
    _pc_num = None
    _mobile_month = None
    _mobile_num = None

    _wait_process: Dict = None

    def init_plugin(self, config: dict = None):
        config = config or {}
        self._enable = config.get("enable", False)
        self._private = config.get("private", True)
        self._first = config.get("first", True)
        self._user = config.get("user", "")
        self._exclude = config.get("exclude", "")
        self._cookie = config.get("cookie", "")

        self._pc_month = int(config.get("pc_month")) if config.get("pc_month", None) else 3
        # 每月显示数默认不限制：未配置该键时 _parse_limit(None) -> None
        self._pc_num = self._parse_limit(config.get("pc_num"))
        self._mobile_month = int(config.get("mobile_month")) if config.get("mobile_month", None) else 2
        self._mobile_num = self._parse_limit(config.get("mobile_num"))

        if self.get_data("processed"):
            from app.db.oper import PluginDataOper
            PluginDataOper().del_data(plugin_id="DouBanWatching")
            logger.warn("检测到本插件旧版本数据，删除旧版本数据，避免报错...")

    @staticmethod
    def _parse_limit(val):
        """
        解析“每月显示数”配置：
        - 正整数  -> 该月最多显示张数（上限）
        - 空 / 0 / 非数字 -> 不限制（返回 None）
        """
        s = str(val).strip() if val is not None else ""
        if s in ("", "0"):
            return None
        try:
            n = int(s)
        except (ValueError, TypeError):
            return None
        return n if n > 0 else None

    @eventmanager.register(EventType.WebhookMessage)
    def sync_log(self, event: Event, played: bool = False):
        event_info: WebhookEventInfo = event.event_data
        play_start = {"playback.start", "media.play", "PlaybackStart"}
        path = event_info.item_path
        processed_items: Dict = self.get_data('data') or {}
        self._wait_process: Dict = self.get_data('wait') or {}

        if (event_info.event in play_start and event_info.user_name in self._user.split(',')) or played:
            logger.info(" ")
            if played:
                logger.info(f"标记播放完成 {event_info.item_name}")

            if not self.exclude_keyword(path=path, keywords=self._exclude).get("ret", False):
                logger.info(self.exclude_keyword(path=path, keywords=self._exclude).get("message", ""))
                return

            if event_info.item_type == "TV":
                self._process_tv_show(event_info, processed_items, played=played)
            elif event_info.item_type == "MOV":
                self._process_movie(event_info, processed_items, played=played)
            else:
                return

    @eventmanager.register(EventType.WebhookMessage)
    def sync_played(self, event: Event):
        event_info: WebhookEventInfo = event.event_data
        played = {'item.markplayed', 'media.scrobble'}
        is_played = event_info.event in played
        if event_info.channel == "jellyfin":
            # this is a temporary solution for jellyfin.
            # a better solution should be resolving the
            # played information in the jellyfin module
            is_played = event_info.event == 'UserDataSaved' and event_info.save_reason == 'TogglePlayed'

        if is_played and event_info.user_name in self._user.split(','):
            with lock:
                self.sync_log(event=event, played=True)

    def _process_tv_show(self, event_info: WebhookEventInfo, processed_items: Dict, played: bool = False):
        index = event_info.item_name.index(" S")
        title = event_info.item_name[:index]
        season_id, episode_id = map(int, [event_info.season_id, event_info.episode_id])
        tmdb_id = event_info.tmdb_id

        if not played:
            logger.info(f"开始播放 {title} 第{season_id}季 第{episode_id}集")

        if episode_id < 2 and self._first:
            logger.info(f"剧集第1集的活动不同步到豆瓣档案，跳过")
            self._retry_pending(processed_items)
            return

        meta = MetaInfo(title)
        meta.begin_season = season_id
        meta.type = MediaType("电视剧")
        mediainfo = self._recognize_media(meta, tmdb_id)

        if not mediainfo:
            logger.warn(f'标题：{title}，tmdbid：{tmdb_id}，指定tmdbid未识别到媒体信息，尝试仅使用标题识别')
            mediainfo = self._recognize_media(meta, None)
            if not mediainfo:
                logger.error(f'仍然未识别到媒体信息，请检查TMDB网络连接...')
                self._retry_pending(processed_items)
                return

        episodes = mediainfo.seasons.get(season_id, [])

        title = self.format_title(title, season_id)
        status = "collect" if len(episodes) == episode_id else "do"

        if processed_items.get(title) and len(episodes) != episode_id:
            logger.info(f"{title} 已同步到豆瓣在看，不处理")
            self._retry_pending(processed_items)
            return

        sync_ret = self._sync_to_douban(title, status, event_info.item_type, processed_items, mediainfo.poster_path)
        # v1.9.9: 三态返回，成功/条目失败/访问不可用
        if sync_ret is not None:
            self._retry_pending(processed_items, exclude=title)

    def _process_movie(self, event_info: WebhookEventInfo, processed_items: Dict, played: bool = False):
        title = event_info.item_name

        if not played:
            logger.info(f"开始播放 {title}")

        meta = MetaInfo(title)
        meta.type = MediaType("电影")
        mediainfo = self._recognize_media(meta, event_info.tmdb_id)

        if not mediainfo:
            logger.warn(f'标题：{title}，tmdbid：{event_info.tmdb_id}，指定tmdbid未识别到媒体信息，尝试仅使用标题识别')
            mediainfo = self._recognize_media(meta, None)
            if not mediainfo:
                logger.error(f'仍然未识别到媒体信息，请检查TMDB网络连接...')
                self._retry_pending(processed_items)
                return

        if processed_items.get(title):
            logger.info(f"{title} 已同步到豆瓣在看，不处理")
            self._retry_pending(processed_items)
            return

        sync_ret = self._sync_to_douban(title, "collect", event_info.item_type, processed_items, mediainfo.poster_path)
        if sync_ret is not None:
            self._retry_pending(processed_items, exclude=title)

    def _retry_pending(self, processed_items: Dict, exclude: str = None):
        """
        v1.9.9: 统一补同步逻辑，避免旧版边遍历边删 dict 导致 RuntimeError。
        返回 None(不可用)/True(成功)/False(条目失败)，当前事件已尝试的条目 exclude 掉避免同轮重复。
        """
        self._wait_process = self.get_data('wait') or {}
        # 同步成功会删除条目；当前事件已经尝试过的条目不在同一轮重复发送。
        for title, value in list(self._wait_process.items()):
            if title == exclude:
                continue
            logger.info(f"尝试同步: {title}")
            result = self._sync_to_douban(title, value["status"], value["type"],
                                          processed_items, value["poster_path"])
            if result is None:
                logger.warn("豆瓣访问不可用，停止本轮补同步，保留待同步条目")
                break

    def _recognize_media(self, meta: MetaInfo, tmdb_id: Optional[int]) -> Optional[MediaInfo]:
        if tmdb_id:
            return MediaChain().recognize_media(meta=meta, mtype=meta.type,
                                                media_source=MediaSource.TMDB,
                                                media_id=str(tmdb_id), cache=True)
        return MediaChain().recognize_media(meta=meta, mtype=meta.type, cache=True)

    def _sync_to_douban(self, title: str, status: str, mediaType: str, processed_items: Dict,
                        poster_path: str) -> Optional[bool]:
        """
        v1.9.9: 三态返回
        - True  : 同步成功
        - False : 条目级失败（subject_id 获取失败、未开播、响应非 0）
        - None  : 豆瓣访问不可用（网络异常、403/401/429、非 JSON 响应），停止本轮补同步
        """
        logger.info(f"开始尝试获取 {title} 豆瓣id")
        douban_helper = DoubanHelper(user_cookie=self._cookie)
        subject_name, subject_id = douban_helper.get_subject_id(title=title)

        if subject_id:
            logger.info(f"查询：{title} => 匹配豆瓣：{subject_name} https://movie.douban.com/subject/{subject_id}/")
            ret = douban_helper.set_watching_status(subject_id=subject_id, status=status, private=self._private)
            if ret:
                processed_items[title] = {
                    "subject_id": subject_id,
                    "subject_name": subject_name,
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "poster_path": poster_path,
                    "type": "电视剧" if mediaType == "TV" else "电影"
                }

                if title in self._wait_process:
                    del self._wait_process[title]

                self.save_data('data', processed_items)
                self.save_data('wait', self._wait_process)
                logger.info(f"{title} 同步到档案成功")
                return True
            else:
                logger.error(f"{title} 同步到档案失败")
                if title not in self._wait_process:
                    self._wait_process[title] = {
                        "subject_id": subject_id,
                        "subject_name": subject_name,
                        "status": status,
                        "poster_path": poster_path,
                        "type": mediaType,
                        "added_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    }
                    self.save_data('wait', self._wait_process)
                    logger.error(f"{title} 添加到待同步列表")
                # 区分：条目失败返回 False，不可用返回 None
                return None if douban_helper.unavailable else False
        else:
            logger.warn(f"获取 {title} subject_id 失败，本条目不存在于豆瓣，或请检查cookie")
            return None if douban_helper.unavailable else False

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'private',
                                            'label': '仅自己可见',
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'first',
                                            'label': '不标记第一集',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'user',
                                            'label': '媒体库用户名',
                                            'placeholder': '多个关键词以,分隔',
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'exclude',
                                            'label': '媒体路径排除关键词',
                                            'placeholder': '多个关键词以,分隔',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'cookie',
                                            'label': '豆瓣cookie',
                                            'placeholder': '留空则每次从cookiecloud获取',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {'class': 'my-3'}
                                    },
                                    {
                                        'component': 'div',
                                        'props': {'class': 'text-subtitle-1'},
                                        'text': '显示数量限制'
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'pc_num',
                                            'label': '大屏幕每月最多显示数',
                                            'placeholder': '留空或0=不限制（默认不限制）',
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'mobile_num',
                                            'label': '小屏幕每月最多显示数',
                                            'placeholder': '留空或0=不限制（默认不限制）',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                ]
            }
        ], {
            "enable": False,
            "private": True,
            "first": True,
            "user": '',
            "exclude": '',
            "cookie": "",
            "pc_month": 3,
            "pc_num": None,
            "mobile_month": 2,
            "mobile_num": None,
        }

    def get_dashboard(self, **kwargs) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        cols = {
            "cols": 12, "md": 12
        }
        mobile = self.is_mobile(kwargs.get('user_agent'))
        attrs = {"refresh": 600, "border": False}
        line_items = self.get_line_item(mobile=mobile)
        if line_items:
            # 海报墙：CSS Grid 自适应列数，剩余宽度均摊到每列，
            # 每行精确填满容器（避免最后一行右侧剩下不到一张海报的空隙）
            gap = "6px" if mobile else "8px"
            min_w = "44px" if mobile else "66px"
            grid_style = (f"display:grid; grid-template-columns:repeat(auto-fill, minmax({min_w}, 1fr)); "
                          f"gap:{gap}; width:100%;")
            elements = [
                {
                    'component': 'VRow',
                    'props': {
                        'no-gutters': True,
                        'style': grid_style
                    },
                    'content': line_items
                }
            ]
        else:
            # 空状态：不渲染时间线，给出一行提示，避免白板
            elements = [
                {
                    'component': 'VRow',
                    'props': {
                        'no-gutters': True
                    },
                    'content': [
                        {
                            'component': 'VCol',
                            'props': {
                                'cols': 12
                            },
                            'content': [
                                {
                                    'component': 'VAlert',
                                    'props': {
                                        'type': 'info',
                                        'variant': 'tonal',
                                        'density': 'compact',
                                        'text': '暂无观影记录，播放媒体后将自动同步到豆瓣书影音档案'
                                    }
                                }
                            ]
                        }
                    ]
                }
            ]

        return cols, attrs, elements

    def get_line_item(self, mobile: bool = False):
        """
        海报墙布局：全部海报按观看时间从新到旧、从左到右平铺，自动换行；
        跨月处插入一张与海报同尺寸的“月份卡”（显示月份与当月观看总数）。
        """
        data: Dict = self.get_data('data') or {}
        content = []

        # 限制显示月数
        limit_month = self._mobile_month if mobile else self._pc_month
        # 限制每月最多显示数
        limit_num = self._mobile_num if mobile else self._pc_num

        month_text_class = "text-subtitle-2 font-weight-bold" if mobile else "text-subtitle-1 font-weight-bold"
        num_text_class = "text-caption"

        def month_card(label: str, year_tag: str, total: int, shown: int, limited: bool) -> dict:
            """
            与海报同尺寸的月份卡：撑满所在网格列，2:3 比例与海报等宽等高。
            label   = 月份标签（如 "9月"）
            year_tag= 年份小字（如 "25年"，当年为空串不显示；单独一行避免
                      “25年9月”连写在窄卡里横向溢出）
            total   = 当月（按年月分组）有海报的观看数
            shown   = 实际铺出的海报数
            limited = 是否因“每月显示上限”被截断（截断时补一行“显示前N”提示）
            """
            lines = []
            if year_tag:
                lines.append({
                    "component": "div",
                    "props": {
                        "class": "text-caption",
                        "style": "font-size:10px; opacity:0.85; line-height:1.1;"
                                 "max-width:100%; overflow:hidden;"
                    },
                    "html": year_tag
                })
            lines += [
                {
                    "component": "div",
                    "props": {"class": month_text_class,
                              "style": "max-width:100%; overflow:hidden;"},
                    "html": label
                },
                {
                    "component": "div",
                    "props": {"class": num_text_class},
                    "html": f"{total}部"
                }
            ]
            if limited and shown < total:
                lines.append({
                    "component": "div",
                    "props": {
                        "class": "text-caption",
                        "style": "font-size:10px; opacity:0.85; line-height:1.1;"
                    },
                    "html": f"显示前{shown}"
                })
            return {
                "component": "VCard",
                "props": {
                    "variant": "tonal",
                    "color": "#AF85FD",
                    "class": "rounded-lg",
                    "style": "width:100%; aspect-ratio:2/3;"
                },
                "content": [
                    {
                        "component": "VCol",
                        "props": {
                            "style": "height:100%; display:flex; flex-direction:column;"
                                     "align-items:center; justify-content:center; padding:0;"
                        },
                        "content": lines
                    }
                ]
            }

        def poster_item(poster: str, val: dict) -> dict:
            return {
                "component": "a",
                "props": {
                    "href": "https://www.douban.com/doubanapp/dispatch?uri=/movie/" + val.get(
                        "subject_id") + "?from=mdouban&open=app",
                    "target": "_blank",
                    "title": val.get("subject_name"),
                    "style": "display:block; width:100%;"
                },
                "content": [
                    {
                        "component": "VCard",
                        "props": {
                            "class": "elevation-4 rounded-lg"
                        },
                        "content": [
                            {
                                "component": "VImg",
                                "props": {
                                    "src": poster.replace("/original/", "/w200/"),
                                    "style": "width:100%; display:block;",
                                    "aspect-ratio": "2/3",
                                    "cover": True
                                }
                            }
                        ]
                    }
                ]
            }

        # 将字典按照 timestamp 排序（从新到旧）
        sorted_data = sorted(data.items(),
                             key=lambda item: datetime.strptime(item[1]['timestamp'], "%Y-%m-%d %H:%M:%S"))

        def resolve_poster(val: dict):
            """返回条目的有效海报路径（original 尺寸），无效返回 None。"""
            if not val.get('poster_path', ''):
                meta = MetaInfo(val.get("subject_name"))
                meta.type = MediaType("电视剧" if not val.get("type", '') else val.get("type"))
                # 识别媒体信息（cache=True，主循环再次调用时命中缓存）
                mediainfo: MediaInfo = MediaChain().recognize_media(meta=meta, mtype=meta.type,
                                                                    cache=True)
                if not mediainfo:
                    return None
                return mediainfo.poster_path
            return val.get('poster_path')

        # 预扫描：统计每月观看总数（按“年-月”分组，避免跨年同月合并计数）
        month_totals: Dict[str, int] = {}
        for key, val in sorted_data[::-1]:
            if not isinstance(val, dict):
                continue
            poster = resolve_poster(val)
            if not poster or (poster.count('original') < 1):
                continue
            t = datetime.strptime(val.get('timestamp'), "%Y-%m-%d %H:%M:%S")
            m = t.strftime("%Y-%m")
            month_totals[m] = month_totals.get(m, 0) + 1

        newest_year = None
        if sorted_data:
            first_val = sorted_data[-1][1]
            if isinstance(first_val, dict):
                newest_year = datetime.strptime(first_val['timestamp'],
                                                "%Y-%m-%d %H:%M:%S").year

        last_month = None
        month_shown = 0   # 当月已展示海报数（受 limit_num 限制）

        for key, val in sorted_data[::-1]:
            if not isinstance(val, dict):
                continue
            poster_path = resolve_poster(val)
            if not poster_path or (poster_path.count('original') < 1):
                continue

            time_object = datetime.strptime(val.get('timestamp'), "%Y-%m-%d %H:%M:%S")

            # 跨月（按“年-月”判断）：在组头插入月份卡
            m = time_object.strftime("%Y-%m")
            if m != last_month:
                if last_month is not None:
                    limit_month -= 1
                    if limit_month < 1:
                        break
                last_month = m
                month_shown = 0
                # 实际铺出的海报数 = 总数（无上限）或被上限截断后的值
                shown_count = month_totals.get(m, 0)
                if limit_num:
                    shown_count = min(shown_count, limit_num)
                # 非当年月份卡：年份单独一行小字，避免与当年同月卡混淆且不撑破卡片
                if newest_year is not None and time_object.year != newest_year:
                    label = f"{time_object.month}月"
                    year_tag = f"{time_object.year % 100}年"
                else:
                    label = f"{time_object.month}月"
                    year_tag = ""
                content.append(month_card(label, year_tag,
                                         month_totals.get(m, 0),
                                         shown_count,
                                         bool(limit_num)))

            if limit_num is None or month_shown < limit_num:
                month_shown += 1
                content.append(poster_item(poster_path, val))

        return content

    @staticmethod
    def is_mobile(user_agent):
        mobile_keywords = [
            'Mobile', 'Android', 'Silk/', 'Kindle', 'BlackBerry', 'Opera Mini', 'Opera Mobi', 'iPhone', 'iPad'
        ]
        for keyword in mobile_keywords:
            if re.search(keyword, user_agent, re.IGNORECASE):
                return True
        return False

    def get_page(self) -> List[dict]:
        """
        数据页面：展示待同步（同步失败）的条目。
        来源：插件持久化存储的 'wait' 队列。
        """
        wait_data: Dict = self.get_data('wait') or {}
        if not wait_data:
            return [{
                'component': 'VAlert',
                'props': {
                    'type': 'success',
                    'variant': 'tonal',
                    'text': '暂无同步失败的条目，待同步队列为空'
                }
            }]

        # 表头
        headers = [
            {'text': '标题', 'value': 'title', 'sortable': False},
            {'text': '类型', 'value': 'type', 'sortable': False},
            {'text': '豆瓣条目', 'value': 'subject_name', 'sortable': False},
            {'text': '同步状态', 'value': 'status', 'sortable': False},
            {'text': '加入队列时间', 'value': 'added_at', 'sortable': False},
            {'text': '操作', 'value': 'actions', 'sortable': False, 'width': 120}
        ]

        rows = []
        for title, info in wait_data.items():
            if not isinstance(info, dict):
                continue
            rows.append({
                'title': title,
                'type': '电视剧' if info.get('type') == 'TV' else '电影',
                'subject_name': info.get('subject_name', '未知'),
                'status': '在看' if info.get('status') == 'do' else '看过',
                'added_at': info.get('added_at', '未知'),
                'actions': title  # 用标题作为 key 传给前端按钮
            })

        return [{
            'component': 'VCard',
            'props': {'variant': 'tonal', 'class': 'pa-4'},
            'content': [
                {
                    'component': 'div',
                    'props': {'class': 'text-h6 mb-4'},
                    'text': f'待同步队列（共 {len(rows)} 条）'
                },
                {
                    'component': 'VDataTable',
                    'props': {
                        'headers': headers,
                        'items': rows,
                        'item-key': 'title',
                        'density': 'compact',
                        'hide-default-footer': True,
                        'mobile-breakpoint': 0
                    },
                    'slots': {
                        'item.actions': '''
                            <v-btn size="x-small" variant="tonal" color="primary" @click="retryItem(props.item.actions)">
                                立即重试
                            </v-btn>
                            <v-btn size="x-small" variant="tonal" color="error" @click="removeItem(props.item.actions)">
                                移除
                            </v-btn>
                        '''
                    },
                    'methods': {
                        'retryItem': 'async (title) => { const res = await this.$api.post("/api/v1/plugin/DouBanWatching/retry", { title }); this.$message(res.data.message); if (res.data.success) this.$refs.table.refresh(); }',
                        'removeItem': 'async (title) => { const res = await this.$api.post("/api/v1/plugin/DouBanWatching/remove", { title }); this.$message(res.data.message); if (res.data.success) this.$refs.table.refresh(); }'
                    },
                    'ref': 'table'
                }
            ]
        }]


    def get_state(self) -> bool:
        return self._enable

    def stop_service(self):
        pass

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """
        数据页面 API：重试单条 / 移除单条
        """
        return [
            {
                "path": "/retry",
                "methods": ["POST"],
                "handler": "api_retry_wait_item",
                "auth": True
            },
            {
                "path": "/remove",
                "methods": ["POST"],
                "handler": "api_remove_wait_item",
                "auth": True
            }
        ]

    def api_retry_wait_item(self, request_data: Dict) -> Dict[str, Any]:
        """手动重试单个待同步条目"""
        title = request_data.get("title")
        if not title:
            return {"success": False, "message": "缺少 title 参数"}

        wait_data: Dict = self.get_data('wait') or {}
        item = wait_data.get(title)
        if not item:
            return {"success": False, "message": f"待同步队列中未找到: {title}"}

        processed_items: Dict = self.get_data('data') or {}
        logger.info(f"手动重试同步: {title}")
        result = self._sync_to_douban(title, item["status"], item["type"],
                                      processed_items, item["poster_path"])

        if result is True:
            return {"success": True, "message": f"{title} 同步成功，已从队列移除"}
        elif result is None:
            return {"success": False, "message": "豆瓣访问不可用，条目已保留在队列"}
        else:
            return {"success": False, "message": f"{title} 同步失败，已保留在队列"}

    def api_remove_wait_item(self, request_data: Dict) -> Dict[str, Any]:
        """手动移除单个待同步条目"""
        title = request_data.get("title")
        if not title:
            return {"success": False, "message": "缺少 title 参数"}

        wait_data: Dict = self.get_data('wait') or {}
        if title in wait_data:
            del wait_data[title]
            self.save_data('wait', wait_data)
            logger.info(f"手动移除待同步条目: {title}")
            return {"success": True, "message": f"{title} 已从待同步队列移除"}
        else:
            return {"success": False, "message": f"待同步队列中未找到: {title}"}

    @staticmethod
    def exclude_keyword(path: str, keywords: str) -> Dict[str, Any]:
        if not keywords:
            return {"ret": True, "message": "空关键词"}

        if not path:
            logger.warn('媒体路径为空,不执行过滤操作')
            return {"ret": True, "message": "媒体路径为空,不执行过滤操作"}

        keywords_list = re.split(r'[，,]', keywords)
        if any(k in path for k in keywords_list):
            return {"ret": False, "message": f"路径 {path} 包含 {keywords}"}

        return {"ret": True, "message": f"路径 {path} 不包含任何关键词 {keywords}"}

    @staticmethod
    def format_title(title: str, season_id: int) -> str:
        if season_id > 1:
            return f"{title} 第{season_id}季"
        else:
            return title