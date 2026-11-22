"""B 站 API 封装 - httpx + 自动重试。

设计要点：
- async 优先（API 调用都是 IO 密集），但提供 sync 包装器
- 412/429 触发 tenacity 指数退避
- 所有响应统一解析，错误抛出分层异常（APIError / RateLimitError / NeedLoginError）
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from .config import HTTPConfig
from .exceptions import (
    APIError,
    NeedLoginError,
    RateLimitError,
    VideoNotFoundError,
)
from .models import CookieInfo, SubtitleTrack, VideoInfo

# B 站基础 URL
API_BASE = "https://api.bilibili.com"
NAV_URL = f"{API_BASE}/x/web-interface/nav"
VIEW_URL = f"{API_BASE}/x/web-interface/view"
PLAYER_V2_URL = f"{API_BASE}/x/player/v2"
PLAYER_WBI_V2_URL = f"{API_BASE}/x/player/wbi/v2"
DEFAULT_HEADERS = {
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com/",
    # 显式禁用缓存，避免命中中间缓存导致拿到陈旧/错位字幕（参考浏览器扩展做法）
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}


class BilibiliAPI:
    """B 站 API 客户端。

    使用示例：
        async with BilibiliAPI(config) as api:
            info = await api.get_video_info("BV1xxx")
            tracks = await api.get_subtitle_tracks("BV1xxx", info.cid)
    """

    def __init__(self, config: HTTPConfig, cookie: str = ""):
        self.config = config
        self.cookie = cookie
        self._client: httpx.AsyncClient | None = None
        # 可重试状态码（来自配置，不再写死）
        self._retry_codes = set(config.retry_status_codes)
        # 重试次数上限：0 = 自动（可重试状态码数 + 1），保持旧版默认行为
        self._max_attempts = config.retry_max_attempts or (len(self._retry_codes) + 1)

    async def __aenter__(self) -> BilibiliAPI:
        headers = {
            "User-Agent": self.config.user_agent,
            **DEFAULT_HEADERS,
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(self.config.timeout_sec),
            follow_redirects=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise APIError("BilibiliAPI 必须在 async with 上下文中使用")
        return self._client

    async def _request_with_retry(self, url: str) -> dict[str, Any]:
        """GET 请求。可重试状态码、退避参数、重试次数均来自配置（http.*）。"""
        client = self._ensure_client()
        retry_codes = self._retry_codes

        def _is_retryable(exc: BaseException) -> bool:
            # 限流/服务异常状态码可重试；传输层异常（SSL EOF、连接重置、超时）同样可重试，
            # 否则偶发的 TLS 抖动会直接冒到调用方，表现为随机的 cookie 校验失败。
            if isinstance(exc, APIError) and exc.status_code in retry_codes:
                return True
            return isinstance(exc, httpx.TransportError)

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=wait_exponential(
                    multiplier=self.config.retry_base_delay_sec,
                    min=self.config.retry_base_delay_sec,
                    max=self.config.retry_max_delay_sec,
                ),
                retry=retry_if_exception(_is_retryable),
                reraise=True,
            ):
                with attempt:
                    response = await client.get(url)
                    if response.status_code in (412, 429):
                        raise RateLimitError(
                            f"B 站限流 {response.status_code}",
                            status_code=response.status_code,
                            response_body=response.text[:200],
                        )
                    if response.status_code in retry_codes:
                        raise APIError(
                            f"B 站服务异常 {response.status_code}",
                            status_code=response.status_code,
                            response_body=response.text[:200],
                        )
                    if response.status_code == 404:
                        raise VideoNotFoundError(f"资源不存在（404）: {url}")
                    if response.status_code != 200:
                        raise APIError(
                            f"HTTP {response.status_code}",
                            status_code=response.status_code,
                            response_body=response.text[:200],
                        )
                    try:
                        return response.json()
                    except Exception as e:
                        raise APIError(f"响应 JSON 解析失败: {e}") from e
        except RetryError as e:
            raise RateLimitError(
                f"B 站持续限流，已达重试上限: {e}",
                status_code=429,
            ) from e
        except httpx.TransportError as e:
            # 重试耗尽仍是传输层错误：包装成 APIError 并带上异常类型，
            # 避免调用方拿到空字符串消息（如 SSLEOFError 的 str() 为空）。
            raise APIError(f"网络连接失败（{type(e).__name__}）: {e!r}") from e
        raise APIError("请求异常结束（不应到达此处）")  # pragma: no cover

    # ============ 公开方法 ============

    async def validate_cookie(self) -> CookieInfo:
        """校验 Cookie 有效性。

        API: GET /x/web-interface/nav
        响应: {"code": 0, "data": {"isLogin": true, "uname": "...", "mid": 123}}
        """
        try:
            data = await self._request_with_retry(NAV_URL)
        except APIError as e:
            return CookieInfo(valid=False, reason=f"api_error: {e.message}")

        if data.get("code") != 0:
            return CookieInfo(valid=False, reason=f"code={data.get('code')}: {data.get('message')}")

        payload = data.get("data") or {}
        if not payload.get("isLogin"):
            return CookieInfo(valid=False, reason="not_login")

        return CookieInfo(
            valid=True,
            uname=str(payload.get("uname", "")),
            uid=int(payload.get("mid", 0)),
        )

    async def get_video_info(self, bvid: str, page: int = 1) -> VideoInfo:
        """获取视频元信息。

        API: GET /x/web-interface/view?bvid=xxx
        响应: {"code": 0, "data": {"bvid": "...", "title": "...", "owner": {...}, ...}}

        `page`（KB 合并版新增）：多 P 视频取第几 P。B 站详情接口的顶层
        `cid`/`duration` 永远是第 1 P，真正每 P 的 cid 在 `pages[]` 里。
        字幕是按 cid 取的，所以不分 P 就永远只能拿到 P1 的字幕。
        """
        url = f"{VIEW_URL}?bvid={bvid}"
        data = await self._request_with_retry(url)

        if data.get("code") != 0:
            code = data.get("code")
            msg = data.get("message", "")
            if code in (-101, -352):
                raise NeedLoginError(f"需要登录: {msg}", status_code=200)
            if code == -404:
                raise VideoNotFoundError(f"视频不存在: {bvid}")
            raise APIError(f"获取视频信息失败 code={code}: {msg}")

        payload = data.get("data") or {}
        if not payload.get("bvid"):
            raise VideoNotFoundError(f"视频不存在: {bvid}")

        owner = payload.get("owner") or {}
        tag_raw = payload.get("tag", "")
        tag = ",".join(tag_raw) if isinstance(tag_raw, list) else str(tag_raw or "")

        # 多 P：按 page 取该 P 的 cid / 时长 / 分集标题；越界视为不存在，
        # 不能悄悄回落到 P1（那会让上层以为 P3 抓到了，实际抓到的是 P1 的字幕）。
        cid = int(payload.get("cid", 0))
        duration = int(payload.get("duration", 0))
        part_title = ""
        pages = payload.get("pages") or []
        if page and page > 1:
            if page > len(pages):
                raise VideoNotFoundError(
                    f"分P不存在: {bvid} P{page}（该视频共 {len(pages)} P）"
                )
            chunk = pages[page - 1] or {}
            cid = int(chunk.get("cid") or cid)
            duration = int(chunk.get("duration") or duration)
            part_title = str(chunk.get("part") or "")

        return VideoInfo(
            bvid=payload["bvid"],
            aid=int(payload.get("aid", 0)),
            title=payload.get("title", ""),
            author=owner.get("name", ""),
            mid=int(owner.get("mid", 0)),
            duration=duration,
            pubdate=int(payload.get("pubdate", 0)),
            cid=cid,
            desc=payload.get("desc", ""),
            tag=tag,
            tname=payload.get("tname", ""),
            cover=payload.get("pic", ""),
            page=page or 1,
            part_title=part_title,
        )

    async def get_subtitle_tracks(
        self, bvid: str, cid: int, aid: int = 0
    ) -> list[SubtitleTrack]:
        """获取字幕轨道列表。

        优先调用 wbi/v2（aid+cid+bvid，参考浏览器扩展 / SubBatch），请求失败再回退
        player/v2。响应中 data.subtitle.subtitles 为轨道数组（id / lan / lan_doc /
        subtitle_url）。
        """
        safe_bvid = quote(bvid)
        wbi_url = (
            f"{PLAYER_WBI_V2_URL}?aid={aid}&cid={cid}&bvid={safe_bvid}"
            if aid
            else ""
        )
        v2_url = f"{PLAYER_V2_URL}?bvid={safe_bvid}&cid={cid}"
        if aid:
            v2_url += f"&aid={aid}"

        wbi_error: APIError | None = None
        if wbi_url:
            try:
                data = await self._request_with_retry(wbi_url)
                return self._parse_subtitle_tracks(data)
            except NeedLoginError:
                raise
            except APIError as e:
                wbi_error = e

        try:
            data = await self._request_with_retry(v2_url)
        except APIError as e:
            if wbi_error is not None:
                raise APIError(
                    f"wbi/v2 与 player/v2 均失败。wbi: {wbi_error.message}; v2: {e.message}"
                ) from e
            raise
        return self._parse_subtitle_tracks(data)

    def _parse_subtitle_tracks(self, data: dict[str, Any]) -> list[SubtitleTrack]:
        """从 player 接口响应解析字幕轨道。"""
        if data.get("code") != 0:
            code = data.get("code")
            msg = data.get("message", "")
            if code in (-101, -352):
                raise NeedLoginError(f"获取字幕需要登录: {msg}", status_code=200)
            raise APIError(f"获取字幕列表失败 code={code}: {msg}")

        payload = data.get("data") or {}
        subtitle_block = payload.get("subtitle") or {}
        raw_list = subtitle_block.get("subtitles") or []

        tracks: list[SubtitleTrack] = []
        for item in raw_list:
            url_str = item.get("subtitle_url") or item.get("url") or ""
            if not url_str:
                continue
            if url_str.startswith("//"):
                url_str = "https:" + url_str
            tracks.append(
                SubtitleTrack(
                    id=str(item.get("id", "") or ""),
                    lan=item.get("lan", ""),
                    lan_doc=item.get("lan_doc", ""),
                    url=url_str,
                )
            )
        return tracks

    async def download_subtitle(self, url: str) -> list[dict[str, Any]]:
        """下载字幕 JSON 内容。

        字幕 URL 返回: {"body": [{"from": 0.0, "to": 3.0, "content": "..."}, ...]}
        """
        try:
            data = await self._request_with_retry(url)
        except RateLimitError:
            raise
        except APIError as e:
            raise APIError(f"字幕下载失败: {e.message}") from e

        body = data.get("body")
        if not isinstance(body, list):
            raise APIError(f"字幕 body 字段格式错误: {type(body).__name__}")
        return body


# ============ 同步包装器（CLI 用） ============


def run_sync(coro: Any) -> Any:
    """在同步上下文中运行 async coroutine（CLI 友好）。"""
    import asyncio

    return asyncio.run(coro)
