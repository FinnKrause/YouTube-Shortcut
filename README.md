# FK-YT-Download

Share a YouTube video on iPhone or iPad, pick a quality, and it lands in Photos (video) or Files (audio).
A small service on the Raspberry Pi does the downloading. For private use.

## 1. Create the token

On your Mac, in this folder:

    ./setup.sh

Then open `.env` and set `PUBLIC_URL` to the service's https address, for example `https://yt.example.com`.

The service and the shortcut must use the same token, so copy this `.env` to the Pi. Don't run `setup.sh` there again.

## 2. Start the service on the Pi

Copy the whole folder to the Pi, including `.env`, then run there:

    docker compose up -d --build

Point your reverse proxy at `http://127.0.0.1:8080`. If the proxy runs in its own container or on another
machine, it can't reach that address. Change `BIND` in `.env` in that case, and don't open the port on your router.

The proxy needs a read timeout of at least 30 seconds, which is below the usual default of 60.

To check it, open `https://your-address/health`. It should show `{"status":"ok"}`.

## 3. Build and import the shortcut

This needs a Mac that is signed in to iCloud, because Apple only lets signed shortcuts be imported:

    ./shortcut/build.py

Send `shortcut/FK-YT-Download.shortcut` to your iPhone or iPad with AirDrop and open it.

The file is signed with your Apple Account. It opens on your own devices, and for people who have you in their
contacts. `./shortcut/build.py --anyone` signs it for everyone, but needs iCloud to work fully on the Mac.

Before the first use:

1. In Photos, create an album named exactly `FK-YT-Download`.
2. Keep the shortcut's name as it is. It uses the name to reopen itself in the Shortcuts app.
3. Run it once and allow the permissions it asks for.

## Using it

In YouTube, tap Share, then More, then FK-YT-Download. You can also copy a link and start the shortcut directly.
Keep the Shortcuts app open until "Saved" appears.

Notifications tell you what is happening: waiting, downloading with percentage, speed and time left, processing,
converting (rarely needed) and sending. A short download skips most of them. While the file travels from the server
to your device there is no percentage, because Shortcuts can't show one.

- Video goes to the Photos album `FK-YT-Download`.
- Audio goes to iCloud Drive › Shortcuts › `FK-YT-Download`. For a folder stored only on the device,
  edit the shortcut's Save File action and tap the folder.

If the switch to the Shortcuts app bothers you, build with `./shortcut/build.py --no-handoff`.
Large videos may then fail, because the share sheet has little memory.

## Updates

`yt-dlp` and its Deno runtime update themselves at start and every 24 hours. A version that doesn't start is
discarded. Set `YTDLP_CHANNEL=nightly` in `.env` to get YouTube fixes sooner.

Python, ffmpeg and the system packages belong to the image. To refresh them weekly, add this to `crontab -e`
on the Pi, with your own path:

    0 4 * * 1 cd /home/pi/AdfreeYoutube && docker compose build --pull --no-cache -q && docker compose up -d

## The token

Anyone who has the shortcut has the token. To lock everyone out, put a new one in `.env`, run
`docker compose up -d` on the Pi, then rebuild and share the shortcut again.

## If something fails

    docker compose logs --tail 50

The log shows how long each download took and how large the file is. If that is quick but the video still takes long
to arrive, the connection between the server and your device is the slow part. A lower quality helps then.

"YouTube is refusing downloads" means YouTube has flagged the connection for a while, usually after many
downloads in a short time.
