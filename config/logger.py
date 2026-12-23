import sys

from loguru import logger

FORMAT = ("<green>{time:YYMMDD HH:mm:ss}</green>[<light-blue>{extra[tag]}</light-blue>]"
          "-<level>{level}</level>-<light-green>{message}</light-green>")
_level = None


def setup_logging(config=None):
    """The logger. It never reads the settings: the modules ask for it while they are imported,
    before app.py has fetched the latest ones."""
    global _level
    level = (config or {}).get("log", {}).get("log_level") or _level or "INFO"
    if level != _level:
        _level = level
        logger.remove()
        logger.configure(extra={"tag": "-"})
        # diagnose would write the values of the variables, and among them there are keys
        logger.add(sys.stdout, format=FORMAT, level=level, diagnose=False)
    return logger
