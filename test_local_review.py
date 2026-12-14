import unittest
import io
import json
import urllib.error
from unittest.mock import patch

from local_review import OllamaClient, completion_decision, review_question


class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        return self.answers.pop(0)


OBS = {"question_text": "Find x if x + 1 = 3", "attempted": True,
       "handwriting_legible": True, "student_work": "x = 2", "student_answer": "2",
       "evidence": "Added x = 2 below Q1"}
SOLVE = {"solvable": True, "solution": "Subtract 1: x = 2", "final_answer": "2", "confidence": .98}
VERIFY = {"solvable": True, "independent_solution": "3 - 1 = 2", "final_answer": "2",
          "assessment": "correct", "evidence": "Student subtracts one", "feedback": "Correct.", "confidence": .95}


class LocalReviewTests(unittest.TestCase):
    def test_bridge_recovers_from_501_without_schema_format(self):
        sent = []

        def reply(request, timeout):
            payload = json.loads(request.data)
            sent.append(payload)
            if len(sent) == 1:
                raise urllib.error.HTTPError(request.full_url, 501, "Not Implemented", {},
                                             io.BytesIO(b'{"error":"structured output is unavailable"}'))
            class Response(io.BytesIO):
                def __enter__(self): return self
                def __exit__(self, *_): self.close()
            return Response(b'{"message":{"content":"{\\"question_text\\":\\"x\\",\\"attempted\\":false,\\"handwriting_legible\\":true,\\"student_work\\":\\"\\",\\"student_answer\\":\\"\\",\\"evidence\\":\\"none\\"}"}}')

        with patch("local_ollama.urllib.request.urlopen", side_effect=reply):
            answer = OllamaClient().chat(model="non-mlx-model", prompt="Observe", images=[b"png"],
                                         schema=__import__("local_review").OBSERVE_SCHEMA, timeout_s=5)
        self.assertIs(answer["attempted"], False)
        self.assertIn("format", sent[0]); self.assertNotIn("format", sent[1])
        self.assertTrue(all(payload["think"] is False for payload in sent))

    def test_independent_roles_and_confident_agreement(self):
        client = FakeClient([OBS, SOLVE, VERIFY])
        result = review_question(b"question", b"work", subject="Mathematics", question_id="Q1", client=client)
        self.assertEqual(result["assessment"], "correct")
        self.assertTrue(result["handwriting_legible"])
        self.assertTrue(completion_decision([result], ["Q1"], file_stable=True)["complete"])
        self.assertEqual([s["role"] for s in result["stages"]],
                         ["observer", "independent_solver", "independent_verifier"])
        self.assertEqual(len(client.calls[1]["images"]), 1)
        self.assertNotIn("student_answer", client.calls[1]["prompt"])

    def test_answer_disagreement_abstains(self):
        result = review_question(b"q", b"w", subject="Mathematics", question_id="Q1",
                                 client=FakeClient([OBS, SOLVE, {**VERIFY, "final_answer": "3"}]))
        self.assertEqual(result["assessment"], "uncertain")

    def test_explicitly_unfinished_work_cannot_be_marked_complete(self):
        partial_observation = {**OBS, "student_answer": "None of these",
                               "student_work": "Selection count=150. Still need to account for arranging the 7 letters."}
        result = review_question(b"q", b"w", subject="Mathematics", question_id="Q1",
                                 client=FakeClient([partial_observation, SOLVE, VERIFY]))
        self.assertEqual(result["assessment"], "partial")
        self.assertIn("unfinished", result["feedback"])
        decision = completion_decision([result], ["Q1"], file_stable=True)
        self.assertFalse(decision["complete"])
        self.assertEqual(decision["missing_question_ids"], ["Q1"])

    def test_uncertain_and_partial_attempts_stay_incomplete(self):
        for assessment in ("partial", "uncertain"):
            row = {**OBS, "question_id": "Q1", "assessment": assessment}
            result = completion_decision([row], ["Q1"], file_stable=True)
            self.assertFalse(result["complete"])
            self.assertEqual(result["missing_question_ids"], ["Q1"])

    def test_partial_or_unreadable_attempt_never_autocompletes(self):
        client = FakeClient([{**OBS, "handwriting_legible": False}])
        row = review_question(b"q", b"w", subject="Mathematics", question_id="Q1", client=client)
        self.assertEqual(row["assessment"], "uncertain")
        self.assertEqual(len(client.calls), 1)
        self.assertFalse(completion_decision([row], ["Q1", "Q2"], file_stable=True)["complete"])
        self.assertFalse(completion_decision([OBS | {"question_id": "Q1", "observation_evidence": "ink"}],
                                             ["Q1"], file_stable=False)["complete"])

    def test_error_and_loopback_guard(self):
        self.assertRaises(ValueError, OllamaClient, "https://example.com:11434")
        self.assertRaises(ValueError, OllamaClient, "http://192.168.1.4:11434")
        self.assertRaises(ValueError, OllamaClient, "http://127.0.0.1:11434/path")
        result = review_question(b"q", b"w", subject="Chemistry", question_id="Q1",
                                 client=FakeClient([]), total_timeout_s=0)
        self.assertEqual(result["assessment"], "uncertain")


if __name__ == "__main__":
    unittest.main()
