import gc
import os
import sys
import signal
import asyncio
from config.config_loader import load_config
from config.logger import setup_logging
from core import watch
from core.console_settings import fetch_settings, fetch_until_read

TAG = __name__
logger = setup_logging()


async def wait_for_exit() -> None:
    """
    阻塞直到收到 Ctrl‑C / SIGTERM。
    - Unix: 使用 add_signal_handler
    - Windows: 依赖 KeyboardInterrupt
    """
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    if sys.platform != "win32":  # Unix / macOS
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_event.set)
        await stop_event.wait()
    else:
        # Windows：await一个永远pending的fut，
        # 让 KeyboardInterrupt 冒泡到 asyncio.run，以此消除遗留普通线程导致进程退出阻塞的问题
        try:
            await asyncio.Future()
        except KeyboardInterrupt:  # Ctrl‑C
            pass


async def main():
    for _ in range(3):
        try:
            await fetch_settings()
            break
        except Exception as e:
            logger.bind(tag=TAG).warning(f"Console settings not updated from GitHub, using the deployed ones: {e}")
            await asyncio.sleep(2)
    config = load_config()  # only now: with the settings saved after the last deploy

    # Dynamic PORT environment variable support (Render, Railway, etc.)
    env_port = os.environ.get("PORT")
    if env_port:
        config["server"]["port"] = int(env_port)
    if address := os.environ.get("RENDER_EXTERNAL_URL"):  # each service of Render says its own
        config["server"]["websocket"] = address.replace("http", "ws", 1) + "/xiaozhi/v1/"
        config["server"]["vision_explain"] = address + "/mcp/vision/explain"

    settings_task = asyncio.create_task(fetch_until_read(config))  # over at once when GitHub answered
    watch_task = asyncio.create_task(watch.run(config))

    # 启动 Unified Web Manager & WebSocket Server
    from core.unified_server import UnifiedServer
    from aiohttp import web
    unified_server = UnifiedServer(config)
    web_app = unified_server.create_app()
    server_port = int(config["server"].get("port", 8000))
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", server_port)
    await site.start()
    logger.bind(tag=TAG).info("Unified Web Console & WebSocket running on port {}", server_port)
    # What is loaded by now stays until the end: without this every collection goes through all of it,
    # 0.02 s of CPU on a PC and ten times more on Render, while nothing else runs
    gc.collect()
    gc.freeze()

    try:
        await wait_for_exit()  # 阻塞直到收到退出信号
    except asyncio.CancelledError:
        print("任务被取消，清理资源中...")
    finally:
        settings_task.cancel()
        watch_task.cancel()
        print("服务器已关闭，程序退出。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("手动中断，程序终止。")
