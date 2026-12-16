"""Tests for the Hermes plugin in hermes-plugin/.

Run from the repository root:

    python -m unittest discover -s tests -v

Nothing here talks to Telegram: every call goes to tests/mock_telegram.py on 127.0.0.1.

The first group loads the plugin the way Hermes does (import the folder, call register(ctx))
with a stand-in for Hermes, so it runs anywhere. The second group (test_hermes_install.py) runs
only where the `hermes` command is installed and uses the real Hermes.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PLUGIN_DIR = os.path.join(ROOT, 'hermes-plugin')
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, 'scripts'))

import pack  # noqa: E402
from mock_telegram import MockTelegram  # noqa: E402

try:
    import agent.secret_scope  # noqa: F401 - Hermes's own, where Hermes is installed
except ImportError:
    # Without Hermes, stand in for the one function the plugin reads secrets through.
    import types
    _agent = types.ModuleType('agent')
    _scope = types.ModuleType('agent.secret_scope')
    _scope.get_secret = lambda name, default=None: os.environ.get(name, default)
    _agent.secret_scope = _scope
    sys.modules['agent'] = _agent
    sys.modules['agent.secret_scope'] = _scope

# The plugin's warnings are checked with assertLogs; keep them out of the test output otherwise.
logging.getLogger().addHandler(logging.NullHandler())

TOKEN = '111111:test-operator-token'
OTHER_TOKEN = '222222:someone-elses-token'
SET = 'speedy_by_OperatorTestBot'
BIT = 'bit_by_OperatorTestBot'
POSES = [tag for tag, _, _ in pack.TAGS]       # the 15 tags, in set order
EMOJI = [emoji for _, emoji, _ in pack.TAGS]   # their first emoji
# A sticker's full emoji list, as a set really carries it: the tag's emoji first, one more after.
FULL = [[e, '\U0001F47B' if i == 0 else '\u2B50'] if i in (0, 14) else [e] for i, e in enumerate(EMOJI)]
ENV_KEYS = ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_HOME_CHANNEL', 'TELEGRAM_HOME_CHANNEL_THREAD_ID',
            'TELEGRAM_ALLOWED_USERS', 'STICKERS_SET', 'STICKERS_TAGS', 'STICKERS_PLATFORMS',
            'STICKERS_CHAT', 'STICKERS_API_BASE', 'HERMES_HOME', 'HERMES_SESSION_PLATFORM',
            'HERMES_SESSION_CHAT_ID', 'HERMES_SESSION_THREAD_ID')

BUS = 'godspeed_reply_steps_v1'
_loaded = 0


def load_plugin():
    """Import hermes-plugin/ as a package, the way Hermes's plugin loader does."""
    global _loaded
    _loaded += 1
    name = 'hermes_plugins_test_%d.hermes_telegram_stickers' % _loaded
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(PLUGIN_DIR, '__init__.py'), submodule_search_locations=[PLUGIN_DIR])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeContext:
    def __init__(self, config=None):
        self.hooks = {}
        self.config = config or {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)


class PluginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tg = MockTelegram({TOKEN: 'OperatorTestBot', OTHER_TOKEN: 'SomeoneElsesBot'})
        cls.tg.add_set(SET, 'Speedy', FULL)
        cls.tg.add_set(BIT, 'Bit', FULL)
        # quiet carries the moon as its SECOND emoji, and there is no night sticker
        cls.tg.add_set('trap_by_OperatorTestBot', 'Trap', [[EMOJI[6], EMOJI[14]]])
        # two stickers share the first emoji of done
        cls.tg.add_set('twins_by_OperatorTestBot', 'Twins', [EMOJI[5], [EMOJI[5], EMOJI[0]]])
        cls.base = cls.tg.start()

    @classmethod
    def tearDownClass(cls):
        cls.tg.stop()

    def setUp(self):
        self.tg.calls.clear()
        self.home = tempfile.TemporaryDirectory()
        env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
        env.update({'HERMES_HOME': self.home.name, 'TELEGRAM_BOT_TOKEN': TOKEN,
                    'TELEGRAM_HOME_CHANNEL': '424242', 'STICKERS_SET': SET,
                    'STICKERS_API_BASE': self.base})
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.bus_patch = mock.patch.dict(sys.modules)   # each test gets its own reply-steps bus
        self.bus_patch.start()
        sys.modules.pop(BUS, None)
        self.plugin = load_plugin()
        self.ctx = FakeContext()
        self.plugin.register(self.ctx)

    def tearDown(self):
        self.bus_patch.stop()
        self.env.stop()
        self.home.cleanup()

    def reply(self, text, platform='telegram', session='s1', person='424242'):
        """A finished reply. A Telegram turn first tells the plugin who it answers (person), the
        way Hermes's pre_llm_call does; person=None leaves the chat unknown."""
        self.plugin._recent.clear()   # each call here is a new reply; the repeat window has its own tests
        if person and platform == 'telegram':
            self.turn_starts(session, person)
        return self.ctx.hooks['transform_llm_output'][0](
            response_text=text, session_id=session, model='m', platform=platform,
            telemetry_schema_version=1)

    def turn_starts(self, session, sender, platform='telegram'):
        return self.ctx.hooks['pre_llm_call'][0](
            session_id=session, task_id='t', turn_id='1', user_message='hi', conversation_history=[],
            is_first_turn=True, model='m', platform=platform, sender_id=sender,
            telemetry_schema_version=1)

    def sent(self):
        return self.tg.calls_to('sendSticker')

    # -- the checks ------------------------------------------------------------------------------
    def test_register_adds_its_two_hooks(self):
        self.assertEqual(sorted(self.ctx.hooks), ['pre_llm_call', 'transform_llm_output'])

    def test_turn_start_adds_nothing_to_the_prompt(self):
        self.assertIsNone(self.turn_starts('s1', '424242'))
        self.assertEqual(self.tg.calls, [])

    def test_person_being_answered_beats_home_channel_and_allowed_users(self):
        # What happens when Hermes runs plugins in a separate process and the gateway's own
        # record of the chat is out of reach: the user the turn started with gets the sticker.
        os.environ['TELEGRAM_ALLOWED_USERS'] = '999001,555'
        self.turn_starts('s-anna', '555')
        self.reply('ok [[sticker:done]]', session='s-anna', person=None)
        self.assertEqual(self.sent()[0]['params']['chat_id'], '555')
        self.tg.calls.clear()
        self.reply('ok [[sticker:done]]', session='s-unknown', person=None)  # nobody remembered
        self.assertEqual(self.sent(), [])

    def test_unknown_chat_on_telegram_sends_nothing_and_says_so_once(self):
        os.environ['TELEGRAM_ALLOWED_USERS'] = '999001'
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('ok [[sticker:done]]', person=None)
            self.reply('again [[sticker:done]]', person=None)
        self.assertEqual(out, 'ok')
        self.assertEqual(self.tg.calls, [])   # not even a lookup: nothing was sent anywhere
        said = [m for m in logs.output if 'could not tell which Telegram chat' in m]
        self.assertEqual(len(said), 1, logs.output)
        self.assertIn('rather than risk sending it to someone else', said[0])

    def test_non_telegram_platforms_still_fall_back_to_the_home_channel(self):
        os.environ['STICKERS_PLATFORMS'] = 'telegram,cron'
        self.reply('ok [[sticker:done]]', platform='cron')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '424242')
        self.tg.calls.clear()
        del os.environ['TELEGRAM_HOME_CHANNEL']
        os.environ['TELEGRAM_ALLOWED_USERS'] = '*, 777'
        self.reply('ok [[sticker:done]]', platform='cron')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '777')

    def test_fixed_chat_wins_even_when_the_chat_is_unknown(self):
        os.environ['STICKERS_CHAT'] = '-100123'
        self.reply('ok [[sticker:done]]', person=None)
        self.assertEqual(self.sent()[0]['params']['chat_id'], '-100123')

    def test_person_is_only_remembered_for_telegram(self):
        self.turn_starts('s-cli', '555', platform='cli')
        os.environ['STICKERS_PLATFORMS'] = 'cli'
        self.reply('ok [[sticker:done]]', session='s-cli', platform='cli')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '424242')   # home channel, not 555

    def test_done_tag_sends_exactly_one_done_sticker_and_disappears(self):
        out = self.reply('The report is in your inbox.\n\n[[sticker:done]]')
        self.assertEqual(out, 'The report is in your inbox.')
        sent = self.sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, POSES.index('done')))
        self.assertEqual(sent[0]['params']['chat_id'], '424242')   # the person answered
        self.assertEqual(sent[0]['bot'], '111111')

    def test_every_speedy_pose_sends_its_own_sticker(self):
        for i, pose in enumerate(POSES):
            self.tg.calls.clear()
            self.assertEqual(self.reply('ok [[sticker:%s]]' % pose), 'ok')
            self.assertEqual([c['params']['sticker'] for c in self.sent()],
                             [self.tg.file_id(TOKEN, SET, i)], pose)

    def test_file_ids_come_from_the_operators_own_bot(self):
        self.reply('first [[sticker:copy]]')
        lookups = self.tg.calls_to('getStickerSet')
        self.assertEqual(len(lookups), 1)
        self.assertEqual(lookups[0]['bot'], '111111')
        self.assertNotIn('222222', self.sent()[0]['params']['sticker'])

    def test_set_is_looked_up_once_then_cached(self):
        self.reply('one [[sticker:done]]')
        self.reply('two [[sticker:done]]')
        self.assertEqual(len(self.tg.calls_to('getStickerSet')), 1)
        self.assertEqual(len(self.sent()), 2)

    def test_unknown_tag_is_removed_without_sending_or_crashing(self):
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('Here you go. [[sticker:banana]]')
        self.assertEqual(out, 'Here you go.')
        self.assertEqual(self.sent(), [])
        self.assertIn('unknown tag [[sticker:banana]]', '\n'.join(logs.output))

    def test_several_tags_send_one_sticker_and_all_tags_go(self):
        out = self.reply('[[sticker:onit]] Working.\n[[sticker:wat]]\nDone now. [[sticker:done]]')
        self.assertNotIn('[[', out)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, 1))

    def test_missing_token_strips_tag_and_says_so_plainly(self):
        del os.environ['TELEGRAM_BOT_TOKEN']
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('All set. [[sticker:done]]')
        self.assertEqual(out, 'All set.')
        self.assertEqual(self.tg.calls, [])
        self.assertIn('no Telegram bot token', '\n'.join(logs.output))
        self.assertIn('TELEGRAM_BOT_TOKEN', '\n'.join(logs.output))

    def test_missing_chat_strips_tag_and_says_so_plainly(self):
        del os.environ['TELEGRAM_HOME_CHANNEL']
        os.environ['STICKERS_PLATFORMS'] = 'cron'
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('All set. [[sticker:done]]', platform='cron')
        self.assertEqual(out, 'All set.')
        self.assertEqual(self.sent(), [])
        self.assertIn('no chat to send the sticker to', '\n'.join(logs.output))

    def test_register_warns_when_token_is_missing(self):
        del os.environ['TELEGRAM_BOT_TOKEN']
        with self.assertLogs(level=logging.WARNING) as logs:
            load_plugin().register(FakeContext())
        self.assertIn('no TELEGRAM_BOT_TOKEN', '\n'.join(logs.output))

    def test_never_reads_the_dotenv_file_itself(self):
        # Hermes puts .env values where plugins may read them; the plugin does not open the file.
        del os.environ['TELEGRAM_BOT_TOKEN']
        with open(os.path.join(self.home.name, '.env'), 'w', encoding='utf-8') as fh:
            fh.write('# hermes\nTELEGRAM_BOT_TOKEN="%s"\n' % TOKEN)
        with self.assertLogs(level=logging.WARNING) as logs:
            self.reply('ok [[sticker:done]]')
        self.assertIn('no Telegram bot token', chr(10).join(logs.output))
        self.assertEqual(self.tg.calls, [])

    def test_a_ctx_without_get_config_still_loads_the_hooks(self):
        class Bare:
            def __init__(self):
                self.hooks = {}

            def register_hook(self, name, callback):
                self.hooks[name] = callback

        ctx = Bare()
        self.plugin.register(ctx)
        self.assertEqual(sorted(ctx.hooks), ['pre_llm_call', 'transform_llm_output'])
        self.reply('ok [[sticker:done]]')   # the legacy environment names still apply
        self.assertEqual(len(self.sent()), 1)

    def test_settings_come_from_the_plugin_config(self):
        for name in ('STICKERS_SET', 'STICKERS_API_BASE'):
            del os.environ[name]
        self.ctx.config.update({'set': BIT, 'api_base': self.base, 'chat': '-100777'})
        self.plugin.register(self.ctx)
        self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '-100777')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, BIT, 5))

    def test_config_beats_the_legacy_environment_name(self):
        self.ctx.config['set'] = BIT   # the environment still says SET (speedy)
        self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, BIT, 5))

    def test_empty_config_falls_back_to_the_legacy_environment_name(self):
        self.ctx.config['set'] = '  '
        self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, 5))

    def test_falls_back_to_first_allowed_user(self):
        del os.environ['TELEGRAM_HOME_CHANNEL']
        os.environ['TELEGRAM_ALLOWED_USERS'] = '*, someone, 777, 888'
        os.environ['STICKERS_PLATFORMS'] = 'cron'
        self.reply('ok [[sticker:done]]', platform='cron')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '777')

    def test_unknown_set_is_reported_not_raised(self):
        os.environ['STICKERS_SET'] = 'nope_by_OperatorTestBot'
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('ok [[sticker:done]]')
        self.assertEqual(out, 'ok')
        self.assertIn('no sticker set', '\n'.join(logs.output))
        self.assertIn('STICKERSET_INVALID', '\n'.join(logs.output))

    def test_unpublished_set_does_not_call_telegram(self):
        os.environ['STICKERS_SET'] = 'bit'
        self.plugin.SETS['bit'] = 'bit_by_<BOT>'  # as shipped before publish-set.sh fills it in
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('ok [[sticker:done]]')
        self.assertEqual(out, 'ok')
        self.assertEqual(self.tg.calls, [])
        self.assertIn('the bit set is not published yet', '\n'.join(logs.output))

    def test_register_says_when_the_chosen_set_is_not_published(self):
        os.environ['STICKERS_SET'] = 'mochi'
        plugin = load_plugin()
        plugin.SETS['mochi'] = 'mochi_by_<BOT>'
        with self.assertLogs(level=logging.WARNING) as logs:
            plugin.register(FakeContext())
        self.assertIn('the mochi set is not published yet', '\n'.join(logs.output))

    def test_set_chosen_by_short_name(self):
        self.plugin.SETS['bit'] = BIT
        os.environ['STICKERS_SET'] = 'Bit'
        self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, BIT, 5))

    def test_speedy_is_the_default(self):
        del os.environ['STICKERS_SET']
        self.plugin.SETS['speedy'] = SET
        self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, 5))
        self.assertEqual(self.plugin.DEFAULT, 'speedy')

    def test_plugin_tags_are_the_repository_tags(self):
        # The plugin is installed on its own, so it carries its own copy; it must match.
        self.assertEqual(list(self.plugin.TAGS.items()), [(t, e) for t, e, _ in pack.TAGS])
        self.assertEqual(sorted(self.plugin.SETS), ['bit', 'mochi', 'speedy'])
        self.assertLessEqual(set(pack.all_packs()), set(self.plugin.SETS))

    def test_only_the_first_emoji_finds_a_sticker(self):
        os.environ['STICKERS_SET'] = 'trap_by_OperatorTestBot'
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('Sleep well. [[sticker:night]]')
        self.assertEqual(out, 'Sleep well.')
        self.assertEqual(self.sent(), [])
        self.assertIn("has no sticker whose first emoji is the one for tag 'night'", '\n'.join(logs.output))

    def test_two_stickers_with_one_first_emoji_send_nothing(self):
        os.environ['STICKERS_SET'] = 'twins_by_OperatorTestBot'
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('Done. [[sticker:done]]')
        self.assertEqual(out, 'Done.')
        self.assertEqual(self.sent(), [])
        self.assertIn("two stickers have the first emoji of tag 'done'", '\n'.join(logs.output))
        self.tg.calls.clear()
        self.reply('Hi. [[sticker:today]]')  # the second twin's other emoji does not count either
        self.assertEqual(self.sent(), [])

    def test_other_platforms_only_strip_the_tag(self):
        self.assertEqual(self.reply('ok [[sticker:done]]', platform='cli'), 'ok')
        self.assertEqual(self.sent(), [])

    def test_platform_list_can_be_widened(self):
        os.environ['STICKERS_PLATFORMS'] = 'telegram,cron'
        self.reply('ok [[sticker:done]]', platform='cron')
        self.assertEqual(len(self.sent()), 1)

    def test_reply_without_tag_is_left_alone(self):
        self.assertIsNone(self.reply('Just words.'))
        self.assertEqual(self.tg.calls, [])

    def test_tag_only_reply_becomes_the_emoji(self):
        self.assertEqual(self.reply('[[sticker:done]]'), '\U0001FAE1')
        self.assertEqual(len(self.sent()), 1)

    def test_tag_in_backticks_and_odd_spacing_is_removed(self):
        self.assertEqual(self.reply('Done. `[[ sticker: DONE ]]`'), 'Done.')
        self.assertEqual(len(self.sent()), 1)

    def test_custom_tags_for_your_own_set(self):
        os.environ['STICKERS_TAGS'] = 'yay=\U0001FAE1,hmm=\U0001F4E1'
        self.reply('ok [[sticker:yay]]')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, 5))
        self.tg.calls.clear()
        self.reply('ok [[sticker:done]]')  # the Speedy names are replaced, not added to
        self.assertEqual(self.sent(), [])

    def test_fixed_chat_overrides_home_channel(self):
        os.environ['STICKERS_CHAT'] = '-100123'
        self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '-100123')

    def test_sticker_is_silent(self):
        self.reply('ok [[sticker:done]]')
        self.assertIs(self.sent()[0]['params']['disable_notification'], True)

    def test_telegram_down_never_breaks_the_reply_or_leaks_the_token(self):
        os.environ['STICKERS_API_BASE'] = 'http://127.0.0.1:9'  # nothing listens there
        with self.assertLogs(level=logging.WARNING) as logs:
            out = self.reply('ok [[sticker:done]]')
        self.assertEqual(out, 'ok')
        self.assertNotIn(TOKEN, '\n'.join(logs.output))
        self.assertNotIn('test-operator-token', '\n'.join(logs.output))

    def test_bad_api_base_error_does_not_leak_the_token(self):
        os.environ['STICKERS_API_BASE'] = 'htp:/broken'
        with self.assertLogs(level=logging.WARNING) as logs:
            self.reply('ok [[sticker:done]]')
        self.assertNotIn('test-operator-token', '\n'.join(logs.output))

    # -- strip_tags keeps what it did not touch ---------------------------------------------------
    def test_a_tag_does_not_collapse_spacing_elsewhere(self):
        code = 'def a():\n    pass\n\n\ndef b():\n    pass'
        self.assertEqual(self.reply(code + '\n\n[[sticker:done]]'), code)

    def test_blank_lines_around_a_tag_only_line_shrink_to_one(self):
        self.assertEqual(self.reply('One.\n\n[[sticker:onit]]\n\n\nTwo.'), 'One.\n\nTwo.')
        self.assertEqual(self.reply('One.\n[[sticker:onit]]\nTwo.'), 'One.\nTwo.')
        self.assertEqual(self.reply('  [[sticker:onit]] Working.\n\n\n\nEnd.'), 'Working.\n\n\n\nEnd.')

    # -- fenced code is shown, not obeyed ----------------------------------------------------------
    def test_a_tag_inside_a_code_fence_is_neither_sent_nor_removed(self):
        text = 'Write this at the end:\n```\nend your reply with [[sticker:done]]\n```\nThat is all.'
        self.assertIsNone(self.reply(text))
        self.assertEqual(self.tg.calls, [])
        text = 'Example:\n~~~md\n[[sticker:done]]\n~~~\nNow for real. [[sticker:ok]]'
        out = self.reply(text)
        self.assertEqual(out, 'Example:\n~~~md\n[[sticker:done]]\n~~~\nNow for real.')
        self.assertEqual([c['params']['sticker'] for c in self.sent()],
                         [self.tg.file_id(TOKEN, SET, POSES.index('ok'))])

    def test_inline_backticks_do_not_make_a_fence(self):
        self.assertEqual(self.reply('Use `[[sticker:done]]` to say done.'), 'Use to say done.')
        self.assertEqual(len(self.sent()), 1)

    # -- the sticker cache -------------------------------------------------------------------------
    def test_a_refusal_that_is_not_about_the_file_keeps_the_cache(self):
        self.tg.sticker_refusals.append('chat not found')
        with self.assertLogs(level=logging.WARNING) as logs:
            self.reply('one [[sticker:done]]')
        self.assertIn('chat not found', '\n'.join(logs.output))
        self.reply('two [[sticker:done]]')
        self.assertEqual(len(self.tg.calls_to('getStickerSet')), 1)
        self.assertEqual(len(self.sent()), 2)

    def test_a_stale_file_id_refreshes_the_set_and_retries_once(self):
        self.tg.sticker_refusals.append('wrong remote file identifier specified')
        self.reply('one [[sticker:done]]')
        self.assertEqual(len(self.tg.calls_to('getStickerSet')), 2)
        self.assertEqual(len(self.sent()), 2)   # refused, then sent
        self.tg.calls.clear()
        self.tg.sticker_refusals.extend(['wrong file identifier', 'wrong file identifier'])
        with self.assertLogs(level=logging.WARNING):
            self.reply('two [[sticker:done]]')
        self.assertEqual(len(self.sent()), 2)   # one retry, not a loop

    def test_no_retry_once_the_time_budget_is_spent(self):
        self.tg.sticker_refusals.append('wrong file identifier')
        self.plugin.sender.BUDGET = 0
        with self.assertLogs(level=logging.WARNING):
            self.reply('one [[sticker:done]]')
        self.assertEqual(len(self.tg.calls_to('getStickerSet')), 1)
        self.assertEqual(len(self.sent()), 1)

    def test_a_failed_set_lookup_is_remembered_for_five_minutes(self):
        os.environ['STICKERS_SET'] = 'nope_by_OperatorTestBot'
        with self.assertLogs(level=logging.WARNING) as logs:
            self.reply('one [[sticker:done]]')
            self.reply('two [[sticker:done]]')
        self.assertEqual(len(self.tg.calls_to('getStickerSet')), 1)
        self.assertEqual(len([m for m in logs.output if 'STICKERSET_INVALID' in m]), 2)  # same outcome
        real = self.plugin.sender.time.monotonic
        with mock.patch.object(self.plugin.sender.time, 'monotonic', lambda: real() + 301):
            with self.assertLogs(level=logging.WARNING):
                self.reply('three [[sticker:done]]')
        self.assertEqual(len(self.tg.calls_to('getStickerSet')), 2)

    def test_unreachable_telegram_is_remembered_too(self):
        os.environ['STICKERS_API_BASE'] = 'http://127.0.0.1:9'
        with self.assertLogs(level=logging.WARNING) as logs:
            with mock.patch.object(self.plugin.sender, '_call', side_effect=OSError('down')) as call:
                self.reply('one [[sticker:done]]')
                self.reply('two [[sticker:done]]')
        self.assertEqual(call.call_count, 1)
        self.assertIn('could not ask Telegram', '\n'.join(logs.output))
        self.assertIn('can reach the Bot API', '\n'.join(logs.output))
        self.assertNotIn('Check the set setting', '\n'.join(logs.output))

    def test_the_cache_is_keyed_by_the_bot_id_and_reset_clears_both_caches(self):
        sender = self.plugin.sender
        self.reply('one [[sticker:done]]')
        self.assertEqual(list(sender._sets), [('111111', SET)])
        os.environ['STICKERS_SET'] = 'nope_by_OperatorTestBot'
        with self.assertLogs(level=logging.WARNING):
            self.reply('two [[sticker:done]]')
        self.assertEqual(list(sender._failed), [('111111', 'nope_by_OperatorTestBot')])
        sender.reset_cache()
        self.assertEqual((sender._sets, sender._failed), ({}, {}))

    # -- settings written by hand ------------------------------------------------------------------
    def test_a_list_for_platforms_and_a_mapping_for_tags_are_read(self):
        self.ctx.config.update({'platforms': ['telegram', 'cron'],
                                'tags': {'yay': '\U0001FAE1', 'hmm': '\U0001F4E1'}})
        self.reply('ok [[sticker:yay]]', platform='cron')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, 5))

    def test_unreadable_tag_pairs_are_named_once(self):
        os.environ['STICKERS_TAGS'] = 'yay=\U0001FAE1,broken,=\U0001F4E1,two words=\U0001F4E1,ok='
        with self.assertLogs(level=logging.WARNING) as logs:
            self.assertEqual(list(self.plugin.tags()), ['yay'])
            self.plugin.tags()
        said = [m for m in logs.output if 'ignored' in m]
        self.assertEqual(len(said), 1, logs.output)
        for part in ('broken', 'two words=', 'ok='):
            self.assertIn(part, said[0])

    def test_no_usable_custom_tag_is_said_once_and_every_tag_goes(self):
        os.environ['STICKERS_TAGS'] = 'nonsense'
        with self.assertLogs(level=logging.WARNING) as logs:
            self.plugin.register(self.ctx)   # shows in the load log
            self.assertEqual(self.reply('ok [[sticker:done]]'), 'ok')
            self.reply('ok [[sticker:done]]')
        self.assertEqual(self.sent(), [])
        said = [m for m in logs.output if 'no usable tag' in m]
        self.assertEqual(len(said), 1, logs.output)
        self.assertIn('every sticker tag will be removed', said[0])

    # -- the bot token must not travel in clear text -----------------------------------------------
    def test_plain_http_to_another_machine_is_warned_about_never_the_token(self):
        os.environ['STICKERS_API_BASE'] = 'http://192.168.1.20:8081'
        with self.assertLogs(level=logging.WARNING) as logs:
            self.plugin.register(self.ctx)
            self.reply('ok [[sticker:done]]')
            self.reply('ok [[sticker:done]]')
        said = [m for m in logs.output if 'travels unencrypted' in m]
        self.assertEqual(len(said), 1, logs.output)   # once, at register; use is the same process
        self.assertIn('api_base http://192.168.1.20:8081 is plain http to another machine', said[0])
        self.assertNotIn('test-operator-token', '\n'.join(logs.output))

    def test_the_warning_also_comes_at_first_use_when_register_did_not_see_it(self):
        os.environ['STICKERS_API_BASE'] = 'http://bots.example.com'
        with self.assertLogs(level=logging.WARNING) as logs:
            self.reply('ok [[sticker:done]]')
        self.assertTrue(any('travels unencrypted' in m for m in logs.output))

    def test_loopback_http_and_https_are_silent(self):
        sender = self.plugin.sender
        for base in (self.base, 'http://localhost:8081', 'http://[::1]:8081', 'http://127.5.5.5',
                     'https://bots.example.com', 'https://api.telegram.org'):
            os.environ['STICKERS_API_BASE'] = base
            self.assertEqual(sender.insecure_api_base(), '', base)
        os.environ['STICKERS_API_BASE'] = 'http://10.0.0.5:8081'
        self.assertEqual(sender.insecure_api_base(), 'http://10.0.0.5:8081')

    # -- composing with godspeed-reply, and send_tag for other plugins ----------------------------
    def reply_plugin(self):
        """What godspeed-reply does when it loads: the bus module, its STEPS and a callable add_step
        that replaces by name."""
        import types
        bus = sys.modules.setdefault(BUS, types.ModuleType(BUS))
        bus.__dict__.setdefault('STEPS', [])

        def add_step(name, fn):
            bus.STEPS[:] = [s for s in bus.STEPS if s[0] != name] + [(name, fn)]
        bus.add_step = add_step
        return bus

    def mine(self):
        return [fn for name, fn in sys.modules[BUS].STEPS if name == 'hermes-telegram-stickers']

    def run_step(self, text, platform='telegram', session='s1'):
        self.turn_starts(session, '424242')
        return self.mine()[0](text, session_id=session, platform=platform, model='m', turn_id='1')

    def test_hook_defers_to_godspeed_reply(self):
        self.reply_plugin()
        self.assertIsNone(self.reply('ok [[sticker:done]]'))
        self.assertEqual(self.sent(), [])

    def test_step_sends_once_and_strips(self):
        self.reply_plugin()
        self.plugin.register(self.ctx)
        out = self.run_step('All set.\n\n[[sticker:done]]')
        self.assertEqual(out, 'All set.')
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.sent()[0]['params']['chat_id'], '424242')

    def test_step_keeps_a_tag_only_reply_non_empty_and_leaves_plain_text_alone(self):
        self.assertEqual(self.run_step('[[sticker:done]]'), EMOJI[POSES.index('done')])
        self.assertIsNone(self.run_step('no tag here'))

    def test_step_never_raises_and_respects_platforms(self):
        self.assertIsNone(self.mine()[0](None, platform=None))
        self.assertEqual(self.run_step('hi [[sticker:done]]', platform='cli'), 'hi')
        self.assertEqual(self.sent(), [])

    def test_without_godspeed_reply_the_hook_works_as_before(self):
        self.assertEqual(self.reply('ok [[sticker:done]]'), 'ok')
        self.assertEqual(len(self.sent()), 1)

    def test_register_twice_leaves_one_step(self):
        self.plugin.register(self.ctx)
        self.plugin.register(self.ctx)
        self.assertEqual(len(self.mine()), 1)
        self.reply_plugin()
        self.plugin.register(self.ctx)
        self.assertEqual(len(self.mine()), 1)

    def test_load_order_this_plugin_first(self):
        # setUp already registered us and created the bus; godspeed-reply then arrives
        self.assertEqual(len(self.mine()), 1)
        self.reply_plugin()
        self.assertEqual(len(self.mine()), 1)               # the step is still there
        self.assertIsNone(self.reply('ok [[sticker:done]]'))  # and the hook now defers

    def test_load_order_godspeed_reply_first(self):
        sys.modules.pop(BUS, None)
        self.reply_plugin()
        self.plugin.register(FakeContext())
        self.assertEqual(len(self.mine()), 1)
        self.assertIsNone(self.reply('ok [[sticker:done]]'))

    def test_send_tag_to_a_given_chat(self):
        self.assertEqual(self.plugin.send_tag('copy', chat_id='-100777'), 'sent')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '-100777')
        self.assertEqual(self.sent()[0]['params']['sticker'], self.tg.file_id(TOKEN, SET, POSES.index('copy')))

    def test_send_tag_without_chat_picks_the_chat_like_a_reply(self):
        self.turn_starts('s-anna', '555')
        self.assertEqual(self.plugin.send_tag('Morning', session_id='s-anna'), 'sent')
        self.assertEqual(self.sent()[0]['params']['chat_id'], '555')
        self.tg.calls.clear()
        os.environ['STICKERS_PLATFORMS'] = 'telegram,cron'
        self.assertEqual(self.plugin.send_tag('morning', platform='cron'), 'sent')   # home channel
        self.assertEqual(self.sent()[0]['params']['chat_id'], '424242')
        self.assertEqual(self.plugin.send_tag('morning'), 'unknown-chat')

    def test_send_tag_notification_only_when_not_silent(self):
        self.plugin.send_tag('copy', chat_id='1')
        self.assertNotIn('disable_notification', self.sent()[0]['params'])
        self.tg.calls.clear()
        self.plugin.send_tag('copy', chat_id='1', silent=True)
        self.assertTrue(self.sent()[0]['params']['disable_notification'])

    def test_send_tag_unknown_tag_and_unpublished_set(self):
        self.assertEqual(self.plugin.send_tag('nonsense', chat_id='1'), 'unknown-tag')
        self.assertEqual(self.plugin.send_tag(None), 'unknown-tag')
        self.assertEqual(self.sent(), [])
        os.environ['STICKERS_SET'] = 'x_by_<bot>'
        self.assertTrue(self.plugin.send_tag('done', chat_id='1').startswith('no-such-set'))
        self.assertEqual(self.sent(), [])

    # -- review round: one send per reply, has_plugin, unload, platforms, threads ------------------
    def test_step_run_two_and_three_times_for_one_reply_sends_once(self):
        self.reply_plugin()
        self.plugin.register(self.ctx)
        for _ in range(3):
            self.assertEqual(self.run_step('All set. [[sticker:done]]'), 'All set.')
        self.assertEqual(len(self.sent()), 1)

    def test_new_reply_after_the_window_and_other_sessions_send_again(self):
        self.run_step('a [[sticker:done]]')
        self.run_step('a [[sticker:done]]', session='s2')
        self.assertEqual(len(self.sent()), 2)
        with mock.patch.object(self.plugin.time, 'monotonic', return_value=self.plugin.time.monotonic() + 31):
            self.run_step('b [[sticker:done]]')
        self.assertEqual(len(self.sent()), 3)

    def test_recent_memory_stays_bounded(self):
        for i in range(600):
            self.plugin._already_sent('s%d' % i, 'done')
        self.assertLessEqual(len(self.plugin._recent), 500)

    def test_hook_defers_only_when_has_plugin_agrees(self):
        self.reply_plugin()
        ctx = FakeContext()
        ctx.has_plugin = lambda name: False     # godspeed-reply's register() did not succeed
        self.plugin.register(ctx)
        self.assertEqual(self.reply('ok [[sticker:done]]'), 'ok')
        self.tg.calls.clear()
        ctx.has_plugin = lambda name: name == 'godspeed-reply'
        self.assertIsNone(self.reply('ok [[sticker:done]]', session='s9'))
        def boom(name):
            raise RuntimeError('x')
        ctx.has_plugin = boom
        self.assertIsNone(self.reply('ok [[sticker:done]]', session='s10'))   # falls back to the bus

    def test_unload_removes_only_our_step(self):
        callbacks = []
        ctx = FakeContext()
        ctx.on_unload = callbacks.append
        self.plugin.register(ctx)
        self.assertEqual(len(callbacks), 1)
        bus = sys.modules[BUS]
        bus.STEPS.append(('other', lambda t, **h: None))
        callbacks[0]()
        self.assertEqual([n for n, _ in bus.STEPS], ['other'])
        self.plugin.register(ctx)
        bus.STEPS[:] = [('hermes-telegram-stickers', lambda t, **h: None)]   # someone else's entry
        callbacks[-1]()
        self.assertEqual(len(bus.STEPS), 1)

    def test_send_tag_respects_the_platforms_setting(self):
        os.environ['STICKERS_PLATFORMS'] = 'none'
        self.assertEqual(self.plugin.send_tag('done', chat_id='1'), 'off: platforms setting')
        os.environ['STICKERS_PLATFORMS'] = 'cron'
        self.assertEqual(self.plugin.send_tag('done', chat_id='1'), 'off: platforms setting')
        self.assertEqual(self.plugin.send_tag('done', chat_id='1', platform='cron'), 'sent')
        os.environ['STICKERS_PLATFORMS'] = '*'
        self.assertEqual(self.plugin.send_tag('done', chat_id='1', platform='cli'), 'sent')
        os.environ['STICKERS_PLATFORMS'] = ''
        self.assertEqual(self.plugin.send_tag('done', chat_id='1'), 'sent')   # empty = default telegram
        os.environ['STICKERS_PLATFORMS'] = 'none'
        self.assertEqual(self.reply('ok [[sticker:done]]', session='s-none'), 'ok')   # replies too
        self.assertEqual(len(self.sent()), 3)

    def test_send_tag_thread(self):
        self.plugin.send_tag('done', chat_id='-100', thread_id='7')
        self.assertEqual(self.sent()[0]['params']['message_thread_id'], '7')
        self.tg.calls.clear()
        self.plugin.send_tag('done', chat_id='-100')
        self.assertNotIn('message_thread_id', self.sent()[0]['params'])


if __name__ == '__main__':
    unittest.main()
