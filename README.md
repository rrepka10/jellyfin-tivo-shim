# Jellyfin for TiVo

Browse and play a [Jellyfin](https://jellyfin.org) library on an older TiVo, using the TiVo's own remote.

This is a small server that runs on a computer in your home. It shows menus on the TiVo and passes video to it from Jellyfin. Jellyfin does all the video converting, so the computer running this needs very little power.

It's a working prototype. It has been tested on one TiVo, a Roamio OTA with software 20.7.4d, and Jellyfin 12.4.

## What it does

- Continue watching, Next up, and your movie and TV libraries, with posters
- Search for movies and shows
- Play, pause, stop, and skip forward or back
- Resume where you stopped, shared with your other Jellyfin apps
- Mark videos as watched when they finish
- Show what's playing on the Jellyfin dashboard
- Draw subtitles into the picture, following your Jellyfin settings
- Add black bars, so widescreen and 4:3 videos keep their shape

## What you need

- **A TiVo that still runs HME apps.** HME is TiVo's old app system. The newer TiVo Experience 4 software is reported to have dropped it, so don't upgrade if your TiVo offers that.
- **A Jellyfin server** that's allowed to convert video, and fast enough to do it live.
- **A Linux computer** on the same network as the TiVo, with Docker. It needs TCP port 80 free, which some NAS boxes use for their own settings page.

## Set it up

**1. Get the code.**

```bash
git clone https://github.com/repkam09/jellyfin-tivo-shim.git
cd jellyfin-tivo-shim
```

**2. Add your settings.** Make an API key in Jellyfin's Dashboard, under API Keys. Then copy the example file and fill it in:

```bash
cp jellyfin.ini.example jellyfin.ini
chmod 600 jellyfin.ini
```

| Setting | What it is |
|---|---|
| `url` | Your Jellyfin server's address |
| `key` | The API key |
| `user` | Whose watch history to use |
| `libraries` | The movie and TV libraries to show, separated by commas |

**3. Open the firewall**, if the computer has one. The TiVo needs to reach TCP port 80 and UDP port 5353.

**4. Start it.**

```bash
docker compose up -d
```

**5. Open Jellyfin on the TiVo.** It should appear with the other apps. If it doesn't, choose "Add an App" and enter the computer's IP address.

After changing `jellyfin.ini` or updating the code, run `docker compose restart`. To see what it's doing, run `docker compose logs -f`.

## Using the remote

**In menus**

| Button | What it does |
|---|---|
| Up / Down | Move |
| CHAN UP / DOWN | Move a page |
| SELECT, RIGHT or PLAY | Open |
| LEFT | Go back |

**While playing**

| Button | What it does |
|---|---|
| PAUSE / PLAY | Pause and continue |
| Skip forward / instant replay | 30 seconds forward / back |
| Fast forward / rewind | 5 minutes forward / back |
| INFO | Show or hide the time |
| LEFT | Stop, and save your place |

Skips add up while you keep pressing, then jump after a short pause. PLAY or SELECT jumps at once, and LEFT cancels.

**In search**

| Button | What it does |
|---|---|
| Arrows and SELECT | Pick letters |
| Number keys | Type as on an old phone: 2 for A, 2 twice for B |
| CLEAR | Delete a letter |
| PLAY | Go to the results |
| RIGHT, in the results | Back to the letters |

## Good to know

- Starting a video takes about 15 seconds, and so does each skip. The TiVo is slow to begin any video, and a live stream can't be searched, so each skip starts a new one.
- An API key doesn't belong to a user, so the dashboard shows the name as part of the device, such as "TiVo (alice)".
- Everyone using the TiVo shares the one account in `jellyfin.ini`.
- You can't choose a subtitle or audio track on the TiVo yet.
- Punctuation can matter in search: "spider man" may not find "Spider-Man".

## Security

- **The API key gives full control of your Jellyfin server.** It stays in `jellyfin.ini` and is never sent to the TiVo.
- **Keep this on your home network.** There's no sign-in, so anyone who can reach port 80 can open the app. It also runs on Python 2.7, which no longer gets security fixes.

## If something goes wrong

| Problem | Try |
|---|---|
| The app isn't listed, or won't open | Check the firewall, then run `docker compose restart` and look again. Or use "Add an App" with the IP address. |
| "Can't reach Jellyfin" | Check `url`, `key` and `user` in `jellyfin.ini`. The log has the details. |
| A library is missing | Check its name in `libraries`, and that the user may see it. Only movie and TV libraries work. |
| "Jellyfin can't play this one" | Check that the user is allowed to convert video in Jellyfin. |
| Video stalls | The server may be converting too slowly. While something is playing, Jellyfin's dashboard shows how the conversion is going. |

## How it works

[docs/how-it-works.md](docs/how-it-works.md) explains the design, and what we learned about the video this TiVo will play.

## Credits and licences

This is built on [HME for Python](https://github.com/wmcbrine/hmeforpython) by William McBrine.

- `hme.py`, `start.py` and `zeroconf.py` come from that project, under the LGPL 2.1 or later ([LICENSE.LGPL-2.1](LICENSE.LGPL-2.1)). `start.py` has been changed, and the changes are listed at the top of the file.
- Everything else is under the MIT licence ([LICENSE](LICENSE)).

This project isn't connected with TiVo or Jellyfin.
