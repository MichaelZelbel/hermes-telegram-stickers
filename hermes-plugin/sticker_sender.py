"""Telegram side of the hermes-telegram-stickers plugin.

Finds a sticker in a Telegram sticker set by its primary emoji and sends it through YOUR bot.

Why it looks the sticker up instead of shipping a fixed id: Telegram gives every bot its own
file_id for the same sticker, and a file_id from one bot does not work for another. So the plugin
asks Telegram (getStickerSet, with your bot's own token) for the set once, keeps the ids it gets
back in memory, and sends with those.

Standard library only, so dropping the folder into ~/.hermes/plugins/ is the whole install.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

DEFAULT_API = 'https://api.telegram.org'
TIMEOUT = 5  # seconds per Telegram call; a sticker must never hold up a reply for long

# (bot token tail, set name) -> {primary emoji: file_id, or None when two stickers share it}
_sets: dict[tuple[str, str], dict[str, str | None]] = {}


def _plain(emoji: str) -> str:
    """The emoji itself, without the invisible variation selector (U+FE0F) some clients add."""
    return (emoji or '').replace('\ufe0f', '').strip()


# The plugin's own settings. Each has a key in the plugin's config (plugins.entries.<id>.settings in
# config.yaml, edited with `hermes plugins config hermes-telegram-stickers`) and a legacy name that
# earlier versions read from the environment. The config wins; the legacy name still works.
CONFIG_KEYS = {
    'STICKERS_SET': 'set',
    'STICKERS_TAGS': 'tags',
    'STICKERS_PLATFORMS': 'platforms',
    'STICKERS_CHAT': 'chat',
    'STICKERS_API_BASE': 'api_base',
}

_config = None  # ctx.get_config of this plugin, set by use_config() when Hermes registers it


def use_config(get_config) -> None:
    """Remember the plugin's config reader (ctx.get_config)."""
    global _config
    _config = get_config


_config_warned = False


def _warn_config_once(exc) -> None:
    global _config_warned
    if not _config_warned:
        _config_warned = True
        logger.warning('hermes-telegram-stickers: could not read the plugin settings (%s); using '
                       'the defaults and any STICKERS_* environment settings.', exc)


def secret(name: str) -> str:
    """A value Hermes holds for this agent (the bot token, the gateway's chat ids), read the way
    Hermes asks plugins to read credentials: agent.secret_scope.get_secret. It honours the active
    agent and the process environment; this plugin never opens a .env file itself."""
    try:
        from agent.secret_scope import get_secret
        return (get_secret(name) or '').strip()
    except Exception:  # noqa: BLE001 - no Hermes secret scope here, or none active for this call
        return ''


def setting(name: str, default: str = '') -> str:
    """One of the plugin's own settings: its config key, else the legacy STICKERS_* name."""
    key = CONFIG_KEYS.get(name)
    if key and _config:
        try:
            value = _config(key, '')
        except Exception as exc:  # noqa: BLE001
            _warn_config_once(exc)
            value = ''
        value = ('' if value is None else str(value)).strip()
        if value:
            return value
    return secret(name) or default


def _session_chat():
    """The Telegram chat this reply is going to, when the Hermes gateway says so."""
    try:
        from gateway.session_context import get_session_env  # part of hermes-agent
    except Exception:  # noqa: BLE001 - running outside the gateway
        return '', ''
    try:
        if get_session_env('HERMES_SESSION_PLATFORM', '').lower() != 'telegram':
            return '', ''
        return (get_session_env('HERMES_SESSION_CHAT_ID', '').strip(),
                get_session_env('HERMES_SESSION_THREAD_ID', '').strip())
    except Exception:  # noqa: BLE001
        return '', ''


def target_chat(person: str = ''):
    """Where the sticker goes: STICKERS_CHAT if set, else the chat being answered (from
    the gateway), else `person` (the Telegram user being answered, whose private chat has the
    same id), else the gateway's home channel, else the first allowed user.
    Returns (chat_id, thread_id)."""
    fixed = setting('STICKERS_CHAT')
    if fixed:
        return fixed, ''
    chat, thread = _session_chat()
    if chat:
        return chat, thread
    if person and person.lstrip('-').isdigit():
        return person, ''
    home = secret('TELEGRAM_HOME_CHANNEL')
    if home:
        return home, secret('TELEGRAM_HOME_CHANNEL_THREAD_ID')
    # The first entry that is a chat id (the list may also hold "*" or usernames).
    allowed = [a.strip() for a in secret('TELEGRAM_ALLOWED_USERS').split(',')]
    first = next((a for a in allowed if a.lstrip('-').isdigit()), '')
    return first, ''


def _scrub(text, token):
    text = str(text)
    return text.replace(token, '<token>') if token else text


def _call(token: str, method: str, payload: dict) -> dict:
    api = setting('STICKERS_API_BASE', DEFAULT_API).rstrip('/')
    req = urllib.request.Request('%s/bot%s/%s' % (api, token, method),
                                 data=json.dumps(payload).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as err:  # Telegram answers 400/401/404 with a JSON body
        try:
            return json.loads(err.read().decode('utf-8'))
        except Exception:  # noqa: BLE001
            return {'ok': False, 'description': 'HTTP %s' % err.code}


def _set_ids(token: str, set_name: str, refresh: bool = False) -> dict:
    key = (token[-12:], set_name)
    if refresh or key not in _sets:
        got = _call(token, 'getStickerSet', {'name': set_name})
        if not got.get('ok'):
            raise LookupError('Telegram has no sticker set %r for this bot (%s)'
                              % (set_name, got.get('description', 'no reason given')))
        # Telegram's `emoji` field is the sticker's primary emoji (the first in its list). A tag
        # names exactly one sticker, so a primary emoji used twice in a set names none.
        ids = {}
        for sticker in got.get('result', {}).get('stickers', []):
            primary = _plain(sticker.get('emoji', ''))
            ids[primary] = None if primary in ids else sticker['file_id']
        _sets[key] = ids
    return _sets[key]


def send(set_name: str, emoji: str, person: str = '') -> str:
    """Send the sticker carrying `emoji` from `set_name`, silently. Returns a short outcome
    ('sent', 'no-token', 'no-chat', 'no-such-set: ...', 'no-such-sticker', 'ambiguous',
    'refused: ...', 'failed: ...'); never raises and never includes the bot token."""
    token = secret('TELEGRAM_BOT_TOKEN')
    if not token:
        return 'no-token'
    chat, thread = target_chat(person)
    if not chat:
        return 'no-chat'
    try:
        try:
            ids = _set_ids(token, set_name)
        except LookupError as exc:
            return 'no-such-set: %s' % _scrub(exc, token)
        primary = _plain(emoji)
        if primary not in ids:
            return 'no-such-sticker'
        file_id = ids[primary]
        if file_id is None:
            return 'ambiguous'
        payload = {'chat_id': chat, 'sticker': file_id, 'disable_notification': True}
        if thread:
            payload['message_thread_id'] = int(thread) if thread.isdigit() else thread
        sent = _call(token, 'sendSticker', payload)
        if sent.get('ok'):
            return 'sent'
        _sets.pop((token[-12:], set_name), None)  # a stale id: look the set up again next time
        return 'refused: %s' % _scrub(sent.get('description', sent), token)[:160]
    except Exception as exc:  # noqa: BLE001 - a sticker must never break the agent's reply
        return 'failed: %s' % _scrub(exc, token)[:160]


def reset_cache() -> None:
    _sets.clear()
