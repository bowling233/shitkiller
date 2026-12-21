from shitkiller.qq import parse_c2c_event, parse_group_event


def test_parse_group_full_message_not_mentioned():
    raw = {
        "id": "m1",
        "group_openid": "g1",
        "content": "听说今天要停水",
        "author": {"member_openid": "u1", "member_nickname": "张三", "bot": False},
        "message_scene": {"ext": ["msg_idx=IDX_1"]},
        "attachments": [{"url": "//cdn.example.com/a.jpg", "content_type": "image/jpeg"}],
    }
    ev = parse_group_event(raw, full_message=True)
    assert ev is not None
    assert ev.mentioned is False
    assert ev.msg_idx == "IDX_1"
    assert ev.author_name == "张三"
    assert ev.attachments[0].url == "https://cdn.example.com/a.jpg"


def test_parse_group_full_message_with_mention_and_quote():
    raw = {
        "id": "m2",
        "group_openid": "g1",
        "content": "<@BOT_OPENID> 真的吗",
        "author": {"member_openid": "u2", "bot": False},
        "mentions": [{"member_openid": "BOT_OPENID", "is_you": True}],
        "message_scene": {"ext": ["msg_idx=IDX_2", "ref_msg_idx=IDX_1"]},
        "msg_elements": [{"message_type": 103, "content": "引用兜底文本"}],
    }
    ev = parse_group_event(raw, full_message=True)
    assert ev is not None
    assert ev.mentioned is True
    assert ev.content == "真的吗"
    assert ev.ref_msg_idx == "IDX_1"
    assert ev.quoted_text == "引用兜底文本"


def test_parse_group_at_message_ignores_bot_author():
    bot_raw = {
        "id": "m3",
        "group_openid": "g1",
        "content": "hi",
        "author": {"member_openid": "b1", "bot": True},
    }
    assert parse_group_event(bot_raw, full_message=False) is None

    at_raw = {
        "id": "m4",
        "group_openid": "g1",
        "content": "<@!12345> 帮我查一下",
        "author": {"member_openid": "u3", "bot": False},
    }
    ev = parse_group_event(at_raw, full_message=False)
    assert ev is not None
    assert ev.mentioned is True
    assert ev.content == "帮我查一下"


def test_parse_c2c_event():
    raw = {
        "id": "c1",
        "content": " /status ",
        "author": {"user_openid": "admin_u"},
        "attachments": [{"url": "https://cdn.example.com/pic.png", "content_type": "image/png"}],
    }
    ev = parse_c2c_event(raw)
    assert ev is not None
    assert ev.user_openid == "admin_u"
    assert ev.content == "/status"
    assert len(ev.attachments) == 1


def test_parse_merged_forward_quote_without_inner_message_type():
    raw = {
        "id": "m_fwd_q",
        "group_openid": "g1",
        "content": " <@BOT_OPENID> check",
        "author": {"member_openid": "u1", "bot": False},
        "mentions": [{"member_openid": "BOT_OPENID", "is_you": True}],
        "message_type": 103,
        "message_scene": {"ext": ["msg_idx=REFIDX_NEW", "ref_msg_idx=TMP_abc-123"]},
        "msg_elements": [
            {
                "content": (
                    "=== 消息 1 ===\n"
                    "[附件1] 类型:图片 文件名:TEST123.jpg 尺寸:100x200 大小:10KB "
                    "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&rkey=FRESH\n"
                    "--- 第2条 ---\n[消息内容] 某爆料正文"
                )
            }
        ],
    }
    ev = parse_group_event(raw, full_message=True)
    assert ev is not None
    assert ev.mentioned is True
    assert ev.content == "check"
    assert ev.ref_msg_idx == "TMP_abc-123"
    assert "某爆料正文" in ev.quoted_text
    assert len(ev.quoted_attachments) == 1
    assert ev.quoted_attachments[0].filename == "TEST123.jpg"
    assert ev.quoted_attachments[0].url.startswith("https://multimedia.nt.qq.com.cn/download?")


def test_parse_quoted_image_element():
    raw = {
        "id": "m_img_q",
        "group_openid": "g1",
        "content": " <@BOT_OPENID> check",
        "author": {"member_openid": "u1", "bot": False},
        "mentions": [{"member_openid": "BOT_OPENID", "is_you": True}],
        "message_type": 103,
        "message_scene": {"ext": ["ref_msg_idx=REFIDX_IMG"]},
        "msg_elements": [
            {
                "message_type": 103,
                "content": "",
                "attachments": [
                    {
                        "url": "https://multimedia.nt.qq.com.cn/download?rkey=NEW",
                        "content_type": "image/jpeg",
                        "filename": "pic.jpg",
                    }
                ],
            }
        ],
    }
    ev = parse_group_event(raw, full_message=True)
    assert ev is not None
    assert ev.quoted_text == ""
    assert len(ev.quoted_attachments) == 1
    assert ev.quoted_attachments[0].content_type == "image/jpeg"


def test_parse_original_merged_forward_inline_media():
    raw = {
        "id": "m_fwd_orig",
        "group_openid": "g1",
        "message_type": 102,
        "author": {"member_openid": "u1", "bot": False},
        "content": (
            "[群聊的聊天记录]\n"
            "[附件1] 类型:图片 文件名:ABC.jpg 尺寸:100x200 大小:10KB "
            "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&rkey=ORIG\n"
            "这是正文"
        ),
        "message_scene": {"ext": ["msg_idx=REFIDX_FWD"]},
    }
    ev = parse_group_event(raw, full_message=True)
    assert ev is not None
    assert len(ev.attachments) == 1
    assert ev.attachments[0].filename == "ABC.jpg"

