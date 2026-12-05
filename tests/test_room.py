"""Exercises the room engine with fake generation and answer checking.

Run with `python -m tests.test_room` or with pytest. Timers are shortened so
the whole file finishes in a few seconds of wall-clock time.
"""

import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from game import Room, RoomError, RoomManager, is_power, mark_text, power_mark_offset  # noqa: E402

RAW = 'This (pronounced "thiss") man wrote Hamlet. For 10 points, (*) name this playwright.'
WORDS = ['This', 'man', 'wrote', 'Hamlet.', 'For', '10', 'points,', 'name', 'this', 'playwright.']
SYNC = {'fragments': [
    {'begin': f'{i * 0.5:.3f}', 'end': f'{(i + 1) * 0.5:.3f}', 'lines': [w]} for i, w in enumerate(WORDS)
]}


BONUS_WORDS = ['For', '10', 'points', 'each', 'name', 'this', 'thing.']
BONUS_SYNC = {'fragments': [
    {'begin': f'{i * 0.1:.3f}', 'end': f'{(i + 1) * 0.1:.3f}', 'lines': [w]} for i, w in enumerate(BONUS_WORDS)
]}  # 0.7 s per part


def packet_tossup(n):
    return {'text': RAW, 'answer': 'Shakespeare', 'setName': 'Test Set', 'number': n}


def packet_bonus(n):
    return {'leadin': f'Bonus {n} lead-in.', 'parts': ['Part one.', 'Part two.', 'Part three.'],
            'answers': ['Alpha', 'Beta', 'Gamma'], 'values': [10, 10, 10],
            'setName': 'Test Set', 'number': n}


class Fake:
    """Question source, answer checker and emitter in one."""

    def __init__(self, verdicts=None, fail_generate=False, packet_size=20, bonus_count=None):
        self.events = []
        self.verdicts = list(verdicts or [])
        self.fail_generate = fail_generate
        self.generated = 0
        self.synthesized = []
        self.packets_fetched = []
        self.packet_size = packet_size
        self.bonus_count = packet_size if bonus_count is None else bonus_count
        self.expired = []

    # Source ----------------------------------------------------------------
    async def random_tossup(self, settings):
        return await self.synth_tossup(packet_tossup(None), settings)

    async def random_bonus(self, settings):
        return await self.synth_bonus(packet_bonus(None), settings)

    async def synth_tossup(self, question, settings):
        self.generated += 1
        self.synthesized.append(('tossup', question.get('number')))
        if self.fail_generate:
            raise RuntimeError('tts down')
        await asyncio.sleep(0.01)
        return {
            'id': f't{self.generated}',
            'audioPath': f'/static/audio/x/t{self.generated}/audio.mp3',
            'text': question['text'],
            'answer': question['answer'],
            'setName': question['setName'],
            'syncMap': SYNC,
            'expiredIds': list(self.expired),
        }

    async def synth_bonus(self, question, settings):
        self.generated += 1
        self.synthesized.append(('bonus', question.get('number')))
        if self.fail_generate:
            raise RuntimeError('tts down')
        await asyncio.sleep(0.01)
        bid = f'b{self.generated}'
        return {
            'id': bid,
            'setName': question['setName'],
            'leadin': question['leadin'],
            'parts': [{'text': t, 'answer': a, 'value': v,
                       'audioPath': f'/static/audio/x/{bid}/part{i}.mp3', 'syncMap': BONUS_SYNC}
                      for i, (t, a, v) in enumerate(zip(question['parts'], question['answers'], question['values']))],
            'expiredIds': [],
        }

    async def packet(self, set_name, number):
        self.packets_fetched.append((set_name, number))
        return {'tossups': [packet_tossup(n) for n in range(1, self.packet_size + 1)],
                'bonuses': [packet_bonus(n) for n in range(1, self.bonus_count + 1)]}

    async def num_packets(self, set_name):
        return 3 if set_name == 'Test Set' else 0

    # Checker and emitter -----------------------------------------------------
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

    def of(self, kind):
        return [p for e, p, _ in self.events if e == kind]


async def wait_for(condition, timeout=3.0):
    """Poll until `condition()` holds; timers tick every 0.1 s."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, 'timed out waiting'
        await asyncio.sleep(0.02)


def make_room(fake, code='ABCD', **kw):
    kw.setdefault('grace_seconds', 0.3)
    kw.setdefault('answer_seconds', 0.3)
    kw.setdefault('start_lead', 0.0)
    kw.setdefault('bonus_answer_seconds', 0.3)
    kw.setdefault('bonus_part_pause', 0.05)
    return Room(code, fake, fake.check, fake.emit, **kw)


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
    assert room.state == 'buzzed' and room.round.buzzer_id == 'b'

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
    held = room.round.reading.tracker.getPlaybackPosition()
    await asyncio.sleep(0.2)
    assert abs(room.round.reading.tracker.getPlaybackPosition() - held) < 0.01
    assert fake.last_state()['playback']['playing'] is False
    try:
        await room.buzz('a')
        assert False, 'no buzzing while paused'
    except RoomError:
        pass
    await room.resume('a')
    await asyncio.sleep(0.1)
    assert room.round.reading.tracker.getPlaybackPosition() > held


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
    fake.expired = ['old1']
    await room.next_tossup('a')
    audio = [p for e, p, _ in fake.events if e == 'audio'][-1]
    assert audio['expiredIds'] == ['old1']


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
    assert room.round.answer_pending is True
    pending = fake.last_state()
    assert pending['answerPending'] is True and pending['timer'] is None

    # Typing while the recording is out is refused
    try:
        await room.answer('a', 'Marlowe')
        assert False, 'typed answer must wait for the transcript'
    except RoomError:
        pass

    assert await task == 'Shakespeare'
    assert room.round.answer_pending is False and room.state == 'revealed'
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
    assert room.state == 'buzzed' and room.round.answer_pending is False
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
    assert room.round.answer_pending is False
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


def test_clean_subjects_follows_qbreader_meaning():
    from util.questions import clean_subjects
    # Narrowed categories keep their parts; whole ones list none
    assert clean_subjects(['Science', 'History'], ['Biology', 'Physics']) == (['Science', 'History'], ['Biology', 'Physics'])
    # Every part chosen is the same as the whole category
    assert clean_subjects(['Science'], ['Biology', 'Chemistry', 'Physics', 'Other Science']) == (['Science'], [])
    # A part whose category is not chosen, or an unknown name, is dropped
    assert clean_subjects(['History'], ['Biology', 'Nope']) == (['History'], [])
    assert clean_subjects(['Nope', 'History', 'History']) == (['History'], [])
    # Trash is now Pop Culture; qbreader ignores the old name
    assert clean_subjects(['Trash'], ['Video Games']) == (['Pop Culture'], ['Video Games'])


def test_question_filters_send_subcategories():
    from util.questions import _filters
    params = _filters('3,4', 'Science,History', 'Biology')
    assert params['categories'] == 'Science,History' and params['subcategories'] == 'Biology'
    assert 'subcategories' not in _filters('3', 'History', '')


async def _subcategory_settings():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'subjects': ['Science', 'Trash'], 'subcategories': ['Biology', 'Movies']})
    assert room.settings['subjects'] == ['Science', 'Pop Culture']
    assert room.settings['subcategories'] == ['Biology', 'Movies']
    # Dropping a category drops its parts, even from a client that sends only subjects
    await room.update_settings('a', {'subjects': ['Pop Culture']})
    assert room.settings['subjects'] == ['Pop Culture'] and room.settings['subcategories'] == ['Movies']


def test_subcategory_settings():
    asyncio.run(_subcategory_settings())


def test_room_manager_codes_and_sweep():
    fake = Fake()
    mgr = RoomManager()
    room = mgr.create(lambda code: make_room(fake, code))
    assert len(room.code) == 4 and mgr.get(room.code.lower()) is room
    room.last_activity = 0
    mgr.sweep()
    assert mgr.get(room.code) is None


# ----------------------------------------------------------------------
# Bonuses
# ----------------------------------------------------------------------

async def _bonus_solo_answer_early_and_timeout():
    fake = Fake()
    room = make_room(fake)
    room.solo = True
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'mode': 'bonuses'})
    await room.next_round('a')
    assert room.state == 'readingPart' and room.bonus.part_index == 0
    assert fake.of('audio')[-1]['kind'] == 'bonus' and fake.of('audio')[-1]['part'] == 0

    # No buzzing on a bonus, and voice is for tossups only
    for action in (room.buzz('a'), room.answer_voice('a', None)):
        try:
            await action
            assert False
        except RoomError:
            pass

    # Answering mid-reading ends the part at once in solo
    await room.answer('a', 'Alpha')
    assert room.state == 'partRevealed'
    assert room.players['a'].bonus_points == 10
    assert fake.of('bonusPart')[-1]['answer'] == 'Alpha'

    # Part two starts after the pause; let it run out with no answer
    await wait_for(lambda: room.state == 'readingPart' and room.bonus.part_index == 1)
    await wait_for(lambda: room.state == 'answeringPart')
    await wait_for(lambda: room.bonus.parts[1].revealed)
    assert 'a' not in room.bonus.parts[1].results

    # Part three, wrong answer: the bonus ends
    await wait_for(lambda: room.state == 'readingPart' and room.bonus.part_index == 2)
    await room.answer('a', 'Delta')
    assert room.state == 'revealed'
    a = room.players['a']
    assert (a.bonus_points, a.bonuses_heard, a.total, a.ppb) == (10, 1, 10, 10.0)
    reveal = fake.of('reveal')[-1]
    assert reveal['kind'] == 'bonus' and [p['answer'] for p in reveal['parts']] == ['Alpha', 'Beta', 'Gamma']

    # Mark the wrong part as correct, then a part never answered cannot be
    await room.toggle_result('a', 2)
    assert a.bonus_points == 20
    try:
        await room.toggle_result('a', 1)
        assert False
    except RoomError:
        pass


def test_bonus_solo_answer_early_and_timeout():
    asyncio.run(_bonus_solo_answer_early_and_timeout())


async def _bonus_multiplayer_waits_for_everyone_and_hides_verdicts():
    fake = Fake()
    room = make_room(fake, bonus_answer_seconds=5)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.update_settings('a', {'mode': 'bonuses'})
    await room.next_round('a')

    await room.answer('a', 'Alpha')
    assert room.state == 'readingPart', 'the part waits for Ben'
    assert fake.results()[-1]['verdict'] == 'accept'
    # Ada's verdict went to Ada alone, and nobody's score has moved yet
    assert all(to == 'a' for e, p, to in fake.events if e == 'result')
    assert room.players['a'].bonus_points == 0
    snap = fake.last_state()
    assert snap['bonus']['answered'] == ['a'] and 'answer' not in snap['bonus']['parts'][0]

    try:
        await room.answer('a', 'Alpha again')
        assert False, 'one answer per part'
    except RoomError:
        pass

    await room.answer('b', 'Wrong')
    assert room.state == 'partRevealed'
    assert room.players['a'].bonus_points == 10 and room.players['b'].bonus_points == 0
    part = fake.of('bonusPart')[-1]
    assert part['results']['a']['correct'] and not part['results']['b']['correct']

    # Ben leaves during part two: Ada's answer is then enough
    await wait_for(lambda: room.state == 'readingPart' and room.bonus.part_index == 1)
    await room.answer('a', 'Beta')
    assert room.state == 'readingPart'
    await room.remove_player('b')
    assert room.state == 'partRevealed'
    assert room.players['b'].bonuses_heard == 1


def test_bonus_multiplayer_waits_for_everyone_and_hides_verdicts():
    asyncio.run(_bonus_multiplayer_waits_for_everyone_and_hides_verdicts())


async def _bonus_prompt_and_answer_judged_after_timeout():
    fake = Fake(verdicts=['prompt'])
    room = make_room(fake)
    room.solo = True
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'mode': 'bonuses'})
    await room.next_round('a')
    await room.answer('a', 'Alp')
    assert room.state == 'readingPart' and fake.results()[-1]['verdict'] == 'prompt'
    await room.answer('a', 'Alpha')
    assert room.state == 'partRevealed'

    # An answer still at the checker when time runs out is judged, not lost
    await wait_for(lambda: room.state == 'readingPart' and room.bonus.part_index == 1)
    slow = asyncio.Event()

    async def slow_check(answer_line, given):
        await slow.wait()
        return 'accept'
    room._check = slow_check
    task = asyncio.create_task(room.answer('a', 'Beta'))
    await asyncio.sleep(0.05)
    await room.bonus._close_part()
    assert room.state == 'readingPart'
    slow.set()
    await task
    assert room.state == 'partRevealed' and room.players['a'].bonus_points == 20


def test_bonus_prompt_and_answer_judged_after_timeout():
    asyncio.run(_bonus_prompt_and_answer_judged_after_timeout())


async def _next_during_bonus_moves_on_cleanly():
    fake = Fake()
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'mode': 'bonuses'})
    await room.next_round('a')
    first = room.bonus
    await room.next_round('a')
    assert room.bonus is not first and room.bonus.part_index == 0
    await asyncio.sleep(0.5)
    assert first.state == 'readingPart', 'the abandoned bonus never advances'


def test_next_during_bonus_moves_on_cleanly():
    asyncio.run(_next_during_bonus_moves_on_cleanly())


# ----------------------------------------------------------------------
# Scrimmages
# ----------------------------------------------------------------------

async def _scrimmage_reads_bonus_only_after_a_conversion():
    fake = Fake(packet_size=3)
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')

    await room.update_settings('a', {'mode': 'scrimmage'})
    try:
        await room.next_round('a')
        assert False, 'a scrimmage needs a set'
    except RoomError:
        pass

    await room.update_settings('a', {'mode': 'scrimmage', 'setName': 'Test Set', 'packetNumber': 2})
    await room.next_round('a')
    assert fake.packets_fetched == [('Test Set', 2)]
    assert room.round.kind == 'tossup'
    assert fake.last_state()['progress']['tossup'] == 1

    assert fake.last_state()['progress']['next'] == 'tossup', 'nobody has the tossup yet'

    # Ben gets tossup 1: its bonus is next, for everyone
    await room.buzz('b')
    await room.answer('b', 'Shakespeare')
    assert fake.last_state()['progress']['next'] == 'bonus'
    next_task = asyncio.create_task(room.next_round('a'))
    await asyncio.sleep(0)
    assert fake.last_state()['state'] == 'generating' and fake.last_state()['progress']['next'] == 'bonus'
    await next_task
    assert room.round.kind == 'bonus' and room.round.number == 1
    await room.answer('a', 'Alpha')
    await room.answer('b', 'Alpha')
    assert room.players['a'].bonus_points == 10 and room.players['b'].bonus_points == 10

    # Skipping the rest of the bonus moves on to tossup 2
    await room.next_round('a')
    assert room.round.kind == 'tossup' and room.round.number == 2

    # Tossup 2 goes dead (skipped): no bonus, straight to tossup 3
    await room.next_round('a')
    assert room.round.kind == 'tossup' and room.round.number == 3

    # Tossup 3 is negged, then the packet is done
    await room.buzz('a')
    await room.answer('a', 'Marlowe')
    await room.next_round('a')
    assert room.state == 'gameOver'
    over = fake.of('gameOver')[-1]
    assert over['packet'] == 2 and over['players'][0]['name'] == 'Ben'
    assert fake.last_state()['progress']['finished'] is True

    # Bonuses 2 and 3 may have been prepared ahead, but none was ever read
    assert len([e for e in fake.of('audio') if e['kind'] == 'bonus' and e['part'] == 0]) == 1

    # Next again starts the following packet of the set
    await room.next_round('a')
    assert room.settings['packetNumber'] == 3 and fake.packets_fetched[-1] == ('Test Set', 3)
    assert room.round.number == 1


def test_scrimmage_reads_bonus_only_after_a_conversion():
    asyncio.run(_scrimmage_reads_bonus_only_after_a_conversion())


async def _scrimmage_random_packet_twenty_tossups_and_bonus_fallback():
    fake = Fake(packet_size=22, bonus_count=1)
    room = make_room(fake)
    room.solo = True
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'mode': 'scrimmage', 'setName': 'Test Set'})
    await room.next_round('a')
    mode = room.mode
    assert 1 <= mode.packet_number <= 3
    assert len(mode.tossups) == 20, 'tiebreakers are left out'

    # Tossup 1 converted, but the packet has only bonus 1; tossup 2's bonus
    # falls back to nothing once it is used
    await room.buzz('a')
    await room.answer('a', 'Shakespeare')
    await room.next_round('a')
    assert room.round.kind == 'bonus'
    await room.next_round('a')
    await room.buzz('a')
    await room.answer('a', 'Shakespeare')
    await room.next_round('a')
    assert room.round.kind == 'tossup' and room.round.number == 3

    # Unknown set
    await room.update_settings('a', {'setName': 'Nope'})
    await room.next_round('a')
    assert room.state == 'init' and 'no packets' in fake.of('error')[-1]['message']


def test_scrimmage_random_packet_twenty_tossups_and_bonus_fallback():
    asyncio.run(_scrimmage_random_packet_twenty_tossups_and_bonus_fallback())


async def _scrimmage_prepares_next_questions_ahead():
    fake = Fake(packet_size=4)
    room = make_room(fake)
    await room.add_player('a', 'Ada')
    await room.update_settings('a', {'mode': 'scrimmage', 'setName': 'Test Set', 'packetNumber': 1})
    await room.next_round('a')
    await asyncio.sleep(0.05)
    # Tossup 1 is playing; tossup 2 and bonus 1 are already synthesized
    assert ('tossup', 2) in fake.synthesized and ('bonus', 1) in fake.synthesized
    before = len(fake.synthesized)
    await room.buzz('a')
    await room.answer('a', 'Shakespeare')
    await room.next_round('a')   # bonus 1, already prepared
    await room.next_round('a')   # tossup 2, already prepared
    assert room.round.number == 2
    assert fake.synthesized[before:].count(('bonus', 1)) == 0
    assert fake.synthesized[before:].count(('tossup', 2)) == 0


def test_scrimmage_prepares_next_questions_ahead():
    asyncio.run(_scrimmage_prepares_next_questions_ahead())


# ----------------------------------------------------------------------
# Countdowns and prompts
# ----------------------------------------------------------------------

async def _countdown_is_live_in_the_snapshot_sent_at_once():
    fake = Fake()
    room = make_room(fake, answer_seconds=10)
    await room.add_player('a', 'Ada')
    await room.next_round('a')
    await room.buzz('a')
    # The very snapshot broadcast by the buzz must already be counting down
    timer = fake.last_state()['timer']
    assert timer['kind'] == 'answer' and timer['deadline'] is not None, timer
    assert 9.5 < timer['remaining'] <= 10 and timer['duration'] == 10

    # A prompt restarts the clock, and that snapshot is live too
    fake.verdicts = [{'directive': 'prompt', 'directedPrompt': 'which playwright?'}]
    await asyncio.sleep(0.3)
    await room.answer('a', 'Will')
    prompt = fake.results()[-1]
    assert prompt['verdict'] == 'prompt' and prompt['directedPrompt'] == 'which playwright?'
    timer = fake.last_state()['timer']
    assert timer['deadline'] is not None and timer['remaining'] > 9.5


def test_countdown_is_live_in_the_snapshot_sent_at_once():
    asyncio.run(_countdown_is_live_in_the_snapshot_sent_at_once())


async def _bonus_prompt_is_private_and_remembered_in_the_result():
    fake = Fake(verdicts=[{'directive': 'prompt', 'directedPrompt': 'which alpha?'}, 'accept'])
    room = make_room(fake, bonus_answer_seconds=5)
    await room.add_player('a', 'Ada')
    await room.add_player('b', 'Ben')
    await room.update_settings('a', {'mode': 'bonuses'})
    await room.next_round('a')

    await room.answer('a', 'Alp')
    prompt = fake.results()[-1]
    assert prompt['verdict'] == 'prompt' and prompt['directedPrompt'] == 'which alpha?'
    assert [to for e, p, to in fake.events if e == 'result'] == ['a'], 'only Ada hears her prompt'
    assert 'a' not in fake.last_state()['bonus']['answered'], 'Ada may still answer'

    await room.answer('a', 'Alpha Centauri')
    await room.answer('b', 'Nope')
    part = fake.of('bonusPart')[-1]
    assert part['results']['a'] == {'given': 'Alpha Centauri', 'correct': True, 'points': 10, 'prompted': 'Alp'}
    assert 'prompted' not in part['results']['b']

    # Between parts the room shows the wait as a countdown
    timer = fake.last_state()['timer']
    assert timer['kind'] == 'nextPart' and timer['deadline'] is not None


def test_bonus_prompt_is_private_and_remembered_in_the_result():
    asyncio.run(_bonus_prompt_is_private_and_remembered_in_the_result())


# ----------------------------------------------------------------------
# Set catalog
# ----------------------------------------------------------------------

def test_set_catalog_incremental_refresh(tmp_path=None):
    import tempfile
    from datetime import datetime
    from util.sets import SetCatalog

    year = datetime.now().year
    folder = tmp_path or tempfile.mkdtemp()
    path = os.path.join(str(folder), 'sets.json')
    with open(path, 'w') as f:
        f.write('{"2010 Old Set": 10, "%d Recent Set": 5, "2011 Gone Set": 3}' % year)

    catalog = SetCatalog(path)
    assert catalog.packets('2010 Old Set') == 10
    asked = []

    def num_packets(name):
        asked.append(name)
        if name == 'Broken Set':
            raise RuntimeError('down')
        return {'2010 Old Set': 99, f'{year} Recent Set': 7, f'{year} New Set': 4}.get(name, 0)

    names = ['2010 Old Set', f'{year} Recent Set', f'{year} New Set', 'Broken Set']
    summary = catalog.refresh(lambda: names, num_packets)
    assert '2010 Old Set' not in asked, 'old sets are not recounted by default'
    assert summary['added'] == [f'{year} New Set']
    assert summary['changed'] == {f'{year} Recent Set': [5, 7]}
    assert summary['removed'] == ['2011 Gone Set']
    assert list(SetCatalog(path).sets) == [f'{year} New Set', f'{year} Recent Set', '2010 Old Set']

    catalog.refresh(lambda: names, num_packets, full=True)
    assert catalog.packets('2010 Old Set') == 99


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
