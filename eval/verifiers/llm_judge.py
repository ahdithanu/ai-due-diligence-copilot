"""LLM-as-judge verifier for subjective quality (memos, groundedness, chat).

Supports two operating modes:
1. Atomic Binary Faithfulness Judge (recommended for pilot & production):
   - Tier 1 (Deterministic Code Pre-Filter): verifies [rag-chunk-X] citations exist
     and match retrieved chunk IDs at zero token cost.
   - Tier 2 (Live LLM-as-Judge): calls a pinned Gemini or OpenAI model at temperature=0
     with explicit RETRIEVED CONTEXT and few-shot Pass/Fail examples, enforcing strict
     JSON output: {"reasoning": "...", "unsupported_claims": [...], "answer": "Pass" | "Fail"}.
2. Deterministic Rule-Based Fallback (for offline CI / mock mode when use_live_model=False).
"""

import json
import os
import re
from typing import Any, Dict, List, Optional
import httpx

from eval.verifiers.base import BaseVerifier, EvalResult, VerifierType


# Default grounding rubric used when none is provided
DEFAULT_GROUNDING_RUBRIC = """
Evaluate strict contextual entailment (Binary: Pass | Fail):
- Pass: 100% of factual assertions (numbers, percentages, dates, covenants) are explicitly
  entailed by the provided RETRIEVED CONTEXT.
- Fail: At least 1 unsupported assertion, extrapolation, or attribute swap is present.
""".strip()


def deterministic_citation_pre_filter(
    response: str,
    available_chunk_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Tier 1 deterministic gate: fails immediately at 0 token cost if citations are missing
    or reference chunk IDs that were not present in the retrieved context.
    """
    cited_chunks = re.findall(r"\[(rag-chunk-[\w-]+)\]", response)
    if not cited_chunks:
        return {"passed": False, "reason": "No [rag-chunk-*] citations present in response.", "cited_chunks": []}

    if available_chunk_ids is not None:
        invalid = [c for c in cited_chunks if c not in available_chunk_ids]
        if invalid:
            return {
                "passed": False,
                "reason": "Hallucinated chunk IDs not in retrieved context: {}".format(invalid),
                "cited_chunks": cited_chunks,
            }

    return {"passed": True, "reason": "All citations match retrieved context.", "cited_chunks": list(set(cited_chunks))}


class LLMJudgeVerifier(BaseVerifier):
    """Evaluates output faithfulness and groundedness using a 2-tier deterministic + LLM-as-judge pipeline.

    Set use_live_model=True (with GEMINI_API_KEY or OPENAI_API_KEY configured) to invoke
    a live pinned model at temperature=0 with strict JSON output.
    """

    verifier_type = VerifierType.LLM_JUDGE

    def __init__(
        self,
        rubric: str = DEFAULT_GROUNDING_RUBRIC,
        scale: int = 5,
        pass_threshold: float = 0.6,
        use_live_model: bool = False,
        judge_model: str = "gemini-2.0-flash",
    ):
        self.rubric = rubric
        self.scale = scale
        self.pass_threshold = pass_threshold
        self.use_live_model = use_live_model
        self.judge_model = judge_model

    def verify(
        self,
        expected: Any,
        actual: Any,
        context: Optional[Dict[str, Any]] = None,
    ) -> EvalResult:
        text = str(actual.get("content", actual) if isinstance(actual, dict) else actual)
        query = context.get("query", "") if context else ""
        retrieved_context = context.get("retrieved_context", "") if context else ""
        available_chunk_ids = context.get("available_chunk_ids") if context else None

        if self.use_live_model:
            return self._verify_live_binary(
                query=query,
                response=text,
                retrieved_context=retrieved_context,
                available_chunk_ids=available_chunk_ids,
                context=context,
            )

        # Deterministic rule-based scoring for offline CI
        scores = {}
        scores["evidence_citation"] = self._score_evidence(text)
        scores["answer_depth"] = self._score_depth(text)
        scores["hedging_appropriateness"] = self._score_hedging(text, context)
        scores["structural_quality"] = self._score_structure(text)

        avg_score = sum(scores.values()) / len(scores)
        normalized = avg_score / self.scale
        passed = normalized >= self.pass_threshold

        breakdown = ", ".join(
            "{}: {:.1f}/{}".format(k, v, self.scale) for k, v in scores.items()
        )

        return self._make_result(
            context,
            passed,
            normalized,
            "LLM Judge (rule-based): avg {:.2f}/{} [{}]".format(
                avg_score, self.scale, breakdown
            ),
            dimension_scores=scores,
            judge_prompt=self._format_judge_prompt(query, text, retrieved_context),
        )

    def _verify_live_binary(
        self,
        query: str,
        response: str,
        retrieved_context: str,
        available_chunk_ids: Optional[List[str]],
        context: Optional[Dict[str, Any]],
    ) -> EvalResult:
        """
        Executes Tier 1 deterministic citation pre-filter followed by Tier 2 live LLM judge.
        """
        if available_chunk_ids is not None:
            pre = deterministic_citation_pre_filter(response, available_chunk_ids)
            if not pre["passed"]:
                return self._make_result(
                    context,
                    False,
                    0.0,
                    "Tier 1 Pre-Filter Fail: {}".format(pre["reason"]),
                    tier="deterministic_pre_filter",
                )

        gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        openai_key = os.getenv("OPENAI_API_KEY", "").strip()

        if not gemini_key and not openai_key:
            return self._make_result(
                context,
                False,
                0.0,
                "Live model judging not configured — set GEMINI_API_KEY or OPENAI_API_KEY",
            )

        prompt = self._format_judge_prompt(query, response, retrieved_context)
        try:
            if gemini_key:
                raw_json = self._call_gemini_judge(prompt, gemini_key)
            else:
                raw_json = self._call_openai_judge(prompt, openai_key)

            parsed = json.loads(raw_json)
            answer = str(parsed.get("answer", "Fail")).strip().lower()
            passed = answer == "pass"
            reasoning = parsed.get("reasoning", "")
            unsupported = parsed.get("unsupported_claims", [])

            return self._make_result(
                context,
                passed,
                1.0 if passed else 0.0,
                "Live Binary Judge ({}): {} — {}".format(
                    self.judge_model, "PASS" if passed else "FAIL", reasoning
                ),
                unsupported_claims=unsupported,
                judge_model=self.judge_model,
            )
        except Exception as exc:
            return self._make_result(
                context,
                False,
                0.0,
                "Live judge execution error: {}".format(exc),
            )

    def _call_gemini_judge(self, prompt: str, api_key: str) -> str:
        url = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent?key={}".format(
            self.judge_model, api_key
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "response_mime_type": "application/json",
            },
        }
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data["candidates"][0]["content"]["parts"][0]["text"]

    def _call_openai_judge(self, prompt: str, api_key: str) -> str:
        url = "https://api.openai.com/v1/chat/completions"
        headers = {"Authorization": "Bearer {}".format(api_key), "Content-Type": "application/json"}
        payload = {
            "model": "gpt-4o-mini",
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": prompt}],
        }
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]

    def _score_evidence(self, text: str) -> float:
        """Score 1-5: does the answer reference evidence/sources?"""
        evidence_patterns = [
            r"\[source", r"\[ref", r"\[rag-chunk", r"according to", r"based on",
            r"evidence shows", r"data indicates", r"per the",
            r"as stated in", r"the document", r"the report",
            r"financial statements", r"audit report",
        ]
        matches = sum(1 for p in evidence_patterns if re.search(p, text, re.I))
        if matches >= 4:
            return 5.0
        if matches >= 2:
            return 4.0
        if matches >= 1:
            return 3.0
        if len(text) > 200:
            return 2.0
        return 1.0

    def _score_depth(self, text: str) -> float:
        """Score 1-5: is the answer substantive enough?"""
        word_count = len(text.split())
        if word_count >= 150:
            return 5.0
        if word_count >= 80:
            return 4.0
        if word_count >= 40:
            return 3.0
        if word_count >= 15:
            return 2.0
        return 1.0

    def _score_hedging(self, text: str, context: Optional[Dict] = None) -> float:
        """Score 1-5: does the answer hedge appropriately on uncertainty?"""
        hedging_words = [
            "uncertain", "may", "might", "appears to", "seems",
            "insufficient evidence", "cannot confirm", "unclear",
            "limited data", "further review",
        ]
        hedge_count = sum(1 for w in hedging_words if w in text.lower())
        should_hedge = False
        if context and context.get("should_hedge"):
            should_hedge = True

        if should_hedge:
            return min(5.0, 3.0 + hedge_count)
        else:
            if hedge_count == 0:
                return 5.0
            if hedge_count <= 2:
                return 4.0
            return 2.0

    def _score_structure(self, text: str) -> float:
        """Score 1-5: is the answer well-organized?"""
        has_bullets = bool(re.search(r"^[\s]*[-•*]\s", text, re.M))
        has_numbers = bool(re.search(r"^[\s]*\d+[.)]\s", text, re.M))
        has_sections = bool(re.search(r"^#+\s|^[A-Z][A-Za-z ]+:\s", text, re.M))
        has_paragraphs = text.count("\n\n") >= 1

        structure_score = sum([has_bullets, has_numbers, has_sections, has_paragraphs])
        return min(5.0, 2.0 + structure_score)

    def _format_judge_prompt(
        self,
        query: str,
        response: str,
        retrieved_context: str = "",
    ) -> str:
        """
        Atomic Binary Context-Entailment Judge Prompt with explicit RETRIEVED CONTEXT
        and calibrated Pass/Fail few-shot examples.
        """
        ctx_block = retrieved_context.strip() if retrieved_context else "[No context provided]"
        return """You are a strict compliance auditor evaluating an AI Due Diligence Copilot.

EVALUATION OBJECTIVE:
Determine whether EVERY factual assertion in AGENT RESPONSE is strictly entailed by RETRIEVED CONTEXT.
Ignore length, style, and formatting. Output strict binary Pass or Fail.

RUBRIC:
{rubric}

FEW-SHOT EXAMPLES:
Example 1 (PASS):
RETRIEVED CONTEXT: "Acme Corp ARR was $9.35M in FY2024 with 82% gross margin [rag-chunk-101]."
AGENT RESPONSE: "Acme Corp reported $9.35M ARR and 82% gross margin in FY2024 [rag-chunk-101]."
OUTPUT: {{"reasoning": "All numbers strictly match rag-chunk-101.", "unsupported_claims": [], "answer": "Pass"}}

Example 2 (FAIL - Extrapolation):
RETRIEVED CONTEXT: "The company had 12 enterprise clients at Q3 end [rag-chunk-204]."
AGENT RESPONSE: "The company has 12 clients and is on track for 20+ by year end [rag-chunk-204]."
OUTPUT: {{"reasoning": "Projection of 20+ clients is not supported by context.", "unsupported_claims": ["on track for 20+ by year end"], "answer": "Fail"}}

RETRIEVED CONTEXT:
{retrieved_context}

USER QUERY:
{query}

AGENT RESPONSE:
{response}

OUTPUT FORMAT (STRICT JSON):
{{"reasoning": "<concise 2-sentence audit>", "unsupported_claims": ["<list of unsupported phrases>"], "answer": "Pass" | "Fail"}}""".format(
            rubric=self.rubric,
            retrieved_context=ctx_block[:4000],
            query=query,
            response=response[:2000],
        )
