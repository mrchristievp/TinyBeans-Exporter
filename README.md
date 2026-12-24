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

**The `aura` folder contains every photo, including private ones like bath time.** To choose first,
use the NAS setup below: its review page collects only the photos you approve.

- **Google Photos:** upload the `aura` folder to an album, then sync that album in the Aura app.
- **Aura's web uploader:** drag in the photos from `aura`.

## Run it every night on a Synology NAS

Needs DSM 7.2 or newer and a model that supports Container Manager, such as the DS218+.

**1. Put the files on the NAS**

1. In **Package Center**, install **Container Manager**. It creates a shared folder called `docker`.
2. Download this repository (green **Code** button > **Download ZIP**) and unzip it.
3. In **File Station**, make the folder `docker/tinybeans` and upload the unzipped files into it,
   so that `docker/tinybeans/compose.yaml` exists. Make sure there is a `photos` folder inside too.

**2. Add your settings**

Copy `settings.example.env`, name the copy `settings.env`, and fill in your Tinybeans email,
password and time zone, plus a new password for the review page. Leave the email settings empty
for now. Your passwords are stored in this file as plain text, so only give trusted accounts
access to the `docker` folder.

**3. Start it**

1. In **Container Manager > Project**, choose **Create**.
2. Name it `tinybeans`, set the path to `docker/tinybeans`, and use the existing `compose.yaml`.
3. Skip the web portal step and finish. The first build takes several minutes.
4. Open the `tinybeans` container's **Log**. The first backup starts straight away.

If the log says it cannot write to `/data`, your account has a different number. In
**Control Panel > Task Scheduler**, run a one-off script `id YOUR_NAME` (or use SSH), then put the
uid and gid in the `user:` line of `compose.yaml` and rebuild the project.

**4. Choose what goes to the frame**

Nothing reaches the frame until you approve it. On your phone or computer, at home, open
`http://YOUR-NAS-ADDRESS:8420`. Type anything as the user name, and your review password.

- Photos come in groups of 60, oldest first. Tap any that should stay private, then approve the rest.
- Held-back photos stay in your backup. You can change your mind in the **Held back** and **Approved** tabs.
- You can start while the first backup is still running, and stop and continue whenever you like.
- **Filter and sort** narrows things by date, tagged child, caption words, or hearts and comments. It
  can also limit how many you see per month, counting the ones already approved for that month.
- **Tap to choose** is for picking a few from many: only the photos you tap are approved, and the
  others on the page are held back.
- **Hold back all matching** clears out the rest of a filtered group. There is no way to approve
  photos you have not seen.
- **Playlists** are named groups. Each gets its own folder in `photos/upload-to-aura`. Aura has no
  playlists itself: once uploaded, the frame mixes everything together.

Approved photos from the first backup collect in `photos/upload-to-aura`, sorted by year or playlist. Upload
them with Aura's web uploader, perhaps a year at a time. To have the NAS email them slowly instead,
set `EXISTING_PHOTOS='email'` before you approve any.

The page is for your home network only. Do not forward port 8420 on your router: the connection
is not encrypted.

**5. Turn on automatic sending**

1. In the Aura app, open the frame's **Settings** and copy its **Email to frame** address.
2. In `settings.env`, fill in `FRAME_EMAIL`, `MAIL_FROM` (the address on your Aura account) and
   `MAIL_PASSWORD`. Gmail needs an [app password](https://support.google.com/accounts/answer/185833).
   For other providers, change `SMTP_HOST` too.
3. In Container Manager, stop the project and **Build** it again so it reads the new settings.
4. Approve at least one photo, then test: open the container's **Terminal**, create a `sh` session and run
   `python nas.py test`.

From then on, you get an email when new Tinybeans photos are waiting for review. The ones you approve
are emailed to the frame that night, one at a time, up to 50 a night. You also get an email if a backup fails. "Sent" means your mail provider accepted the email;
the NAS cannot see whether Aura put the photo on the frame.

### Updating to a newer version

1. Upload the new ZIP to `docker` and extract it there. It makes a folder called `TinyBeans-Exporter-main`.
2. Copy its files into `docker/tinybeans` and choose **Overwrite**. Do not copy the `photos` folder,
   and do not delete `docker/tinybeans`: your photos and `settings.env` are in there.
3. In **Container Manager > Project > tinybeans**, choose **Action > Stop**, then **Action > Build**.

## If login fails

Tinybeans may demand a captcha, or you may sign in with Google or Apple. Then:

1. Sign in at tinybeans.com in a desktop browser and open Developer Tools > Network.
2. Reload, click a request whose address contains `/api/1/`, and copy its `authorization` request header.
3. Run `uv run tinybeans_backup.py --token` and paste it.

The token gives access to your account, so do not share it.

This uses Tinybeans' private web API, which can change without notice.
