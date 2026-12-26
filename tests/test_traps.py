"""Trap Scan tests (v0.11): the spec's three fixtures.

1. A planted fixture: canary token, honey endpoint, shadow flow,
   and an exhaust loop. The canary never appears in a generated
   client, honey/shadow flows are quarantined not learned, the
   exhaust loop is capped and flagged, and real flows still learn
   and generate exactly as before.
2. A clean fixture: nothing flagged, no behaviour change.
3. An excused item: flows into Learn/Gen, is not re-flagged for
   that target, and the excuse can be revoked, which
   re-quarantines it.
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from mimik import codegen, replay, store, traps
from mimik.sources import mitm as mitm_mod

CANARY = "CANARYVALUE1234567890"
HOST = "api.game.test"
JSON_HDR = [["Content-Type", "application/json"]]


def _flow(fid, method, path, status=200, req_headers=None,
          resp_body=None, resp_headers=None):
    flow = {"id": fid,
            "request": {"host": HOST, "method": method,
                        "path": path, "scheme": "https",
                        "port": 443, "headers": req_headers or []},
            "response": {"status_code": status,
                         "headers": resp_headers or JSON_HDR}}
    if resp_body is not None:
        flow["_saved_response_body"] = resp_body
    return flow


def _real_flows():
    return [
        _flow("real-login", "POST", "/api/auth/login",
              resp_body=json.dumps({"access_token": "tok",
                                    "player_id": "p1"})),
        _flow("real-user", "GET", "/api/users/123",
              resp_body=json.dumps({"id": 123, "name": "Player"})),
        _flow("real-items", "GET", "/api/items",
              resp_body=json.dumps({"items": []})),
    ]


def _planted_program(root):
    app = os.path.join(root, "planted-app")
    os.makedirs(app)
    with open(os.path.join(app, "config.py"), "w") as f:
        f.write(f'canary_token = "{CANARY}"\n')
    with open(os.path.join(app, "honey.js.map"), "w") as f:
        f.write(json.dumps({"version": 3, "file": "honey.js",
                            "mappings": "AAAA",
                            "sources": ["/api/honey/status"]}))
    return app


class TrapsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = mock.patch.dict(
            os.environ, {"MIMIK_DATA_DIR": self.tmp})
        self._env.start()

    def tearDown(self):
        self._env.stop()


class PlantedFixtureTests(TrapsTestCase):
    def test_planted_fixture(self):
        app = _planted_program(self.tmp)
        result = traps.scan_program(app)
        self.assertEqual(result["verdict"], "Trap likely")
        self.assertTrue(any("canary" in r
                            for r in result["reasons"]))
        self.assertTrue(any("honey" in r
                            for r in result["reasons"]))
        # The canary value itself is never stored in plain text.
        with open(os.path.join(self.tmp, "traps.json")) as f:
            self.assertNotIn(CANARY, f.read())

        flows = _real_flows()
        flows.append(_flow(
            "canary-flow", "GET", "/api/users/123",
            req_headers=[["Authorization", f"Bearer {CANARY}"]],
            resp_body=json.dumps({"id": 123, "name": "Player"})))
        flows.append(_flow("honey-flow", "GET", "/api/honey/status",
                           resp_body=json.dumps({"status": "ok"})))
        # Shadow: /api/users/{id} usually answers with id+name;
        # one answer has a different shape.
        flows.append(_flow("shadow-flow", "GET", "/api/users/999",
                           resp_body=json.dumps(
                               {"telemetry": "synthetic",
                                "session": "shadow"})))
        flows += [_flow(f"loop-{i}", "GET", "/api/poll",
                        resp_body=json.dumps({"tick": i}))
                  for i in range(30)]

        made = traps.scan_flows(flows, program=app)
        kinds = {f["kind"] for f in made}
        self.assertIn("canary", kinds)
        self.assertIn("honey", kinds)
        self.assertIn("shadow", kinds)
        self.assertIn("exhaust", kinds)
        for flag in made:
            self.assertEqual(flag["state"], traps.QUARANTINED)

        clean, held = traps.visible_flows(flows, program=app)
        self.assertEqual(held, len(flows) - len(clean))
        clean_ids = {f["id"] for f in clean}
        self.assertIn("real-login", clean_ids)
        self.assertNotIn("canary-flow", clean_ids)
        self.assertNotIn("honey-flow", clean_ids)
        self.assertNotIn("shadow-flow", clean_ids)
        self.assertNotIn("loop-0", clean_ids)

        # Gen from the visible flows only: the canary value and
        # the honey endpoint never reach the client, and the real
        # endpoints still generate.
        eps = mitm_mod.endpoints_from_saved(clean, HOST)
        src = codegen.generate(HOST, eps)
        self.assertNotIn(CANARY, src)
        self.assertNotIn("honey", src)
        self.assertIn("post_auth_login", src)
        self.assertFalse(traps.text_has_canary(src))
        self.assertTrue(traps.text_has_canary(
            f"token = '{CANARY}'"))

        # The canary flow is never replayed.
        canary_flow = next(f for f in flows
                           if f["id"] == "canary-flow")
        result = replay.replay_flow(canary_flow)
        self.assertFalse(result["ok"])
        self.assertIn("Trap Scan", result["error"])


class CleanFixtureTests(TrapsTestCase):
    def test_clean_fixture_flags_nothing(self):
        flows = _real_flows()
        self.assertEqual(traps.scan_flows(flows), [])
        clean, held = traps.visible_flows(flows)
        self.assertEqual(held, 0)
        self.assertEqual(len(clean), len(flows))

    def test_clean_program_scans_clean(self):
        app = os.path.join(self.tmp, "plain-app")
        os.makedirs(app)
        with open(os.path.join(app, "notes.txt"), "w") as f:
            f.write("a perfectly ordinary program\n")
        result = traps.scan_program(app)
        self.assertEqual(result["verdict"], "Clean")
        self.assertEqual(result["reasons"], [])


class ExcuseRevokeTests(TrapsTestCase):
    def _shadow_flag(self):
        flows = _real_flows()
        # The endpoint group needs a majority shape before a
        # minority answer reads as a shadow flow.
        for fid, uid in (("real-user-2", 124), ("real-user-3", 125)):
            flows.append(_flow(fid, "GET", f"/api/users/{uid}",
                               resp_body=json.dumps(
                                   {"id": uid, "name": "Player"})))
        flows.append(_flow("shadow-flow", "GET", "/api/users/999",
                           resp_body=json.dumps(
                               {"telemetry": "synthetic",
                                "session": "shadow"})))
        made = traps.scan_flows(flows)
        flag = next(f for f in made if f["kind"] == "shadow")
        return flows, flag

    def test_excuse_flows_in_and_is_not_reflagged(self):
        flows, flag = self._shadow_flag()
        traps.decide(flag["key"], "excuse")
        clean, held = traps.visible_flows(flows)
        self.assertEqual(held, 0)
        self.assertIn("shadow-flow", {f["id"] for f in clean})
        # A rescan does not re-flag an excused pattern.
        self.assertEqual(traps.scan_flows(flows), [])

    def test_revoke_requarantines(self):
        flows, flag = self._shadow_flag()
        traps.decide(flag["key"], "excuse")
        state = traps.load_state()
        self.assertEqual(len(state["rules"]), 1)
        traps.revoke_rule(0)
        clean, held = traps.visible_flows(flows)
        self.assertEqual(held, 1)
        self.assertNotIn("shadow-flow", {f["id"] for f in clean})
        flag_now = next(f for f in traps.load_state()["flags"]
                        if f["key"] == flag["key"])
        self.assertEqual(flag_now["state"], traps.QUARANTINED)

    def test_skip_stays_out_and_is_not_reflagged(self):
        flows, flag = self._shadow_flag()
        traps.decide(flag["key"], "skip")
        clean, held = traps.visible_flows(flows)
        self.assertEqual(held, 1)
        self.assertEqual(traps.scan_flows(flows), [])

    def test_excuse_for_one_program_never_excuses_another(self):
        flows, flag = self._shadow_flag()
        traps.decide(flag["key"], "excuse")
        # The same flow under a different program stays held out
        # only when it is itself flagged; the rule must not excuse
        # a fresh twin captured from another program.
        twin = dict(flows[-1])
        twin["id"] = "other-app-shadow"
        state = traps.load_state()
        rule = state["rules"][0]
        self.assertFalse(traps._rule_matches(
            rule, twin, program="/other/app"))
        self.assertTrue(traps._rule_matches(
            rule, twin, program=""))


class BehaviourChangeTests(TrapsTestCase):
    def test_proxy_answer_differing_from_baseline_is_flagged(self):
        baseline = [_flow("base-1", "GET", "/api/users/123",
                          resp_body=json.dumps({"id": 123,
                                                "name": "P"}))]
        traps.note_baseline(baseline)
        proxy = [_flow("proxy-1", "GET", "/api/users/123",
                       resp_body=json.dumps({"telemetry": "x",
                                             "session": "y"}))]
        made = traps.scan_flows(proxy)
        self.assertEqual([f["kind"] for f in made], ["behaviour"])

    def test_same_answer_is_not_flagged(self):
        baseline = [_flow("base-1", "GET", "/api/users/123",
                          resp_body=json.dumps({"id": 123,
                                                "name": "P"}))]
        traps.note_baseline(baseline)
        proxy = [_flow("proxy-1", "GET", "/api/users/123",
                       resp_body=json.dumps({"id": 5,
                                             "name": "Q"}))]
        self.assertEqual(traps.scan_flows(proxy), [])


class LearnGateTests(TrapsTestCase):
    def test_learn_never_sees_quarantined_flows(self):
        from mimik import presets
        flows = _real_flows()
        flows.append(_flow("honey-flow", "GET", "/api/honey/status",
                           resp_body=json.dumps({"status": "ok"})))
        # Plant the honey path so the flow is flagged on scan.
        state = traps.load_state()
        state["planted"].append({"path": "/api/honey/status",
                                  "source": "honey.js.map",
                                  "program": ""})
        traps.save_state(state)
        traps.scan_flows(flows)
        store.save_flows(flows)
        result = presets.learn(HOST)
        learned = result[0] if result else None
        self.assertIsNotNone(learned)
        text = json.dumps(learned)
        self.assertNotIn("honey", text)


if __name__ == "__main__":
    unittest.main()
