"""End-to-end check of the room WebSocket through Quart's test client.

Generation is stubbed so no Google credentials or network are needed. Run
with `python -m tests.test_ws`.
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as server  # noqa: E402
from tests.test_room import RAW, SYNC  # noqa: E402


def fake_question(difficulties='', categories='', subcategories=''):
    return {'text': RAW, 'answer': 'Shakespeare', 'setName': 'Test Set', 'number': 1}


def fake_synthesize(owner_id, question, reading_speed):
    return {
        'id': 'abc123',
        'audioPath': f'/static/audio/{owner_id}/abc123/audio.mp3',
        'text': question['text'],
        'answer': question['answer'],
        'setName': question['setName'],
        'syncMap': SYNC,
        'expiredIds': [],
    }


async def recv_until(ws, kind, limit=20):
    for _ in range(limit):
        msg = json.loads(await ws.receive())
        if msg['type'] == kind:
            return msg['data']
    raise AssertionError(f'never received {kind}')


async def main():
    server.questions.random_tossup = fake_question
    server._synthesize_tossup_sync = fake_synthesize
    server.check_answer = lambda answer_line, given: 'accept' if given == 'Shakespeare' else 'reject'
    server.app.config['TESTING'] = True

    host = server.app.test_client()
    guest = server.app.test_client()

    # Create a room over HTTP as the host
    resp = await host.post('/rooms')
    data = await resp.get_json()
    assert data['success'], data
    code = data['code']
    assert len(code) == 4

    # The room page sets each browser's session id
    assert (await host.get(f'/room/{code}')).status_code == 200
    assert (await guest.get(f'/room/{code}')).status_code == 200
    # Lower-case codes redirect to the canonical one, unknown ones to the lobby
    assert (await host.get(f'/room/{code.lower()}')).status_code == 302
    assert (await host.get('/room/ZZZZ')).status_code == 302

    async with host.websocket(f'/ws/{code}') as hws, guest.websocket(f'/ws/{code}') as gws:
        # Clock handshake
        await hws.send(json.dumps({'type': 'clock', 't0': 1}))
        clock = await recv_until(hws, 'clock')
        assert clock['t0'] == 1 and clock['server'] > 0

        # Host joins first and therefore hosts
        await hws.send(json.dumps({'type': 'join', 'name': 'Ada'}))
        welcome = await recv_until(hws, 'welcome')
        host_id = welcome['playerId']
        state = await recv_until(hws, 'state')
        assert state['hostId'] == host_id and state['state'] == 'init'

        await gws.send(json.dumps({'type': 'join', 'name': 'Ben'}))
        guest_id = (await recv_until(gws, 'welcome'))['playerId']
        assert guest_id != host_id
        state = await recv_until(gws, 'state')
        assert {p['name'] for p in state['players']} == {'Ada', 'Ben'}

        # A guest pressing Next is refused
        await gws.send(json.dumps({'type': 'next'}))
        err = await recv_until(gws, 'error')
        assert 'host' in err['message'].lower()

        # The host starts a tossup; both browsers get the audio
        await hws.send(json.dumps({'type': 'next'}))
        audio = await recv_until(gws, 'audio')
        assert audio['audioPath'].endswith('/audio.mp3') and audio['duration'] == 5.0
        state = await recv_until(gws, 'state')
        while state['state'] != 'playTossup':
            state = await recv_until(gws, 'state')
        assert state['playback']['playing'] is True

        # Wait until the scheduled start has passed, then the guest buzzes
        await asyncio.sleep(state['playback']['position'] * -1 + 0.2)
        await gws.send(json.dumps({'type': 'buzz'}))
        state = await recv_until(hws, 'state')
        while state['state'] != 'buzzed':
            state = await recv_until(hws, 'state')
        assert state['buzzerId'] == guest_id
        assert state['timer']['kind'] == 'answer'

        # The host cannot answer for them
        await hws.send(json.dumps({'type': 'answer', 'answer': 'Shakespeare'}))
        assert 'turn' in (await recv_until(hws, 'error'))['message']

        await gws.send(json.dumps({'type': 'answer', 'answer': 'Shakespeare'}))
        result = await recv_until(hws, 'result')
        assert result['verdict'] == 'accept' and result['playerId'] == guest_id
        reveal = await recv_until(hws, 'reveal')
        assert reveal['answer'] == 'Shakespeare' and '(#)' in reveal['text']
        state = await recv_until(hws, 'state')
        while state['state'] != 'revealed':
            state = await recv_until(hws, 'state')
        ben = next(p for p in state['players'] if p['id'] == guest_id)
        assert ben['total'] in (10, 15)

    # Both sockets closed: the room is empty but still exists until the sweep
    room = server.rooms.get(code)
    assert room is not None and room.is_empty
    print('ok    websocket flow')

    await solo_flow()
    await voice_flow()
    await bonus_flow()


async def solo_flow():
    """Single player is a solo room seeded from, and saved to, the session."""
    player = server.app.test_client()
    other = server.app.test_client()

    # Scores from an earlier session are waiting in the cookie
    resp = await player.post('/save-settings', json={
        'difficulties': ['3'], 'subjects': ['History'], 'readingSpeed': 1.25,
        'allowRebuzz': True, 'powers': 1, 'tens': 2, 'negs': 0, 'total': 35,
    })
    assert (await resp.get_json())['success']

    page = await player.get('/play')
    assert page.status_code == 200
    html = (await page.get_data()).decode()
    assert 'data-solo="1"' in html
    code = html.split('data-room-code="')[1][:4]
    room = server.rooms.get(code)
    assert room.solo and room.settings['difficulties'] == ['3'] and room.settings['allowRebuzz'] is True

    # A reload lands in the same room; nobody else can get in
    page2 = await player.get('/play')
    assert code in (await page2.get_data()).decode()
    assert (await other.get(f'/room/{code}')).status_code == 302
    await other.get('/play')  # gives `other` a session id
    async with other.websocket(f'/ws/{code}') as ows:
        await ows.send(json.dumps({'type': 'join', 'name': 'Intruder'}))
        try:
            await asyncio.wait_for(ows.receive(), 1)
            got_message = True
        except Exception:  # closed with 4404, or nothing at all
            got_message = False
        assert not got_message or room.is_empty

    async with player.websocket(f'/ws/{code}') as ws:
        await ws.send(json.dumps({'type': 'join', 'name': 'You'}))
        me_id = (await recv_until(ws, 'welcome'))['playerId']
        state = await recv_until(ws, 'state')
        mine = next(p for p in state['players'] if p['id'] == me_id)
        assert (mine['powers'], mine['tens'], mine['total']) == (1, 2, 35)
        assert state['hostId'] == me_id

        await ws.send(json.dumps({'type': 'reset'}))
        # Joining sends a broadcast and a catch-up snapshot; read past them
        state = await recv_until(ws, 'state')
        while any(p['total'] != 0 for p in state['players']):
            state = await recv_until(ws, 'state')
        assert all(p['total'] == 0 for p in state['players'])

        await ws.send(json.dumps({'type': 'next'}))
        audio = await recv_until(ws, 'audio')
        assert 'expiredIds' in audio
    print('ok    solo flow')


async def voice_flow():
    """A spoken answer is posted as a WAV and judged like a typed one."""
    import io
    import wave

    from quart.datastructures import FileStorage

    heard = {}

    def fake_transcribe(audioPath=None, audio_bytes=None, client=None):
        heard['bytes'] = audio_bytes
        return 'Shakespeare'

    server.audioToText = fake_transcribe
    server.speech_client = object()  # voice_available() must be true

    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b'\x00\x00' * 4800)
    wav = buf.getvalue()

    def upload():
        return {'audio': FileStorage(io.BytesIO(wav), filename='answer.wav', content_type='audio/wav')}

    player = server.app.test_client()
    stranger = server.app.test_client()
    page = await player.get('/play')
    html = (await page.get_data()).decode()
    assert 'data-voice="1"' in html and 'voice-answer-toggle' in html
    code = html.split('data-room-code="')[1][:4]

    # Not in the room: refused
    resp = await stranger.post(f'/rooms/{code}/voice-answer', files=upload())
    assert resp.status_code == 403

    async with player.websocket(f'/ws/{code}') as ws:
        await ws.send(json.dumps({'type': 'join', 'name': 'You'}))
        me_id = (await recv_until(ws, 'welcome'))['playerId']

        # Nobody has buzzed: refused, and nothing is transcribed
        resp = await player.post(f'/rooms/{code}/voice-answer', files=upload())
        assert resp.status_code == 409 and 'bytes' not in heard

        await ws.send(json.dumps({'type': 'next'}))
        state = await recv_until(ws, 'state')
        while state['state'] != 'playTossup':
            state = await recv_until(ws, 'state')
        await asyncio.sleep(state['playback']['position'] * -1 + 0.2)
        await ws.send(json.dumps({'type': 'buzz'}))
        state = await recv_until(ws, 'state')
        while state['state'] != 'buzzed':
            state = await recv_until(ws, 'state')

        # An empty upload is a bad request and leaves the turn intact
        resp = await player.post(f'/rooms/{code}/voice-answer', form={'x': '1'})
        assert resp.status_code == 400

        resp = await player.post(f'/rooms/{code}/voice-answer', files=upload())
        body = await resp.get_json()
        assert resp.status_code == 200 and body['transcript'] == 'Shakespeare', body
        assert heard['bytes'] == wav

        pending = await recv_until(ws, 'state')
        assert pending['answerPending'] is True and pending['timer'] is None
        result = await recv_until(ws, 'result')
        assert result['verdict'] == 'accept' and result['given'] == 'Shakespeare' and result['playerId'] == me_id
        state = await recv_until(ws, 'state')
        while state['state'] != 'revealed':
            state = await recv_until(ws, 'state')
        assert state['answerPending'] is False

    # Without a speech client the page hides the option and the route says so
    server.speech_client = None
    page = await player.get('/play')
    assert 'data-voice="0"' in (await page.get_data()).decode()
    print('ok    voice flow')



async def bonus_flow():
    """Bonus mode over the socket: answer without buzzing, then fix a verdict."""
    from tests.test_room import BONUS_SYNC, packet_bonus

    def fake_bonus(difficulties='', categories='', subcategories=''):
        return packet_bonus(1)

    def fake_synth_bonus(owner_id, question, reading_speed):
        return {
            'id': 'bon1', 'setName': question['setName'], 'leadin': question['leadin'], 'expiredIds': [],
            'parts': [{'text': t, 'answer': a, 'value': 10, 'audioPath': f'/static/audio/{owner_id}/bon1/part{i}.mp3',
                       'syncMap': BONUS_SYNC} for i, (t, a) in enumerate(zip(question['parts'], question['answers']))],
        }

    server.questions.random_bonus = fake_bonus
    server._synthesize_bonus_sync = fake_synth_bonus
    server.check_answer = lambda answer_line, given: 'accept' if given == answer_line else 'reject'

    sets = await (await server.app.test_client().get('/api/sets')).get_json()
    assert any(entry['name'] == '2025 ACF Fall' and entry['packets'] == 15 for entry in sets['sets'])

    player = server.app.test_client()
    html = (await (await player.get('/play')).get_data()).decode()
    assert 'mode-select' in html and 'set-name-input' in html
    code = html.split('data-room-code="')[1][:4]

    async with player.websocket(f'/ws/{code}') as ws:
        await ws.send(json.dumps({'type': 'join', 'name': 'You'}))
        me_id = (await recv_until(ws, 'welcome'))['playerId']
        await ws.send(json.dumps({'type': 'settings', 'settings': {'mode': 'bonuses'}}))
        state = await recv_until(ws, 'state')
        while state['settings']['mode'] != 'bonuses':
            state = await recv_until(ws, 'state')

        await ws.send(json.dumps({'type': 'next'}))
        audio = await recv_until(ws, 'audio')
        assert audio['kind'] == 'bonus' and audio['part'] == 0 and audio['audioPath'].endswith('part0.mp3')

        await ws.send(json.dumps({'type': 'buzz'}))
        assert 'bonus' in (await recv_until(ws, 'error'))['message']

        await ws.send(json.dumps({'type': 'answer', 'answer': 'Wrong'}))
        result = await recv_until(ws, 'result')
        assert result['kind'] == 'bonus' and result['verdict'] == 'reject'
        part = await recv_until(ws, 'bonusPart')
        assert part['part'] == 0 and part['answer'] == 'Alpha'

        await ws.send(json.dumps({'type': 'toggle', 'part': 0}))
        override = await recv_until(ws, 'result')
        assert override['override'] and override['verdict'] == 'accept' and override['points'] == 10
        state = await recv_until(ws, 'state')
        while next(p for p in state['players'] if p['id'] == me_id)['bonusPoints'] != 10:
            state = await recv_until(ws, 'state')
    print('ok    bonus flow')

if __name__ == '__main__':
    asyncio.run(main())
