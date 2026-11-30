#!/usr/bin/env python3
"""Tests for hermes02/actions.py — typed action contract (HERMES-02 step 1).
Stdlib only. Covers B1 (positive-admission rejection battery) and B3 (hash freeze/drift).

Run: python3 -m unittest discover -s hermes02 -p 'test_*.py'
       (or: python3 -m unittest hermes02.test_actions)
"""
import unittest
from hermes02 import actions as A


class AdmissionTest(unittest.TestCase):
    def test_admissible(self):
        r = A.parse_request({"kind": "selfhost-install", "params": {"slug": "jellyfin"}})
        self.assertEqual(r.kind, "selfhost-install")
        self.assertEqual(r.params["slug"], "jellyfin")

    def test_reject_unknown_kind(self):
        with self.assertRaises(A.AdmissionError):
            A.parse_request({"kind": "shell", "params": {"cmd": "rm -rf /"}})

    def test_reject_extra_param(self):
        with self.assertRaises(A.AdmissionError):
            A.parse_request({"kind": "selfhost-install",
                             "params": {"slug": "x", "privileged": True}})

    def test_reject_command_in_slug(self):
        for bad in ("a b", "x;rm", "x&y", "x|y", "`id`", "$(id)", "../etc", "a\\b"):
            with self.assertRaises(A.AdmissionError):
                A.parse_request({"kind": "selfhost-install", "params": {"slug": bad}})

    def test_reject_array_params(self):
        with self.assertRaises(A.AdmissionError):
            A.parse_request({"kind": "selfhost-install", "params": ["x"]})

    def test_reject_missing_params(self):
        with self.assertRaises(A.AdmissionError):
            A.parse_request({"kind": "selfhost-install"})

    def test_reject_extra_top_key(self):
        with self.assertRaises(A.AdmissionError):
            A.parse_request({"kind": "selfhost-install", "params": {"slug": "x"}, "extra": 1})

    def test_reject_non_dict(self):
        with self.assertRaises(A.AdmissionError):
            A.parse_request("not a dict")


class FreezeTest(unittest.TestCase):
    def _resolve(self, kind, slug):
        return {"version": 1, "image": "img@sha256:abc", "ports": ["8096:8096"],
                "mounts": ["/srv:/config"], "network": "bridge", "user": "1000",
                "capabilities": [], "security": [], "entrypoint": "/init",
                "env_refs": [], "replace": None}

    def test_freeze_stable_and_verifies(self):
        r = A.parse_request({"kind": "selfhost-install", "params": {"slug": "jellyfin"}})
        f1 = A.freeze(r, self._resolve)
        f2 = A.freeze(r, self._resolve)
        self.assertEqual(f1.action_hash, f2.action_hash)   # deterministic
        self.assertTrue(A.verify_frozen(f1))

    def test_drift_detected(self):
        r = A.parse_request({"kind": "selfhost-install", "params": {"slug": "jellyfin"}})
        f = A.freeze(r, self._resolve)
        tampered = A.FrozenAction(kind=f.kind, slug=f.slug,
                                  manifest={**f.manifest, "ports": ["9999:9999"]},
                                  action_hash=f.action_hash, executor_version=f.executor_version)
        self.assertFalse(A.verify_frozen(tampered))

    def test_effect_field_changes_hash(self):
        r = A.parse_request({"kind": "selfhost-install", "params": {"slug": "jellyfin"}})
        base = {"version": 1, "ports": ["1:1"], "mounts": [], "network": "bridge",
                "user": "1000", "capabilities": [], "security": [], "entrypoint": "/init",
                "env_refs": [], "replace": None}
        fa = A.freeze(r, lambda k, s: {**base, "image": "i@sha256:a"})
        fb = A.freeze(r, lambda k, s: {**base, "image": "i@sha256:b"})
        self.assertNotEqual(fa.action_hash, fb.action_hash)   # image digest matters


if __name__ == "__main__":
    unittest.main()