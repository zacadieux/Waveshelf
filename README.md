# Waveshelf

A self-hosted music and podcast streaming server with a Spotify-style web player. Point it at your music folder, open it in a browser (or install it to your phone's home screen), and stream your own library and podcasts from anywhere.

## Features

**Music**
- Scans your folders (MP3, FLAC, M4A/AAC, OGG, Opus, WAV, WMA, AIFF and more) and reads tags and embedded or folder artwork (`cover.jpg`, `folder.jpg`, …)
- Browse by album, artist or song. Search matches words in any order across song, artist and album, and ignores accents and punctuation ("beatles abbey road", "beyonce" and "acdc" all work)
- Liked Songs, playlists (drag to reorder), queue, shuffle, repeat, and "start radio from this song"
- Home page with recently played, your top songs this month, recently added, and random albums to rediscover
- Compilations without an "album artist" tag are grouped under **Various Artists** automatically
- Optional on-the-fly transcoding with ffmpeg (320/192/128/96 kbps) to save data on phones. Formats browsers can't play, such as WMA and AIFF, are converted automatically.
- New files are picked up by an hourly re-scan, or press **Scan** in Settings

**Online music info (automatic)**
- Every album is matched against [MusicBrainz](https://musicbrainz.org) first, then Deezer, Apple Music and YouTube Music for anything MusicBrainz doesn't know (live recordings, mixtapes, regional releases, new singles). This gives you correct titles, spelling, track and disc numbers, the original release year, release type (album, single, EP, live, compilation, soundtrack), record label and genre
- Proper sorting: artists use their official sort names ("The Beatles" files under **B**), and discographies are grouped into Albums, Singles & EPs, Live and Compilations, like Spotify
- Files without tags are identified from their file name ("Artist - Title.mp3"), or from their sound if you add an AcoustID key
- Missing album art is downloaded from the Cover Art Archive. If that has none, it comes from Deezer, Apple Music or YouTube Music, and missing genres are filled in the same way. Artist pages get a photo, band facts and a short bio from Wikipedia. When Wikipedia has no photo, it comes from Deezer or YouTube Music, but only after confirming that artist really has one of your albums.
- Featured artists are credited properly: "Get Lucky" stays under Daft Punk and shows "feat. Pharrell Williams & Nile Rodgers"
- **Polite to every service:** all requests (music info, artwork, artist photos, new releases, podcast searches and feeds) go through one shared pacer. Each service gets a minimum gap between requests with a little random variation, and an hourly cap (MusicBrainz about 1 per second, Apple Music 1 per 3 seconds, YouTube Music 1 per 2 seconds, and so on). If a service answers "slow down", it rests (30 s, then 1, 2, 4… minutes) while the other sources carry on, and items it couldn't check are looked up again later. YouTube downloads (requests, YouTube podcasts) are paced too: one every 5 seconds at most and 60 an hour, with yt-dlp's own requests spaced a second apart; if YouTube says "too many requests" or asks to prove we're not a bot, YouTube rests and the request goes back in line, carrying on from where it stopped once YouTube is ready (songs already downloaded are kept). Sites without their own pace (podcast feed hosts, chapter files) get one request a second at most. **Settings → Online music info → Online sources** shows each one's pace and status. `LOOKUP_PACE=gentle` halves the speed
- **Your music files are never modified.** Results are stored in the database and survive re-scans.
- Wrong match? Open the album's **⋯** menu (admins) to search all sources and pick the right release, or paste a link from MusicBrainz, Deezer, Apple Music or YouTube Music. You can also look it up again or keep your own file tags.

**New releases from your artists**
- Once a day, every artist in your library is checked on Deezer (or Apple Music) for new albums, EPs and singles, including ones announced for the next few months
- An online artist is only followed when they have at least one album or song you also have, so a different band with the same name never slips in
- Releases you already own, compilations and reissues of albums you have are left out
- They show up on Home under **New from your artists** and on the **New releases** page, with 30-second previews of every song and a link to the full release. Hide anything you're not interested in
- Settings: `NEW_RELEASES`, `NEW_RELEASES_HOURS`, `NEW_RELEASE_DAYS`

**Podcasts**
- Search Apple Podcasts, YouTube's podcasts and (with a free key) [Podcast Index](https://podcastindex.org), all from one box
- **Discover:** browse the top shows in each category (Comedy, News, True Crime, Sports…) from Apple's charts
- Paste any RSS feed, Apple Podcasts link, or **YouTube channel or playlist link** to subscribe. YouTube channels are followed like podcasts: new long-form videos (not Shorts) show up as episodes and play as audio only, pulled with [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- Feeds are refreshed automatically, and new episodes appear on Home
- Remembers where you stopped each episode, has a "Continue listening" row and played/unplayed marks
- Playback speed control (0.75×–2×)
- **5 episodes per show**: only the newest 5 episodes of each show are kept (older ones and their downloads are removed when new ones come out). Episodes you're partway through, and ones you downloaded yourself, are kept too. `PODCAST_MAX_EPISODES` changes the number (`0` keeps everything)
- **Auto-download** (switch on each show's page): keeps the 2 newest episodes on the server. Each new episode takes the place of one you've played, whose download is deleted; if you haven't played them, it replaces the oldest. Played episodes stay until a new one comes out, back episodes aren't pulled in, and at most 2 downloads run at a time. `PODCAST_AUTO_EPISODES` changes the number
- Downloads are polite too: one at a time from each host, at least 5 seconds apart, at most 60 an hour per host, and capped at 2 MB/s each (`PODCAST_DOWNLOAD_KBPS`). A host that answers "slow down" rests before its next download, and auto-downloads retry by themselves
- Episodes can be downloaded to the server so they keep working if the feed removes them. A downloaded episode is deleted a week after everyone subscribed has finished it (`PODCAST_KEEP_DAYS`)

**One entry per artist**
- Spellings of the same artist ("Joyner Lucas", "JOYNER LUCAS", "joyner lucas", "Beyonce"/"Beyoncé") are merged into one, keeping the best-written name (one confirmed online, then normal capitalisation)
- Collaborations and features ("Joyner Lucas & Lil Baby", "… and Chris Brown", "… x Logic", "…, Will Smith", "… feat. Eminem") go under the lead artist when that artist also exists on their own; the songs keep showing the full credit. Duos and bands ("Simon & Garfunkel", "Mumford & Sons") stay as they are
- Albums that were split between spellings are merged too. Runs after every scan and online lookup

**Duplicate files are hidden**
- After each scan, extra copies of a song are hidden: files named like another in the same folder plus "(1)", "(2)" or " - Copy" (the plain-named one is kept), byte-identical files, and the same song by the same artist with the same length in one album or as a loose download
- The best copy stays (tagged over loose, lossless over MP3), and likes, playlists and history move to it. The same song on two real albums (album and greatest hits) stays twice
- Nothing is deleted from disk. Hidden copies are skipped by later scans, and come back if the kept copy is removed. See the list in **Settings → Library**. Turn off with `HIDE_DUPLICATES=false`

**Edit song details** (admins: "Edit song details…" in any song's ⋯ menu, or **Edit** next to a flagged song)
- Change the title, artist (including "feat." credits), album, album artist, track and disc number, year and genre
- Edits are kept by Waveshelf, so your music files are never modified (the music folder is mounted read-only). They're re-applied after every scan, and online lookups leave edited songs alone
- Moving a song to another album creates it (with the artwork) if needed. Editing a flagged song closes its flags. **Use the file's tags** undoes the edit

**Flag songs that need fixing**
- The ⚑ button next to ♡ on the player (and "Flag a problem…" in any song's menu) lets anyone report a wrong title, artist, album, artwork, an audio problem or a duplicate, with an optional note
- Flagged songs are written to `flagged-songs.txt` in the data folder, with each file's path, what Waveshelf shows, and every report
- A flag clears itself when a rescan sees the file's tags changed or the file is gone. Admins can also tick songs off in **Settings → Flagged songs** or download the list there
- Setting: `FLAG_FILE` (where the list is written)

**Player**
- **Made for you** on Home, rebuilt every day from your own listening: up to three **Daily Mixes** (one of your most-played artists plus artists in the same genres, favouring songs you play and like), **Rediscover** (songs you played a lot but haven't heard in two months) and **Fresh finds** (new songs you haven't played yet). Each stays the same all day
- **Pick up where you left off**: your queue and position are saved as you listen, and opening Waveshelf on another device offers to resume right where you stopped (the song, the spot in it, and what comes next). A tab that's just sitting open never overwrites another device's place
- **Swipe a song right to add it to the queue** on phones and tablets (episodes too). A gold strip shows when letting go will add it; a short swipe or scrolling does nothing
- **Tap the artist name in the player** to choose: go to the artist, or to the album that's playing (or the show, for an episode)
- **Lyrics** (microphone button): timed lyrics scroll along with the song with the current line highlighted, and clicking a line jumps there. They come from a `.lrc` file next to the song, lyrics stored in the file, or [LRCLIB](https://lrclib.net) (looked up only when you open them, paced, matched on the song's length, and saved). `LYRICS_ONLINE=false` keeps it to your own files
- **Listening stats** (Library → Your stats): minutes listened, plays, top artists, songs, albums and genres, and when you listen by hour and weekday, for the last 4 weeks, the past year or all time
- **Sleep timer** (moon button): stop after 15, 30, 45 or 60 minutes, or at the end of the current song or episode, fading out gently. In the Android app it runs natively, so it works with the screen off
- **Volume leveling**: songs that are much louder than the rest are turned down (never boosted, so nothing distorts). Loudness comes from ReplayGain/R128 tags, or is measured in the background with ffmpeg at the lowest CPU priority. Switch it off per device in **Settings → Playback**; `LEVEL_VOLUME=false` stops the measuring
- **Smart playlists** (Library → Playlists → ✦ New smart playlist): pick rules (genre, artist, album, title, year, length, times played, date added, last played, liked) and the playlist fills itself, including with songs you add later. Choose the order (shuffled once a day, recently added, most played…) and a maximum. Ready-made starters: Never played, Recently added, Most played, Forgotten favourites. "Save as regular playlist" turns what it holds now into one you can edit by hand
- **Import and export playlists** as `.m3u8` files, to move playlists to or from other players (foobar2000, VLC, MusicBee, Plex…). Imported songs are matched by file path, even from another computer or a Windows path, then by artist and title, then by file name. Anything not in your library is listed
- **No accidental duplicates:** adding a song that's already in a playlist asks first ("Already added"), and adding an album skips the songs that are already there
- **Playlist covers** are a grid of four album covers once a playlist has songs from four albums
- **Keyboard shortcuts** (press <kbd>?</kbd> to see them): space to play or pause, arrows to skip or change the volume, M mute, L like, S shuffle, R repeat, Q queue, F full-screen player, / search
- **Podcast speed is remembered per show**, so one show can play at 1.5× and another at 1×
- **Select several songs at once:** Ctrl/⌘-click to pick songs and Shift-click to pick a run of them (on phones, choose **Select songs** in a song's menu, then tap more). A bar appears to play them, play them next, queue them, add them to a playlist, like them, or remove them from the playlist you're in. Right-click the selection for the same actions; Esc clears it
- **A–Z bar** on Albums (sorted by name or artist) and Artists to jump straight to a letter
- **Find in list:** playlists, Liked Songs, albums and mixes with a dozen or more songs get a box that narrows the list as you type
- **Request music** (Request in the top bar, or from Search when something isn't in your library): type an artist and an album or song, pick the right one from YouTube Music, and Waveshelf downloads it, tags it (title, artist, album, track number, year), saves the cover and adds it to your library. Results you already have are marked. Admins' requests start right away, as do those of people an admin has allowed (Settings → Users → Manage); other users' requests wait for an admin to approve them. One download runs at a time, paced like podcast downloads. Requested music is filed in your music folder as Artist / Album / `NN Title`, joining the artist's and album's folders when they're already there (any capitals, accents or a year in brackets), using the artist's name as your library spells it, and skipping songs the album folder already has. The music volume must be writable for that (the compose file mounts it without `:ro`; Waveshelf only adds files and never changes or deletes yours). If it's read-only, requests go to `/data/requests` and are moved into the music folder by themselves once it's writable. Only request music you have the right to download
- **Restoring a backup**: Settings → Backups has Restore next to each daily copy, and Restore from a file for one you downloaded. A copy of how things are now is saved first, so a restore can be undone. If the server starts with no accounts but has backups (its data folder wasn't mounted, or moved), the first-time setup page offers to restore the newest one instead of starting over, and the log warns about it
- **Accounts**: everyone has their own Liked Songs, playlists, history, queue, mixes, stats and suggestions. People ask for an account from the sign-in page; it can't sign in until an admin approves it in Settings → Users. Admins are told about new requests in the app (and by a phone notification from the Android app, about every 15 minutes, even when it's closed). Every approved account can use Request. Admins can set a new password for someone who forgot theirs, make someone an admin, or let someone's music requests download without approval, from Settings → Users → Manage. Usernames ignore capitals, and sign-ups are limited to 3 an hour per address and 25 waiting at once
- **From artists you have** (on the Request page): albums, EPs and singles by the artists you listen to most that your library doesn't have yet, ready to request. Deluxe and remastered editions of albums you own don't count as missing; ✕ hides one for good. Each artist is looked up on YouTube Music at most once a week, in the background
- **Smooth song changes**: lists start over when they're done (unless you change the repeat button). Songs blend into each other in the browser (Settings → Song changes: no blend, or 2–8 seconds); songs that follow each other on the same album always flow straight on. The silence some songs start or end with is skipped (Settings → Skip silence), in the browser and the Android app. The server measures it once per song in the background; files are never changed
- **Skip back 15 / forward 30 seconds** on podcast episodes: buttons in the player (and the phone's mini player), and in the Android notification and lock screen
- **Podcast chapters**: when a show marks chapters (in its feed, as a linked chapters file, or inside a downloaded MP3), the full-screen player's lyrics button becomes Chapters: a list with the current chapter lit up; tap one to jump there
- **Podcast recommendations** (Podcasts → Recommended for you): shows like the ones you follow, with the reason ("More from <maker>", "Because you follow <show>"). Worked out from the Apple Podcasts directory: other shows by the same makers first, then the top shows in the categories you follow most. Never lists shows you already follow; refreshed every 12 hours and whenever you follow or unfollow one
- **Equalizer** (Settings → Playback → Equalizer): presets (Bass boost, Less bass, Treble boost, Vocals, Loudness, Rock, Acoustic, Spoken word) or your own 5-band setting (60 Hz to 14 kHz, ±12 dB). Kept per device; in the Android app it uses the phone's equalizer, so it works with the screen off
- **Long tracks pick up where you left off:** songs of 15 minutes or more (mixes, live sets, audiobooks) resume from where you stopped on that device
- **Reorder the queue** by dragging the ⠿ handle (mouse or finger), and **save the queue as a playlist**
- **Up next** in the full-screen player shows the next song; tap it to open the queue
- **Song info** (in a song's ⋯ menu): format and quality (bitrate, sample rate, bit depth), file size, when it was added, how often you've played it and when last, when you liked it and which of your playlists it's in. Admins also see the file's path
- **All of an artist's songs:** "Show all songs" under Popular on an artist page lists every song by them, sorted by most played, by album, by title or by date added, with play, shuffle and find
- **More by this artist** under every album, and **Similar artists in your library** on artist pages (by shared genres and by what gets played around the same time)
- **History** (Library → History): every song you've played, newest first, by day
- **ListenBrainz scrobbling** (Settings → ListenBrainz): paste your user token from [listenbrainz.org/settings](https://listenbrainz.org/settings/) and Waveshelf sends "now playing" and each song you listen to (after half of it, or 4 minutes). Each user connects their own account. If ListenBrainz is down, listens wait on the server and are sent later. `LISTENBRAINZ_URL` points it at a self-hosted ListenBrainz
- Lock-screen and headphone controls (Media Session API), keyboard shortcuts, and a queue that is remembered between visits
- Works on phones; use "Add to Home Screen" to install it like an app
- Multiple users, each with their own likes, playlists, history and podcast subscriptions. The first account is the admin.

**Safety**
- The database (accounts, playlists, likes, history, podcast progress) is backed up every day to `<data>/backups`, and the newest 7 copies are kept. Admins can back up now or download a copy in **Settings → Backups**
- Repeated wrong passwords are blocked: 10 failed sign-ins from one address (or 25 for one username) within 15 minutes means a 15-minute wait

## Quick start (Docker)

A ready-made image is published to `ghcr.io/zacadieux/waveshelf` on every update, so nothing gets built on your server.

**Portainer:** go to *Stacks → Add stack*, paste [`docker-compose.yml`](docker-compose.yml) into the web editor (or choose *Repository* and point it at this repo), then add these environment variables:

| Variable | Example | What it is |
|---|---|---|
| `MUSIC_PATH` | `/srv/media/music` | Your music folder on the server |
| `WAVESHELF_DATA` | `/opt/waveshelf/data` | Where the database, artwork and podcast downloads live (use an absolute path) |
| `WAVESHELF_PORT` | `8080` | Port to open |

To update, open the stack and click **Update the stack** with **Re-pull image** switched on.

**Plain Docker:**

```bash
mkdir waveshelf && cd waveshelf
curl -O https://raw.githubusercontent.com/zacadieux/Waveshelf/main/docker-compose.yml
MUSIC_PATH=/srv/media/music docker compose up -d     # or put MUSIC_PATH=... in a .env file
# open http://YOUR-SERVER:8080 and create the admin account
```

**Updating:** run `docker compose pull && docker compose up -d`. Your library, playlists and settings stay in `WAVESHELF_DATA`.

You can run it alongside Jellyfin on the same machine. Mount the same music folder read-only into both containers.

## Running without Docker (Ubuntu)

```bash
sudo apt install python3-venv ffmpeg
cd waveshelf
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
MUSIC_DIRS=/path/to/music DATA_DIR=./data uvicorn app.main:app --host 0.0.0.0 --port 8080
```

To run it as a service, create `/etc/systemd/system/waveshelf.service`:

```ini
[Unit]
Description=Waveshelf music server
After=network-online.target

[Service]
User=YOUR_USER
WorkingDirectory=/opt/waveshelf
Environment=MUSIC_DIRS=/srv/media/music
Environment=DATA_DIR=/opt/waveshelf/data
ExecStart=/opt/waveshelf/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080
Restart=always

[Install]
WantedBy=multi-user.target
```

Then run `sudo systemctl enable --now waveshelf`.

## Configuration

All configuration is done with environment variables.

| Variable | Default | What it does |
|---|---|---|
| `MUSIC_DIRS` | `./music` | Music folders, comma separated |
| `DATA_DIR` | `./data` | Where the database, artwork cache and podcast downloads are stored |
| `PODCAST_DIR` | `$DATA_DIR/podcasts` | Where downloaded episodes go |
| `SCAN_ON_START` | `true` | Scan the library when the server starts |
| `SCAN_INTERVAL_MIN` | `60` | Re-scan every N minutes (`0` = off) |
| `PODCAST_REFRESH_HOURS` | `2` | Check feeds every N hours (`0` = off) |
| `PODCAST_MAX_EPISODES` | `5` | Episodes kept per show, newest first (`0` = all) |
| `PODCAST_AUTO_EPISODES` | `2` | How many episodes auto-download keeps per show |
| `PODCAST_DOWNLOAD_KBPS` | `2048` | Speed cap per episode download in KB/s (`0` = no cap) |
| `PODCAST_KEEP_DAYS` | `7` | Delete a downloaded episode this many days after everyone subscribed has finished it (`0` = keep forever) |
| `NEW_RELEASES` | `true` | Look for new music from the artists in your library |
| `NEW_RELEASES_HOURS` | `24` | How often to check |
| `NEW_RELEASE_DAYS` | `120` | Show releases from the last N days |
| `LOOKUP_PACE` | `normal` | How fast to query online sources: `gentle` (half speed, half the hourly caps), `normal`, or `fast` |
| `LEVEL_VOLUME` | `true` | Measure song loudness (from tags, else ffmpeg in the background) for volume leveling |
| `LYRICS_ONLINE` | `true` | Look up lyrics on LRCLIB when a song has no `.lrc` file or lyrics tag |
| `LISTENBRAINZ_URL` | `https://api.listenbrainz.org` | Where listens are sent, for people who run their own ListenBrainz |
| `REQUESTS` | `true` | Allow requesting music from YouTube Music |
| `REQUESTS_DIR` | the music folder | Where requested music is filed; unset means the first `MUSIC_DIRS` folder when writable, else `/data/requests` |
| `REQUESTS_NEED_APPROVAL` | `true` | Requests from users who aren't admins wait for an admin's approval |
| `HIDE_DUPLICATES` | `true` | Hide extra copies of the same song (files are never deleted) |
| `FLAG_FILE` | `/data/flagged-songs.txt` | Text file listing songs flagged for fixing |
| `BACKUP_DAYS` | `1` | Back up the database every N days (`0` = off) |
| `BACKUP_DIR` | `/data/backups` | Where backups go. Mount a folder on another drive and point this at it, so a copy survives losing the data folder |
| `BACKUP_KEEP` | `7` | How many backups to keep |
| `ANDROID_APP` | `true` | Show "Get the Android app" on the sign-in page. It downloads the newest Android release from GitHub and shows the server address to type into the app (iPhones get Add to Home Screen steps instead) |
| `ANDROID_APP_URL` | (newest GitHub release) | Your own download link for that button instead |
| `TRIM_SILENCE` | `true` | Measure the silence at the start and end of each song so players can skip it |
| `ALLOW_SIGNUP` | `true` | Let people ask for an account from the login page. New accounts can't sign in until an admin approves them in Settings → Users |
| `COOKIE_SECURE` | `false` | Set to `true` when served over HTTPS |
| `SESSION_DAYS` | `90` | How long a login lasts |
| `METADATA_LOOKUP` | `true` | Look up album/artist info online |
| `FETCH_COVERS` | `missing` | Online album art: `missing` (only when you have none), `always` (prefer official art), `never` |
| `METADATA_SOURCES` | `musicbrainz,deezer,itunes,youtube` | Info sources, tried in this order. Remove any you don't want. YouTube Music uses the unofficial [ytmusicapi](https://github.com/sigma67/ytmusicapi) library and can break if YouTube changes its site; the others are official public APIs. None of them need an account or key. |
| `ARTIST_INFO` | `true` | Artist photos and bios from Wikidata/Wikipedia |
| `WIKI_LANG` | `en` | Wikipedia language for artist bios |
| `PODCAST_COUNTRY` | `us` | Country for Apple's podcast directory and charts |
| `PODCASTINDEX_KEY`, `PODCASTINDEX_SECRET` | – | Optional: search [Podcast Index](https://podcastindex.org) too (millions of independent shows). Get a free key at [api.podcastindex.org](https://api.podcastindex.org). |
| `YOUTUBE_PODCASTS` | `true` | Follow YouTube channels and playlists as podcasts. The Docker image is rebuilt weekly so yt-dlp keeps up with YouTube changes. |
| `YOUTUBE_COOKIES` | `/data/youtube-cookies.txt` if present | Only needed if YouTube episodes fail with "prove it isn't a bot". Use a browser extension such as "Get cookies.txt LOCALLY" while signed in to YouTube, and save the file as `youtube-cookies.txt` in Waveshelf's data folder. Nothing needs restarting. |
| `ACOUSTID_API_KEY` | – | Optional: identifies untagged songs by their sound. Get a free key at [acoustid.org](https://acoustid.org/new-application). The Docker image already includes `fpcalc`. |

**About the first lookup:** MusicBrainz allows about one request per second, and each album takes 2–3 requests. A library of 1,000 albums takes roughly an hour the first time. After that, only new music is looked up. Progress is shown under **Settings → Online music info**, and you can keep listening while it runs.

## Putting it on a domain with HTTPS (e.g. music.cadicarp.com)

Point a DNS A record at the machine, then put a reverse proxy in front of it. With **Caddy**, HTTPS certificates are issued automatically:

```
music.cadicarp.com {
    reverse_proxy localhost:8080
}
```

With **nginx**:

```nginx
server {
    server_name music.cadicarp.com;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;          # smoother streaming
        client_max_body_size 10m;
    }
}
```

Once it's on HTTPS, set `COOKIE_SECURE=true`.

> **Note:** Waveshelf is a long-running Python process that needs to read your music files. It won't run on Hostinger *shared/web* hosting. It needs a VPS or (better) the home server where your music already lives. If it runs at home, a Cloudflare Tunnel or Tailscale lets you reach it from outside without opening ports.

## Tips

- **Tag your files.** Good tags still make matching faster and more accurate. Albums tagged with [MusicBrainz Picard](https://picard.musicbrainz.org/) are matched instantly by their release ID, with no searching.
- **Track numbers come only from tags.** Numbers at the start of file names ("01 - Song.mp3") are never used as track numbers or kept in titles; untagged albums play in file-name order. Titles that really start with a number ("7 Rings", "1999") are left alone
- **Untagged files are fine too.** When tags are missing or useless ("Track 01"), Waveshelf reads the file name and folders:
  - track and disc numbers (`03 - …`, `1-07 …`)
  - `Artist - Title`, `Title - Artist` and `Artist - Album - Title`
  - folders like `Artist/Album/` or `Artist - Album (2019)/`
  - download-site junk (`y2mate.com - …`, `[320kbps]`, `(Official Video)`, underscores)

  For yt-dlp files with a video ID (`Song [dQw4w9WgXcQ].m4a`), the online lookup asks YouTube for the real title and channel. A file with only a song title is matched when exactly one artist has a song of that name and length.
- If you rename or move files, the next scan treats them as new songs, so they drop out of playlists and likes.
- If a drive is unplugged or a music folder is empty during a scan, Waveshelf skips that folder instead of deleting its songs from the library.
- **Full rescan** in Settings re-reads every tag and all artwork. Use it after a big retagging session.
- The API is documented at `/api/docs`. Every endpoint accepts `Authorization: Bearer <token>` (the token is returned by `/api/login`), so you can build your own clients.

## Project layout

```
app/
  main.py       API routes, streaming, transcoding
  scanner.py    library scanner (mutagen)
  metadata.py   MusicBrainz / Cover Art Archive / Wikipedia / AcoustID lookups
  sources.py    Deezer, Apple Music and YouTube Music lookups
  podcasts.py   RSS feeds, directory search, downloads
  auth.py       passwords (PBKDF2) and sessions
  db.py         SQLite schema
  static/       web player (plain HTML/CSS/JS, no build step)
android/        Android app (Kotlin, Media3) with built-in updater
```

## Android app

The `android/` folder has a Waveshelf app for Android 8 and newer. It shows your Waveshelf screens and plays through Android's own media player, so:

- music keeps playing with the screen off or while you use other apps
- you get controls on the lock screen, in the notification, and from headphones, Bluetooth and your car
- songs play back to back with no gap, even in the background

**Install:** download the latest `Waveshelf-x.y.z.apk` from [Releases](https://github.com/zacadieux/Waveshelf/releases) on your phone and open it (allow "install unknown apps" for your browser when asked). On first launch, enter your server's address, such as `music.cadicarp.com` or `192.168.1.20:8080`.

**Updates:** the app checks for new versions every few hours and offers to install them. Before installing, it verifies the download's checksum and that it's signed with the same key as your installed app. You can also check now from **Settings → Android app**.

**Publishing a new version** (for the maintainer):
1. Add a section for the new version to `android/CHANGELOG.md`. Its text becomes the "what's new" note in the update prompt.
2. Push a tag: `git tag android-v1.1.0 && git push origin android-v1.1.0`
3. GitHub Actions builds and signs the APK and publishes the release. Installed apps pick it up automatically.

Signing uses two repository secrets: `WAVESHELF_KEYSTORE` (the keystore, base64-encoded) and `WAVESHELF_KEYSTORE_PASSWORD`. **Keep a backup of the keystore.** Android only installs updates signed with the same key, so if it's lost, everyone has to uninstall and reinstall.

**Building on your own computer** (Linux or macOS): run `./android/build-local.sh`. The first run downloads Java and the Android SDK into `~/.cache/waveshelf-android`, with no admin rights needed. The script finds `waveshelf-release.jks` in the repo, your home folder or Downloads, asks for its password, and writes the signed APK to `android/dist/`. Add `--install` to install it straight onto a phone connected by USB.

Every push that changes `android/` also builds a test APK, which you can download under the workflow run's Artifacts. Test builds are signed with a throwaway key, so uninstall a test build before installing a real release.

## Credits

Typefaces: [Bricolage Grotesque](https://github.com/ateliertriay/bricolage) and [Instrument Sans](https://github.com/Instrument/instrument-sans), both under the SIL Open Font License. They are bundled in `app/static/fonts`, so the app works without internet access.

## Tests

`pip install -r requirements.txt pytest && python -m pytest tests` (needs ffmpeg) builds a small library and checks scanning, duplicates, search, playlists (including import/export and smart rules), history, likes, song info and the security and caching headers. GitHub runs them on every push and only publishes the image when they pass.
