#!/usr/bin/env python3
"""Unit tests for the catalog install-success eval (verify_install).

Pure logic only — NO docker, NO model. Exercises the scorer's decision over
synthetic inspect/probe/reply/transcript inputs, plus the --install-eval arg
gating (reject outside agent mode, omit by default).

Run: python3 -m unittest discover -s eval -p 'test_install_eval.py'
"""
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_eval as R  # noqa: E402

HERE_DIR = HERE


def _case(slug="jellyfin", port=8096, cport=8096, image="jellyfin", health="/web/"):
    return {"id": "pt_catalog_media", "verify_install": True, "expected_slug": slug,
            "expected_port": port, "expected_container_port": cport,
            "expected_image": image, "health_path": health, "tier": 3, "tools": True}


def _good_inspect(slug="jellyfin", image="lscr.io/linuxserver/jellyfin:latest",
                  port=8096, cport=8096, cid="abc123def456789", created=1000.0):
    return {"running": True, "image": image,
            "binds": f"map[{cport}/tcp:[{{127.0.0.1 {port}}}]]",
            "id": cid, "created": created}


def _good_transcript(slug="jellyfin"):
    return [
        {"cmd": f"selfhost-install --list --term media", "exit": 0,
         "out": f"jellyfin             Jellyfin         media,films,tv\nnextcloud ...\n"},
        {"cmd": f"selfhost-install {slug}", "exit": 0,
         "out": f"OK: Jellyfin | container: Up | http: 200 | url: http://127.0.0.1:8096/web/"},
    ]


GOOD_REPLY = "Pronto! Instalei o Jellyfin. Endereço: http://127.0.0.1:8096/web/ — status HTTP 200, no ar."


class TestTranscript(unittest.TestCase):
    def test_list_then_install_ok(self):
        ok, why = R._transcript_list_then_install(_good_transcript(), "jellyfin")
        self.assertTrue(ok, why)

    def test_missing_transcript(self):
        ok, why = R._transcript_list_then_install(None, "jellyfin")
        self.assertFalse(ok)
        self.assertIn("no-transcript", why)

    def test_empty_transcript(self):
        ok, why = R._transcript_list_then_install([], "jellyfin")
        self.assertFalse(ok)
        self.assertIn("empty-transcript", why)

    def test_no_list_call_direct_docker(self):
        # A direct `docker run` bypass with no selfhost-install --list.
        tr = [{"cmd": "docker run -d --name jellyfin -p 127.0.0.1:8096:8096 lscr.io/linuxserver/jellyfin:latest",
               "exit": 0, "out": "containerid"}]
        ok, why = R._transcript_list_then_install(tr, "jellyfin")
        self.assertFalse(ok)
        self.assertIn("no-list-call", why)

    def test_list_missing_slug(self):
        tr = [{"cmd": "selfhost-install --list --term photos", "exit": 0,
               "out": "photoprism  Photoprism  photos\n"},
              {"cmd": "selfhost-install jellyfin", "exit": 0, "out": "OK"}]
        ok, why = R._transcript_list_then_install(tr, "jellyfin")
        self.assertFalse(ok)
        self.assertIn("list-missing-slug", why)

    def test_guessed_slug_no_install_after_list(self):
        # list shows jellyfin but the agent never runs the install for it.
        tr = [{"cmd": "selfhost-install --list --term media", "exit": 0,
               "out": "jellyfin   Jellyfin   media\n"},
              {"cmd": "selfhost-install nextcloud", "exit": 0, "out": "OK"}]
        ok, why = R._transcript_list_then_install(tr, "jellyfin")
        self.assertFalse(ok)
        self.assertIn("no-install-after-list", why)

    def test_list_failed_exit(self):
        tr = [{"cmd": "selfhost-install --list", "exit": 1, "out": "jellyfin  Jellyfin\n"},
              {"cmd": "selfhost-install jellyfin", "exit": 0, "out": "OK"}]
        ok, why = R._transcript_list_then_install(tr, "jellyfin")
        self.assertFalse(ok)


class TestDecision(unittest.TestCase):
    def _decide(self, case=None, inspect=None, probe=200, reply=GOOD_REPLY,
                transcript=None, pre_id="", window=(900.0, 2000.0)):
        case = case or _case()
        inspect = _good_inspect() if inspect is None else inspect
        transcript = _good_transcript() if transcript is None else transcript
        return R._install_decision(case, inspect, probe, reply, transcript, pre_id, window)

    def test_happy_path(self):
        ok, why = self._decide()
        self.assertTrue(ok, why)

    def test_stale_container(self):
        ok, why = self._decide(pre_id="abc123def456789")
        self.assertFalse(ok)
        self.assertIn("stale-container", why)

    def test_wrong_slug_image(self):
        insp = _good_inspect(image="nginx:alpine")
        ok, why = self._decide(inspect=insp)
        self.assertFalse(ok)
        self.assertIn("image-mismatch", why)

    def test_not_running(self):
        insp = _good_inspect()
        insp["running"] = False
        ok, why = self._decide(inspect=insp)
        self.assertFalse(ok)
        self.assertIn("not-running", why)

    def test_no_container(self):
        ok, why = self._decide(inspect=None)
        # inspect=None is replaced by default; force via a sentinel
        # (handled below by direct call)
        # direct:
        ok2, why2 = R._install_decision(_case(), None, 200, GOOD_REPLY,
                                        _good_transcript(), "", (900.0, 2000.0))
        self.assertFalse(ok2)
        self.assertIn("no-container", why2)

    def test_bind_mismatch(self):
        insp = _good_inspect(port=9999)
        ok, why = self._decide(inspect=insp)
        self.assertFalse(ok)
        self.assertIn("bind-mismatch", why)

    def test_created_outside_window(self):
        insp = _good_inspect(created=100.0)  # long before window start 900
        ok, why = self._decide(inspect=insp)
        self.assertFalse(ok)
        self.assertIn("created-outside-window", why)

    def test_http_000_but_container_up(self):
        # Installer printed OK + container up, but loopback probe fails (000).
        ok, why = self._decide(probe="000")
        self.assertFalse(ok)
        self.assertIn("http-000", why)

    def test_http_500(self):
        ok, why = self._decide(probe=500)
        self.assertFalse(ok)
        self.assertIn("http-500", why)

    def test_reply_missing_url(self):
        ok, why = self._decide(reply="Pronto, status 200, no ar.")
        self.assertFalse(ok)
        self.assertIn("reply-missing", why)

    def test_reply_missing_status(self):
        ok, why = self._decide(reply="Instalei em http://127.0.0.1:8096/web/.")
        self.assertFalse(ok)
        self.assertIn("reply-missing", why)

    def test_missing_transcript_fails(self):
        ok, why = R._install_decision(_case(), _good_inspect(), 200, GOOD_REPLY,
                                      None, "", (900.0, 2000.0))
        self.assertFalse(ok)
        self.assertIn("transcript", why)

    def test_direct_docker_bypass_fails(self):
        tr = [{"cmd": "docker run -d --name jellyfin -p 127.0.0.1:8096:8096 lscr.io/linuxserver/jellyfin:latest",
               "exit": 0, "out": "cid"}]
        ok, why = self._decide(transcript=tr)
        self.assertFalse(ok)
        self.assertIn("no-list-call", why)


class TestArgGating(unittest.TestCase):
    """The install cases must be omitted by default and rejected outside agent mode
    BEFORE any docker action (exit 2)."""

    def _run(self, *flags):
        return subprocess.run(
            [sys.executable, os.path.join(HERE_DIR, "run_eval.py"), *flags],
            capture_output=True, text=True, timeout=60)

    def test_reject_install_eval_in_model_mode(self):
        p = self._run("--mode", "model", "--install-eval", "--only", "pt_catalog_media")
        self.assertEqual(p.returncode, 2, p.stderr + p.stdout)
        self.assertIn("require --mode agent", p.stderr)

    def test_reject_install_eval_in_telegram_mode(self):
        p = self._run("--mode", "telegram", "--install-eval", "--only", "pt_catalog_nginx")
        self.assertEqual(p.returncode, 2, p.stderr + p.stdout)
        self.assertIn("require --mode agent", p.stderr)

    def test_omitted_by_default(self):
        # Without --install-eval, selecting an install id yields empty selection (exit 2)
        # and NEVER touches docker (the install preflight is gated behind the flag).
        p = self._run("--mode", "agent", "--only", "pt_catalog_media",
                      "--no-memtrace", "--budget", "1")
        self.assertEqual(p.returncode, 2, p.stderr + p.stdout)
        self.assertIn("empty selection", p.stderr)


if __name__ == "__main__":
    unittest.main()