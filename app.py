"""QBVReader web server.

Runs on Quart, the asyncio twin of Flask from the Pallets project, so that the
multiplayer room engine's timers share the server's event loop and browsers
can hold a WebSocket open to it. The single-player routes are unchanged apart
from becoming coroutines.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import time
from datetime import datetime, timedelta

from dotenv import load_dotenv
from google.cloud import speech, texttospeech
from quart import (Quart, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for, websocket)

from game import Room, RoomError, RoomManager
from game.modes import build_mode as build_room_mode
from util import questions
from util.audio import audioToText
from util.questions import check_answer
from util.sets import SetCatalog
from util.util import (create_tossup_folder, get_or_create_user_id, get_user_folder,
                       prune_tossup_folders, sweep_stale_sessions, synthesize_clip)

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()

app = Quart(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev')  # Needed for sessions
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=1)  # Optional: set session lifetime

# Configuration
app.config['UPLOAD_FOLDER'] = os.getenv('UPLOAD_FOLDER', 'static/audio')
# Quart would otherwise tell browsers to keep static files for 12 hours, so a
# changed stylesheet or script went unseen until then. With max-age 0 the
# browser revalidates each time and gets a cheap 304 while a file is unchanged.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.config['GOOGLE_APPLICATION_CREDENTIALS'] = os.getenv('GOOGLE_APPLICATION_CREDENTIALS')

# A spoken answer is at most ANSWER_SECONDS of 16-bit mono at 48 kHz, well
# under a megabyte; anything larger is not a real recording.
app.config['MAX_CONTENT_LENGTH'] = 4 * 1024 * 1024
# How long the speech service gets before the player is told to type instead
TRANSCRIBE_TIMEOUT_SECONDS = 12

# Ensure upload folder exists
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
logger.info(f"Using upload folder: {app.config['UPLOAD_FOLDER']}")

# Initialize Google Cloud Text-to-Speech client
try:
    # Set the environment variable for Google credentials
    if app.config['GOOGLE_APPLICATION_CREDENTIALS']:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = app.config['GOOGLE_APPLICATION_CREDENTIALS']
        # Initialize the client
        texttospeech_client = texttospeech.TextToSpeechClient()
        logger.info("Google Cloud Text-to-Speech client initialized successfully.")
    else:
        logger.error("GOOGLE_APPLICATION_CREDENTIALS environment variable not set")
        texttospeech_client = None
except Exception as e:
    logger.error(f"Error initializing Google Cloud Text-to-Speech client: {e}")
    texttospeech_client = None

# Speech-to-Text, for answers spoken into the microphone. Same credentials;
# the API has to be enabled on the project separately. Without a client the
# page hides the voice answer option and the endpoint answers 503.
try:
    speech_client = speech.SpeechClient() if app.config['GOOGLE_APPLICATION_CREDENTIALS'] else None
    if speech_client:
        logger.info("Google Cloud Speech-to-Text client initialized successfully.")
except Exception as e:
    logger.error(f"Error initializing Google Cloud Speech-to-Text client: {e}")
    speech_client = None


def voice_available() -> bool:
    return speech_client is not None


# ----------------------------------------------------------------------
# Question synthesis, shared by every room
#
# Each question gets its own folder under the room's audio folder: a tossup
# holds one clip, a bonus one clip per part. Blocking, so callers run these in
# a worker thread; a room pays the cost once per question, not per player.
# ----------------------------------------------------------------------

def _new_question_folder(owner_id: str):
    if not texttospeech_client:
        raise RuntimeError('Google Cloud Text-to-Speech client not initialized. Please check your credentials.')
    user_folder = get_user_folder(app, owner_id)
    question_id, folder = create_tossup_folder(user_folder)
    return user_folder, question_id, folder


def _housekeeping(owner_id: str, user_folder: str) -> list:
    """Drop the oldest questions past the retention cap, and reap folders
    left behind by sessions that closed without notice. Returns the ids of
    this owner's questions whose audio is gone."""
    expired_ids = prune_tossup_folders(user_folder)
    if expired_ids:
        logger.info(f"Pruned {len(expired_ids)} expired question folders for {owner_id}")
    swept = sweep_stale_sessions(app.config['UPLOAD_FOLDER'], keep_user_id=owner_id)
    if swept:
        logger.info(f"Swept {swept} stale session folders")
    return expired_ids


def _synthesize_tossup_sync(owner_id: str, question: dict, reading_speed: float) -> dict:
    user_folder, tossup_id, folder = _new_question_folder(owner_id)
    sync_map = synthesize_clip(question['text'], folder, 'audio', texttospeech_client, reading_speed)
    if not sync_map.get('fragments'):
        logger.warning(f"No sync map produced for tossup {tossup_id}; the text will only "
                       f"be shown once the tossup ends")
    return {
        'id': tossup_id,
        'audioPath': f"/static/audio/{owner_id}/{tossup_id}/audio.mp3",
        'text': question['text'],
        'answer': question['answer'],
        'setName': question.get('setName') or '',
        'syncMap': sync_map,
        'expiredIds': _housekeeping(owner_id, user_folder),
    }


def _synthesize_bonus_sync(owner_id: str, question: dict, reading_speed: float) -> dict:
    """The lead-in is read together with the first part, so the first clip
    sounds like a moderator reading straight through."""
    user_folder, bonus_id, folder = _new_question_folder(owner_id)
    parts = question.get('parts') or []
    if not parts:
        raise RuntimeError('This bonus has no parts.')
    texts = list(parts)
    leadin = (question.get('leadin') or '').strip()
    if leadin:
        texts[0] = f"{leadin} {texts[0]}"

    def clip(i):
        return synthesize_clip(texts[i], folder, f'part{i}', texttospeech_client, reading_speed)

    # Synthesis and alignment are mostly waiting on Google and ffmpeg, so the
    # parts are prepared side by side
    with ThreadPoolExecutor(max_workers=len(texts)) as pool:
        sync_maps = list(pool.map(clip, range(len(texts))))

    answers = question.get('answers') or []
    values = question.get('values') or []
    return {
        'id': bonus_id,
        'setName': question.get('setName') or '',
        'leadin': leadin,
        'parts': [{
            'text': texts[i],
            'answer': answers[i] if i < len(answers) else '',
            'value': values[i] if i < len(values) else 10,
            'audioPath': f"/static/audio/{owner_id}/{bonus_id}/part{i}.mp3",
            'syncMap': sync_maps[i],
        } for i in range(len(texts))],
        'expiredIds': _housekeeping(owner_id, user_folder),
    }


class LiveSource:
    """Questions from qbreader, read aloud by Google TTS, for one room."""

    def __init__(self, owner_id: str):
        self.owner_id = owner_id

    @staticmethod
    def _filters(settings):
        return (','.join(settings.get('difficulties') or []),
                ','.join(settings.get('subjects') or []),
                ','.join(settings.get('subcategories') or []))

    async def random_tossup(self, settings):
        question = await asyncio.to_thread(questions.random_tossup, *self._filters(settings))
        return await self.synth_tossup(question, settings)

    async def random_bonus(self, settings):
        question = await asyncio.to_thread(questions.random_bonus, *self._filters(settings))
        return await self.synth_bonus(question, settings)

    async def synth_tossup(self, question, settings):
        return await asyncio.to_thread(
            _synthesize_tossup_sync, self.owner_id, question, settings.get('readingSpeed', 1.0))

    async def synth_bonus(self, question, settings):
        return await asyncio.to_thread(
            _synthesize_bonus_sync, self.owner_id, question, settings.get('readingSpeed', 1.0))

    async def packet(self, set_name, number):
        return await asyncio.to_thread(questions.packet, set_name, number)

    async def num_packets(self, set_name):
        known = set_catalog.packets(set_name)
        if known:
            return known
        return await asyncio.to_thread(questions.num_packets, set_name)


# ----------------------------------------------------------------------
# The set catalog, for choosing a scrimmage packet
# ----------------------------------------------------------------------

set_catalog = SetCatalog()


@app.before_serving
async def refresh_set_catalog():
    """Bring data/sets.json up to date in the background once it is a week
    old. Set SETS_AUTO_REFRESH=0 to turn this off."""
    if os.getenv('SETS_AUTO_REFRESH', '1') == '0' or not set_catalog.stale:
        return

    async def run():
        try:
            summary = await asyncio.to_thread(
                set_catalog.refresh, questions.set_list, questions.num_packets)
            logger.info(f"Set catalog refreshed: {len(summary['added'])} added, "
                        f"{len(summary['changed'])} changed, {len(summary['removed'])} removed")
        except Exception as e:
            logger.warning(f"Could not refresh the set catalog: {e}")

    asyncio.ensure_future(run())


@app.route('/api/sets')
async def list_sets():
    return jsonify({'sets': set_catalog.as_list()})


# ----------------------------------------------------------------------
# Pages
# ----------------------------------------------------------------------

@app.context_processor
async def inject_globals():
    """Values every template can use; the shared footer needs the year."""
    return {'current_year': datetime.now().year}


@app.template_global()
def static_url(filename: str) -> str:
    """url_for('static') with the file's modification time as a version, so
    stylesheets and scripts get a new URL whenever they change and are never
    served stale from a browser or proxy cache."""
    try:
        version = int(os.stat(os.path.join(app.static_folder, filename)).st_mtime)
    except OSError:
        return url_for('static', filename=filename)
    return url_for('static', filename=filename, v=version)


@app.route('/')
async def landing():
    return await render_template('landing.html')

@app.route('/play')
async def play():
    """Single player is a solo room: the same engine and page as multiplayer,
    with one player who is always the host. The room code is remembered in
    the session so a reload lands back in the same game."""
    user_id = get_or_create_user_id()
    room = rooms.get(session.get('solo_room', ''))
    if room is None or not room.solo or room.owner_id != user_id:
        room = rooms.create(_make_room)
        room.solo = True
        room.owner_id = user_id
        _seed_solo_room(room, user_id)
        session['solo_room'] = room.code
        logger.info(f"Created solo room {room.code} for {user_id}")
    return await render_template('room.html', code=room.code, solo=True, voice=voice_available(),
                                 categories=questions.CATEGORIES)

@app.route('/install')
async def install():
    return await render_template('install.html')

@app.route('/changelog')
async def changelog():
    return await render_template('changelog.html')

@app.route('/privacy-policy')
async def privacy_policy():
    return await render_template('privacyPolicy.html')

@app.route('/terms-of-service')
async def terms_of_service():
    return await render_template('termsOfService.html')

@app.route('/about')
async def about():
    return await render_template('about.html')


# ----------------------------------------------------------------------
# Single-player persistence
#
# Scores and settings for solo play live in the browser's session cookie, as
# they always have, so they outlive the in-memory room. The solo page posts
# them after every change and a new solo room is seeded from them.
# ----------------------------------------------------------------------

def _seed_solo_room(room: Room, user_id: str):
    saved = session.get('game_settings') or {}
    if saved:
        packet = saved.get('packetNumber')
        room.settings.update({
            'mode': saved.get('mode') if saved.get('mode') in ('tossups', 'bonuses', 'scrimmage') else 'tossups',
            'difficulties': [str(d) for d in saved.get('difficulties') or []],
            'readingSpeed': float(saved.get('readingSpeed') or 1.0),
            'allowRebuzz': bool(saved.get('allowRebuzz', False)),
            'setName': str(saved.get('setName') or ''),
            'packetNumber': int(packet) if isinstance(packet, int) and packet > 0 else None,
        })
        room.settings['subjects'], room.settings['subcategories'] = questions.clean_subjects(
            saved.get('subjects'), saved.get('subcategories'))
        room.mode = build_room_mode(room)
    scores = session.get('scores') or {}
    if scores:
        room.preset_scores[user_id] = scores


@app.route('/audio/<path:filename>')
async def serve_audio(filename):
    try:
        return await send_from_directory(app.config['UPLOAD_FOLDER'], filename)
    except Exception as e:
        logger.error(f"Error serving audio file {filename}: {e}")
        return jsonify({'error': str(e)}), 404

@app.route('/save-settings', methods=['POST'])
async def save_settings():
    try:
        data = await request.get_json()
        session['game_settings'] = {
            'mode': data.get('mode', 'tossups'),
            'setName': data.get('setName', ''),
            'packetNumber': data.get('packetNumber'),
            'difficulties': data.get('difficulties', []),
            'subjects': data.get('subjects', []),
            'subcategories': data.get('subcategories', []),
            'readingSpeed': data.get('readingSpeed', 1.0),
            'showText': data.get('showText', True),
            'voiceAnswer': data.get('voiceAnswer', False),
            'allowRebuzz': data.get('allowRebuzz', False),
        }
        session['scores'] = {
            'powers': data.get('powers', 0),
            'tens': data.get('tens', 0),
            'negs': data.get('negs', 0),
            'bonusPoints': data.get('bonusPoints', 0),
            'bonusesHeard': data.get('bonusesHeard', 0),
            'total': data.get('total', 0)
        }
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"Error saving settings: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

# ----------------------------------------------------------------------
# Multiplayer rooms
# ----------------------------------------------------------------------

class Connections:
    """The open WebSockets for each room, keyed by player. A player may have
    more than one tab open; each tab gets its own outbound queue and the
    player only leaves the room when the last tab closes."""

    def __init__(self):
        self._rooms: dict[str, dict[str, set[asyncio.Queue]]] = {}

    def add(self, code: str, player_id: str, queue: asyncio.Queue):
        self._rooms.setdefault(code, {}).setdefault(player_id, set()).add(queue)

    def remove(self, code: str, player_id: str, queue: asyncio.Queue):
        players = self._rooms.get(code)
        if not players:
            return
        queues = players.get(player_id)
        if queues:
            queues.discard(queue)
            if not queues:
                players.pop(player_id, None)
        if not players:
            self._rooms.pop(code, None)

    def has_player(self, code: str, player_id: str) -> bool:
        return bool(self._rooms.get(code, {}).get(player_id))

    async def emit(self, code: str, event: str, payload: dict, to: str | None = None):
        message = json.dumps({'type': event, 'data': payload})
        players = self._rooms.get(code, {})
        targets = [to] if to is not None else list(players)
        for player_id in targets:
            for queue in players.get(player_id, ()):
                queue.put_nowait(message)


rooms = RoomManager()
connections = Connections()


def _make_room(code: str) -> Room:
    async def check(answer_line, given):
        return await asyncio.to_thread(check_answer, answer_line, given)

    async def emit(event, payload, to=None):
        await connections.emit(code, event, payload, to)

    return Room(code, LiveSource(f'room-{code}'), check, emit)


@app.route('/multiplayer')
async def multiplayer():
    get_or_create_user_id()
    missing = request.args.get('missing', '')
    return await render_template('multiplayer.html', missing=missing.upper()[:8])

@app.route('/rooms', methods=['POST'])
async def create_room():
    get_or_create_user_id()
    room = rooms.create(_make_room)
    logger.info(f"Created room {room.code}")
    return jsonify({'success': True, 'code': room.code, 'url': url_for('room_page', code=room.code)})

@app.route('/room/<code>')
async def room_page(code):
    room = rooms.get(code)
    user_id = get_or_create_user_id()
    if room is None or (room.solo and room.owner_id != user_id):
        return redirect(url_for('multiplayer', missing=code))
    if room.solo:
        return redirect(url_for('play'))
    if code != room.code:
        return redirect(url_for('room_page', code=room.code))
    return await render_template('room.html', code=room.code, solo=False, voice=voice_available(),
                                 categories=questions.CATEGORIES)


@app.route('/rooms/<code>/voice-answer', methods=['POST'])
async def voice_answer(code):
    """The buzzer's spoken answer, as a WAV recording in the `audio` field.

    The room pauses the answer timer while the clip is transcribed and then
    judges the transcript exactly as if it had been typed; the verdict reaches
    everyone over the WebSocket as usual. The response only tells the sender
    what was heard, or why they should type instead.
    """
    room = rooms.get(code)
    player_id = session.get('user_id')
    if room is None or not player_id or not connections.has_player(room.code, player_id):
        return jsonify({'success': False, 'error': 'You are not in this room.'}), 403
    if not voice_available():
        return jsonify({'success': False, 'error': 'Voice answers are not available on this server.'}), 503

    files = await request.files
    upload = files.get('audio')
    data = upload.read() if upload is not None else b''
    if not data:
        return jsonify({'success': False, 'error': 'No recording was sent.'}), 400

    async def transcribe():
        return await asyncio.wait_for(
            asyncio.to_thread(audioToText, audio_bytes=data, client=speech_client),
            TRANSCRIBE_TIMEOUT_SECONDS)

    try:
        transcript = await room.answer_voice(player_id, transcribe)
    except RoomError as e:
        return jsonify({'success': False, 'error': str(e)}), 409
    return jsonify({'success': True, 'transcript': transcript})


@app.websocket('/ws/<code>')
async def room_socket(code):
    room = rooms.get(code)
    player_id = session.get('user_id')
    if room is None or not player_id or (room.solo and room.owner_id != player_id):
        await websocket.close(4404, 'No such room')
        return

    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue()
    connections.add(room.code, player_id, queue)

    async def pump():
        while True:
            await websocket.send(await queue.get())

    async def guarded(coro):
        # Long actions (generation, the answer check) run as their own task
        # so the socket keeps reading; rule violations go back to the sender.
        try:
            await coro
        except RoomError as e:
            await connections.emit(room.code, 'error', {'message': str(e)}, to=player_id)
        except Exception:
            logger.exception('Unhandled error in room %s', room.code)

    pump_task = asyncio.ensure_future(pump())
    joined = False
    try:
        while True:
            raw = await websocket.receive()
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            kind = msg.get('type')

            if kind == 'clock':
                await websocket.send(json.dumps({'type': 'clock', 'data': {
                    't0': msg.get('t0'), 'server': time.time() * 1000}}))
                continue

            if kind == 'join':
                await room.add_player(player_id, msg.get('name', ''))
                joined = True
                await websocket.send(json.dumps({'type': 'welcome', 'data': {'playerId': player_id}}))
                await room.send_catch_up(player_id)
                continue

            if not joined:
                await connections.emit(room.code, 'error', {'message': 'Join the room first.'}, to=player_id)
                continue

            if kind == 'settings':
                await guarded(room.update_settings(player_id, msg.get('settings') or {}))
            elif kind == 'next':
                asyncio.ensure_future(guarded(room.next_round(player_id)))
            elif kind == 'pause':
                await guarded(room.pause(player_id))
            elif kind == 'resume':
                await guarded(room.resume(player_id))
            elif kind == 'buzz':
                await guarded(room.buzz(player_id))
            elif kind == 'answer':
                asyncio.ensure_future(guarded(room.answer(player_id, msg.get('answer') or '')))
            elif kind == 'ended':
                await guarded(room.audio_ended(player_id))
            elif kind == 'reset':
                await guarded(room.reset_scores(player_id))
            elif kind == 'toggle':
                part = msg.get('part')
                await guarded(room.toggle_result(player_id, part if isinstance(part, int) else None))
    finally:
        pump_task.cancel()
        connections.remove(room.code, player_id, queue)
        if joined and not connections.has_player(room.code, player_id):
            await room.remove_player(player_id)


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    host = os.getenv('HOST', '0.0.0.0')
    # logging.getLogger('asyncio').setLevel(logging.ERROR)
    app.run(host=host, port=port, debug=True)
