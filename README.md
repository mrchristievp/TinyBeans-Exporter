# TinyBeans-Exporter

Downloads every photo from your Tinybeans journal to your computer, and makes a
second copy ready for an Aura frame. Videos are skipped unless you ask for them.

## Run it

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/). It fetches Python and everything else.
2. In a terminal, go to this folder and run:

       uv run tinybeans_backup.py

3. Enter your Tinybeans email and password. The script does not save them.

Run the same command whenever you want to add new photos or retry failures.
Files you already have are skipped.

Useful options:

| Option | What it does |
|---|---|
| `--list` | Show your journals and the ones you follow |
| `--journal ID` | Back up one journal, including one you only follow |
| `--since 2019-06` | Start earlier or later (default: a year before the first birth) |
| `-o FOLDER` | Save somewhere else, such as an external drive |
| `--videos` | Also save videos and voice notes |
| `--no-aura` | Skip the Aura copies |

Try one month first: `uv run tinybeans_backup.py --since 2024-05 --until 2024-05`

## What you get

    tinybeans-photos/Journal name (id)/
      originals/2024/2024-05/   files exactly as Tinybeans served them
      aura/2024/                JPEG copies for the frame
      metadata/                 captions, comments, dates and text-only moments

Aura copies are upright, under 9 MB, dated, and have no GPS location in them.
Nothing is ever deleted from the backup, even if it is deleted on Tinybeans.
One computer is one copy: also put the folder on an external drive or cloud storage.

## Put them on the Aura frame

- **Google Photos:** upload the `aura` folder to an album, then sync that album in the Aura app.
- **Aura's web uploader:** drag in the photos from `aura`.

## If login fails

Tinybeans may demand a captcha, or you may sign in with Google or Apple. Then:

1. Sign in at tinybeans.com in a desktop browser and open Developer Tools > Network.
2. Reload, click a request whose address contains `/api/1/`, and copy its `authorization` request header.
3. Run `uv run tinybeans_backup.py --token` and paste it.

The token gives access to your account, so do not share it.

This uses Tinybeans' private web API, which can change without notice.
