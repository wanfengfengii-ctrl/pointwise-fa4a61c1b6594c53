from tests.support import HttpCase
from substitution_sample import SPLIT_FRAMES, segments


APPROVAL_PATH = '/claims/reader/substitution'


class SubstitutionEdgeTests(HttpCase):
    def stage(self):
        old = self.publish()['version_id']
        new = self.publish(revision='r-split', segments=segments(SPLIT_FRAMES))['version_id']
        original = self.issue(old, 2, 3)
        replacement = self.issue(new, 1, 3, session='split-session')
        self.assert_pending(self.claim('reader', old, 2, 3))
        return old, new, original, replacement

    def approve(self, version, *, key='approval', first=1, last=3, status=200):
        return self.call(f'/claims/reader/substitution',
                         dict(request_id=key, version_id=version, first=first, last=last),
                         status=status)

    def play_full(self, lineup, tag, count=3):
        take = self.start(lineup, f'open-{tag}')
        plays = [self.step(take, f'{tag}-{index}') for index in range(1, count + 1)]
        return take, plays

    def test_pre_commit_failure_does_not_take_effect(self):
        old, new, _, replacement = self.stage()
        self.observer = lambda phase, key: (phase, key) == ('before_substitution', 'approval')
        failure = self.approve(new, status=503)
        self.assertEqual(failure, {'error': 'evidence_unavailable'})
        self.observer = None

        # Recovery: plays happen first, yet the original claim stays open because
        # no approval ever committed.
        first_take, first_plays = self.play_full(replacement, 'early-pass')
        claim = self.get_claim('reader')
        self.assert_pending(claim)

        # The same approval number is retried with the same parameters and now
        # records the frontier established by the earlier plays.
        receipt = self.approve(new)
        self.assertEqual(receipt['after_actual_id'], first_plays[-1]['actual_id'])

        # A take already in progress before approval still qualifies once its
        # target first segment lands after the frontier; here a fresh full pass
        # starts strictly after the approval and wins.
        take, plays = self.play_full(replacement, 'winning-pass')
        claim = self.get_claim('reader')
        self.assertEqual(claim['status'], 'settled')
        self.assertEqual(claim['settlement'], dict(
            request_id='reader', take_id=take,
            actual_ids=[play['actual_id'] for play in plays],
            substitution_id='approval', actual_version_id=new))
        self.assertNotIn(first_take, claim['settlement']['actual_ids'])

    def test_unreadable_evidence_holds_review_and_blocks_archive(self):
        old, new, _, replacement = self.stage()
        receipt = self.approve(new)
        self.assertEqual(receipt['after_actual_id'], 0)

        # Field evidence unreadable: the claim may show pending_review, and no
        # new handover piece may be signed.
        self.observer = lambda phase, key: (phase, key) in {
            ('before_claim_evidence', 'reader'), ('before_archive', 'blocked')}
        claim = self.get_claim('reader')
        self.assertEqual(claim['status'], 'pending_review')
        self.assertIsNone(claim['settlement'])
        blocked = self.call('/archives', {'session_id': 'morning', 'request_id': 'blocked'},
                            status=503)
        self.assertEqual(blocked, {'error': 'evidence_unavailable'})
        self.observer = None

        # Nothing was signed while evidence was unavailable.
        self.error('/archives/1', None, 404, 'archive_not_found')

        # After recovery the same flow completes normally.
        take, plays = self.play_full(replacement, 'recovered')
        claim = self.get_claim('reader')
        self.assertEqual(claim['settlement']['take_id'], take)
        archive = self.close_session('handover')
        self.assertEqual(archive['facts']['claims'][0], claim)

    def test_unadmitted_claim_is_rejected_without_creating_admission(self):
        old, new, _, _ = self.stage()
        # A separate original number whose field admission can never be recorded:
        # it stays under review instead of gaining an official admission point.
        self.observer = lambda phase, key: (phase, key) == ('before_admission', 'unadmitted')
        self.assert_pending(self.claim('unadmitted', old, 2, 3), 'pending_review')
        self.assertEqual(self.get_claim('unadmitted')['status'], 'pending_review')

        rejected = self.call('/claims/unadmitted/substitution',
                             dict(request_id='approval', version_id=new, first=1, last=3),
                             status=409)
        self.assertEqual(rejected, {'error': 'claim_not_admitted'})

        # The approval must not manufacture an admission point.
        self.assertEqual(self.get_claim('unadmitted')['status'], 'pending_review')
        self.observer = None

    def test_unknown_claim_and_version_and_same_version(self):
        old, new, _, _ = self.stage()
        self.error('/claims/missing/substitution',
                   dict(request_id='approval', version_id=new, first=1, last=3),
                   404, 'claim_not_found')
        self.approve(new)
        # Same-version substitution is illegal input.
        self.error(APPROVAL_PATH,
                   dict(request_id='same', version_id=old, first=2, last=3),
                   400, 'same_version')
        # Unknown replacement version.
        self.error(APPROVAL_PATH,
                   dict(request_id='ghost', version_id=999, first=1, last=3),
                   404, 'version_not_found')

    def test_frame_gap_and_extra_frames_are_rejected(self):
        old, new, _, _ = self.stage()
        filled = self.publish(revision='r-filled', segments=segments([(8, 36)]))['version_id']
        other_tape = self.publish(revision='r-other', source='磁带乙面',
                                  segments=segments(SPLIT_FRAMES))['version_id']
        gap = self.publish(revision='r-gap',
                           segments=segments([(8, 14), (14, 20), (23, 36)]))['version_id']
        # Extra frames 20-21, different tape, and a shifted gap all fail coverage.
        self.error(APPROVAL_PATH,
                   dict(request_id='filled', version_id=filled, first=1, last=1),
                   400, 'coverage_mismatch')
        self.error(APPROVAL_PATH,
                   dict(request_id='tape', version_id=other_tape, first=1, last=3),
                   400, 'source_mismatch')
        self.error(APPROVAL_PATH,
                   dict(request_id='gap', version_id=gap, first=1, last=3),
                   400, 'coverage_mismatch')
        # A window missing a segment number is a bad window.
        self.error(APPROVAL_PATH,
                   dict(request_id='broken', version_id=new, first=1, last=4),
                   400, 'bad_window')

    def test_one_open_claim_allows_only_one_substitution(self):
        old, new, _, replacement = self.stage()
        receipt = self.approve(new)
        # Same approval number with changed parameters conflicts.
        self.error(APPROVAL_PATH,
                   dict(request_id='approval', version_id=new, first=1, last=2),
                   409, 'request_conflict')
        # A second approval number for the same open claim conflicts.
        self.error(APPROVAL_PATH,
                   dict(request_id='another', version_id=new, first=1, last=3),
                   409, 'substitution_exists')
        # Identical re-submission returns the original approval document.
        self.assertEqual(self.approve(new), receipt)

    def test_original_path_win_keeps_original_settlement_shape(self):
        old, new, original, replacement = self.stage()
        self.approve(new)
        take, plays = self.play_full(original, 'original', count=2)
        self.play_full(replacement, 'replacement')
        claim = self.get_claim('reader')
        self.assertEqual(claim['settlement'], dict(
            request_id='reader', take_id=take,
            actual_ids=[play['actual_id'] for play in plays]))
        self.assertNotIn('substitution_id', claim['settlement'])
        archive = self.close_session('original-won')
        # The handover release is still the original version.
        self.assertEqual(archive['facts']['release']['version_id'], old)
        self.assertEqual(archive['facts']['claims'][0], claim)
