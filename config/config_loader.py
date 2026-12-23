import os
import yaml
from collections.abc import Mapping


def get_project_dir():
    """获取项目根目录"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + "/"


def read_config(config_path):
    with open(config_path, "r", encoding="utf-8") as file:
        config = yaml.safe_load(file)
    return config


def load_config():
    """The settings in the files as they are now, with the keys from the environment."""
    default_config_path = get_project_dir() + "config.yaml"
    custom_config_path = get_project_dir() + "data/.config.yaml"

    # 加载默认配置
    default_config = read_config(default_config_path)
    custom_config = read_config(custom_config_path)

    config = merge_configs(default_config, custom_config)

    # Settings saved from the Web Console (core/console_settings.py) win over .config.yaml
    console_path = get_project_dir() + "data/console.yaml"
    if os.path.exists(console_path):
        config = merge_configs(config, read_config(console_path) or {})

    # API keys from environment variables (GEMINI_API_KEY, GROQ_API_KEY on Render)
    from core.web_security import apply_env_secrets

    apply_env_secrets(config)
    return config


def merge_configs(default_config, custom_config):
    """
    递归合并配置，custom_config优先级更高

    Args:
        default_config: 默认配置
        custom_config: 用户自定义配置

    Returns:
        合并后的配置
    """
    if not isinstance(default_config, Mapping) or not isinstance(
        custom_config, Mapping
    ):
        return custom_config

    merged = dict(default_config)

    for key, value in custom_config.items():
        if (
            key in merged
            and isinstance(merged[key], Mapping)
            and isinstance(value, Mapping)
        ):
            merged[key] = merge_configs(merged[key], value)
        else:
            merged[key] = value

    return merged
