from __future__ import annotations

import argparse
import asyncio
import fcntl
import logging
import signal
from pathlib import Path
from typing import TextIO

from shitkiller.bot import ShitkillerBot
from shitkiller.config import load_config
from shitkiller.qq import QQClient, QQGateway
from shitkiller.store import Store, prune_unreferenced_media
from shitkiller.verifier import GeminiVerifier

logger = logging.getLogger(__name__)


def acquire_instance_lock(data_dir: Path, app_id: str) -> TextIO:
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / f"qqbot-{app_id}.lock"
    fp = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        fp.close()
        raise RuntimeError(f"Another shitkiller instance is already running (lock: {lock_path})") from exc
    return fp


async def _prune_loop(
    store: Store,
    data_dir: Path,
    msg_ttl_hours: int,
    cache_ttl_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=3600.0)
            break
        except asyncio.TimeoutError:
            msgs, caches = store.prune(msg_ttl_hours, cache_ttl_seconds)
            removed_media = prune_unreferenced_media(data_dir, store.referenced_media_paths())
            if msgs or caches or removed_media:
                logger.info(
                    "Pruned expired store rows: messages=%d verdicts=%d media=%d",
                    msgs,
                    caches,
                    removed_media,
                )


async def run(config_path: Path) -> None:
    config = load_config(config_path)
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Keep HTTP/WS libraries quiet so credentials/headers never leak into logs.
    for lib_name in ("httpx", "httpcore", "httpx2", "httpcore2", "websockets"):
        logging.getLogger(lib_name).setLevel(logging.WARNING)

    try:
        lock_fp = acquire_instance_lock(config.data_dir, config.qq_app_id)
    except RuntimeError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc

    store = Store(config.data_dir / "shitkiller.db")
    qq = QQClient(config.qq_app_id, config.qq_app_secret)
    verifier = GeminiVerifier(
        api_key=config.gemini_api_key,
        model=config.gemini_model,
        thinking_level=config.gemini_thinking_level,
    )
    bot = ShitkillerBot(config=config, store=store, qq=qq, verifier=verifier)
    gateway = QQGateway(
        client=qq,
        on_group_message=bot.handle_group_message,
        on_c2c_message=bot.handle_c2c_message,
    )
    bot.gateway_connected_fn = lambda: gateway.connected

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Starting shitkiller (config=%s, QQ AppID=%s)", config_path, config.qq_app_id)
    logger.info(
        "Gemini status: key=%s model=%s thinking=%s",
        verifier.masked_key,
        verifier.model,
        verifier.thinking_level or "default",
    )
    if bot.admin_openid:
        logger.info("Admin status: configured")
    else:
        logger.warning(
            "Admin not configured; send 'id' in DM to get your user_openid and set admin_openid in %s",
            config_path,
        )

    prune_task = asyncio.create_task(
        _prune_loop(
            store,
            config.data_dir,
            config.msg_ttl_hours,
            config.verify_cache_ttl_seconds,
            stop_event,
        )
    )
    try:
        await gateway.run(stop_event)
    finally:
        stop_event.set()
        prune_task.cancel()
        await asyncio.gather(prune_task, return_exceptions=True)
        await qq.close()
        store.close()
        lock_fp.close()
        logger.info("shitkiller stopped")


def cli() -> None:
    parser = argparse.ArgumentParser(description="shitkiller QQ fact-checking bot")
    parser.add_argument(
        "-c",
        "--config",
        default="config.yaml",
        help="Path to YAML config file (default: config.yaml)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(Path(args.config)))
    except KeyboardInterrupt:
        pass
