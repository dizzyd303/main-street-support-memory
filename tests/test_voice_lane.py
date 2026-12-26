import http.client
import threading
import unittest
import urllib.parse

from main_street import LocalDevStore, load_seed, make_server, render_page, voice_intake


class VoicePageTest(unittest.TestCase):
    def test_page_has_voice_controls_fallback_and_disclosure(self):
        page = render_page("LOCAL DEV STORE (NOT MEKO)", csrf_token="tok")
        for text in (
            "Browser voice intake",
            "SpeechRecognition",
            "webkitSpeechRecognition",
            "speechSynthesis",
            'id="voice-mic"',
            'id="voice-stop"',
            'id="voice-transcript"',
            'id="voice-speak-toggle"',
            'action="/intake"',
            "editable before you send",
            "untrusted input",
            "No recording is stored",
            "cloud speech service",
            "Voice input is not supported in this browser. Type your message instead",
            "Microphone permission was denied",
            "Speak the reply",
        ):
            self.assertIn(text, page)
        # No recording/storage APIs, no external scripts.
        for banned in ("MediaRecorder", "localStorage", "sessionStorage",
                       "indexedDB", "<script src"):
            self.assertNotIn(banned, page)

    def test_speak_only_when_toggle_submitted(self):
        result = {"agent": "support-agent", "reply": "Known fix.",
                  "authority": "support"}
        off = render_page("LOCAL", voice_result=result, speak_reply=False)
        on = render_page("LOCAL", voice_result=result, speak_reply=True)
        self.assertIn('data-auto-speak="0"', off)
        self.assertIn('data-auto-speak="1"', on)
        self.assertIn("if (!reply || !speakToggle || !speakToggle.checked)", on)


class VoiceGateTest(unittest.TestCase):
    def intake(self, message):
        return voice_intake(LocalDevStore(load_seed()), message)

    def test_support_issue_solves_through_agents(self):
        result = self.intake(
            "My front-load washer is humming at the drain and there is standing water.")
        self.assertIn("drain pump", result["reply"])
        self.assertTrue(result["voice_transcript_untrusted"])

    def test_price_booking_no_invented_commitment(self):
        result = self.intake("How much will it cost and can you book me tomorrow?")
        self.assertTrue(result["pending_owner_id"])
        self.assertIn("cannot quote a price or confirm a booking", result["reply"])

    def test_safety_escalates_no_fix(self):
        result = self.intake("My dryer is smoking.")
        self.assertTrue(result["safety_escalated"])
        self.assertTrue(result["pending_owner_id"])
        self.assertNotIn("thermal fuse", result["reply"])

    def test_unknown_and_refund_route_owner(self):
        for message in ("I want a reimbursement for last time.",
                        "Delete my data please."):
            result = self.intake(message)
            self.assertTrue(result["pending_owner_id"], message)


class VoiceServerTest(unittest.TestCase):
    def setUp(self):
        self.server, _label, self.token = make_server(True, 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, path, fields, headers=None):
        body = urllib.parse.urlencode(fields)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, body=body, headers={
            "Content-Type": "application/x-www-form-urlencoded", **(headers or {})})
        resp = conn.getresponse()
        text = resp.read().decode()
        conn.close()
        return resp.status, text

    def test_intake_requires_csrf_and_same_origin(self):
        status, _ = self.post("/intake", {"message": "washer humming drain standing water"})
        self.assertEqual(status, 403)
        status, _ = self.post("/intake", {
            "csrf_token": self.token, "message": "washer humming drain standing water"},
            {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_intake_submit_path_and_empty_refused(self):
        status, page = self.post("/intake", {
            "csrf_token": self.token,
            "message": "My front-load washer is humming at the drain and there is standing water.",
            "speak": "1"})
        self.assertEqual(status, 200)
        self.assertIn("Voice intake result", page)
        self.assertIn("drain pump", page)
        self.assertIn('data-auto-speak="1"', page)
        status, page = self.post("/intake", {
            "csrf_token": self.token, "message": "   "})
        self.assertEqual(status, 400)
        self.assertIn("1 to 1000 characters", page)

    def test_intake_transcript_escaped(self):
        status, page = self.post("/intake", {
            "csrf_token": self.token,
            "message": "<script>alert(1)</script> reimbursement"})
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)


if __name__ == "__main__":
    unittest.main()
