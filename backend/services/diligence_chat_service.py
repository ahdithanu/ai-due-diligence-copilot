import time
import uuid
from typing import List, Dict, Any, Tuple
from backend.config import settings
from backend.domain.schemas import DiligenceState, ChatMessage, DataRoomRequest, EvidenceRecord, UserIntent
from backend.engine.model_adapter import get_model_adapter
from backend.services.intent_router import intent_router_service, OUT_OF_SCOPE_RESPONSE, PROMPT_INJECTION_RESPONSE
from backend.services.telemetry_service import telemetry_service

class DiligenceChatService:
    def process_query(self, state: DiligenceState, question: str) -> Tuple[ChatMessage, List[DataRoomRequest]]:
        """
        Processes user Q&A query against DiligenceState evidence records and financial metrics.
        Returns a ChatMessage (with grounded citations) and auto-generated DataRoomRequests.
        Includes Layer 1/2 Ingress Guardrails & Intent Classifier short-circuiting.
        """
        # Step 0: Ingress Guardrail & Intent Classification
        classification = intent_router_service.classify_intent(question)
        if not classification.is_in_scope:
            if classification.intent == UserIntent.PROMPT_INJECTION:
                msg = ChatMessage(
                    role="assistant",
                    content=PROMPT_INJECTION_RESPONSE,
                    evidence_citations=[]
                )
                return msg, []
            elif classification.intent == UserIntent.OUT_OF_SCOPE:
                msg = ChatMessage(
                    role="assistant",
                    content=OUT_OF_SCOPE_RESPONSE,
                    evidence_citations=[]
                )
                return msg, []

        question_lower = question.lower()
        matched_citations = []
        matching_evidence_text = []

        # 1. Search evidence records for relevant matches
        if state.evidence_records:
            keywords = [k for k in ["arr", "revenue", "growth", "margin", "nrr", "churn", "customer", "valuation", "risk", "team", "legal", "cac", "runway", "moat", "debt"] if k in question_lower]
            for ev in state.evidence_records:
                content_lower = ev.content.lower()
                sec_lower = (ev.section_title or "").lower()
                
                if any(kw in content_lower or kw in sec_lower for kw in keywords) or not keywords:
                    matched_citations.append(ev.id)
                    loc_str = f"Page {ev.page_number}" if ev.page_number else (ev.section_title or "Doc Evidence")
                    matching_evidence_text.append(f"[{loc_str}] {ev.content}")

        matched_citations = matched_citations[:5]

        # 2. Build answer text grounded in state and evidence
        context_intro = f"Regarding '{question}' for **{state.company_name}** ({state.target_round}, {state.industry}):"
        
        if matching_evidence_text:
            evidence_summary = "\n".join(matching_evidence_text[:3])
            answer_content = (
                f"{context_intro}\n\n"
                f"**Extracted Evidence Findings:**\n{evidence_summary}\n\n"
                f"Based on extracted evidence, {state.company_name} shows strong indicators in its core market segment. "
                f"However, additional formal documentation is recommended for complete institutional verification."
            )
        else:
            metrics_summary = []
            if state.financial_metrics:
                for fm in state.financial_metrics[:4]:
                    metrics_summary.append(f"- **{fm.metric_name}**: {fm.value} {fm.unit} ({fm.period})")
            
            metrics_str = "\n".join(metrics_summary) if metrics_summary else "No financial metrics extracted yet."
            
            answer_content = (
                f"{context_intro}\n\n"
                f"**Current Workspace Financial Snapshot:**\n{metrics_str}\n\n"
                f"Investment Status: {state.status.value if hasattr(state.status, 'value') else state.status}. "
                f"Recommendation: {state.recommendation or 'Under Review'} (Confidence: {state.confidence_score or 'N/A'})."
            )

        # 3. Auto-generate Data Room Document Requests based on query intent & missing evidence
        new_requests: List[DataRoomRequest] = []
        existing_doc_types = {r.document_needed.lower() for r in state.data_room_requests}

        def add_request(category: str, doc_needed: str, priority: str, rationale: str):
            if doc_needed.lower() not in existing_doc_types:
                req = DataRoomRequest(
                    category=category,
                    document_needed=doc_needed,
                    priority=priority,
                    status="PENDING",
                    rationale=rationale
                )
                new_requests.append(req)
                existing_doc_types.add(doc_needed.lower())

        if any(w in question_lower for w in ["audited", "financial", "revenue", "arr", "margin", "tax", "p&l", "accounting"]):
            add_request(
                category="Financial",
                doc_needed="2-Year Audited Financial Statements & Monthly P&L",
                priority="HIGH",
                rationale="Required to independently verify historical revenue growth, gross margins, and operating burn rate."
            )
            add_request(
                category="Financial",
                doc_needed="Quality of Earnings (QofE) Report",
                priority="HIGH",
                rationale="Confirm non-recurring revenue items and quality of reported ARR."
            )

        if any(w in question_lower for w in ["churn", "customer", "retention", "nrr", "concentration", "cohort"]):
            add_request(
                category="Commercial",
                doc_needed="Customer Cohort Retention & Concentration Matrix",
                priority="HIGH",
                rationale="Analyze net revenue retention, logo expansion, and top customer revenue concentration risk."
            )

        if any(w in question_lower for w in ["cap table", "valuation", "waterfall", "shares", "investor", "liquidation"]):
            add_request(
                category="Legal & Governance",
                doc_needed="Fully Diluted Cap Table & Shareholder Rights Agreement",
                priority="HIGH",
                rationale="Validate liquidation preference multipliers, anti-dilution provisions, and option pool sizing."
            )

        if any(w in question_lower for w in ["tech", "product", "architecture", "security", "soc2", "ip", "patent"]):
            add_request(
                category="Technology & IP",
                doc_needed="SOC 2 Type II Audit & IP Assignment Agreements",
                priority="MEDIUM",
                rationale="Verify enterprise security compliance and proprietary technology ownership."
            )

        if not new_requests and len(state.data_room_requests) == 0:
            add_request(
                category="General Diligence",
                doc_needed="Management Presentation & Detailed Financial Model",
                priority="MEDIUM",
                rationale="Standard institutional data room requirement for diligence completion."
            )

        # 4. Construct ChatMessage
        assistant_message = ChatMessage(
            role="assistant",
            content=answer_content,
            evidence_citations=matched_citations
        )

        return assistant_message, new_requests

    async def process_query_async(
        self,
        state: DiligenceState,
        question: str,
        org_id: str = "org_sequoia_apex",
    ) -> Tuple[ChatMessage, List[DataRoomRequest]]:
        """
        Pilot-ready async diligence Q&A:
        1. Runs deterministic ingress guardrails & intent routing (<50ms).
        2. When a live LLM provider (gemini/openai/routed) is configured, synthesizes
           an answer strictly grounded in retrieved evidence chunks with inline [chunk_id] citations.
        3. Logs full trace telemetry (latency, tokens, guardrail verdict) to telemetry_service.
        4. Falls back to deterministic template synthesis when LLM_PROVIDER == 'mock'.
        """
        start_ts = time.perf_counter()
        classification = intent_router_service.classify_intent(question)
        if not classification.is_in_scope:
            resp_text = (
                PROMPT_INJECTION_RESPONSE
                if classification.intent == UserIntent.PROMPT_INJECTION
                else OUT_OF_SCOPE_RESPONSE
            )
            telemetry_service.record_trace(
                operation="diligence_chat",
                investment_id=state.investment_id,
                org_id=org_id,
                model_name="ingress_guardrail",
                latency_ms=(time.perf_counter() - start_ts) * 1000.0,
                guardrail_passed=False,
                metadata={"intent": classification.intent.value},
            )
            return ChatMessage(role="assistant", content=resp_text, evidence_citations=[]), []

        # Reuse deterministic retrieval & data room request generation
        base_msg, new_requests = self.process_query(state, question)
        provider = (settings.LLM_PROVIDER or "mock").lower()

        if provider != "mock" and (settings.GEMINI_API_KEY or settings.OPENAI_API_KEY):
            adapter = get_model_adapter(provider=provider)
            context_blocks = []
            for ev in state.evidence_records[:8]:
                page_str = f"p.{ev.page_number}" if ev.page_number else "n/a"
                context_blocks.append(f"[{ev.id}] ({page_str}): {ev.content}")
            context_str = "\n".join(context_blocks) if context_blocks else "NO_EVIDENCE_UPLOADED"

            sys_prompt = (
                "You are an institutional private equity due diligence analyst. "
                "Answer ONLY using facts explicitly present in the provided EVIDENCE CHUNKS. "
                "Cite every factual claim inline using its exact chunk ID in brackets like [chunk_id]. "
                "If the evidence does not contain the answer, explicitly state that the data room lacks "
                "evidence on that point rather than guessing."
            )
            user_prompt = (
                f"Company: {state.company_name} ({state.target_round}, {state.industry})\n"
                f"Question: {question}\n\n"
                f"EVIDENCE CHUNKS:\n{context_str}"
            )
            try:
                llm_text = await adapter.generate(prompt=user_prompt, system_prompt=sys_prompt)
                usage = adapter.get_last_token_usage()
                telemetry_service.record_trace(
                    operation="diligence_chat",
                    investment_id=state.investment_id,
                    org_id=org_id,
                    model_name=adapter.model_name,
                    latency_ms=(time.perf_counter() - start_ts) * 1000.0,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    guardrail_passed=True,
                    metadata={"citations_count": len(base_msg.evidence_citations)},
                )
                return (
                    ChatMessage(
                        role="assistant",
                        content=str(llm_text),
                        evidence_citations=base_msg.evidence_citations,
                    ),
                    new_requests,
                )
            except Exception as exc:
                telemetry_service.record_trace(
                    operation="diligence_chat_fallback",
                    investment_id=state.investment_id,
                    org_id=org_id,
                    model_name=provider,
                    latency_ms=(time.perf_counter() - start_ts) * 1000.0,
                    guardrail_passed=True,
                    metadata={"error": str(exc)},
                )

        telemetry_service.record_trace(
            operation="diligence_chat",
            investment_id=state.investment_id,
            org_id=org_id,
            model_name="mock-deterministic",
            latency_ms=(time.perf_counter() - start_ts) * 1000.0,
            guardrail_passed=True,
            metadata={"citations_count": len(base_msg.evidence_citations)},
        )
        return base_msg, new_requests


def process_diligence_chat(state: DiligenceState, question: str) -> Tuple[ChatMessage, List[DataRoomRequest]]:
    service = DiligenceChatService()
    return service.process_query(state, question)

diligence_chat_service = DiligenceChatService()

