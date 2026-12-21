from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Protocol

from shitkiller.config import Config
from shitkiller.formatter import format_verdict, sanitize_for_qq
from shitkiller.qq import Attachment, C2CMessageEvent, GroupMessageEvent, QQAPIError, QQClient
from shitkiller.store import CachedGroupMessage, Store, save_media
from shitkiller.verifier import (
    GeminiAuthOrQuotaError,
    GeminiNotConfiguredError,
    GeminiTransientError,
    ImageInput,
    VerifyResult,
)

logger = logging.getLogger(__name__)

_GENERIC_TRIGGERS = {
    "",
    "真的吗",
    "是真的吗",
    "真的假的",
    "真假",
    "假不假",
    "属实吗",
    "查证",
    "核查",
    "辟谣",
    "check",
    "fact check",
    "factcheck",
    "is this true",
    "is this true?",
    "is that true",
    "is that true?",
}

_HELP_TEXT = """直接发送内容或引用消息 @我 即可触发事实核查（支持文字、图片与合并转发）。

可用命令：
- id：查看当前用户 ID（私聊）或群聊 ID（群聊 @我）
- status：查看运行状态与缓存统计（仅管理员私聊可用）
- help：显示本帮助"""


class VerifierProtocol(Protocol):
    model: str
    thinking_level: str | None

    @property
    def configured(self) -> bool: ...

    @property
    def masked_key(self) -> str: ...

    async def verify(
        self,
        claim_text: str,
        user_question: str = "",
        context_lines: list[str] | None = None,
        images: list[ImageInput] | None = None,
    ) -> VerifyResult: ...


_QQ_MEDIA_URL_RE = re.compile(r"URL:https?://multimedia\.nt\.qq\.com\.cn/[^\s]+")


def _strip_qq_media_urls(text: str) -> str:
    if not text:
        return ""
    return _QQ_MEDIA_URL_RE.sub("URL:[图片已附带]", text)


def _is_qq_url_error(exc: QQAPIError) -> bool:
    if exc.code in (304003, 40034005):
        return True
    msg = (exc.message or "").lower()
    return any(kw in msg for kw in ("url", "链接", "不允许"))


def _is_generic_trigger(text: str) -> bool:
    normalized = text.strip().lower().rstrip("？?。!！")
    return normalized in _GENERIC_TRIGGERS or text.strip().lower() in _GENERIC_TRIGGERS


class ShitkillerBot:
    def __init__(
        self,
        config: Config,
        store: Store,
        qq: QQClient,
        verifier: VerifierProtocol,
    ) -> None:
        self.config = config
        self.store = store
        self.qq = qq
        self.verifier = verifier
        self.started_at = time.time()
        self.gateway_connected_fn = lambda: False

        self.admin_openid: str | None = config.admin_openid
        self.last_error: str = ""
        self._last_alert_at: float = 0.0
        self._inflight_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, key: str) -> asyncio.Lock:
        lock = self._inflight_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._inflight_locks[key] = lock
        return lock

    async def _cache_group_attachments(
        self,
        group_openid: str,
        msg_id: str,
        attachments: list[Attachment],
        limit: int = 5,
    ) -> list[Attachment]:
        updated: list[Attachment] = []
        changed = False
        for idx, att in enumerate(attachments):
            if idx >= limit or att.local_path:
                updated.append(att)
                continue
            downloaded = await self.qq.download_image(att.url, hint_content_type=att.content_type)
            if downloaded is None:
                updated.append(att)
                continue
            data, mime = downloaded
            try:
                rel_path = save_media(self.config.data_dir, data, mime)
            except OSError as exc:
                logger.warning("Failed to cache attachment locally: %s", exc)
                updated.append(att)
                continue
            updated.append(
                Attachment(
                    url=att.url,
                    content_type=mime,
                    filename=att.filename,
                    local_path=rel_path,
                )
            )
            changed = True
        if changed:
            self.store.update_group_message_attachments(
                group_openid,
                msg_id,
                [att.to_dict() for att in updated],
            )
        return updated

    async def _load_images(self, attachments: list[Attachment], limit: int = 3) -> list[ImageInput]:
        images: list[ImageInput] = []
        data_root = self.config.data_dir.resolve()
        for att in attachments[:limit]:
            if att.local_path:
                try:
                    candidate = (self.config.data_dir / att.local_path).resolve()
                    if candidate.is_relative_to(data_root) and candidate.is_file():
                        images.append(
                            ImageInput(
                                data=candidate.read_bytes(),
                                mime_type=att.content_type or "image/jpeg",
                            )
                        )
                        continue
                except OSError as exc:
                    logger.warning("Failed to read cached attachment %s: %s", att.local_path, exc)
            downloaded = await self.qq.download_image(att.url, hint_content_type=att.content_type)
            if downloaded is not None:
                data, mime = downloaded
                images.append(ImageInput(data=data, mime_type=mime))
        return images

    async def _safe_reply_group(self, event: GroupMessageEvent, text: str) -> None:
        try:
            await self.qq.reply_group(event.group_openid, event.msg_id, text)
        except QQAPIError as exc:
            if _is_qq_url_error(exc):
                safe_text = sanitize_for_qq(text)
                if safe_text != text:
                    logger.info(
                        "QQ rejected raw URL (code=%s); retrying with defanged full URLs",
                        exc.code,
                    )
                    try:
                        await self.qq.reply_group(
                            event.group_openid,
                            event.msg_id,
                            safe_text,
                            msg_seq=2,
                        )
                        return
                    except QQAPIError as retry_exc:
                        logger.warning("Failed to reply in group after defanging URLs: %s", retry_exc)
                        return
            logger.warning("Failed to reply in group: %s", exc)

    async def _safe_reply_c2c(self, event: C2CMessageEvent, text: str) -> None:
        try:
            await self.qq.reply_c2c(event.user_openid, event.msg_id, text)
        except QQAPIError as exc:
            if _is_qq_url_error(exc):
                safe_text = sanitize_for_qq(text)
                if safe_text != text:
                    logger.info(
                        "QQ rejected raw URL in C2C (code=%s); retrying with defanged full URLs",
                        exc.code,
                    )
                    try:
                        await self.qq.reply_c2c(
                            event.user_openid,
                            event.msg_id,
                            safe_text,
                            msg_seq=2,
                        )
                        return
                    except QQAPIError as retry_exc:
                        logger.warning("Failed to reply in C2C after defanging URLs: %s", retry_exc)
                        return
            logger.warning("Failed to reply in C2C: %s", exc)

    async def notify_admin(self, message: str, force: bool = False) -> None:
        if not self.admin_openid:
            logger.warning("Admin alert skipped (admin_openid not configured): %s", message)
            return
        now = time.time()
        if not force and (now - self._last_alert_at) < self.config.alert_cooldown_seconds:
            logger.info("Admin alert suppressed by cooldown")
            return
        self._last_alert_at = now
        try:
            await self.qq.send_c2c_proactive(self.admin_openid, f"[shitkiller 告警]\n{message}")
        except QQAPIError as exc:
            logger.warning("Failed to send proactive admin alert: %s", exc)

    async def handle_group_message(self, event: GroupMessageEvent) -> None:
        # Always cache group messages so future quoted @bot mentions can resolve context.
        current_attachments = list(event.attachments)
        if event.content or current_attachments:
            self.store.save_group_message(
                CachedGroupMessage(
                    group_openid=event.group_openid,
                    msg_id=event.msg_id,
                    msg_idx=event.msg_idx,
                    author_openid=event.author_openid,
                    author_name=event.author_name,
                    content=event.content,
                    attachments=[att.to_dict() for att in current_attachments],
                    created_at=event.timestamp,
                )
            )
            if current_attachments:
                current_attachments = await self._cache_group_attachments(
                    event.group_openid,
                    event.msg_id,
                    current_attachments,
                )

        if not event.mentioned:
            return

        if not event.ref_msg_idx:
            cmd = event.content.strip().lower()
            if cmd in ("id", "/id"):
                await self._safe_reply_group(event, f"当前群聊 ID：\n{event.group_openid}")
                return
            if cmd in ("help", "/help"):
                await self._safe_reply_group(event, _HELP_TEXT)
                return
            if cmd in ("status", "/status"):
                await self._safe_reply_group(event, "status 仅限管理员私聊使用。")
                return

        claim_text = ""
        user_question = ""
        target_attachments: list[Attachment] = []
        context_lines: list[str] = []
        cache_key: str | None = None

        if event.ref_msg_idx:
            ref_msg = self.store.get_message_by_ref(event.group_openid, event.ref_msg_idx)
            if ref_msg:
                claim_text = ref_msg.content or event.quoted_text
                cached_atts = [Attachment.from_dict(a) for a in ref_msg.attachments]
                target_attachments = list(cached_atts)
                if event.quoted_attachments:
                    if not target_attachments:
                        target_attachments = list(event.quoted_attachments)
                    else:
                        has_local = {a.local_path for a in target_attachments if a.local_path}
                        known_urls = {a.url for a in target_attachments}
                        if not has_local:
                            for qa in event.quoted_attachments:
                                if qa.url not in known_urls:
                                    target_attachments.append(qa)
                                    known_urls.add(qa.url)
                if not _is_generic_trigger(event.content):
                    user_question = event.content
                else:
                    cache_key = f"{event.group_openid}:{event.ref_msg_idx}"
                recent = self.store.get_recent_context(
                    event.group_openid,
                    before_ts=ref_msg.created_at,
                    exclude_msg_id=ref_msg.msg_id,
                    limit=4,
                )
                context_lines = [
                    f"{m.author_name or '群友'}: {m.content}" for m in recent if m.content
                ]
            elif event.quoted_text or event.quoted_attachments:
                claim_text = event.quoted_text
                target_attachments = list(event.quoted_attachments)
                if not _is_generic_trigger(event.content):
                    user_question = event.content
                elif event.ref_msg_idx.startswith("TMP_") and claim_text:
                    digest = hashlib.sha256(claim_text.encode("utf-8")).hexdigest()[:16]
                    cache_key = f"{event.group_openid}:quote:{digest}"
                else:
                    cache_key = f"{event.group_openid}:{event.ref_msg_idx}"
            else:
                await self._safe_reply_group(
                    event,
                    "未能获取被引用的消息内容（可能早于机器人启动或未开启「获取群内全部消息」）。请直接 @我 并粘贴要核查的内容或截图。",
                )
                return
        elif event.quoted_text or event.quoted_attachments:
            claim_text = event.quoted_text
            target_attachments = list(event.quoted_attachments)
            if not _is_generic_trigger(event.content):
                user_question = event.content
        elif not _is_generic_trigger(event.content) or current_attachments:
            claim_text = event.content
            target_attachments = list(current_attachments)
        else:
            latest = self.store.get_latest_message(event.group_openid, exclude_msg_id=event.msg_id)
            if latest and (latest.content or latest.attachments):
                claim_text = latest.content
                target_attachments = [Attachment.from_dict(a) for a in latest.attachments]
                cache_key = f"{event.group_openid}:{latest.msg_id}"
            else:
                await self._safe_reply_group(
                    event,
                    "请引用一条需要核查的消息并 @我，或直接 @我 发送要查证的文字/截图。",
                )
                return

        if not self.verifier.configured:
            await self._safe_reply_group(event, "查证服务尚未配置 API Key，已通知管理员处理。")
            await self.notify_admin(
                "收到群内查证请求，但尚未配置 Gemini API Key，请在 config.yaml 中设置 gemini.api_key 并重启。"
            )
            return

        # Merge any image attached directly to the @bot message.
        all_attachments = list(target_attachments)
        if current_attachments and all_attachments != current_attachments:
            existing_urls = {a.url for a in all_attachments}
            for att in current_attachments:
                if att.url not in existing_urls:
                    all_attachments.append(att)

        if cache_key:
            cached = self.store.get_cached_verdict(cache_key, self.config.verify_cache_ttl_seconds)
            if cached:
                await self._safe_reply_group(event, cached)
                return

            lock = self._get_lock(cache_key)
            async with lock:
                cached = self.store.get_cached_verdict(cache_key, self.config.verify_cache_ttl_seconds)
                if cached:
                    await self._safe_reply_group(event, cached)
                    return
                reply = await self._execute_verify(claim_text, user_question, context_lines, all_attachments)
                if reply is not None:
                    self.store.save_cached_verdict(cache_key, reply)
                    await self._safe_reply_group(event, reply)
                return

        reply = await self._execute_verify(claim_text, user_question, context_lines, all_attachments)
        if reply is not None:
            await self._safe_reply_group(event, reply)

    async def _execute_verify(
        self,
        claim_text: str,
        user_question: str,
        context_lines: list[str],
        attachments: list[Attachment],
    ) -> str | None:
        images = await self._load_images(attachments) if attachments else []
        if not claim_text and not images:
            return "被引用的消息没有可供核查的文字或图片内容。"
        try:
            result = await self.verifier.verify(
                claim_text=_strip_qq_media_urls(claim_text),
                user_question=user_question,
                context_lines=context_lines,
                images=images,
            )
            return format_verdict(result.text, result.sources)
        except GeminiNotConfiguredError:
            await self.notify_admin("Gemini API Key 未配置，请在 config.yaml 中设置 gemini.api_key 并重启。")
            return "查证服务尚未配置 API Key，已通知管理员处理。"
        except GeminiAuthOrQuotaError as exc:
            self.last_error = str(exc)
            logger.error("Gemini auth/quota error: %s", exc)
            await self.notify_admin(
                f"Gemini API Key 异常或配额不足：\n{exc}\n请更新 config.yaml 中的 gemini.api_key 并重启。"
            )
            return "查证服务当前配额不足或凭证失效，已通知管理员处理。"
        except GeminiTransientError as exc:
            self.last_error = str(exc)
            logger.warning("Gemini transient error: %s", exc)
            return "查证服务暂时不可用，请稍后再试。"

    async def handle_c2c_message(self, event: C2CMessageEvent) -> None:
        text = event.content.strip()
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower() if len(parts) == 1 and not event.attachments else ""

        if cmd in ("id", "/id"):
            await self._safe_reply_c2c(event, f"你的用户 ID：\n{event.user_openid}")
            return

        if cmd in ("help", "/help"):
            await self._safe_reply_c2c(event, _HELP_TEXT)
            return

        if cmd in ("status", "/status"):
            if not self.admin_openid or event.user_openid != self.admin_openid:
                await self._safe_reply_c2c(event, "status 仅限管理员私聊使用。发送 id 可查看你的用户 ID。")
                return
            uptime_s = int(time.time() - self.started_at)
            hours, rem = divmod(uptime_s, 3600)
            minutes, seconds = divmod(rem, 60)
            stats = self.store.stats()
            status_lines = [
                f"运行时长：{hours}h {minutes}m {seconds}s",
                f"QQ 网关：{'已连接' if self.gateway_connected_fn() else '未连接'}",
                f"Gemini Key：{self.verifier.masked_key}",
                f"Gemini 模型：{self.verifier.model}",
                f"思考深度：{self.verifier.thinking_level or '默认'}",
                f"缓存群消息：{stats['group_messages']} 条",
                f"缓存查证结果：{stats['verdict_cache']} 条",
            ]
            if self.last_error:
                status_lines.append(f"最近错误：{self.last_error}")
            await self._safe_reply_c2c(event, "\n".join(status_lines))
            return

        if not text and not event.attachments:
            await self._safe_reply_c2c(event, "请发送需要核查的文字或图片，或发送 help 查看帮助。")
            return

        if not self.verifier.configured:
            await self._safe_reply_c2c(event, "查证服务尚未配置 API Key，已通知管理员处理。")
            await self.notify_admin(
                "收到私聊查证请求，但尚未配置 Gemini API Key，请在 config.yaml 中设置 gemini.api_key 并重启。"
            )
            return

        reply = await self._execute_verify(text, "", [], event.attachments)
        if reply is not None:
            await self._safe_reply_c2c(event, reply)
