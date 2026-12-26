# How it works

```
TiVo  <--- menus, video --->  this server  <--- lists, video --->  Jellyfin
      ---- remote keys ---->               ---- progress ------>
```

1. `start.py` announces the app on the network and answers the TiVo on port 80.
2. The app in `jellyfin/` draws the menus, using lists from Jellyfin.
3. When you play something, the app asks Jellyfin to convert it. The TiVo gets an address on this server containing a random token, never the API key.
4. Jellyfin sends MPEG-2 video as it converts. The app repacks it, adds black bars if needed, and passes it on.

## The files

| File | What it does |
|---|---|
| `jellyfin/__init__.py` | Menus, search, playback, and everything said to Jellyfin |
| `jellyfin/remux.py` | Repacks Jellyfin's stream so the sound arrives on time |
| `jellyfin/bars.py` | Adds black bars |
| `start.py`, `hme.py`, `zeroconf.py` | HME for Python: the web server, the TiVo protocol and the network announcement |
| `install.sh`, `jellyfin-tivo.service` | Installs the app on Ubuntu, Debian or Raspberry Pi OS, and runs it as a service |

## Video the TiVo will play

Tested on a Roamio OTA with software 20.7.4d.

| Setting | Works |
|---|---|
| Container | MPEG program stream, sent as `video/mpeg` |
| Video | MPEG-2, 1280x720, 29.97 frames per second, up to 8 Mbps |
| Sound | Dolby Digital (AC-3), stereo, 48 kHz |

1080p, 24 frames per second and 5.1 sound haven't been tried.

**H.264 didn't work.** Every file we tried was black, garbled, or ended within seconds, and an H.264 transport stream hung the TiVo. TiVos of this age are reported to play H.264 in other apps, so the cause may be how we delivered it.

## Why the stream is repacked

Jellyfin can make an MPEG program stream itself, but the sound kept cutting out on the TiVo. When the picture got busy, Jellyfin's stream had the sound up to 14 seconds behind the picture. The TiVo had nothing to play until it caught up.

So the app asks Jellyfin for a transport stream, where sound and picture stay close together, and `remux.py` repacks that as a program stream. Nothing is converted again. Two details matter:

- Sound is always placed about an eighth of a second before it's needed.
- Every block is exactly 2048 bytes, as in the files the TiVo plays well.

## Why the black bars are built in

The TiVo makes every video fill the screen, even when the file gives its correct shape. The only way to get bars is to send a full 1280x720 picture that already contains them.

MPEG-2 pictures are made of 16x16 pixel blocks, in rows called slices. `bars.py` moves the slices to the middle of a larger picture and writes black slices around them, without converting the video again.

Because it works in whole blocks, a strip of up to 15 pixels at one edge can look slightly smeared.

## Speed

Measured with the original Python 2.7 version on a laptop with an Intel i5-1135G7, using one core. A video needs about 1 MB/s. In a side-by-side test on another computer, the Python 3 version ran at about the same speed, and faster with bars at the sides.

| Repacking | Speed |
|---|---|
| 16:9, no bars | 70-150 MB/s |
| Bars above and below | 60 MB/s |
| Bars at the sides | 20 MB/s |

The app uses about 25 MB of memory.

## Useful to know

- `RSRC_STATUS_COMPLETE` means the download finished, not the video.
- During live streams the TiVo reports a length and position of 0, so the app keeps its own clock.
- Jellyfin 12.4 drops every video frame when it draws text subtitles on a video that starts partway through. Sending `CopyTimestamps=true` avoids that.
- With an API key, playback reports appear on Jellyfin's dashboard but don't save the user's position. The app saves it separately, once a minute and when you stop.
