# hermes-telegram-stickers, the Hermes plugin

Lets your Hermes agent send a Telegram sticker to the person it is talking to. The agent ends a
reply with a tag such as `[[sticker:done]]`; just before the reply goes out, the plugin sends the
matching sticker through your bot and removes the tag. The person sees the sticker and the
words, never the tag.

## Install

You need Hermes 0.21.7 or newer (tested on 0.21.7 and 1.0.0), with a gateway that already talks to you on Telegram.
The plugin is in the [Hermes plugin store](https://hermesagent.com/marketplace/hermes-telegram-stickers),
so it installs by name:

```sh
hermes plugins install hermes-telegram-stickers --enable
hermes gateway restart
```

That installs the version the store reviewed, and `hermes plugins update hermes-telegram-stickers`
brings the next reviewed one. To run the newest code from this repository instead, install it by
its address: `hermes plugins install MichaelZelbel/hermes-telegram-stickers/hermes-plugin --enable`.

Or by hand: copy this folder to `~/.hermes/plugins/hermes-telegram-stickers`, then run
`hermes plugins enable hermes-telegram-stickers` and `hermes gateway restart`. Hermes only loads
plugins you have enabled.

`hermes plugins list` should now show `hermes-telegram-stickers` as enabled.

## Tell your agent when to send one

Add a line or two to your agent's instructions, for example in `~/.hermes/SOUL.md`:

> When you finish something I asked for, end your reply with `[[sticker:done]]`.
> When you need my yes on something, end it with `[[sticker:copy]]`.

Every tag and what it means is listed in the [main README](../README.md#the-tags).

## What it does exactly

- It sends one sticker per reply: the first tag it knows. Every tag is removed, known or not.
  Only the tags are touched: the rest of the reply, spacing included, stays as written. A tag
  inside a fenced code block (``` or ~~~) is shown as written and sends nothing, so your agent can
  explain how the tags work.
- The sticker goes to the chat the reply goes to, silently (the words that follow make the
  sound). Outside a Telegram chat, for example in `hermes chat` on the command line, the tag is
  only removed.
- On a Telegram turn it never guesses where to send: if it cannot tell which chat the reply goes
  to, no sticker is sent and the gateway log says so once.
- It finds the sticker through your own bot: the first time, it asks Telegram for the whole set
  with your bot's token and remembers the ids. Telegram gives every bot its own ids, so ids from
  someone else's bot would not work.
- It matches a tag to the sticker whose first emoji is that tag's emoji, and to nothing else. If
  two stickers in a set have the same first emoji, it sends neither.
- It uses the `TELEGRAM_BOT_TOKEN` your Telegram gateway already has. It asks Hermes for the
  token (`agent.secret_scope.get_secret`) and never opens a `.env` file itself. If no chat is
  known on a turn that is not a Telegram one (a scheduled job delivering to Telegram, for example),
  it falls back to `TELEGRAM_HOME_CHANNEL`, then to the first user in `TELEGRAM_ALLOWED_USERS`,
  both also read through Hermes.
- If something is missing (no token, no chat, a set that does not exist), the reply still goes
  out without the tag, and the gateway log says in one sentence what to fix.
- Known limitation: under `plugins.isolation: host` the plugin only learns who asked, not the
  chat. In a group chat the sticker therefore goes to that person's private chat with the bot
  (they must have started it). In-process, the default, it follows the group.
- A set that cannot be found (or Telegram being unreachable) is remembered for 5 minutes, so
  every tagged reply does not wait and log again. If Telegram says a sticker's file id is stale
  (the set was republished), the plugin reloads the set and tries that sticker once more, within
  12 seconds in all. Any other refusal, such as a chat that blocked the bot, keeps what it knows.
- With streaming switched on, the tag can show for a moment until Hermes replaces the message
  with the final text.

## For other plugin authors

Inside Godspeed Mission Control the plugin `godspeed-reply` is the only one that changes a reply,
because Hermes keeps just the first replacement when several plugins register
`transform_llm_output`. So when `godspeed-reply` is loaded, this plugin's hook does nothing (it
checks at the moment of each reply, so load order does not matter) and the plugin adds a step
named `hermes-telegram-stickers` to the `godspeed_reply_steps_v1` bus, once, replacing any
entry of that name; it is always added. The plugin's own hook stays registered but stands aside
while `godspeed-reply` is loaded (and, where Hermes offers `has_plugin`, says so). The step is `step(text, **hook)` with `hook` carrying `session_id`,
`platform` and `model` (Hermes passes `transform_llm_output` only `response_text`, `session_id`,
`model` and `platform`, so there is no turn id). It sends the first known tag's sticker, removes every tag, and
never returns an empty reply. Because `godspeed-reply` may run its steps more than once for one
reply, the same tag in the same session within 30 seconds is sent once; later runs still remove
the tag. The step leaves the bus when the plugin unloads. Without `godspeed-reply`, nothing changes.

To send a sticker from your own plugin, find this module (a module in `sys.modules` whose `NAME`
is `hermes-telegram-stickers` and which has a callable `strip_tags` and a callable `send_tag`; 2.1.x modules have the first two but
not `send_tag`) and call:

```python
send_tag(tag, *, platform='telegram', session_id='', chat_id=None, thread_id=None,
         silent=False) -> str
```

It sends the current set's sticker for a known tag, for example `copy` beside a yes/no question or
`morning` with a morning brief. With `silent=True` the sticker goes out without a notification, so a sticker sent just before a question does not make the phone buzz twice. With `chat_id` it goes to that chat, and `thread_id` (a forum topic) is used with it. Without it, the chat is chosen
as for a reply: the `chat` setting, else the chat being answered, else the person `session_id` is
answering, else (off Telegram) the home channel. It returns the same words as the sender
(`sent`, `no-token`, `no-chat`, `unknown-chat`, `no-such-set: ...`, `no-such-sticker`, `ambiguous`,
`refused: ...`, `failed: ...`), `unknown-tag` for a tag the plugin does not know, `off: platforms setting` when the `platforms`
setting does not include `platform` (the same rule as replies; `none` sends nowhere), and
`no-such-set: ...` for a set that is not published. It never raises.

Known limit: if Hermes skips `godspeed-reply`'s own hook (its 30-second limit), this plugin stands
aside for that reply, so the tag can show; the reply transformer that runs the steps owns that budget.

## Settings

All optional. Run `hermes plugins config hermes-telegram-stickers`, change what you want, and
restart the gateway. (Or set them in `config.yaml` under
`plugins.entries.hermes-telegram-stickers.settings`.)

- `set`: which stickers to send. `speedy` (the default), `bit`, `mochi`, or the name of any
  Telegram sticker set, the part after `t.me/addstickers/`.
- `tags`: your own tags for your own set, as `tag=emoji` pairs: `yay=🎉,hmm=🤔`. Each emoji must
  be the first emoji of that sticker in the set. A tag is letters, digits, `_` or `-`. This
  replaces the built-in tags. A part the plugin cannot read is named once in the gateway log; if
  none is usable, every tag is only removed.
- `platforms`: where a tag sends a sticker. Default `telegram`. Add `cron` if your scheduled jobs
  deliver to Telegram, use `*` for everywhere, or `none` to send nowhere (an empty value means the default). Written in `config.yaml`, a list works too:
  `[telegram, cron]`.
- `chat`: always send stickers to this chat id.
- `api_base`: the Bot API address, if you run your own Bot API server. Default
  `https://api.telegram.org`. Plain `http://` to another machine sends your bot token
  unencrypted; the plugin warns once in the log. Use `https`, or a server on the same machine.

Coming from version 2.0? You set these as `STICKERS_SET`, `STICKERS_TAGS`, `STICKERS_PLATFORMS`,
`STICKERS_CHAT` and `STICKERS_API_BASE` in `~/.hermes/.env`. Those still work, but only for a
setting you have left empty above, so nothing needs to change. Move them when you like.

## What to know before you install it

- **Network:** it calls only the Telegram Bot API, `https://api.telegram.org` or your `api_base`,
  with your bot's token: `getStickerSet` once per set (the ids are kept in memory) and
  `sendSticker` for each tag. Each call times out after 5 seconds.
- **Files:** it reads nothing outside its own folder and writes no files of its own (Python keeps
  its usual `__pycache__` next to the code).
- **Hooks:** `pre_llm_call` only notes which Telegram user a turn answers, and adds nothing to
  the prompt. `transform_llm_output` sends the sticker and removes the tags from the reply.
- **Secrets:** it needs `TELEGRAM_BOT_TOKEN` (and reads the gateway's chat ids), through Hermes.
  The token goes only to the Bot API address above and is left out of every log line.
- **No** shell commands, background processes, telemetry or self-update.

## Tests

From the repository root: `python3 -m unittest discover -s tests -v`. Run with a Python that can
import Hermes, this also installs the plugin into a throwaway Hermes home and runs a real gateway
against a stand-in for Telegram on your machine. Nothing reaches Telegram.
