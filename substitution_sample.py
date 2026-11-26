import argparse
from contextlib import contextmanager
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler
import json
import unittest
from unittest.mock import patch

from tests.support import HttpCase


APPROVAL_PATH = "/claims/reader/substitution"
SPLIT_FRAMES = [(8, 14), (14, 20), (22, 36)]


def segments(ranges):
    return [dict(number=index, name=f"片段{index}", start_frame=start, stop_frame=stop)
            for index, (start, stop) in enumerate(ranges, 1)]


@contextmanager
def withhold_success_reply(path):
    send_response = BaseHTTPRequestHandler.send_response

    def send(handler, code, message=None):
        if handler.command == "POST" and handler.path == path and code == 200:
            raise ConnectionResetError("Sample withheld the successful response")
        return send_response(handler, code, message)

    with patch.object(BaseHTTPRequestHandler, "send_response", send):
        yield


class SubstitutionScenario(HttpCase):
    def stage(self):
        old = self.publish()["version_id"]
        new = self.publish(revision="r-split", segments=segments(SPLIT_FRAMES))["version_id"]
        original = self.issue(old, 2, 3)
        replacement = self.issue(new, 1, 3, session="split-session")
        self.assert_pending(self.claim("reader", old, 2, 3))
        return old, new, original, replacement

    def play(self, lineup, tag, count):
        take = self.start(lineup, f"open-{tag}")
        return take, [self.step(take, f"{tag}-{index}") for index in range(1, count + 1)]

    def approve(self, version, *, key="approval", last=3, status=200):
        return self.call(APPROVAL_PATH, dict(request_id=key, version_id=version, first=1, last=last),
                         status=status)

    def check_new_result(self, claim, old, new, take, plays):
        self.assertEqual((claim["request_id"], claim["version_id"], claim["first"], claim["last"]),
                         ("reader", old, 2, 3))
        self.assertEqual(claim["status"], "settled")
        self.assertEqual(claim["settlement"], dict(request_id="reader", take_id=take,
                         actual_ids=[play["actual_id"] for play in plays],
                         substitution_id="approval", actual_version_id=new))

    def test_baseline(self):
        old, new, _, replacement = self.stage()
        take, plays = self.play(replacement, "split", 3)
        self.assertEqual([play["number"] for play in plays], [1, 2, 3])
        claim = self.get_claim("reader")
        self.assert_pending(claim)
        archive = self.close_session("before-feature")
        self.assertEqual(archive["facts"]["claims"], [claim])
        self.assertEqual(archive["facts"]["takes"], [])
        print(json.dumps(dict(original_version=old, played_version=new, take=take,
                              plays=plays, original_claim=claim), ensure_ascii=False))

    def test_early_first_segment_and_archive(self):
        old, new, _, replacement = self.stage()
        frozen = self.close_session("before")
        filled = self.publish(revision="r-filled", segments=segments([(8, 36)]))["version_id"]
        other = self.publish(revision="r-other", source="磁带乙面",
                             segments=segments(SPLIT_FRAMES))["version_id"]
        self.approve(filled, last=1, status=400)
        self.approve(other, status=400)
        self.approve(new, last=4, status=400)
        early = self.start(replacement, "open-early")
        with self.gated_step(early, "early-1", "after_actual", drop=True) as first:
            played = self.history(early)["plays"][0]
            receipt = self.approve(new)
            self.assertEqual(receipt["after_actual_id"], played["actual_id"])
            self.assertEqual(receipt["request_id"], "approval")
            self.assertEqual(receipt["original"], dict(version_id=old, first=2, last=3))
            self.assertEqual(receipt["replacement"], dict(version_id=new, first=1, last=3))
            self.assertEqual(receipt["source"], dict(recording_id="river", source="磁带甲面",
                                                      total_frames=48, frames=[[8, 20], [22, 36]]))
            self.step(early, "early-2")
            self.step(early, "early-3")
            claims = self.call("/sessions/morning/claims/open")
            self.assertEqual([item["request_id"] for item in claims], ["reader"])
            self.assert_pending(claims[0])
        with self.assertRaises(RemoteDisconnected):
            first.result()
        take, plays = self.play(replacement, "eligible", 3)
        self.reopen()
        facts = self.close_session("after")["facts"]
        self.assertEqual(facts["takes"], [])
        self.check_new_result(facts["claims"][0], old, new, take, plays)
        origins = [(item["actual_id"], item["version_id"], item["start_frame"], item["stop_frame"])
                   for item in facts["origins"]]
        self.assertEqual(origins, [(play["actual_id"], new, start, stop)
                                   for play, (start, stop) in zip(plays, SPLIT_FRAMES)])
        self.assertEqual(self.get_claim("reader"), facts["claims"][0])
        self.assertEqual(self.call("/sessions/morning/claims/open"), [])
        self.assertEqual(self.close_session("before"), frozen)
        self.assertEqual(self.approve(new), receipt)
        self.approve(new, last=2, status=409)
        self.approve(new, key="another", status=409)
        print(json.dumps(dict(approval=receipt, claim=facts["claims"][0], origins=facts["origins"]),
                         ensure_ascii=False))

    def test_original_win_and_prior_original_coverage(self):
        old, new, original, replacement = self.stage()
        self.claim("prior", old, 2, 3)
        self.approve(new)
        take, plays = self.play(original, "original", 2)
        self.call("/claims/prior/substitution", dict(request_id="late-approval", version_id=new,
                                                     first=1, last=3), status=409)
        self.play(replacement, "replacement", 3)
        facts = self.close_session("original-won")["facts"]
        expected_ids = [play["actual_id"] for play in plays]
        for claim in facts["claims"]:
            self.assertEqual(claim["settlement"], dict(request_id=claim["request_id"], take_id=take,
                                                       actual_ids=expected_ids))
        self.assertEqual(facts["claims"][1], self.get_claim("reader"))

    def test_success_reply_lost(self):
        old, new, original, replacement = self.stage()
        take = self.start(replacement, "open-lost")
        with withhold_success_reply(APPROVAL_PATH), self.assertRaises(RemoteDisconnected):
            self.approve(new)
        self.reopen()
        plays = [self.step(take, f"lost-{index}") for index in range(1, 4)]
        self.play(original, "original-second", 2)
        claim = self.get_claim("reader")
        self.check_new_result(claim, old, new, take, plays)
        self.assertEqual(self.close_session("loss")["facts"]["claims"], [claim])
        self.assertEqual(self.approve(new)["after_actual_id"], 0)


def main():
    parser = argparse.ArgumentParser(description="Exercise oral history substitution examples over HTTP")
    parser.add_argument("mode", choices=("baseline", "feature"))
    mode = parser.parse_args().mode
    if mode == "baseline":
        names = ("test_baseline",)
    else:
        names = ("test_early_first_segment_and_archive", "test_original_win_and_prior_original_coverage",
                 "test_success_reply_lost")
    suite = unittest.TestSuite(SubstitutionScenario(name) for name in names)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
