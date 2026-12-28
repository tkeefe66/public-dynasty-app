"""Speech/timeline normalization must agree without modifying raw evidence."""
import copy

from media.timeline import build_episode, digest, validate_episode


def test_timeline_preserves_decimal_fragments_and_audible_homophones():
    # Mutation: join ASR fragments with spaces or omit position-bound homophones.
    script = dict(opening='Welcome.', closing='Good night.', segments=[dict(id='game',
        text='Avery won. Avery beat Blake 123.4 to 110.2.', claim_ids=['result:demo'],
        spoken_numbers=[dict(claim_id='result:demo', spoken='123.4'),
                        dict(claim_id='result:demo', spoken='110.2')])])
    claim = dict(id='result:demo', kind='result', owner_ids=['a', 'b'], matchup_ids=['demo'],
                 winner_id='a', result='win', values=dict(score_a='123.4', score_b='110.2', margin='13.2'))
    inputs = dict(script=script, script_digest=digest(script), claims=dict(period_id='demo',
        owners=[dict(id='a', name='Avery'), dict(id='b', name='Blake')], claims=[claim], matchup_ids=['demo']))
    fragments = [' Welcome.', ' Avery', ' one.', ' Avery', ' beat', ' Blake', ' 123', '.4', ' to',
                 ' 110', '.2.', ' Good', ' night.']
    raw = dict(text=''.join(fragments).strip(), words=[dict(word=w, start=i, end=i+.5, probability=.99)
                                                     for i, w in enumerate(fragments)])
    original = copy.deepcopy(raw)
    episode = build_episode(inputs, raw, ['audio'], '0'*64, 13)
    assert validate_episode(episode) == []
    assert episode['transcript_digest'] == digest(original)
    assert raw == original
    assert ' '.join(c['text'] for c in episode['captions']) == 'Welcome. Avery won. Avery beat Blake 123.4 to 110.2. Good night.'
    assert episode['scenes'][1]['start'] == 1
    assert episode['scenes'][1]['end'] == 11


def test_a_settled_recording_drives_the_scenes_and_captions_the_worker_builds():
    # Mutation: settle the check but leave the pinned worker unable to time the video.
    from app.services.recap_video.speech_match import confidence_review, settle
    script = dict(opening='Welcome to week 4 — the matchup show.', closing='See you next week.', segments=[
        dict(id='one', text='Avery Stone beat Blake, one hundred two point five to ninety-eight. Avery is back.',
             claim_ids=['r1'], spoken_numbers=[dict(claim_id='r1', spoken='one hundred two point five')]),
        dict(id='two', text='Casey beat Devon by 0 point 4. A top two finish awaits.', claim_ids=['r2'], spoken_numbers=[])])
    def claim(ident, owners, a, b, margin):
        return dict(id=ident, kind='result', owner_ids=owners, matchup_ids=[ident], winner_id=owners[0], result='win',
                    values=dict(score_a=a, score_b=b, margin=margin))
    names = dict(a='Avery Stone', b='Blake', c='Casey', d='Devon')
    inputs = dict(script=script, script_digest=digest(script), claims=dict(period_id='w4',
        owners=[dict(id=k, name=v) for k, v in names.items()], matchup_ids=['r1', 'r2'],
        claims=[claim('r1', ['a', 'b'], '102.5', '98', '4.5'), claim('r2', ['c', 'd'], '88.4', '88', '0.4')]))
    heard = ("Welcome to week for the match up show. Averie Stone beat Blake, 102.5 to 98. Avery is back. "
             "Kasey beat Devin by 0.4. A top-2 finish awaits. See you next week.").split()
    raw = dict(text=' '.join(heard), words=[dict(word=' '+w, start=i*.5, end=i*.5+.4, probability=.6)
                                            for i, w in enumerate(heard)])
    raw['segments'] = [dict(text=raw['text'], start=0, end=raw['words'][-1]['end'], avg_logprob=-.8, no_speech_prob=.1)]
    settled, differences = settle(script, raw, names=names.values())
    assert differences == 3
    episode = build_episode(inputs, settled, ['audio'], '0'*64, 16.0, aliases={},
                            listening_review=confidence_review(script, settled))
    assert validate_episode(episode) == []
    assert [s.get('winner') for s in episode['scenes']] == [None, 'Avery Stone', 'Casey', None]
    assert episode['scenes'][1]['start'] == heard.index('Averie')*.5
    assert episode['scenes'][2]['start'] == heard.index('Kasey')*.5
    assert 'ninety-eight' in ' '.join(c['text'] for c in episode['captions'])
