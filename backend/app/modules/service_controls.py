"""Reversible, process-local switches for read-only operation."""
import os


def requests_paused() -> bool:
    return os.getenv('MEDIADECK_PAUSE_REQUESTS') == '1'


def group_posts_paused() -> bool:
    return os.getenv('MEDIADECK_PAUSE_GROUP_POSTS') == '1'


def quiet_target(chat_id) -> bool:
    return group_posts_paused() and str(chat_id or '').strip().startswith(('-', '@'))
