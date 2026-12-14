"""Conservative, fully local question review using sequential Ollama roles.

The caller supplies exact question crops and an explicit list of assigned
question IDs. This module never moves, edits, or marks a PDF complete.
"""

from __future__ import annotations

import re
import threading
import time
from local_ollama import LocalModelError, OllamaClient as BaseOllamaClient

MAX_IMAGE_BYTES = 8_000_000
_ONE_MODEL_AT_A_TIME = threading.BoundedSemaphore(1)


class LocalReviewError(RuntimeError):
    pass


class OllamaClient(BaseOllamaClient):
    """Keep the review API while delegating MLX quirks to the shared bridge."""

    def chat(self, *, model: str, prompt: str, images: list[bytes], schema: dict, timeout_s: float) -> dict:
        return self.ask(model=model, prompt=prompt, images=images, schema=schema,
                        timeout_s=timeout_s, max_predict=1300)


OBSERVE_SCHEMA = {"type": "object", "properties": {
    "question_text": {"type": "string"}, "attempted": {"type": "boolean"},
    "handwriting_legible": {"type": "boolean"}, "student_work": {"type": "string"},
    "student_answer": {"type": "string"}, "evidence": {"type": "string"}},
    "required": ["question_text", "attempted", "handwriting_legible", "student_work", "student_answer", "evidence"]}
SOLVE_SCHEMA = {"type": "object", "properties": {
    "solvable": {"type": "boolean"}, "solution": {"type": "string"},
    "final_answer": {"type": "string"}, "confidence": {"type": "number"}},
    "required": ["solvable", "solution", "final_answer", "confidence"]}
VERIFY_SCHEMA = {"type": "object", "properties": {
    "solvable": {"type": "boolean"}, "independent_solution": {"type": "string"},
    "final_answer": {"type": "string"},
    "assessment": {"type": "string", "enum": ["correct", "incorrect", "partial", "uncertain"]},
    "evidence": {"type": "string"}, "feedback": {"type": "string"},
    "confidence": {"type": "number"}},
    "required": ["solvable", "independent_solution", "final_answer", "assessment", "evidence", "feedback", "confidence"]}


def _confidence(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if 0 <= value <= 1 else 0.0


def _answer_key(value: object) -> str:
    """Conservative exact comparison; uncertain for alternate forms."""
    text = str(value or "").lower().strip()
    text = re.sub(r"\\(?:boxed|mathrm|text)\{([^{}]*)\}", r"\1", text)
    return re.sub(r"[\s$]", "", text).rstrip(".")


def review_question(question_png: bytes, work_png: bytes, *, subject: str,
                    question_id: str, model_vision: str = "gemma4:12b-mlx",
                    model_solver: str = "gemma4:12b-mlx",
                    model_verifier: str = "gemma4:12b-mlx",
                    base_url: str = "http://127.0.0.1:11434",
                    total_timeout_s: float = 600, client: OllamaClient | None = None) -> dict:
    """Observe, independently solve, then verify one exact assigned question.

    Images go only to local Ollama. No answer key is trusted as ground truth.
    Distinct roles may use distinct local models; calls are sequential. An
    exact final-answer mismatch abstains, including equivalent expressions.
    """
    if not question_id or subject not in {"Mathematics", "Physics", "Chemistry"}:
        raise ValueError("An explicit question ID and JEE subject are required")
    if not question_png or not work_png or max(len(question_png), len(work_png)) > MAX_IMAGE_BYTES:
        raise ValueError("PNG crops are missing or exceed the 8 MB budget")
    local = client or OllamaClient(base_url)
    deadline = time.monotonic() + total_timeout_s
    result = {"question_id": question_id, "subject": subject, "attempted": False,
              "assessment": "uncertain", "feedback": "Review pending.", "stages": []}

    def call(stage: str, model: str, prompt: str, images: list[bytes], schema: dict) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Local review time budget exhausted")
        response = local.chat(model=model, prompt=prompt, images=images,
                              schema=schema, timeout_s=min(remaining, 240))
        result["stages"].append({"role": stage, "model": model})
        return response

    try:
        with _ONE_MODEL_AT_A_TIME:
            observation = call("observer", model_vision,
                "Two images show the exact original question crop and the annotated student crop. "
                "Transcribe the question and only the ADDED handwriting. Say attempted only if a substantive answer/work is visible. "
                "Do not decide correctness. Return evidence tied to visible marks as JSON.",
                [question_png, work_png], OBSERVE_SCHEMA)
            result.update({"attempted": observation.get("attempted") is True,
                           "handwriting_legible": observation.get("handwriting_legible") is True,
                           "question_text": str(observation.get("question_text", "")),
                           "student_answer": str(observation.get("student_answer", "")),
                           "student_work": str(observation.get("student_work", "")),
                           "observation_evidence": str(observation.get("evidence", ""))})
            if not result["attempted"]:
                result["feedback"] = "No substantive attempt was identified; review before marking complete."
                return result
            if observation.get("handwriting_legible") is not True or not result["question_text"].strip() or not result["observation_evidence"].strip():
                result["feedback"] = "Attempt found, but question or handwriting could not be read reliably."
                return result
            solution = call("independent_solver", model_solver,
                f"Solve this {subject} question independently from its ORIGINAL crop. "
                "Do not rely on a student answer or an answer key. Explain essential steps, final answer and confidence 0..1. "
                f"Question transcription for context: {result['question_text']}",
                [question_png], SOLVE_SCHEMA)
            verifier = call("independent_verifier", model_verifier,
                f"Independently solve this {subject} question from the original crop, then inspect the student crop. "
                "You are not given the first solver's answer. Check the student's reasoning, not just the final answer. "
                "Return your own final answer, visible evidence, concise feedback and confidence 0..1. "
                "Abstain if the question, solution, or handwriting is ambiguous.",
                [question_png, work_png], VERIFY_SCHEMA)
            result.update({"solver_answer": str(solution.get("final_answer", "")),
                           "solver_solution": str(solution.get("solution", "")),
                           "verifier_answer": str(verifier.get("final_answer", "")),
                           "verifier_solution": str(verifier.get("independent_solution", "")),
                           "verifier_evidence": str(verifier.get("evidence", "")),
                           "feedback": str(verifier.get("feedback", ""))})
            agrees = (_answer_key(solution.get("final_answer")) and
                      _answer_key(solution.get("final_answer")) == _answer_key(verifier.get("final_answer")))
            strong = (solution.get("solvable") is True and verifier.get("solvable") is True and
                      _confidence(solution.get("confidence")) >= 0.85 and
                      _confidence(verifier.get("confidence")) >= 0.85 and
                      str(solution.get("solution", "")).strip() and
                      str(verifier.get("independent_solution", "")).strip() and
                      str(verifier.get("evidence", "")).strip())
            if agrees and strong and verifier.get("assessment") in {"correct", "incorrect", "partial"}:
                result["assessment"] = verifier["assessment"]
            else:
                result["feedback"] = "Independent solutions or visible evidence did not agree reliably; review this question manually."
            # Models can over-credit a promising setup as a finished solution.
            # Explicit continuation language is direct evidence that the work
            # is incomplete, even when the verifier mistakenly says "correct".
            unfinished = re.search(
                r"\b(still need to|need to finish|unfinished|not finished|incomplete|"
                r"yet to (?:finish|complete)|remaining steps?|continue this)\b",
                " ".join((result["student_work"], result["observation_evidence"],
                          result["verifier_evidence"])), re.I)
            if unfinished:
                result["assessment"] = "partial"
                result["feedback"] = "Your notes show this solution is still unfinished; continue it in Working."
    except (LocalReviewError, LocalModelError, OSError, TimeoutError, ValueError, KeyError) as exc:
        result["feedback"] = f"Local review pending: {type(exc).__name__}: {exc}"
    return result


def completion_decision(reviews: list[dict], expected_question_ids: list[str], *,
                        file_stable: bool) -> dict:
    """Completion requires a stable attempt with a resolved complete/incorrect verdict.

    Stability must be established by the iCloud watcher outside this module;
    a changed PDF or one successful model call alone never marks completion.
    """
    expected = set(expected_question_ids)
    observed = {str(row.get("question_id")): row for row in reviews}
    missing = sorted(q for q in expected if not observed.get(q, {}).get("attempted") or
                     observed.get(q, {}).get("assessment") not in {"correct", "incorrect"})
    ready = bool(file_stable and expected and len(expected) == len(expected_question_ids) and not missing and
                 all(observed[q].get("handwriting_legible") is True and
                     observed[q].get("observation_evidence", "").strip() for q in expected))
    return {"complete": ready, "missing_question_ids": missing,
            "reason": ("all assigned questions attempted in a stable file" if ready else
                       "completion requires a stable file and visible attempts for every assigned question")}
