from pathlib import Path

import pytest

from shitkiller.bot import ShitkillerBot
from shitkiller.config import Config
from shitkiller.formatter import SourceItem
from shitkiller.main import acquire_instance_lock
from shitkiller.qq import Attachment, C2CMessageEvent, GroupMessageEvent, QQAPIError
from shitkiller.store import Store
from shitkiller.verifier import GeminiAuthOrQuotaError, VerifyResult


class FakeQQ:
    def __init__(self) -> None:
        self.group_replies: list[tuple[str, str, str]] = []
        self.group_reply_seqs: list[int] = []
        self.c2c_replies: list[tuple[str, str, str]] = []
        self.proactive_messages: list[tuple[str, str]] = []
        self.next_download: tuple[bytes, str] | None = (b"fakeimg", "image/png")
        self.fail_group_url_once = False

    async def reply_group(self, group_openid: str, msg_id: str, content: str, msg_seq: int = 1):
        if self.fail_group_url_once:
            self.fail_group_url_once = False
            raise QQAPIError(400, code=304003, message="URL not allowed")
        self.group_replies.append((group_openid, msg_id, content))
        self.group_reply_seqs.append(msg_seq)
        return {}

    async def reply_c2c(self, user_openid: str, msg_id: str, content: str, msg_seq: int = 1):
        self.c2c_replies.append((user_openid, msg_id, content))
        return {}

    async def send_c2c_proactive(self, user_openid: str, content: str):
        self.proactive_messages.append((user_openid, content))
        return {}

    async def download_image(self, url: str, hint_content_type: str = ""):
        return self.next_download


class FakeVerifier:
    def __init__(self, key: str | None = "AIzaTESTKEY12345") -> None:
        self._key = key
        self.model = "gemini-3.5-flash-lite"
        self.thinking_level: str | None = "HIGH"
        self.calls: list[dict] = []
        self.next_error: Exception | None = None

    @property
    def configured(self) -> bool:
        return bool(self._key)

    @property
    def masked_key(self) -> str:
        if not self._key:
            return "未配置"
        return f"{self._key[:4]}...{self._key[-4:]}"

    async def verify(self, claim_text, user_question="", context_lines=None, images=None):
        self.calls.append(
            {
                "claim_text": claim_text,
                "user_question": user_question,
                "context_lines": context_lines or [],
                "images": images or [],
            }
        )
        if self.next_error:
            raise self.next_error
        return VerifyResult(
            text="结论：❌ 不实/谣言\n简述：官方已辟谣。",
            sources=[
                SourceItem(
                    title="官方通报",
                    domain="example.gov.cn",
                    url="https://example.gov.cn/notice/2026-12",
                )
            ],
        )


def _make_bot(tmp_path: Path, key: str | None = "AIzaTESTKEY12345", admin: str | None = "admin1"):
    cfg = Config(
        qq_app_id="123",
        qq_app_secret="sec",
        gemini_api_key=key,
        admin_openid=admin,
        data_dir=tmp_path,
        alert_cooldown_seconds=1800,
    )
    store = Store(tmp_path / "shitkiller.db")
    qq = FakeQQ()
    verifier = FakeVerifier(key=key)
    bot = ShitkillerBot(cfg, store, qq, verifier)
    return bot, store, qq, verifier


async def test_quoted_verify_uses_cache_and_context(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path)
    try:
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m0",
                group_openid="g1",
                author_openid="u0",
                author_name="甲",
                content="最近传言很多",
                mentioned=False,
                msg_idx="IDX_0",
                timestamp=100.0,
            )
        )
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m1",
                group_openid="g1",
                author_openid="u1",
                author_name="乙",
                content="明天全城免费发金条",
                mentioned=False,
                msg_idx="IDX_1",
                attachments=[Attachment(url="https://cdn.example.com/rumor.png", content_type="image/png")],
                timestamp=101.0,
            )
        )

        # First @bot mention triggers verify
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m2",
                group_openid="g1",
                author_openid="u2",
                author_name="丙",
                content="真的吗",
                mentioned=True,
                ref_msg_idx="IDX_1",
                timestamp=102.0,
            )
        )
        # Second @bot mention hits verdict cache
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m3",
                group_openid="g1",
                author_openid="u3",
                author_name="丁",
                content="是真的吗？",
                mentioned=True,
                ref_msg_idx="IDX_1",
                timestamp=103.0,
            )
        )

        assert len(verifier.calls) == 1
        assert verifier.calls[0]["claim_text"] == "明天全城免费发金条"
        assert verifier.calls[0]["context_lines"] == ["甲: 最近传言很多"]
        assert len(verifier.calls[0]["images"]) == 1
        assert len(qq.group_replies) == 2
        reply_text = qq.group_replies[0][2]
        assert "1. 官方通报\n   https://example.gov.cn/notice/2026-12" in reply_text
        assert qq.group_replies[1][2] == reply_text
    finally:
        store.close()


async def test_group_reply_retries_with_defanged_full_url_on_304003(tmp_path: Path):
    bot, store, qq, _ = _make_bot(tmp_path)
    qq.fail_group_url_once = True
    try:
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m_url",
                group_openid="g1",
                author_openid="u1",
                author_name="甲",
                content="请核查这条消息",
                mentioned=True,
            )
        )
        assert len(qq.group_replies) == 1
        assert qq.group_reply_seqs == [2]
        reply_text = qq.group_replies[0][2]
        assert "https://" not in reply_text
        assert "1. 官方通报\n   example·gov·cn/notice/2026-12" in reply_text
    finally:
        store.close()


async def test_quoted_text_fallback_when_cache_miss(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path)
    try:
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m10",
                group_openid="g1",
                author_openid="u1",
                author_name="甲",
                content="真的吗",
                mentioned=True,
                ref_msg_idx="MISSING_IDX",
                quoted_text="兜底被引用的内容",
            )
        )
        assert len(verifier.calls) == 1
        assert verifier.calls[0]["claim_text"] == "兜底被引用的内容"
        assert len(qq.group_replies) == 1
    finally:
        store.close()


async def test_auth_error_alerts_admin_with_cooldown(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path)
    verifier.next_error = GeminiAuthOrQuotaError("401 API key not valid")
    try:
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m1",
                group_openid="g1",
                author_openid="u1",
                author_name="甲",
                content="请核查这条消息",
                mentioned=True,
            )
        )
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m2",
                group_openid="g1",
                author_openid="u1",
                author_name="甲",
                content="再核查一次",
                mentioned=True,
            )
        )
        assert len(qq.group_replies) == 2
        assert "已通知管理员" in qq.group_replies[0][2]
        # Cooldown suppresses second alert
        assert len(qq.proactive_messages) == 1
        assert qq.proactive_messages[0][0] == "admin1"
    finally:
        store.close()


async def test_missing_key_notifies_admin(tmp_path: Path):
    bot, store, qq, _ = _make_bot(tmp_path, key=None)
    try:
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m1",
                group_openid="g1",
                author_openid="u1",
                author_name="甲",
                content="这是真的吗 某新闻",
                mentioned=True,
            )
        )
        assert "尚未配置 API Key" in qq.group_replies[0][2]
        assert len(qq.proactive_messages) == 1
    finally:
        store.close()


async def test_id_command_available_to_everyone(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path, key=None, admin="admin1")
    try:
        # C2C id / /id for non-admin and admin
        await bot.handle_c2c_message(C2CMessageEvent(msg_id="c1", user_openid="guest_u", content="id"))
        assert "guest_u" in qq.c2c_replies[-1][2]
        await bot.handle_c2c_message(C2CMessageEvent(msg_id="c2", user_openid="admin1", content="/id"))
        assert "admin1" in qq.c2c_replies[-1][2]

        # Group @bot id / /id without invoking verifier
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="g_m1",
                group_openid="group_xyz",
                author_openid="guest_u",
                author_name="路人",
                content="id",
                mentioned=True,
            )
        )
        assert "group_xyz" in qq.group_replies[-1][2]
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="g_m2",
                group_openid="group_xyz",
                author_openid="guest_u",
                author_name="路人",
                content="/ID",
                mentioned=True,
            )
        )
        assert "group_xyz" in qq.group_replies[-1][2]
        assert len(verifier.calls) == 0
    finally:
        store.close()


async def test_unified_commands_and_direct_fact_check(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path, key="AIzaTESTKEY12345", admin="owner")
    try:
        # help available to everyone in C2C and group
        await bot.handle_c2c_message(C2CMessageEvent(msg_id="c_h1", user_openid="guest", content="help"))
        assert "status" in qq.c2c_replies[-1][2]
        assert "仅管理员私聊可用" in qq.c2c_replies[-1][2]
        assert "/setkey" not in qq.c2c_replies[-1][2]
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="g_h1",
                group_openid="g1",
                author_openid="guest",
                author_name="路人",
                content="/help",
                mentioned=True,
            )
        )
        assert "仅管理员私聊可用" in qq.group_replies[-1][2]

        # status rejected for non-admin in C2C and in group
        await bot.handle_c2c_message(C2CMessageEvent(msg_id="c0", user_openid="stranger", content="/status"))
        assert "仅限管理员私聊使用" in qq.c2c_replies[-1][2]
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="g_s1",
                group_openid="g1",
                author_openid="owner",
                author_name="管理员",
                content="status",
                mentioned=True,
            )
        )
        assert "仅限管理员私聊使用" in qq.group_replies[-1][2]

        # status works for admin in C2C
        await bot.handle_c2c_message(C2CMessageEvent(msg_id="c6", user_openid="owner", content="status"))
        assert "Gemini Key：AIza...2345" in qq.c2c_replies[-1][2]
        assert "gemini-3.5-flash-lite" in qq.c2c_replies[-1][2]
        assert "思考深度：HIGH" in qq.c2c_replies[-1][2]

        # Direct non-command message in C2C triggers fact check without /check
        await bot.handle_c2c_message(C2CMessageEvent(msg_id="c7", user_openid="guest", content="地球是平的"))
        assert len(verifier.calls) == 1
        assert verifier.calls[0]["claim_text"] == "地球是平的"
        assert "不实" in qq.c2c_replies[-1][2]

        # Image-only C2C message also triggers fact check
        await bot.handle_c2c_message(
            C2CMessageEvent(
                msg_id="c8",
                user_openid="owner",
                content="",
                attachments=[Attachment(url="https://cdn.example.com/dm.png", content_type="image/png")],
            )
        )
        assert len(verifier.calls) == 2
        assert len(verifier.calls[1]["images"]) == 1

        # Empty @bot quoting a message in group triggers fact check directly
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="g_empty_q",
                group_openid="g1",
                author_openid="guest",
                author_name="路人",
                content="",
                mentioned=True,
                ref_msg_idx="TMP_EMPTY",
                quoted_text="被引用的一条传闻",
            )
        )
        assert len(verifier.calls) == 3
        assert verifier.calls[2]["claim_text"] == "被引用的一条传闻"
    finally:
        store.close()


async def test_eager_image_cache_survives_expired_url(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path)
    try:
        qq.next_download = (b"cached-image-data", "image/png")
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m_img",
                group_openid="g1",
                author_openid="u1",
                author_name="乙",
                content="看这张图是真的吗",
                mentioned=False,
                msg_idx="IDX_IMG",
                attachments=[Attachment(url="https://cdn.example.com/expiring.png", content_type="image/png")],
                timestamp=200.0,
            )
        )

        cached_msg = store.get_message_by_ref("g1", "IDX_IMG")
        assert cached_msg is not None
        local_path = cached_msg.attachments[0]["local_path"]
        assert local_path.startswith("media/")
        assert (tmp_path / local_path).is_file()

        # Simulate QQ rkey URL expiration when later quoted
        qq.next_download = None
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m_quote",
                group_openid="g1",
                author_openid="u2",
                author_name="丙",
                content="真的吗",
                mentioned=True,
                ref_msg_idx="IDX_IMG",
                timestamp=201.0,
            )
        )
        assert len(verifier.calls) == 1
        assert len(verifier.calls[0]["images"]) == 1
        assert verifier.calls[0]["images"][0].data == b"cached-image-data"
        assert verifier.calls[0]["images"][0].mime_type == "image/png"
    finally:
        store.close()


async def test_merged_forward_tmp_ref_strips_media_url_and_dedups(tmp_path: Path):
    bot, store, qq, verifier = _make_bot(tmp_path)
    try:
        qq.next_download = (b"fwd-img", "image/jpeg")
        fwd_text = (
            "[群聊的聊天记录]\n"
            "[附件1] 类型:图片 文件名:A.jpg "
            "URL:https://multimedia.nt.qq.com.cn/download?rkey=SECRET1\n"
            "传闻内容：某游戏源码泄露"
        )
        quoted_att = [
            Attachment(
                url="https://multimedia.nt.qq.com.cn/download?rkey=SECRET1",
                content_type="image/jpeg",
                filename="A.jpg",
            )
        ]

        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m_q1",
                group_openid="g1",
                author_openid="u1",
                author_name="甲",
                content="check",
                mentioned=True,
                ref_msg_idx="TMP_111",
                quoted_text=fwd_text,
                quoted_attachments=quoted_att,
            )
        )
        # Second user quotes the same merged forward with a different TMP_ ref
        await bot.handle_group_message(
            GroupMessageEvent(
                msg_id="m_q2",
                group_openid="g1",
                author_openid="u2",
                author_name="乙",
                content="check",
                mentioned=True,
                ref_msg_idx="TMP_222",
                quoted_text=fwd_text,
                quoted_attachments=quoted_att,
            )
        )

        assert len(verifier.calls) == 1
        assert "multimedia.nt.qq.com.cn" not in verifier.calls[0]["claim_text"]
        assert "URL:[图片已附带]" in verifier.calls[0]["claim_text"]
        assert len(verifier.calls[0]["images"]) == 1
        assert len(qq.group_replies) == 2
        assert qq.group_replies[0][2] == qq.group_replies[1][2]
    finally:
        store.close()


def test_single_instance_lock_blocks_second_holder(tmp_path: Path):
    fp1 = acquire_instance_lock(tmp_path, "12345")
    try:
        with pytest.raises(RuntimeError, match="already running"):
            acquire_instance_lock(tmp_path, "12345")
    finally:
        fp1.close()
    # Released after closing
    fp2 = acquire_instance_lock(tmp_path, "12345")
    fp2.close()
