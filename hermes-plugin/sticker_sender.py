"""Telegram side of the hermes-telegram-stickers plugin.

Finds a sticker in a Telegram sticker set by its primary emoji and sends it through YOUR bot.

Why it looks the sticker up instead of shipping a fixed id: Telegram gives every bot its own
file_id for the same sticker, and a file_id from one bot does not work for another. So the plugin
asks Telegram (getStickerSet, with your bot's own token) for the set once, keeps the ids it gets
back in memory, and sends with those.

Standard library only, so dropping the folder into ~/.hermes/plugins/ is the whole install.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

DEFAULT_API = 'https://api.telegram.org'
TIMEOUT = 5  # seconds per Telegram call; a sticker must never hold up a reply for long
BUDGET = 12  # seconds for one send() in all; Hermes gives up on a hook after 30 and then shows the raw tag
FAILED_LOOKUP_MEMORY = 300  # seconds a set that could not be looked up is left alone

# (bot id, set name) -> {primary emoji: file_id, or None when two stickers share it}
_sets: dict[tuple[str, str], dict[str, str | None]] = {}
# (bot id, set name) -> (time.monotonic() until which the failure is remembered, the failure text)
_failed: dict[tuple[str, str], tuple[float, str]] = {}


def _bot_id(token: str) -> str:
    """The public part of a bot token, the number before the first colon."""
    return token.split(':', 1)[0]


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


def _as_text(value) -> str:
    """A setting as text. Someone who writes config.yaml by hand may give a list (platforms:
    [telegram, cron]) or a mapping (tags: {yay: 🎉}); both become the comma form the plugin reads."""
    if value is None:
        return ''
    if isinstance(value, (list, tuple)):
        return ','.join(str(v).strip() for v in value if v is not None).strip()
    if isinstance(value, dict):
        return ','.join('%s=%s' % (str(k).strip(), '' if v is None else str(v).strip())
                        for k, v in value.items()).strip()
    return str(value).strip()


def setting(name: str, default: str = '') -> str:
    """One of the plugin's own settings: its config key, else the legacy STICKERS_* name."""
    key = CONFIG_KEYS.get(name)
    if key and _config:
        try:
            value = _config(key, '')
        except Exception as exc:  # noqa: BLE001
            _warn_config_once(exc)
            value = ''
        value = _as_text(value)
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


def target_chat(person: str = '', platform: str = ''):
    """Where the sticker goes: STICKERS_CHAT if set, else the chat being answered (from the
    gateway), else `person` (the Telegram user being answered, whose private chat has the same id).
    Only when the turn is not a Telegram one (a scheduled job, a platform allowed through the
    platforms setting) it falls back to the gateway's home channel, then the first allowed user.
    On a Telegram turn it never guesses: an unknown chat returns ('', '').
    Returns (chat_id, thread_id)."""
    fixed = setting('STICKERS_CHAT')
    if fixed:
        return fixed, ''
    chat, thread = _session_chat()
    if chat:
        return chat, thread
    if person and person.lstrip('-').isdigit():
        return person, ''
    if (platform or '').lower() == 'telegram':
        return '', ''
    home = secret('TELEGRAM_HOME_CHANNEL')
    if home:
        return home, secret('TELEGRAM_HOME_CHANNEL_THREAD_ID')
    # The first entry that is a chat id (the list may also hold "*" or usernames).
    allowed = [a.strip() for a in secret('TELEGRAM_ALLOWED_USERS').split(',')]
    first = next((a for a in allowed if a.lstrip('-').isdigit()), '')
    return first, ''


def insecure_api_base() -> str:
    """The api_base setting's scheme://host when it is plain http to a machine other than this
    one (so the bot token would travel unencrypted), else ''."""
    try:
        parts = urllib.parse.urlsplit(setting('STICKERS_API_BASE', DEFAULT_API))
        host = parts.hostname or ''
        if parts.scheme.lower() != 'http' or not host:
            return ''
        if host.lower() == 'localhost':
            return ''
        try:
            if ipaddress.ip_address(host).is_loopback:
                return ''
        except ValueError:
            pass  # a host name, not an address
        shown = '[%s]' % host if ':' in host else host
        return 'http://%s%s' % (shown, ':%d' % parts.port if parts.port else '')
    except ValueError:
        return ''


def _scrub(text, token):
    text = str(text)
    return text.replace(token, '<token>') if token else text


def _call(token: str, method: str, payload: dict, timeout: float = TIMEOUT) -> dict:
    api = setting('STICKERS_API_BASE', DEFAULT_API).rstrip('/')
    req = urllib.request.Request('%s/bot%s/%s' % (api, token, method),
                                 data=json.dumps(payload).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as err:  # Telegram answers 400/401/404 with a JSON body
        try:
            return json.loads(err.read().decode('utf-8'))
        except Exception:  # noqa: BLE001
            return {'ok': False, 'description': 'HTTP %s' % err.code}


def _set_ids(token: str, set_name: str, refresh: bool = False, timeout: float = TIMEOUT) -> dict:
    key = (_bot_id(token), set_name)
    if not refresh:
        if key in _sets:
            return _sets[key]
        failed = _failed.get(key)
        if failed and failed[0] > time.monotonic():
            raise LookupError(failed[1])
    try:
        got = _call(token, 'getStickerSet', {'name': set_name}, timeout)
        if not got.get('ok'):
            raise LookupError('Telegram has no sticker set %r for this bot (%s)'
                              % (set_name, got.get('description', 'no reason given')))
    except LookupError as exc:
        _remember_failure(key, str(exc), refresh)
        raise
    except Exception as exc:  # noqa: BLE001 - Telegram could not be reached
        message = 'could not ask Telegram for the sticker set %r (%s)' % (set_name, _scrub(exc, token))
        _remember_failure(key, message, refresh)
        raise LookupError(message) from None
    _failed.pop(key, None)
    # Telegram's `emoji` field is the sticker's primary emoji (the first in its list). A tag
    # names exactly one sticker, so a primary emoji used twice in a set names none.
    ids = {}
    for sticker in got.get('result', {}).get('stickers', []):
        primary = _plain(sticker.get('emoji', ''))
        ids[primary] = None if primary in ids else sticker['file_id']
    _sets[key] = ids
    return ids


def _remember_failure(key, message: str, refresh: bool) -> None:
    """A set that cannot be looked up is left alone for a few minutes, so every tagged reply does
    not wait for Telegram again and write the same line to the log. A refresh of a set we already
    know is the exception: the ids we hold stay in use."""
    if not refresh:
        _failed[key] = (time.monotonic() + FAILED_LOOKUP_MEMORY, message)


def send(set_name: str, emoji: str, person: str = '', platform: str = '', chat_id=None,
         silent: bool = True, thread_id=None) -> str:
    """Send the sticker carrying `emoji` from `set_name` (by default without a notification, see `silent`). Returns a short outcome
    ('sent', 'no-token', 'no-chat', 'unknown-chat', 'no-such-set: ...', 'no-such-sticker',
    'ambiguous', 'refused: ...', 'failed: ...'); never raises and never includes the bot token.
    `platform` is the platform of the turn being answered. `chat_id`, when given, is the chat to
    send to and replaces the usual choice (target_chat). `thread_id` is the forum topic, used only with `chat_id`. `silent` (the default) sends with
    disable_notification; False leaves the key out so the phone buzzes. The whole call stays within BUDGET."""
    started = time.monotonic()

    def left() -> float:
        return max(1.0, min(TIMEOUT, BUDGET - (time.monotonic() - started)))

    token = secret('TELEGRAM_BOT_TOKEN')
    if not token:
        return 'no-token'
    if chat_id not in (None, ''):
        chat, thread = str(chat_id).strip(), str(thread_id or '').strip()
    else:
        chat, thread = target_chat(person, platform)
    if not chat:
        return 'unknown-chat' if (platform or '').lower() == 'telegram' else 'no-chat'
    try:
        try:
            ids = _set_ids(token, set_name, timeout=left())
        except LookupError as exc:
            return 'no-such-set: %s' % _scrub(exc, token)
        primary = _plain(emoji)
        if primary not in ids:
            return 'no-such-sticker'
        file_id = ids[primary]
        if file_id is None:
            return 'ambiguous'
        payload = {'chat_id': chat, 'sticker': file_id}
        if silent:
            payload['disable_notification'] = True
        if thread:
            payload['message_thread_id'] = int(thread) if thread.isdigit() else thread
        sent = _call(token, 'sendSticker', payload, left())
        if sent.get('ok'):
            return 'sent'
        reason = _scrub(sent.get('description', sent), token)
        refusal = 'refused: %s' % reason[:160]
        # Only a refusal about the file id means the ids we hold are stale (the set was
        # republished): look the set up again and try once more. Any other refusal (a chat that
        # blocked the bot, a chat that does not exist) says nothing about the ids, so they stay.
        if 'file' not in str(reason).lower() or time.monotonic() - started >= BUDGET:
            return refusal
        try:
            fresh = _set_ids(token, set_name, refresh=True, timeout=left()).get(primary)
        except LookupError:
            return refusal
        if not fresh:
            return refusal
        payload['sticker'] = fresh
        again = _call(token, 'sendSticker', payload, left())
        if again.get('ok'):
            return 'sent'
        return 'refused: %s' % _scrub(again.get('description', again), token)[:160]
    except Exception as exc:  # noqa: BLE001 - a sticker must never break the agent's reply
        return 'failed: %s' % _scrub(exc, token)[:160]


def reset_cache() -> None:
    _sets.clear()
    _failed.clear()
