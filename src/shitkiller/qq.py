from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

logger = logging.getLogger(__name__)

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_BASE = "https://api.bot.qq.com"
INTENT_GROUP_AND_C2C_EVENT = 1 << 25
MAX_IMAGE_BYTES = 10 * 1024 * 1024
RESET_SESSION_CLOSE_CODES = {4006, 4007, 4009}


@dataclass(frozen=True)
class Attachment:
    url: str
    content_type: str = ""
    filename: str = ""
    local_path: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "url": self.url,
            "content_type": self.content_type,
            "filename": self.filename,
            "local_path": self.local_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Attachment:
        return cls(
            url=str(data.get("url", "")),
            content_type=str(data.get("content_type", "")),
            filename=str(data.get("filename", "")),
            local_path=str(data.get("local_path", "")),
        )


@dataclass(frozen=True)
class GroupMessageEvent:
    msg_id: str
    group_openid: str
    author_openid: str
    author_name: str
    content: str
    mentioned: bool
    msg_idx: str = ""
    ref_msg_idx: str = ""
    quoted_text: str = ""
    quoted_attachments: list[Attachment] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class C2CMessageEvent:
    msg_id: str
    user_openid: str
    content: str
    attachments: list[Attachment] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)


class QQAPIError(RuntimeError):
    def __init__(self, status_code: int, code: int | None = None, message: str = "") -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        detail = f"QQ API HTTP {status_code}"
        if code is not None:
            detail += f" code {code}"
        if message:
            detail += f": {message}"
        super().__init__(detail)


def _normalize_url(url: str) -> str:
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    return url


def _parse_timestamp(raw: Any) -> float:
    if isinstance(raw, str) and raw:
        try:
            normalized = raw.replace("Z", "+00:00")
            return datetime.fromisoformat(normalized).timestamp()
        except ValueError:
            pass
    return time.time()


def _parse_attachments(raw_list: Any) -> list[Attachment]:
    if not isinstance(raw_list, list):
        return []
    items: list[Attachment] = []
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        url = _normalize_url(str(raw.get("url", "")))
        if not url:
            continue
        items.append(
            Attachment(
                url=url,
                content_type=str(raw.get("content_type", "")),
                filename=str(raw.get("filename", "")),
            )
        )
    return items


def _parse_ext(message_scene: Any) -> tuple[str, str]:
    msg_idx = ""
    ref_msg_idx = ""
    if not isinstance(message_scene, dict):
        return msg_idx, ref_msg_idx
    ext = message_scene.get("ext")
    if not isinstance(ext, list):
        return msg_idx, ref_msg_idx
    for entry in ext:
        if not isinstance(entry, str):
            continue
        if entry.startswith("msg_idx="):
            msg_idx = entry.removeprefix("msg_idx=")
        elif entry.startswith("ref_msg_idx="):
            ref_msg_idx = entry.removeprefix("ref_msg_idx=")
    return msg_idx, ref_msg_idx


_INLINE_MEDIA_RE = re.compile(
    r"\[附件\d+\]\s*类型:图片(?:\s+文件名:([^\s]+))?[^\n]*?URL:(https?://[^\s]+)"
)


def _extract_inline_media_attachments(text: str) -> list[Attachment]:
    if not text or "URL:" not in text:
        return []
    found: list[Attachment] = []
    seen: set[str] = set()
    for match in _INLINE_MEDIA_RE.finditer(text):
        filename = (match.group(1) or "").strip()
        url = _normalize_url(match.group(2))
        if not url or url in seen:
            continue
        seen.add(url)
        found.append(Attachment(url=url, content_type="image/jpeg", filename=filename))
    return found


def _merge_attachments(*groups: list[Attachment]) -> list[Attachment]:
    merged: list[Attachment] = []
    seen: set[str] = set()
    for group in groups:
        for att in group:
            if att.url and att.url not in seen:
                seen.add(att.url)
                merged.append(att)
    return merged


def _extract_quoted(msg_elements: Any) -> tuple[str, list[Attachment]]:
    if not isinstance(msg_elements, list):
        return "", []
    texts: list[str] = []
    attachments: list[Attachment] = []
    for elem in msg_elements:
        if not isinstance(elem, dict):
            continue
        content = elem.get("content")
        if isinstance(content, str) and content.strip():
            text = content.strip()
            texts.append(text)
            attachments = _merge_attachments(attachments, _extract_inline_media_attachments(text))
        elem_atts = _parse_attachments(elem.get("attachments"))
        if elem_atts:
            attachments = _merge_attachments(attachments, elem_atts)
    return "\n".join(texts), attachments


def parse_group_event(data: dict[str, Any], full_message: bool) -> GroupMessageEvent | None:
    msg_id = str(data.get("id", "")).strip()
    group_openid = str(data.get("group_openid", "")).strip()
    author = data.get("author")
    if not isinstance(author, dict):
        return None
    if author.get("bot") is True:
        return None
    author_openid = str(author.get("member_openid") or author.get("id") or "").strip()
    if not msg_id or not group_openid or not author_openid:
        return None

    author_name = str(author.get("member_nickname") or author.get("username") or "").strip()
    content = str(data.get("content", ""))
    mentioned = not full_message

    mentions = data.get("mentions")
    if isinstance(mentions, list):
        for target in mentions:
            if not isinstance(target, dict):
                continue
            if target.get("is_you") is True:
                mentioned = True
                member = str(target.get("member_openid") or target.get("id") or "")
                if member:
                    content = content.replace(f"<@{member}>", "", 1)
                break

    if mentioned:
        content = re.sub(r"^\s*<@!?[^>]+>\s*", "", content, count=1)

    msg_idx, ref_msg_idx = _parse_ext(data.get("message_scene"))
    quoted_text, quoted_attachments = _extract_quoted(data.get("msg_elements"))
    cleaned_content = content.strip()
    attachments = _merge_attachments(
        _parse_attachments(data.get("attachments")),
        _extract_inline_media_attachments(cleaned_content),
    )

    return GroupMessageEvent(
        msg_id=msg_id,
        group_openid=group_openid,
        author_openid=author_openid,
        author_name=author_name,
        content=cleaned_content,
        mentioned=mentioned,
        msg_idx=msg_idx,
        ref_msg_idx=ref_msg_idx,
        quoted_text=quoted_text,
        quoted_attachments=quoted_attachments,
        attachments=attachments,
        timestamp=_parse_timestamp(data.get("timestamp")),
    )


def parse_c2c_event(data: dict[str, Any]) -> C2CMessageEvent | None:
    msg_id = str(data.get("id", "")).strip()
    author = data.get("author")
    if not isinstance(author, dict):
        return None
    user_openid = str(author.get("user_openid") or author.get("id") or "").strip()
    if not msg_id or not user_openid:
        return None
    content = str(data.get("content", "")).strip()
    attachments = _parse_attachments(data.get("attachments"))
    return C2CMessageEvent(
        msg_id=msg_id,
        user_openid=user_openid,
        content=content,
        attachments=attachments,
        timestamp=_parse_timestamp(data.get("timestamp")),
    )


class QQClient:
    def __init__(self, app_id: str, app_secret: str) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self._http = httpx.AsyncClient(timeout=20.0, follow_redirects=False)
        self._dl_http = httpx.AsyncClient(timeout=20.0, follow_redirects=True)
        self._token_lock = asyncio.Lock()
        self._token: str = ""
        self._token_expires_at: float = 0.0

    async def close(self) -> None:
        await self._http.aclose()
        await self._dl_http.aclose()

    async def get_access_token(self) -> str:
        async with self._token_lock:
            if self._token and time.time() < self._token_expires_at:
                return self._token
            resp = await self._http.post(
                TOKEN_URL,
                json={"appId": self.app_id, "clientSecret": self.app_secret},
            )
            data = self._parse_json(resp)
            if resp.status_code < 200 or resp.status_code >= 300:
                raise QQAPIError(
                    resp.status_code,
                    data.get("code") if isinstance(data, dict) else None,
                    str(data.get("message", "")) if isinstance(data, dict) else "",
                )
            token = str(data.get("access_token", "")) if isinstance(data, dict) else ""
            raw_ttl = data.get("expires_in", 0) if isinstance(data, dict) else 0
            try:
                ttl = int(raw_ttl)
            except (TypeError, ValueError):
                ttl = 0
            if not token or ttl < 1:
                raise QQAPIError(resp.status_code, message="invalid access token response")
            self._token = token
            self._token_expires_at = time.time() + ttl - min(ttl // 2, 60)
            return self._token

    @staticmethod
    def _parse_json(resp: httpx.Response) -> Any:
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {}

    async def _api(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(2):
            token = await self.get_access_token()
            headers = {
                "Authorization": f"QQBot {token}",
                "X-Union-Appid": self.app_id,
            }
            resp = await self._http.request(method, API_BASE + path, headers=headers, json=body)
            data = self._parse_json(resp)
            code = data.get("code") if isinstance(data, dict) else None
            if resp.status_code == 401 and attempt == 0:
                async with self._token_lock:
                    if self._token == token:
                        self._token_expires_at = 0.0
                continue
            if resp.status_code < 200 or resp.status_code >= 300 or (code is not None and code != 0):
                msg = str(data.get("message", "")) if isinstance(data, dict) else ""
                raise QQAPIError(resp.status_code, code=code if isinstance(code, int) else None, message=msg)
            return data if isinstance(data, dict) else {}
        raise QQAPIError(401, message="QQ authentication failed")

    async def get_gateway_url(self) -> str:
        data = await self._api("GET", "/gateway")
        url = str(data.get("url", ""))
        if not url.startswith("wss://"):
            raise QQAPIError(502, message="QQ returned invalid gateway URL")
        return url

    async def reply_group(
        self,
        group_openid: str,
        msg_id: str,
        content: str,
        msg_seq: int = 1,
    ) -> dict[str, Any]:
        path = f"/v2/groups/{quote(group_openid, safe='')}/messages"
        payload = {
            "content": content,
            "msg_type": 0,
            "msg_id": msg_id,
            "msg_seq": msg_seq,
        }
        return await self._api("POST", path, payload)

    async def reply_c2c(
        self,
        user_openid: str,
        msg_id: str,
        content: str,
        msg_seq: int = 1,
    ) -> dict[str, Any]:
        path = f"/v2/users/{quote(user_openid, safe='')}/messages"
        payload = {
            "content": content,
            "msg_type": 0,
            "msg_id": msg_id,
            "msg_seq": msg_seq,
        }
        return await self._api("POST", path, payload)

    async def send_c2c_proactive(self, user_openid: str, content: str) -> dict[str, Any]:
        path = f"/v2/users/{quote(user_openid, safe='')}/messages"
        payload = {
            "content": content,
            "msg_type": 0,
        }
        return await self._api("POST", path, payload)

    async def download_image(self, url: str, hint_content_type: str = "") -> tuple[bytes, str] | None:
        normalized = _normalize_url(url)
        if not normalized.startswith(("https://", "http://")):
            return None
        try:
            async with self._dl_http.stream("GET", normalized) as resp:
                if resp.status_code != 200:
                    return None
                mime = (resp.headers.get("content-type", "") or hint_content_type).split(";", 1)[0].strip().lower()
                if not mime.startswith("image/"):
                    return None
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES:
                        logger.warning("Skipping oversized attachment (>10MB)")
                        return None
                    chunks.append(chunk)
                return b"".join(chunks), mime
        except httpx.HTTPError as exc:
            logger.warning("Failed to download attachment: %s", exc)
            return None


class QQGateway:
    def __init__(
        self,
        client: QQClient,
        on_group_message: Callable[[GroupMessageEvent], Awaitable[None]],
        on_c2c_message: Callable[[C2CMessageEvent], Awaitable[None]],
    ) -> None:
        self.client = client
        self.on_group_message = on_group_message
        self.on_c2c_message = on_c2c_message
        self.connected = False
        self._session_id = ""
        self._seq: int | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._tasks: set[asyncio.Task[None]] = set()

    def _is_duplicate(self, msg_id: str) -> bool:
        if msg_id in self._seen:
            return True
        self._seen[msg_id] = None
        if len(self._seen) > 4096:
            self._seen.popitem(last=False)
        return False

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.create_task(self._run_handler(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _run_handler(coro: Awaitable[None]) -> None:
        try:
            await coro
        except Exception:
            logger.exception("Unhandled error in message handler")

    async def run(self, stop_event: asyncio.Event) -> None:
        delay = 1.0
        while not stop_event.is_set():
            ready = False
            try:
                ready = await self._connect_once(stop_event)
            except asyncio.CancelledError:
                break
            except ConnectionClosed as exc:
                logger.warning("QQ gateway closed: code=%s reason=%s", exc.code, exc.reason)
                if exc.code in RESET_SESSION_CLOSE_CODES:
                    self._session_id = ""
                    self._seq = None
            except Exception as exc:
                logger.warning("QQ gateway error: %s", exc)
            finally:
                self.connected = False

            if stop_event.is_set():
                break
            if ready:
                delay = 1.0
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 30.0)

        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _connect_once(self, stop_event: asyncio.Event) -> bool:
        gateway_url = await self.client.get_gateway_url()
        ready = False
        async with websockets.connect(gateway_url, max_size=4 << 20, ping_interval=None) as ws:
            hello_raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
            hello = json.loads(hello_raw)
            if hello.get("op") != 10:
                raise RuntimeError("Invalid QQ gateway hello")
            interval_ms = int((hello.get("d") or {}).get("heartbeat_interval") or 0)
            if interval_ms <= 0:
                raise RuntimeError("Invalid QQ gateway heartbeat interval")
            interval_s = interval_ms / 1000.0

            token = await self.client.get_access_token()
            if self._session_id and self._seq is not None:
                await ws.send(
                    json.dumps(
                        {
                            "op": 6,
                            "d": {
                                "token": f"QQBot {token}",
                                "session_id": self._session_id,
                                "seq": self._seq,
                            },
                        }
                    )
                )
            else:
                await ws.send(
                    json.dumps(
                        {
                            "op": 2,
                            "d": {
                                "token": f"QQBot {token}",
                                "intents": INTENT_GROUP_AND_C2C_EVENT,
                                "shard": [0, 1],
                            },
                        }
                    )
                )

            awaiting_ack = False
            next_heartbeat = time.monotonic() + interval_s

            while not stop_event.is_set():
                timeout = max(0.05, min(1.0, next_heartbeat - time.monotonic()))
                try:
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
                except asyncio.TimeoutError:
                    if time.monotonic() >= next_heartbeat:
                        if awaiting_ack:
                            raise RuntimeError("QQ gateway heartbeat timed out")
                        await ws.send(json.dumps({"op": 1, "d": self._seq}))
                        awaiting_ack = True
                        next_heartbeat = time.monotonic() + interval_s
                    continue

                frame = json.loads(raw_msg)
                op = frame.get("op")
                seq = frame.get("s")
                if isinstance(seq, int):
                    self._seq = seq

                if op == 11:
                    awaiting_ack = False
                elif op == 1:
                    await ws.send(json.dumps({"op": 1, "d": self._seq}))
                elif op == 7:
                    logger.info("QQ gateway requested reconnect")
                    return ready
                elif op == 9:
                    if frame.get("d") is not True:
                        self._session_id = ""
                        self._seq = None
                    raise RuntimeError("QQ gateway rejected session")
                elif op == 0:
                    event_name = frame.get("t")
                    payload = frame.get("d") or {}
                    if event_name == "READY":
                        sid = str(payload.get("session_id", ""))
                        if not sid:
                            raise RuntimeError("Invalid QQ READY event")
                        self._session_id = sid
                        ready = True
                        self.connected = True
                        logger.info("QQ gateway connected (READY)")
                    elif event_name == "RESUMED":
                        ready = True
                        self.connected = True
                        logger.info("QQ gateway connected (RESUMED)")
                    elif ready and event_name in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
                        logger.debug("Raw %s payload: %s", event_name, json.dumps(payload, ensure_ascii=False))
                        event = parse_group_event(payload, full_message=(event_name == "GROUP_MESSAGE_CREATE"))
                        if event and not self._is_duplicate(event.msg_id):
                            self._spawn(self.on_group_message(event))
                    elif ready and event_name == "C2C_MESSAGE_CREATE":
                        event = parse_c2c_event(payload)
                        if event and not self._is_duplicate(event.msg_id):
                            self._spawn(self.on_c2c_message(event))
        return ready
