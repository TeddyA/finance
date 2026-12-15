# Signal bot setup (signal-cli)

How to register the dedicated bot number so the pipeline can send advice to the owner on Signal.
No personal data in this file. Use placeholders: `BOT` is the bot number, `OWNER` is the owner's own number, both in international format (for example `+33...`).

## Rules

- The bot number must be **dedicated**. Registering signal-cli on a number that already runs the Signal app logs that app out.
- The bot only **sends** to the owner's number. It never answers incoming messages.
- Never commit the signal-cli data directory, the captcha token, or verification codes.
- A test message is a real send. Get the owner's go-ahead before the first one.

## 1. Install (done once)

signal-cli 0.14.11, native Linux build, no Java needed. Installed at `~/.local/bin/signal-cli`.

`~/.local/bin` is **not** on PATH here. Use the full path, or run `export PATH=$HOME/.local/bin:$PATH`. The pipeline's notifier looks in `~/.local/bin` as well, so it works without PATH changes.

To reinstall: download `signal-cli-<version>-Linux-native.tar.gz` from https://github.com/AsamK/signal-cli/releases, check its SHA-256 against the digest GitHub shows for the asset, extract, and copy `signal-cli` to `~/.local/bin/` with mode 755. (The `Linux-client` tarball is only a daemon client and is not enough.)

## 2. Register the bot number

The owner provides the captcha and the SMS code. The agent cannot do these steps alone.

1. **Captcha.** Open https://signalcaptchas.org/registration/generate.html in a browser, solve it, and copy the `signalcaptcha://...` link it offers. It expires within minutes and works once.
2. **Start registration** with the token (everything after `signalcaptcha://`):

   ```sh
   ~/.local/bin/signal-cli -a BOT register --captcha "<token>"
   ```

   Add `--voice` to receive the code by phone call instead of SMS.
3. **Verify** with the 6-digit code that arrives on the bot number:

   ```sh
   ~/.local/bin/signal-cli -a BOT verify 123456
   ```

4. Optional profile name shown to the owner:

   ```sh
   ~/.local/bin/signal-cli -a BOT updateProfile --given-name "Advice bot"
   ```

Account keys are stored in `~/.local/share/signal-cli`. Back that directory up privately. Losing it means registering again.

## 3. Configure the pipeline

In the local config (`~/.config/bourso-pipeline/pipeline.local.json`, mode 600, never committed):

```json
"notify": {"adapter": "signal", "sender": "BOT", "recipient": "OWNER"}
```

Keep `"adapter": "dryrun"` until the test below succeeds.

## 4. Test

With the owner's go-ahead, send one test message:

```sh
echo "Pipeline test: Signal bot is working." | ~/.local/bin/signal-cli -a BOT send --message-from-stdin OWNER
```

The owner should see it from the bot. Then run the pipeline once with the real notifier:

```sh
python3 pipeline/run.py run --notify signal
```

## 5. Keep the account alive (automatic)

Signal can drop registered accounts that never fetch messages, and a bot that only sends is at risk. The pipeline handles it:

- Every `run` with the `signal` notifier calls `signal-cli receive` first when the last one is older than `notify.keepalive_hours` (default 20). The timestamp is kept in `<runs_dir>/_signal_keepalive.json`.
- A standalone command is available for a daily timer, independent of the advice runs:

  ```sh
  python3 pipeline/run.py keepalive            # only when due
  python3 pipeline/run.py keepalive --force    # ignore the interval
  ```

- Received content is **discarded and never logged**. Only a line count is kept. The bot does not read or act on replies.
- A failed receive is reported in the run status but never blocks sending.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `Captcha required` | Generate a new token and retry. Tokens are single use and short-lived. |
| Rate limited on register | Wait and retry later. Do not retry in a loop. |
| No SMS | Retry with `--voice`. Check the number can receive SMS. |
| `signal-cli not found` from the pipeline | Binary missing from `~/.local/bin`. Reinstall (step 1). |
| `Unregistered user` when sending | The owner's number is not on Signal, or is mistyped. Check the format. |
| Owner's Signal app was logged out | The bot number was shared with the app. Use a dedicated number. |
