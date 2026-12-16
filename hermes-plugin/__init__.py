"""hermes-telegram-stickers: lets a Hermes Agent bot send a Telegram sticker to the person it is
talking to.

The agent ends a reply with a tag such as [[sticker:done]]. Just before the reply goes out, this
plugin sends the matching sticker through your Telegram bot and removes the tag, so the person
sees the sticker and the words, never the tag.

Inside Godspeed Mission Control (its godspeed-reply plugin is loaded) Hermes keeps only the first
reply replacement, so this plugin always adds a step named NAME to the bus module
godspeed_reply_steps_v1, which godspeed-reply runs. It still registers a reply transformer, which
stands aside while godspeed-reply runs the step. Other plugins send a sticker with send_tag(). README.md has both.

Install and setup: README.md next to this file. Settings, all optional, set with
`hermes plugins config hermes-telegram-stickers` (kept under plugins.entries.<id>.settings in
config.yaml). Versions before 2.1 read them from the environment; those STICKERS_* names still work
when the setting is empty.

  set        Which stickers: speedy (the default), bit, mochi, or the name of any Telegram
             sticker set (the part after t.me/addstickers/).      (legacy: STICKERS_SET)
  tags       Your own tags for your own set: "yay=🎉,hmm=🤔". Replaces the built-in tags below.
                                                                    (legacy: STICKERS_TAGS)
  platforms  Where a tag sends a sticker. Default "telegram"; "none" sends nowhere. On every other platform the tag
             is only removed. A list in config.yaml works too: [telegram, cron].
                                                                    (legacy: STICKERS_PLATFORMS)
  chat       Always send to this chat id instead of the chat being answered.
                                                                    (legacy: STICKERS_CHAT)
  api_base   Bot API address. Default https://api.telegram.org (change it for a self-hosted Bot
             API server, or for testing).                           (legacy: STICKERS_API_BASE)

The bot token is the TELEGRAM_BOT_TOKEN the Hermes Telegram gateway already holds. It is read through
Hermes (agent.secret_scope.get_secret); the plugin never opens a .env file.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import re
import sys
import time
import types

logger = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = 'hermes-telegram-stickers'

# The sets this repository publishes. scripts/publish-set.sh fills in each set's Telegram name.
SETS = {
    'speedy': 'speedy_by_GodspeedStickersBot',
    'bit': 'bit_by_GodspeedStickersBot',
    'mochi': 'mochi_by_GodspeedStickersBot',
}
DEFAULT = 'speedy'

# The moments every set has: tag -> the PRIMARY emoji of that tag's sticker in each set.
# A set may carry more emoji per sticker; only the primary one is used to find it.
TAGS = {
    'today': '\U0001F3A7',    # headphones: here and listening
    'onit': '\U0001F4BB',     # laptop: on it
    'note': '\U0001F4DD',     # memo: a note for you
    'copy': '\U0001F4E1',     # satellite antenna: do you copy? I need your yes
    'fix': '\U0001F527',      # wrench: fixing it
    'done': '\U0001FAE1',     # saluting face: done
    'quiet': '\U0001F634',    # sleeping face: keeping quiet watch
    'ok': '\U0001F44D',       # thumbs up: got it
    'think': '\U0001F914',    # thinking face: thinking it over
    'found': '\U0001F50D',    # magnifying glass: found it
    'oops': '\U0001F605',     # sweat smile: my mistake
    'party': '\U0001F389',    # party popper: good news
    'thanks': '\U0001F64F',   # folded hands: thank you
    'morning': '☕',      # hot beverage: good morning
    'night': '\U0001F319',    # crescent moon: good night
}

TAG_RE = re.compile(r'[ \t]*`?\[\[\s*sticker\s*:\s*([A-Za-z0-9_-]+)\s*\]\]`?', re.IGNORECASE)

_spec = importlib.util.spec_from_file_location('hermes_telegram_stickers_sender',
                                               os.path.join(HERE, 'sticker_sender.py'))
sender = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sender)

_warned: set[str] = set()
# session id -> the Telegram user that session is answering, from pre_llm_call. Used when the
# gateway's own record of the chat is out of reach (Hermes's plugins.isolation: host).
_people: dict[str, str] = {}
# (session id, tag) -> when its sticker was last sent. godspeed-reply may run the steps more than
# once for one reply (its own hook, and the charm and coach plugins through its bus), and Hermes
# passes no turn id, so the same tag in the same session within DEDUPE_SECONDS is sent once.
_recent: dict[tuple, float] = {}
DEDUPE_SECONDS = 30
_ctx = None  # the context register() was given, to ask has_plugin at call time


def _warn_once(key: str, message: str, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def _warn_insecure(base: str) -> None:
    _warn_once('insecure:' + base, '%s: api_base %s is plain http to another machine, so your bot '
               'token travels unencrypted; use https or a server on this machine.', NAME, base)


def chosen() -> str:
    return sender.setting('STICKERS_SET', DEFAULT).strip()


def sticker_set() -> str:
    """The Telegram set name: one of ours by its short name, or any set name as given."""
    return SETS.get(chosen().lower(), chosen())


def unpublished() -> bool:
    return '<' in sticker_set()


def tags() -> dict:
    custom = sender.setting('STICKERS_TAGS')
    if not custom:
        return dict(TAGS)
    out = {}
    unreadable = []
    for pair in custom.split(','):
        if not pair.strip():
            continue
        name, sep, emoji = pair.partition('=')
        name = name.strip()
        if sep and emoji.strip() and re.fullmatch(r'[A-Za-z0-9_-]+', name):
            out[name.lower()] = emoji.strip()
        else:
            unreadable.append(pair.strip())
    if unreadable:
        _warn_once('tags-unreadable:' + custom,
                   '%s: the tags setting has parts that are not "tag=emoji" with a tag of letters, '
                   'digits, "_" or "-", so they are ignored: %s', NAME, ', '.join(unreadable))
    if not out:
        _warn_once('tags-none:' + custom,
                   '%s: the tags setting has no usable tag, so every sticker tag will be removed '
                   'without sending a sticker. Write it as tag=emoji pairs, for example yay=%s.',
                   NAME, '\U0001F389')
    return out


def send_platforms() -> set:
    """The platforms a sticker is sent on; '*' means all. The value 'none' means nowhere (an empty
    value means the default, telegram)."""
    raw = sender.setting('STICKERS_PLATFORMS', 'telegram')
    found = {p.strip().lower() for p in raw.split(',') if p.strip()}
    return set() if 'none' in found else found


def _platform_allowed(platform) -> bool:
    platforms = send_platforms()
    return '*' in platforms or (platform or '').lower() in platforms


FENCE_RE = re.compile(r'^ {0,3}(`{3,}|~{3,})')


def _lines(text: str):
    """The reply line by line as (line, inside a fenced code block). A line of up to 3 spaces and
    then ``` or ~~~ opens a fence (the line itself counts as inside); the same mark alone on a line
    closes it. What sits in a fence is code the agent shows, not an instruction to this plugin."""
    fence = None
    for line in text.split('\n'):
        mark = FENCE_RE.match(line)
        if fence is None:
            if mark:
                fence = mark.group(1)[0]
                yield line, True
            else:
                yield line, False
        else:
            yield line, True
            if mark and mark.group(1)[0] == fence and not line.strip().strip(fence):
                fence = None


def find_tags(text: str) -> list:
    """The tag names in the reply, lower case, in order, leaving out any in a fenced code block."""
    return [m.lower() for line, fenced in _lines(text) if not fenced for m in TAG_RE.findall(line)]


def strip_tags(text: str) -> str:
    """The reply without its tags. Tidies only where a tag was removed: a line that held nothing
    else goes, and the blank lines around it shrink to one; everything else, including fenced code
    and any deliberate spacing, stays exactly as written."""
    kept = []
    after_dropped = False  # a tag-only line was just dropped and the last kept line is blank
    for line, fenced in _lines(text):
        if fenced:
            kept.append(line)
            after_dropped = False
            continue
        cleaned = TAG_RE.sub('', line)
        if cleaned != line:
            if not cleaned.strip():
                after_dropped = bool(kept) and not kept[-1].strip()
                continue
            if not line[:TAG_RE.search(line).start()].strip():
                cleaned = cleaned.lstrip(' \t')  # the tag stood first: drop the space it leaves
            kept.append(cleaned)
            after_dropped = False
            continue
        if after_dropped and not line.strip():
            continue
        after_dropped = False
        kept.append(line)
    return '\n'.join(kept).strip()


def explain(outcome: str, tag: str) -> str | None:
    """A plain sentence for every outcome that needs the operator's attention."""
    if outcome == 'no-token':
        return ('%s: no Telegram bot token, so no sticker was sent. Give Hermes '
                'the TELEGRAM_BOT_TOKEN your Telegram gateway uses (hermes plugins config %s).' % (NAME, NAME))
    if outcome == 'no-chat':
        return ('%s: no chat to send the sticker to. Set TELEGRAM_HOME_CHANNEL or '
                'TELEGRAM_ALLOWED_USERS for your Telegram gateway (or the chat setting).' % NAME)
    if outcome == 'unknown-chat':
        return ('%s: could not tell which Telegram chat this reply goes to, so no sticker was sent '
                'rather than risk sending it to someone else.' % NAME)
    if outcome.startswith('no-such-set'):
        reason = outcome.partition(': ')[2]
        if reason.startswith('could not ask Telegram'):
            return ('%s: %s. No sticker for the next 5 minutes; check that this machine can reach '
                    'the Bot API.' % (NAME, reason))
        return ('%s: %s. Check the set setting (speedy, bit, mochi, or the part after '
                't.me/addstickers/).' % (NAME, reason))
    if outcome == 'no-such-sticker':
        return ('%s: set %r has no sticker whose first emoji is the one for tag %r, so none was '
                'sent.' % (NAME, sticker_set(), tag))
    if outcome == 'ambiguous':
        return ('%s: in set %r two stickers have the first emoji of tag %r, so none was sent.'
                % (NAME, sticker_set(), tag))
    if outcome.startswith(('refused', 'failed')):
        return '%s: sticker %r not sent (%s).' % (NAME, tag, outcome)
    return None


def register(ctx):
    ctx.register_hook('pre_llm_call', on_pre_llm_call)
    ctx.register_hook('transform_llm_output', on_transform_llm_output)
    global _ctx
    _ctx = ctx
    _add_step()
    try:
        if callable(getattr(ctx, 'on_unload', None)):
            ctx.on_unload(_remove_step)
    except Exception:  # noqa: BLE001
        pass
    # ctx.get_config reads the settings of whichever agent is active at the moment of the call, so
    # one reader serves every agent in the process.
    sender.use_config(getattr(ctx, 'get_config', None))
    problems = []
    tags()  # reads the tags setting now, so an unreadable one shows in the load log
    insecure = sender.insecure_api_base()
    if insecure:
        _warn_insecure(insecure)
    if not sender.secret('TELEGRAM_BOT_TOKEN'):
        problems.append('no TELEGRAM_BOT_TOKEN')
    if unpublished():
        problems.append('the %s set is not published yet (pick another with the set setting)' % chosen())
    if problems:
        logger.warning('%s: loaded, but stickers will not send yet: %s.', NAME, '; '.join(problems))
    else:
        logger.info('%s: ready (set %s, tags %s)', NAME, sticker_set(), ', '.join(tags()))


def on_pre_llm_call(session_id: str = '', platform: str = '', sender_id: str = '', **_):
    """Remember who this session is answering. Returns None: nothing is added to the prompt."""
    try:
        if session_id and sender_id and (platform or '').lower() == 'telegram':
            _people[str(session_id)] = str(sender_id)
            while len(_people) > 500:
                _people.pop(next(iter(_people)))
    except Exception:  # noqa: BLE001
        pass
    return None


BUS = 'godspeed_reply_steps_v1'


def _bus():
    return sys.modules.get(BUS)


def reply_plugin_loaded() -> bool:
    """True when godspeed-reply runs the reply steps. Asked at call time, so the order the plugins
    loaded in does not matter. godspeed-reply sets a callable add_step on the bus when its module is
    imported, which does not prove its register() worked or that it belongs to this Hermes profile;
    so, where the context offers has_plugin (current Hermes), it must also say it is loaded. Older
    Hermes has no has_plugin: the bus alone decides."""
    try:
        if not callable(getattr(_bus(), 'add_step', None)):
            return False
        has_plugin = getattr(_ctx, 'has_plugin', None)
        if callable(has_plugin):
            try:
                return bool(has_plugin('godspeed-reply'))
            except Exception:  # noqa: BLE001
                return True
        return True
    except Exception:  # noqa: BLE001
        return False


def _remove_step() -> None:
    """On unload: take this module's step off the bus, if the entry is still ours."""
    try:
        bus = _bus()
        if bus is not None and isinstance(getattr(bus, 'STEPS', None), list):
            bus.STEPS[:] = [s for s in bus.STEPS if not (s[0] == NAME and s[1] is step)]
    except Exception:  # noqa: BLE001
        pass


def _already_sent(session_id, tag) -> bool:
    """True when this tag was sent for this session in the last DEDUPE_SECONDS; else records it."""
    now = time.monotonic()
    for key in [k for k, t in _recent.items() if now - t > DEDUPE_SECONDS]:
        del _recent[key]
    key = (str(session_id), tag)
    if key in _recent:
        return True
    _recent[key] = now
    while len(_recent) > 500:
        _recent.pop(next(iter(_recent)))
    return False


def _add_step() -> None:
    """Add this plugin's step to godspeed-reply's bus, once: a second call replaces the entry."""
    bus = sys.modules.setdefault(BUS, types.ModuleType(BUS))
    bus.__dict__.setdefault('STEPS', [])
    add = getattr(bus, 'add_step', None)
    if callable(add):
        try:
            add(NAME, step)
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning('%s: godspeed-reply add_step failed (%s), adding the step directly', NAME, exc)
    bus.STEPS[:] = [s for s in bus.STEPS if s[0] != NAME] + [(NAME, step)]


def on_transform_llm_output(response_text: str = '', platform: str = '', session_id: str = '',
                            **_):
    """Send the first known sticker tag's sticker, and return the reply with every tag removed.
    Does nothing when godspeed-reply is loaded: its step (below) does the same work there."""
    if reply_plugin_loaded():
        return None
    return _process(response_text, platform, session_id)


def step(text, **hook):
    """The step for godspeed-reply's bus: the same work as the hook, with the text the steps
    before it made. Never raises."""
    try:
        return _process(text, hook.get('platform') or '', hook.get('session_id') or '')
    except Exception as exc:  # noqa: BLE001
        logger.warning('%s: %s', NAME, exc)
        return None


def send_tag(tag, *, platform='telegram', session_id='', chat_id=None, thread_id=None,
             silent=False) -> str:
    """For other plugins: send the current set's sticker for a known tag. Returns what sender.send
    returns ('sent', 'no-token', 'no-chat', 'unknown-chat', 'no-such-set: ...', 'no-such-sticker',
    'ambiguous', 'refused: ...', 'failed: ...'), or 'unknown-tag', 'off: platforms setting' or 'no-such-set: ... not published yet'.
    chat_id sends to that chat; without it the chat is chosen as for a reply (sticker_sender.
    target_chat, using the person session_id is answering).
    thread_id is the forum topic, used with chat_id. Sends nothing, and says 'off: platforms setting', when the
    platforms setting does not include `platform` (as replies, '*' means all; 'none' means nowhere).
    silent=True sends it without a notification (disable_notification); by default the
    sticker notifies. Never raises."""
    try:
        name = str(tag or '').strip().lower()
        known = tags()
        if name not in known:
            return 'unknown-tag'
        if not _platform_allowed(platform):
            return 'off: platforms setting'
        if unpublished():
            return 'no-such-set: the %s set is not published yet' % chosen()
        return sender.send(sticker_set(), known[name], person=_people.get(str(session_id), ''),
                           platform=platform, chat_id=chat_id, silent=bool(silent),
                           thread_id=thread_id)
    except Exception as exc:  # noqa: BLE001
        return 'failed: %s' % exc


def _process(response_text, platform, session_id):
    text = response_text or ''
    found = find_tags(text)
    if not found:
        return None
    try:
        known = tags()
        for tag in found:
            if tag not in known:
                logger.warning('%s: unknown tag [[sticker:%s]] removed (known: %s)',
                               NAME, tag, ', '.join(known))
        wanted = next((t for t in found if t in known), None)
        if wanted:
            if _platform_allowed(platform):
                if _already_sent(session_id, wanted):
                    logger.info('%s: %s already sent for this reply', NAME, wanted)
                elif unpublished():
                    _warn_once('unpublished', '%s: the %s set is not published yet, so no sticker '
                               'was sent. Pick another with the set setting (hermes plugins config %s).',
                               NAME, chosen(), NAME)
                else:
                    insecure = sender.insecure_api_base()
                    if insecure:
                        _warn_insecure(insecure)
                    outcome = sender.send(sticker_set(), known[wanted],
                                          person=_people.get(str(session_id), ''), platform=platform)
                    message = explain(outcome, wanted)
                    if outcome == 'unknown-chat':
                        _warn_once('unknown-chat', message)
                    elif message:
                        logger.warning(message)
                    else:
                        logger.info('%s: %s -> %s', NAME, wanted, outcome)
        cleaned = strip_tags(text)
        # A reply that was nothing but a tag must not come back empty (Hermes would then show
        # the original text, tag included), so it becomes the sticker's emoji.
        return cleaned or (known.get(wanted) if wanted else '') or '✅'
    except Exception as exc:  # noqa: BLE001 - never break the chat over a sticker
        logger.warning('%s: %s', NAME, exc)
        return strip_tags(text) or None
