import re
import socket
import threading
import subprocess

TAG = __name__


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Connect to Google's DNS servers
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        return local_ip
    except Exception as e:
        return "127.0.0.1"


def remove_punctuation_and_length(text):
    # 全角符号和半角符号的Unicode范围
    full_width_punctuations = (
        "！＂＃＄％＆＇（）＊＋，－。／：；＜＝＞？＠［＼］＾＿｀｛｜｝～"
    )
    half_width_punctuations = r'!"#$%&\'()*+,-./:;<=>?@[\]^_`{|}~'
    space = " "  # 半角空格
    full_width_space = "　"  # 全角空格

    # 去除全角和半角符号以及空格
    result = "".join(
        [
            char
            for char in text
            if char not in full_width_punctuations
            and char not in half_width_punctuations
            and char not in space
            and char not in full_width_space
        ]
    )

    if result == "Yeah":
        return 0, ""
    return len(result), result


def extract_json_from_string(input_string):
    """提取字符串中的 JSON 部分"""
    pattern = r"(\{.*\})"
    match = re.search(pattern, input_string, re.DOTALL)  # 添加 re.DOTALL
    if match:
        return match.group(1)  # 返回提取的 JSON 字符串
    return None


RADIO_MAX_S = 2 * 60 * 60  # a forgotten radio stops by itself after two hours


def stream_url_to_opus(conn, url, sentence_id, opus_encoder, callback, sample_rate=16000):
    """Plays live audio (internet radio) until the user interrupts, a new reply starts,
    the connection closes or the stream ends. -re keeps ffmpeg at the stream's own pace."""
    frame_bytes = int(sample_rate * 60 / 1000) * 2  # 60 ms of 16-bit mono
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-rw_timeout", "10000000", "-re",
         "-i", url, "-t", str(RADIO_MAX_S), "-f", "s16le", "-ac", "1", "-ar", str(sample_rate), "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )

    def kill_when_interrupted():
        # A stalled stream blocks the read below for up to -rw_timeout: end it at once
        while proc.poll() is None and not conn.stop_event.wait(0.2):
            if conn.client_abort or conn.sentence_id != sentence_id:
                break
        proc.kill()

    threading.Thread(target=kill_when_interrupted, daemon=True).start()
    try:
        while not (conn.client_abort or conn.stop_event.is_set() or conn.sentence_id != sentence_id):
            chunk = proc.stdout.read(frame_bytes)
            if len(chunk) < frame_bytes:
                break  # stream over or unreachable (-rw_timeout: 10 s without data)
            opus_encoder.encode_pcm_to_opus_stream(chunk, end_of_stream=False, callback=callback)
    finally:
        proc.kill()
        proc.wait()


def get_vision_url(config: dict) -> str:
    """获取 vision URL

    Args:
        config: 配置字典

    Returns:
        str: vision URL
    """
    server_config = config["server"]
    vision_explain = server_config.get("vision_explain", "")
    if "你的" in vision_explain:
        local_ip = get_local_ip()
        port = int(server_config.get("http_port", 8003))
        vision_explain = f"http://{local_ip}:{port}/mcp/vision/explain"
    return vision_explain


def sanitize_tool_name(name: str) -> str:
    """Sanitize tool names for OpenAI compatibility."""
    # 支持中文、英文字母、数字、下划线和连字符
    return re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]", "_", name)


def get_system_error_response(config: dict) -> str:
    """获取系统错误时的回复

    Args:
        config: 配置字典

    Returns:
        str: 系统错误时的回复
    """
    return config.get("system_error_response", "主人，小智现在有点忙，我们稍后再试吧。")