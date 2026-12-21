# Session Scribe

Records your D&D sessions on Discord, transcribes them overnight, and has Claude write the synopsis in your style. A reviewer gets a Discord ping when the draft is ready, reads and edits it on a web page, and one click posts it to the players.

```
Craig on your laptop  ──►  script on your laptop  ──►  private GitHub repo  ──►  GitHub Action          ──►  web page + Discord
  records each speaker       cuts silence, uploads      audio (temporary),       transcribes with Groq,      review, edit, approve,
                             the audio                  sessions, settings       Claude writes the draft     post to players
```

Your laptop is only needed during the session and for about half an hour after it, to export and upload the audio. Transcription and writing happen on GitHub, so the laptop can sleep.

There are two repos:

- **session-scribe** (public): this one. The pipeline script, plus the web page in `docs/`, served by GitHub Pages. No campaign data or keys live here.
- **session-scribe-data** (private): your synopses, cast, glossary, style guide and every session's transcript. The script, the web page and the GitHub Actions all read and write it. While a session is being transcribed, its audio sits in an unpublished draft release here, which is deleted once the transcript is done.

Running costs: Craig and Groq's free tier cost nothing. Claude is the only paid part, billed to your API credits. The GitHub Action checks for work hourly from Friday evening to Monday midday (and once each weekday morning), which uses about $2 a month of the $12 in Actions time GitHub includes free with private repos.

---

## Setup

Plan for an hour or so. You only do this once.

### 1. Get the two repos onto your laptop

Both repos are on GitHub already: `session-scribe` (public) and `session-scribe-data` (private). Install [Git for Windows](https://git-scm.com/download/win) if you don't have it, then clone both into your user folder, outside Dropbox (the script handles big audio files and its own Python install, and Dropbox would try to sync all of it):

```powershell
cd C:\Users\2shay
git clone https://github.com/sleepyspoonie/session-scribe.git
git clone https://github.com/sleepyspoonie/session-scribe-data.git
```

The second clone opens a browser window to sign in to GitHub. The script uses that same sign-in later to save its work and upload audio.

### 2. Turn on the web page

In the **session-scribe** repo: Settings → Pages → Source: "Deploy from a branch", Branch: `main`, folder `/docs`. After a minute it's live at `https://sleepyspoonie.github.io/session-scribe/`.

To sign in there you need a token. GitHub → your picture → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate new token:

- Repository access: Only select repositories → `session-scribe-data`
- Permissions → Repository permissions → **Contents: Read and write**

Paste it on the sign-in screen. Your reviewer does the same with their own GitHub account, after you add them to the data repo (Settings → Collaborators).

### 3. Keys and Discord messages

Nothing is ever posted in your Discord channels. Reviewers get a **direct message from the recorder bot** when a draft is ready or something breaks, with a link to the web page.

Get a Groq key at [console.groq.com](https://console.groq.com) → API Keys (free, no card) and your Claude key at [console.anthropic.com](https://console.anthropic.com). In the **session-scribe-data** repo: Settings → Secrets and variables → Actions → New repository secret:

| Name | Value |
|---|---|
| `ANTHROPIC_API_KEY` | your Claude key |
| `TRANSCRIBE_API_KEY` | your Groq key |
| `DISCORD_BOT_TOKEN` | the recorder bot's token: the same one as `BOT_TOKEN` in Craig's `docker.env` (step 5). If you reset the token, update it in both places. |

Then on the web page, under **Style & settings → Reviewers**, add each reviewer's Discord user ID (Discord → Settings → Advanced → turn on Developer Mode, then right-click a person → Copy User ID). Reviewers need to be in a server with the bot and allow direct messages from that server's members, which is Discord's default.

Optional: if you ever want approved synopses posted somewhere automatically, make a webhook in that channel and add it as `PLAYERS_WEBHOOK_URL` (or `PLAYERS_WEBHOOK_URL_ES2`, `PLAYERS_WEBHOOK_URL_OOTA` per campaign). Without it, approved synopses just stay on the web page.

### 4. Install the tools on your laptop

In PowerShell:

```powershell
winget install Docker.DockerDesktop
winget install Python.Python.3.12
winget install Gyan.FFmpeg
```

Restart afterward. Open Docker Desktop once, and in its settings turn on **Start Docker Desktop when you sign in**.

### 5. Set up your own Craig

Craig needs its own Discord bot. At the [Discord developer portal](https://discord.com/developers/applications): New Application (name it something like "Scribe Recorder", not "Craig") →

- **Bot** tab → Reset Token → copy it. That's `BOT_TOKEN`.
- **General Information** → copy the Application ID. That's `BOT_APPLICATION_ID` and `PUBLIC_DISCORD_CLIENT_ID`.
- **OAuth2** tab → Reset Secret → copy it (`DISCORD_CLIENT_SECRET`), and add `http://localhost:9200/api/login` as a redirect.

Invite it to your server, swapping in your Application ID:

```
https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&permissions=68159488&scope=bot%20applications.commands
```

Then get Craig:

```powershell
git clone https://github.com/CraigChat/craig.git C:\Users\2shay\craig
cd C:\Users\2shay\craig
copy docker.env.example docker.env
notepad docker.env
```

Fill in these lines. For the random ones, run the command shown and paste what it prints:

| Setting | Value |
|---|---|
| `POSTGRES_PASSWORD` | `python -c "import secrets; print(secrets.token_hex(24))"` |
| `TOKEN_ENCRYPTION_KEYS` | `1:` followed by `python -c "import secrets, base64; print(base64.b64encode(secrets.token_bytes(32)).decode())"` |
| `BOT_TOKEN`, `BOT_APPLICATION_ID` | from the developer portal |
| `PUBLIC_DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` | from the developer portal |
| `JWT_SECRET` | `python -c "import secrets; print(secrets.token_hex(32))"` |
| `SIZE_LIMIT` | `2147483648` (2 GB, room for a 7-hour session; the default is 512 MB) |

Start it:

```powershell
docker compose up -d
```

Craig's containers restart by themselves whenever Docker starts. When Discord changes something and Craig breaks, update it with:

```powershell
cd C:\Users\2shay\craig
git pull
docker compose pull
docker compose up -d
```

### 6. Turn on auto-recording

In your Discord server, run Craig's command:

```
/autorecord on channel:#your-voice-channel minimum:1
```

Craig now joins as soon as anyone joins that channel and stays until the last person leaves, so it doesn't depend on any one person staying in the call. Recordings shorter than the minimum length on the settings page (30 minutes by default) are thrown away, so someone popping in briefly doesn't become a session. If you'd rather it only start when you join, use `triggers:@you` instead of `minimum:1`, but then it also stops when you leave. Leave out `post-channel`, so Craig posts nothing in your channels: it just DMs whoever triggered it a download link, which you can ignore. Do this for each voice channel you play in.

Eversong 2 and Out of the Abyss share voice channels and players, so the script works out which campaign a recording belongs to, in this order:

1. **The Discord event.** When a recording starts, the script looks at your server's scheduled events and finds the one that's running (or due to start). If its name or description includes the campaign's name or one of its short names (`ES2`, `Eversong 2`, `OOTA`, `Out of the Abyss`, `Abyss` to start; add more under **Style & settings → Other names**), that settles it. It uses your Craig bot's token from `docker.env` to read the events, so there's nothing extra to set up.
2. **A /note.** Typing `/note OOTA` (or any campaign name) in Discord during the session does the same, if there's no event.
3. **Who was in the call** and **play day**. These only help if the groups or days differ, so for you they'll rarely decide anything.
4. **The names in the transcript.** If none of the above settles it, the session is filed under the default campaign for now and transcribed with spelling hints from both campaigns. Once the transcript is done, the script counts how often each campaign's own names come up: characters from its Cast page and names from its glossary. If one campaign clearly wins, the session moves there before Claude writes the draft. If neither does, it stays with the default.

Each session's page says which campaign it was filed under and why. If it's wrong, pick **Move to…** there, and Claude rewrites the draft for the right campaign.

### 7. Make the Session Scribe shortcut

In `C:\Users\2shay\session-scribe\pipeline`, double-click **`make-shortcuts.bat`**. It puts a **Session Scribe** shortcut, with the app icon, on your desktop, in the Start menu and in your startup folder.

Clicking it starts whatever isn't already running, in order: Docker Desktop (it waits for the engine), Craig, then the script. Anything already running is left alone, so it's safe to click any time something seems off. At login the same launcher runs minimized and closes itself when everything is up.

The first time the script starts, it sets up its own Python environment and clones the data repo, which takes a few minutes. After that it runs with no window, as the **Session Scribe** icon in the tray by the clock. If you don't see it, click the **^** arrow there; you can drag the icon out next to the clock to keep it in view. Right-click the icon for:

- **Show log**: a live view of what the script is doing. Double-clicking the icon does the same. Closing the log window doesn't stop anything.
- **Open web page**.
- **Update**: downloads the latest Session Scribe and restarts it, if there's anything new.
- **Restart script**.
- **Quit Session Scribe**: stops the script until you click the shortcut again.

If the script stops on its own, the icon pops up a notice and restarts it a minute later. To watch the script in a normal window instead, for troubleshooting, quit it from the tray and double-click `start-scribe.bat`.

The script's settings are in `pipeline\.env`, which the launcher makes from `.env.example` if it doesn't exist. The keys live in the data repo's secrets (Step 3), so you only need to edit it if your folders differ from the layout above. Only one copy of the script runs at a time; a second one exits right away.

Last laptop settings:

- **Settings → System → Power**: leave sleep on whatever you like. The laptop needs to be awake for the session and about half an hour after it. If it sleeps before the upload finishes, the script picks up where it stopped when it wakes.
- **Settings → Windows Update → Advanced options → Active hours**: cover your usual session times, so an update restart can't cut off a recording.

### 8. Fill in the cast

After the first recorded session, everyone Craig heard shows up on the **Cast** page, highlighted. Fill in who plays whom and mark yourself as DM. You can also add people ahead of time by Discord username.

---

## How a session goes

1. You join the voice channel. Craig starts recording. The session shows up on the web page as **Recording**.
2. The call ends. After 20 quiet minutes (in case Craig dropped and rejoined), the script exports each person's audio, cuts the silence, and uploads it to the private data repo. That takes a few minutes, and then the laptop is done.
3. The **Process sessions** Action picks it up and sends the audio to Groq. On the free tier Groq handles about two hours of audio per hour, so the Action does what it can, saves its progress, and carries on at the next hourly run (hourly over the weekend; once each weekday morning otherwise). A 7-hour weekend session usually finishes in 4–5 hours, and the audio is deleted from GitHub once it's done.
4. Claude reads the transcript alongside your style guide, campaign background, glossary, a few hand-picked example synopses, and the last three sessions. It takes notes first, then writes the synopsis.
5. The reviewer gets a direct message from the bot. On the web page they can read the draft, see what Claude wasn't sure about, edit it, or **Ask for changes** in plain words ("Taber opens the door, not Belasco") for Claude to redraft.
6. **Approve** marks it done (and posts it to a players' channel, if you've set one up). It's also added to "recent sessions," so the next synopsis has continuity.

If anything fails three times, the session shows **Needs attention** with the error and a **Try again** button, and the reviewers get a direct message.

Recordings under 30 minutes are ignored, so a quick voice chat doesn't become a session. You can change that on the settings page.

## The web page

- **Sessions**: what needs you, what's in progress, and every past session, searchable.
- **Add a session** (on the Sessions page): for a session nobody recorded. Type or paste what happened, then either **Post as session** to save it exactly as written, or **Write synopsis from outline** to have Claude turn your bullet points into a synopsis in the house style. That draft goes to review like any other, usually within a few minutes.
- **Cast**: Discord username → player → character, and who's the DM.
- **Glossary**: names Claude should spell right. It started with the ~220 names in your old synopses. Adding a short note ("Aracelli's father") helps Claude keep people straight.
- **+ New campaign…** (in the campaign menu): set up a one-shot or new campaign.
- **Style & settings**: the style guide, campaign background, which sessions to use as style examples, whether a campaign is still running and its play days, reviewers, and the Claude model.

## Notes

- **Playing on a weekday**: works the same, but once the free-tier limit kicks in, transcription only resumes each weekday morning, so a long session can take a few days. To hurry it, open the data repo's **Actions** tab → **Process sessions** → **Run workflow**, about once an hour. Or change the schedule in `.github/workflows/process.yml` to suit when you play.
- **Doing everything on the laptop instead**: set `PROCESS_ON=laptop` in `.env` and put the Claude and Groq keys there too. Then the laptop has to stay on until the draft is ready.
- **Speech-to-text**: Groq by default. Any OpenAI-style transcription service works, including a Whisper server on your own machine, by changing three lines in `.env`.
- **Campaigns**: Eversong is marked finished, so new recordings never go there, but its 161 sessions stay browsable. Eversong 2 starts empty and borrows four Eversong synopses as style examples, so the first drafts sound like yours. Once it has a few approved sessions of its own, you can mark those as examples instead (on each session's page). Fill in its campaign background and cast before the first session.
- **One-shots and new campaigns**: pick **+ New campaign…** in the campaign menu at the top of the web page. Give it a name and short names, pick which campaign's style to copy (it borrows that campaign's example synopses too), and optionally copy the cast with character names blank. Name the Discord event after it so recordings land there. When it's over, untick **Still running** in its settings.
- **Moving to a home server**: copy the Craig folder and this one, update the paths in `.env`, and start it there. The web page and data repo don't change.
- **Logs**: `scribe.log` in the work folder.
