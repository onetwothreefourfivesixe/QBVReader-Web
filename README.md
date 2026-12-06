# QBVReader - Web

**Live at [qbv-reader.com](https://www.qbv-reader.com/).**

The web version of QBVReader, a quiz bowl practice app that reads tossups aloud. Questions come
from the [QBReader](https://www.qbreader.org) database, are synthesized with Google Cloud
Text-to-Speech, and are shown on screen word by word as they are read. Buzz whenever you know
the answer, type it in, and it is checked against the answer line. Scores are tracked as
powers, tens, and negs, just like a real match.

The same project also ships as a Discord bot; the Install page in the app links to it.

## Features

- Three game modes:
  - **Tossups**: random tossups matching your filters.
  - **Bonuses**: random bonuses. Each part is read in turn, and you can type an answer at any
    time; there is no buzzer. Every player in a room answers each part on their own.
  - **Scrimmage**: one packet of a set, in order. Its 20 tossups are read, and each tossup's bonus
    follows whenever somebody gets it.
- Reads questions aloud at a reading speed you choose, from 0.75x to 1.5x.
- Shows the tossup text in sync with the audio, or hides it if you would rather listen.
- Filters by difficulty (middle school through hard college nationals) and by subject.
- Buzz with the button or the spacebar, then answer within the ten-second timer. A tossup that
  finishes without a buzz gives you eight more seconds before it is dead.
- Detects whether a buzz landed before the power mark and scores 15, 10, or -5 accordingly.
  Bonus points are added to the total and shown as points per bonus (PPB).
- Optional re-buzzing after a wrong answer.
- Keeps a history of the tossups read this session, each with its text, answer line, your
  answer, and a replayable copy of the audio.
- Remembers your settings and running score between visits.

Keyboard shortcuts: **N** for the next tossup, **P** to pause, **Space** to buzz.

## How a tossup is made

1. `util/questions.py` asks the QBReader API for a random tossup matching the chosen
   difficulties and subjects (or, in a scrimmage, for the whole packet at once).
2. `util/audio.py` strips pronunciation guides and the power mark from the text, sends the
   result to Google Cloud Text-to-Speech, and saves an MP3.
3. The same module runs [aeneas](https://github.com/readbeyond/aeneas) to align the audio with
   the text, producing a sync map of when each word is spoken.
4. `app.py` returns the audio path, the text, the answer line, the sync map, and the power-mark
   position to the browser, which plays the audio and reveals the text as it goes.
5. When you answer, the browser sends it back and `util/questions.py` asks the QBReader
   answer checker whether it should be accepted, rejected, or prompted.

A bonus is made the same way, with one clip per part (the lead-in is read with the first part).
The parts are synthesized in parallel. In a scrimmage, the next tossup and the current tossup's
bonus are prepared while the current tossup is read, so there is rarely a wait.

Generated files live under `static/audio/<room>/<question id>/`. The server keeps the last
45 questions per room (enough for a whole scrimmage) so they can be replayed from the history list, sweeps sessions that have
been quiet for six hours, and the browser asks for its own files to be removed after an hour of
inactivity.

## Requirements

- Python 3.12
- `ffmpeg` and `espeak`, which aeneas needs for alignment, plus the development headers it
  compiles against (`libespeak-dev`, `festival-dev` and `libestools-dev` on Debian/Ubuntu)
- A Google Cloud project with the Text-to-Speech API enabled and a service account key

## Setup

1. Create a virtual environment:

   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

2. Install the dependencies:

   ```bash
   pip install -r requirements.txt
   ```

   aeneas is deliberately not listed in `requirements.txt`. The PyPI release (1.7.3.0) cannot
   build on Python 3.12, so the Dockerfile installs a fork that can, against a pinned NumPy 1.x:

   ```bash
   pip install "numpy==1.26.4" "setuptools==84.2.1" "wheel==0.48.0"
   pip install --no-build-isolation "aeneas @ git+https://github.com/avinashvarna/aeneas.git@3a9bc17c0e578f3f39a27954650a1f9b821ee5f2"
   ```

3. Put your Google service account key in the project folder (for example `credentials.json`) and
   create a `.env` file pointing at it:

   ```
   GOOGLE_CLOUD_PROJECT=your-project-id
   GOOGLE_APPLICATION_CREDENTIALS=credentials.json
   SECRET_KEY=change-me
   ```

   Both the key file and `.env` are ignored by git.

## Running

```bash
python app.py
```

The app is available at `http://localhost:5000`. In production it runs under gunicorn:

```bash
gunicorn -w 4 -b 0.0.0.0:5000 app:app
```

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `SECRET_KEY` | `dev` | Signs the session cookie that holds your settings and score |
| `GOOGLE_APPLICATION_CREDENTIALS` | none | Path to the service account key; required for audio |
| `UPLOAD_FOLDER` | `static/audio` | Where generated audio is written |
| `PORT`, `HOST` | `5000`, `0.0.0.0` | Where the development server listens |
| `SETS_AUTO_REFRESH` | `1` | Set to `0` to stop the server updating `data/sets.json` when it is a week old |

### The set list

Scrimmages pick a set and packet from `data/sets.json` (set name to number of packets), which
`/api/sets` serves to the page. To bring it up to date by hand:

```bash
python -m scripts.update_sets          # new sets, and recount this year's and last year's
python -m scripts.update_sets --full   # recount every set
python -m scripts.update_sets --dry-run
```

The server also runs the incremental update in the background at startup whenever the file is
more than a week old. A set missing from the file still works: its packet count is fetched from
QBReader when the scrimmage starts.

## Project structure

- `app.py`: Flask application, routes, and the Text-to-Speech client
- `game/`: The room engine. `room.py` holds players, settings, and scores; `tossup.py` and
  `bonus.py` run one question each; `modes.py` chooses what comes next (random tossups, random
  bonuses, or a scrimmage packet)
- `util/questions.py`: QBReader API calls for tossups, bonuses, packets, sets, and answer checking
- `util/sets.py`, `scripts/update_sets.py`, `data/sets.json`: The set catalog for scrimmages
- `util/audio.py`: Text cleanup, speech synthesis, and audio-to-text alignment
- `util/util.py`: Session folders, retention, and cleanup of generated audio
- `templates/`: The landing, play, install, changelog, privacy policy, and terms pages
- `static/js/main.js`: The play page: settings, timers, buzzing, scoring, and keyboard shortcuts
- `static/js/room.js`: The play page for solo and multiplayer: settings, buzzing, answering, scoring
- `static/js/bonus-view.js`: Draws a bonus's parts in the question box
- `static/js/tossup.js`: Syncs the question text to the audio as it is read
- `static/js/history.js`: The list of questions read this session
- `static/js/storage.js`: Asks the server to remove this session's audio after an idle hour
- `static/css/`: Stylesheets for the play page and the content pages
- `static/audio/`: Generated audio, one folder per session (ignored by git)
