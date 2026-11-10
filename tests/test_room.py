"""Exercises the room engine with fake generation and answer checking.

Run with `python -m tests.test_room` or with pytest. Timers are shortened so
the whole file finishes in a few seconds of wall-clock time.
"""

import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from room import Room, RoomError, RoomManager, is_power, mark_text, power_mark_offset  # noqa: E402

RAW = 'This (pronounced "thiss") man wrote Hamlet. For 10 points, (*) name this playwright.'
WORDS = ['This', 'man', 'wrote', 'Hamlet.', 'For', '10', 'points,', 'name', 'this', 'playwright.']
SYNC = {'fragments': [
    {'begin': f'{i * 0.5:.3f}', 'end': f'{(i + 1) * 0.5:.3f}', 'lines': [w]} for i, w in enumerate(WORDS)
]}


class Fake:
    def __init__(self, verdicts=None, fail_generate=False):
        self.events = []
        self.verdicts = list(verdicts or [])
        self.fail_generate = fail_generate
        self.generated = 0

    async def generate(self, settings):
        self.generated += 1
        if self.fail_generate:
            raise RuntimeError('tts down')
        await asyncio.sleep(0.01)
        return {
            'tossupId': f't{self.generated}',
            'audioPath': f'/static/audio/x/t{self.generated}/audio.mp3',
            'text': RAW,
            'answer': 'Shakespeare',
            'setName': 'Test Set',
            'syncMap': SYNC,
        }

    async def check(self, answer_line, given):
        if self.verdicts:
            return self.verdicts.pop(0)
        return 'accept' if given.lower() == answer_line.lower() else 'reject'

    async def emit(self, event, payload, to=None):
        self.events.append((event, payload, to))

    def states(self):
        return [p['state'] for e, p, _ in self.events if e == 'state']

    def last_state(self):
        return [p for e, p, _ in self.events if e == 'state'][-1]

    def results(self):
        return [p for e, p, _ in self.events if e == 'result']


def make_room(fake, code='ABCD', **kw):
    kw.setdefault('grace_seconds', 0.3)
    kw.setdefault('answer_seconds', 0.3)
    kw.setdefault('start_lead', 0.0)
    return Room(code, fake.generate, fake.check, fake.emit, **kw)


# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------

def test_power_mark_offset_ignores_pronunciation_guides():
    # "This man wrote Hamlet. For 10 points," is 37 characters of spoken text
    assert power_mark_offset(RAW) == 37
    assert power_mark_offset('no mark here') is None


def test_is_power_by_position():
    pos = power_mark_offset(RAW)
    assert is_power(SYNC, pos, 0.2) is True        # during "This"
    assert is_power(SYNC, pos, 3.2) is True        # during "points," (starts at char 30)
    assert is_power(SYNC, pos, 3.6) is False       # during "name"
    assert is_power(SYNC, None, 0.2) is False      # no power mark at all


def test_mark_text_places_both_marks():
    pos = power_mark_offset(RAW)
    marked = mark_text(RAW, SYNC, pos, 1.1)  # buzz during "wrote"
    assert marked == 'This man wrote (#) Hamlet. For 10 points, (*) name this playwright.'
    dead = mark_text(RAW, SYNC, pos, None)
    assert '(#)' not in dead and '(*)' in dead


# ----------------------------------------------------------------------
# Room flow
# ----------------------------------------------------------------------

async def _flow_power_then_next():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    assert room.host_id == 'a'

    try:
        await room.next_tossup('b')
        assert False, 'non-host must not start a tossup'
    except RoomError:
        pass

    await room.next_tossup('a')
    assert room.state == 'playTossup'
    assert fake.states()[-2:] == ['generating', 'playTossup']
    assert any(e == 'audio' for e, _, _ in fake.events)

    await asyncio.sleep(0.15)
    await room.buzz('b')
    assert room.state == 'buzzed' and room.buzzer_id == 'b'

    # A second buzz while someone holds the buzz is refused
    try:
        await room.buzz('a')
        assert False
    except RoomError:
        pass

    await room.answer('b', 'Shakespeare')
    assert room.state == 'revealed'
    assert room.players['b'].powers == 1 and room.players['b'].total == 15
    assert fake.results()[-1]['verdict'] == 'accept' and fake.results()[-1]['power'] is True
    reveal = [p for e, p, _ in fake.events if e == 'reveal'][-1]
    assert '(#)' in reveal['text'] and reveal['answer'] == 'Shakespeare'


def test_flow_power_then_next():
    asyncio.run(_flow_power_then_next())


async def _flow_wrong_answer_no_rebuzz():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.next_tossup('a')
    await asyncio.sleep(0.05)
    await room.buzz('a')
    await room.answer('a', 'Marlowe')
    assert room.state == 'revealed'
    assert room.players['a'].negs == 1 and room.players['a'].total == -5


def test_flow_wrong_answer_no_rebuzz():
    asyncio.run(_flow_wrong_answer_no_rebuzz())


async def _flow_rebuzz_resumes_and_locks_out():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.update_settings('a', {'allowRebuzz': True})
    await room.next_tossup('a')
    await asyncio.sleep(0.05)

    await room.buzz('a')
    await room.answer('a', 'Marlowe')
    assert room.state == 'playTossup', 'audio resumes for the other player'
    assert room.players['a'].locked_out
    assert fake.last_state()['playback']['playing'] is True

    try:
        await room.buzz('a')
        assert False, 'locked-out player must not buzz again'
    except RoomError:
        pass

    await room.buzz('b')
    await room.answer('b', 'Shakespeare')
    assert room.state == 'revealed'
    assert room.players['b'].total in (10, 15)


def test_flow_rebuzz_resumes_and_locks_out():
    asyncio.run(_flow_rebuzz_resumes_and_locks_out())


async def _flow_prompt_restarts_timer():
    fake = Fake(verdicts=['prompt', 'accept'])
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    await room.buzz('a')
    await room.answer('a', 'Will')
    assert room.state == 'buzzed'
    assert fake.results()[-1]['verdict'] == 'prompt'
    await room.answer('a', 'William Shakespeare')
    assert room.state == 'revealed'


def test_flow_prompt_restarts_timer():
    asyncio.run(_flow_prompt_restarts_timer())


async def _flow_answer_timeout_counts_as_wrong():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    await room.buzz('a')
    await asyncio.sleep(0.5)
    assert room.state == 'revealed'
    assert room.players['a'].negs == 1


def test_flow_answer_timeout_counts_as_wrong():
    asyncio.run(_flow_answer_timeout_counts_as_wrong())


async def _flow_audio_end_grace_then_dead():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    # Audio is 5.0 s long per the sync map; wait for it and the grace period
    await asyncio.sleep(5.2)
    assert 'grace' in fake.states()
    await asyncio.sleep(0.4)
    assert room.state == 'revealed'
    assert room.players['a'].total == 0
    reveal = [p for e, p, _ in fake.events if e == 'reveal'][-1]
    assert '(#)' not in reveal['text']


def test_flow_audio_end_grace_then_dead():
    asyncio.run(_flow_audio_end_grace_then_dead())


async def _flow_pause_and_resume_holds_position():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    await asyncio.sleep(0.2)
    await room.pause('a')
    held = room.playBackAudioTimer.getPlaybackPosition()
    await asyncio.sleep(0.2)
    assert abs(room.playBackAudioTimer.getPlaybackPosition() - held) < 0.01
    assert fake.last_state()['playback']['playing'] is False
    try:
        await room.buzz('a')
        assert False, 'no buzzing while paused'
    except RoomError:
        pass
    await room.resume('a')
    await asyncio.sleep(0.1)
    assert room.playBackAudioTimer.getPlaybackPosition() > held


def test_flow_pause_and_resume_holds_position():
    asyncio.run(_flow_pause_and_resume_holds_position())


async def _flow_generation_failure_returns_to_init():
    fake = Fake(fail_generate=True)
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    assert room.state == 'init'
    assert any(e == 'error' for e, _, _ in fake.events)


def test_flow_generation_failure_returns_to_init():
    asyncio.run(_flow_generation_failure_returns_to_init())


async def _flow_host_leaves_transfers_and_buzzer_leaves_resolves():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.next_tossup('a')
    await room.buzz('b')
    await room.remove_player('b')
    assert room.state == 'revealed', 'a buzzer who disconnects forfeits'
    await room.remove_player('a')
    assert room.host_id is None and room.is_empty
    await room.add_player('b', 'Ben')
    assert room.host_id == 'b'


def test_flow_host_leaves_transfers_and_buzzer_leaves_resolves():
    asyncio.run(_flow_host_leaves_transfers_and_buzzer_leaves_resolves())


async def _flow_next_during_tossup_cancels_timers():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    await room.buzz('a')
    await room.next_tossup('a')
    assert room.state == 'playTossup'
    assert room.tossup.id == 't2'
    await asyncio.sleep(0.5)
    # The old answer timer must not have fired against the new tossup
    assert room.state == 'playTossup'
    assert room.players['a'].negs == 0


def test_flow_next_during_tossup_cancels_timers():
    asyncio.run(_flow_next_during_tossup_cancels_timers())


async def _preset_scores_and_reset():
    fake = Fake()
    room = make_room(fake)
    room.preset_scores['a'] = {'powers': 2, 'tens': 1, 'negs': 1}
    await room.add_player('a', 'Ada')
    assert room.players['a'].total == 35, 'saved solo scores are restored on first join'
    await room.add_player('b', 'Ben')
    room.players['b'].tens = 3
    try:
        await room.reset_scores('b')
        assert False, 'only the host resets scores'
    except RoomError:
        pass
    await room.reset_scores('a')
    assert all(p.total == 0 for p in room.players.values())


def test_preset_scores_and_reset():
    asyncio.run(_preset_scores_and_reset())


async def _expired_ids_reach_clients():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    real = fake.generate

    async def generate(settings):
        data = await real(settings)
        data['expiredTossupIds'] = ['old1']
        return data
    room._generate = generate
    await room.next_tossup('a')
    audio = [p for e, p, _ in fake.events if e == 'audio'][-1]
    assert audio['expiredTossupIds'] == ['old1']


async def _voice_answer_pauses_timer_and_judges():
    fake = Fake()
    room = make_room(fake, answer_seconds=0.4)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    await asyncio.sleep(0.15)
    await room.buzz('a')

    async def slow_transcribe():
        # Longer than the whole answer window: only survivable because the
        # timer is paused while the recording is out
        await asyncio.sleep(0.6)
        return 'Shakespeare'

    task = asyncio.create_task(room.answer_voice('a', slow_transcribe))
    await asyncio.sleep(0.05)
    assert room.answer_pending is True
    pending = fake.last_state()
    assert pending['answerPending'] is True and pending['timer'] is None

    # Typing while the recording is out is refused
    try:
        await room.answer('a', 'Marlowe')
        assert False, 'typed answer must wait for the transcript'
    except RoomError:
        pass

    assert await task == 'Shakespeare'
    assert room.answer_pending is False and room.state == 'revealed'
    assert fake.results()[-1]['verdict'] == 'accept' and fake.results()[-1]['given'] == 'Shakespeare'


def test_voice_answer_pauses_timer_and_judges():
    asyncio.run(_voice_answer_pauses_timer_and_judges())


async def _voice_answer_silence_resumes_timer():
    fake = Fake()
    room = make_room(fake, answer_seconds=0.5)
    await room.add_player('a', 'Ada')
    await room.next_tossup('a')
    await asyncio.sleep(0.15)
    await room.buzz('a')

    async def nothing_heard():
        await asyncio.sleep(0.05)
        return ''

    try:
        await room.answer_voice('a', nothing_heard)
        assert False, 'an empty transcript must not be judged'
    except RoomError as e:
        assert 'heard' in str(e).lower()
    # Still their turn, timer back on, and they can type
    assert room.state == 'buzzed' and room.answer_pending is False
    assert fake.last_state()['timer']['kind'] == 'answer'
    await room.answer('a', 'Shakespeare')
    assert fake.results()[-1]['verdict'] == 'accept'

    # A failing service is reported as such and resumes the timer too
    await room.next_tossup('a')
    await asyncio.sleep(0.15)
    await room.buzz('a')

    async def broken():
        raise RuntimeError('speech api down')

    try:
        await room.answer_voice('a', broken)
        assert False
    except RoomError as e:
        assert 'transcribe' in str(e).lower()
    assert room.state == 'buzzed'
    # ...and if they then do nothing, the resumed timer negs them
    await asyncio.sleep(0.8)
    assert room.state == 'revealed' and fake.results()[-1]['verdict'] == 'reject'


def test_voice_answer_silence_resumes_timer():
    asyncio.run(_voice_answer_silence_resumes_timer())


async def _voice_answer_abandoned_when_room_moves_on():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.next_tossup('a')
    await asyncio.sleep(0.15)
    await room.buzz('b')

    async def slow():
        await asyncio.sleep(0.3)
        return 'Shakespeare'

    task = asyncio.create_task(room.answer_voice('b', slow))
    await asyncio.sleep(0.05)
    await room.next_tossup('a')  # host moves on mid-transcription
    assert await task is None
    assert room.answer_pending is False
    assert not any(r['given'] == 'Shakespeare' for r in fake.results())

    # Not the buzzer's turn at all
    await asyncio.sleep(0.15)
    await room.buzz('a')
    try:
        await room.answer_voice('b', slow)
        assert False
    except RoomError:
        pass


def test_voice_answer_abandoned_when_room_moves_on():
    asyncio.run(_voice_answer_abandoned_when_room_moves_on())


def test_expired_ids_reach_clients():
    asyncio.run(_expired_ids_reach_clients())


async def _toggle_result_flips_score():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.next_tossup('a')
    await asyncio.sleep(0.05)
    await room.buzz('b')

    try:
        await room.toggle_result('b')
        assert False, 'no toggling before the reveal'
    except RoomError:
        pass

    await room.answer('b', 'Marlowe')
    assert room.state == 'revealed' and room.players['b'].total == -5
    assert fake.last_state()['tossup']['results']['b'] == {'correct': False, 'power': True, 'voided': False}

    try:
        await room.toggle_result('a')
        assert False, 'a player who did not answer cannot toggle'
    except RoomError:
        pass

    await room.toggle_result('b')
    b = room.players['b']
    assert (b.powers, b.tens, b.negs, b.total) == (1, 0, 0, 15)
    assert fake.results()[-1]['override'] and fake.results()[-1]['verdict'] == 'accept'
    assert fake.last_state()['tossup']['results']['b']['correct'] is True

    await room.toggle_result('b')
    assert (b.powers, b.tens, b.negs, b.total) == (0, 0, 1, -5)

    # A new tossup starts with no results to toggle
    await room.next_tossup('a')
    assert fake.last_state()['tossup']['results'] == {}


def test_toggle_result_flips_score():
    asyncio.run(_toggle_result_flips_score())


async def _solo_rebuzz_lets_the_player_buzz_again():
    fake = Fake()
    room = make_room(fake)
    room.solo = True
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'allowRebuzz': True})
    await room.next_tossup('a')
    await asyncio.sleep(0.05)

    await room.buzz('a')
    await room.answer('a', 'Marlowe')
    assert room.state == 'playTossup', 'the reading carries on after a solo neg'
    assert not room.players['a'].locked_out
    assert fake.last_state()['playback']['playing'] is True

    await room.buzz('a')
    await room.answer('a', 'Kyd')
    await room.buzz('a')
    await room.answer('a', 'Shakespeare')
    a = room.players['a']
    assert room.state == 'revealed'
    assert a.negs == 2 and a.powers + a.tens == 1, 'every wrong answer negs, as before'

    # Without rebuzz a solo neg still ends the tossup
    await room.update_settings('a', {'allowRebuzz': False})
    await room.next_tossup('a')
    await room.buzz('a')
    await room.answer('a', 'Marlowe')
    assert room.state == 'revealed'


def test_solo_rebuzz_lets_the_player_buzz_again():
    asyncio.run(_solo_rebuzz_lets_the_player_buzz_again())


async def _overturned_neg_voids_later_buzzes():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.update_settings('a', {'allowRebuzz': True})
    await room.next_tossup('a')
    await asyncio.sleep(0.05)
    await room.buzz('a')
    await room.answer('a', 'Marlowe')
    await room.buzz('b')
    await room.answer('b', 'Shakespeare')
    a, b = room.players['a'], room.players['b']
    assert room.state == 'revealed' and a.total == -5 and b.total == 15

    # Ada's neg was really right: she wins the tossup and Ben's buzz is void
    await room.toggle_result('a')
    assert (a.total, b.total) == (15, 0)
    assert fake.results()[-1]['voided'] == ['b']
    assert fake.last_state()['tossup']['results']['b']['voided'] is True
    try:
        await room.toggle_result('b')
        assert False, 'a voided answer cannot be toggled'
    except RoomError:
        pass

    # Flipping Ada back restores Ben's answer
    await room.toggle_result('a')
    assert (a.total, b.total) == (-5, 15)
    assert fake.results()[-1]['restored'] == ['b']


def test_overturned_neg_voids_later_buzzes():
    asyncio.run(_overturned_neg_voids_later_buzzes())


def test_room_manager_codes_and_sweep():
    fake = Fake()
    mgr = RoomManager()
    room = mgr.create(lambda code: make_room(fake, code))
    assert len(room.code) == 4 and mgr.get(room.code.lower()) is room
    room.last_activity = 0
    mgr.sweep()
    assert mgr.get(room.code) is None


if __name__ == '__main__':
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print(f'ok    {name}')
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f'FAIL  {name}: {type(e).__name__}: {e}')
    sys.exit(1 if failures else 0)
