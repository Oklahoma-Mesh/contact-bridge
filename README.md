# Oklahoma Mesh contact bridge

Posts mail sent to the [Oklahoma Mesh](https://oklahomamesh.org) contact address into a Discord channel, so the
people who answer it see it where they already are.

Discord is for seeing and being notified. Replies are written from a normal mail client, from the same mailbox.

## What it does

Once a minute the bridge:

1. logs in to one mailbox folder over IMAP;
2. finds the messages that don't carry its keyword (`$DiscordPosted`) yet;
3. posts each one to a Discord webhook: who it's from, the subject and the text;
4. sets the keyword on the message, so it's posted only once.

The mailbox is the only record. The bridge stores nothing, and never deletes, moves or marks a message as read.

What a post never does:

- **Ping anyone.** Mentions are switched off for every post, whatever the message says.
- **Hide a link.** Square brackets and backticks are escaped, so a message can't dress a link up as something else.
- **Carry attachments.** They're listed by name; the files stay in the mailbox.

If the mail server recorded that the sender's address failed its check (DMARC), the post says so. Only the inbox
folder is watched, so anything the mail server files as junk never reaches Discord.

If the folder doesn't let the bridge's login save keywords, the bridge posts nothing and says why in its log,
because otherwise it would post every message again each minute.

## Settings

All settings are environment variables. Any of them can be given as `NAME_FILE` instead, holding the path of a
file that contains the value. Use that for the two secrets.

| Setting | Default | What it is |
|---|---|---|
| `IMAP_HOST` | required | The mail server's name |
| `IMAP_PORT` | `993` | IMAP over TLS |
| `IMAP_USER` | required | The login the bridge uses |
| `IMAP_PASSWORD` | required, secret | That login's password; an app password if the server offers them |
| `IMAP_FOLDER` | `INBOX` | The folder to watch. For a shared mailbox, run with `--list-folders` to see its name |
| `DISCORD_WEBHOOK_URL` | required, secret | The webhook of the channel to post in |
| `POLL_SECONDS` | `60` | How often to look (15 at the least) |
| `MAX_PER_CYCLE` | `10` | The most messages to post in one round; the rest wait for the next |
| `POSTED_KEYWORD` | `$DiscordPosted` | The keyword that marks a message as posted |
| `HEARTBEAT_FILE` | `/tmp/bridge-heartbeat` | Touched after every round that worked, for a liveness check |

Anyone who has the webhook address can post in the channel, and anyone who has the password can read the
mailbox. Keep both out of this repository, issues and pull requests.

## Running it

It's one Python file with no packages to install (Python 3.11 or newer).

```sh
python bridge.py --list-folders   # print the folders the login can see, then stop
python bridge.py --once           # post what's new, then stop
python bridge.py                  # keep watching
python -m unittest                # run the tests
```

## How it's published

1. A pull request runs `.github/workflows/build.yml`, which builds the image; the tests run as part of the build.
2. Merging into `main` pushes `ghcr.io/oklahoma-mesh/contact-bridge:main-<sha>-<time>`.
3. The hosting cluster picks up the newest tag and rolls it out.

## Licence

MIT, see [LICENSE](LICENSE). Copyright © 2026 Oklahoma Mesh.
