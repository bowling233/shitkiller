import os
import time
from pathlib import Path

from shitkiller.store import CachedGroupMessage, Store, prune_unreferenced_media, save_media


def test_stats_initial(tmp_path: Path):
    store = Store(tmp_path / "test.db")
    try:
        assert store.stats() == {"group_messages": 0, "verdict_cache": 0}
    finally:
        store.close()


def test_group_message_ref_and_context(tmp_path: Path):
    store = Store(tmp_path / "test.db")
    try:
        t0 = time.time() - 60
        for i in range(5):
            store.save_group_message(
                CachedGroupMessage(
                    group_openid="g1",
                    msg_id=f"m{i}",
                    msg_idx=f"idx{i}",
                    author_openid=f"u{i}",
                    author_name=f"user{i}",
                    content=f"msg-{i}",
                    attachments=[{"url": f"https://img/{i}.png", "content_type": "image/png"}] if i == 4 else [],
                    created_at=t0 + i,
                )
            )

        found = store.get_message_by_ref("g1", "idx4")
        assert found is not None
        assert found.content == "msg-4"
        assert found.attachments[0]["url"] == "https://img/4.png"

        # Fallback to msg_id
        assert store.get_message_by_ref("g1", "m2").content == "msg-2"

        ctx = store.get_recent_context("g1", before_ts=found.created_at, exclude_msg_id=found.msg_id, limit=3)
        assert [m.content for m in ctx] == ["msg-1", "msg-2", "msg-3"]

        latest = store.get_latest_message("g1", exclude_msg_id="m4")
        assert latest is not None and latest.msg_id == "m3"
    finally:
        store.close()


def test_verdict_cache_ttl_and_prune(tmp_path: Path):
    store = Store(tmp_path / "test.db")
    try:
        store.save_cached_verdict("g1:idx1", "✅ 属实")
        assert store.get_cached_verdict("g1:idx1", ttl_seconds=60) == "✅ 属实"
        # Expired TTL lookup deletes entry
        assert store.get_cached_verdict("g1:idx1", ttl_seconds=-1) is None

        store.save_group_message(
            CachedGroupMessage(
                group_openid="g1",
                msg_id="old",
                content="old msg",
                created_at=time.time() - 100 * 3600,
            )
        )
        store.save_group_message(
            CachedGroupMessage(
                group_openid="g1",
                msg_id="new",
                content="new msg",
                created_at=time.time(),
            )
        )
        pruned_msgs, pruned_caches = store.prune(msg_ttl_hours=48, cache_ttl_seconds=3600)
        assert pruned_msgs == 1
        assert pruned_caches == 0
        assert store.get_message_by_ref("g1", "new") is not None
        assert store.get_message_by_ref("g1", "old") is None
    finally:
        store.close()


def test_media_save_dedup_and_gc(tmp_path: Path):
    data_dir = tmp_path / "data"
    rel1 = save_media(data_dir, b"img-bytes-1", "image/png")
    rel2 = save_media(data_dir, b"img-bytes-1", "image/png")
    rel_orphan = save_media(data_dir, b"orphan-bytes", "image/jpeg")
    assert rel1 == rel2
    assert (data_dir / rel1).is_file()
    assert (data_dir / rel_orphan).is_file()

    # Backdate orphan mtime so GC removes it
    old_ts = time.time() - 600
    os.utime(data_dir / rel_orphan, (old_ts, old_ts))

    store = Store(data_dir / "test.db")
    try:
        store.save_group_message(
            CachedGroupMessage(
                group_openid="g1",
                msg_id="m1",
                content="pic",
                attachments=[{"url": "https://cdn/1.png", "content_type": "image/png", "local_path": ""}],
            )
        )
        store.update_group_message_attachments(
            "g1",
            "m1",
            [{"url": "https://cdn/1.png", "content_type": "image/png", "local_path": rel1}],
        )
        referenced = store.referenced_media_paths()
        assert referenced == {rel1}

        removed = prune_unreferenced_media(data_dir, referenced, min_age_seconds=300.0)
        assert removed == 1
        assert (data_dir / rel1).is_file()
        assert not (data_dir / rel_orphan).is_file()
    finally:
        store.close()
