from typing import Dict, Any, List, Literal, Optional
from pydantic import BaseModel, Field

class TravelSlots(BaseModel):
    """Structured travel parameters accumulated incrementally across turns (O(1) context)."""
    destination: Optional[str] = Field(default=None, description="Target travel destination city/region (e.g., 'Đà Lạt').")
    origin_city: Optional[str] = Field(default=None, description="Departure city if specified (e.g., 'TP.HCM', 'Hà Nội').")
    duration_days: Optional[int] = Field(default=None, description="Trip duration in days if specified (e.g., 3 for 3N2Đ).")
    num_travelers: Optional[int] = Field(default=None, description="Number of travelers if specified (e.g., 2).")
    budget: Optional[str] = Field(default=None, description="Total or per-person budget if specified (e.g., '10 triệu VND').")
    transport_mode: Optional[str] = Field(default=None, description="Preferred transport or carrier (e.g., 'xe giường nằm Long Vân Limousine').")
    accommodation_pref: Optional[str] = Field(default=None, description="Hotel/homestay preference or star rating.")
    travel_dates: Optional[str] = Field(default=None, description="Specific travel dates or season if mentioned.")


class InputGuardrailOutput(BaseModel):
    is_in_domain: bool = Field(description="True if the request is related to travel, flights, hotels, or travel FAQs. False otherwise.")
    intent_category: Literal["hotel_booking", "travel_faq", "itinerary_planning", "system_navigation_faq", "out_of_domain", "ambiguous"] = Field(description="The category of the user's request.")
    complexity: str = Field(description="Level of complexity: 'low', 'medium', 'high'.")
    objective: str = Field(description="The overarching, self-contained execution objective for the Planner incorporating any known prior slots.")
    detected_language: str = Field(description="The detected language of the user's prompt (e.g., 'English', 'Vietnamese', 'Spanish').")
    rationale: str = Field(description="Internal chain-of-thought justification.")
    confidence: float = Field(default=1.0, description="Confidence score 0.0-1.0 for the intent classification.")
    ambiguity_reason: Optional[str] = Field(default=None, description="If confidence < 0.7, explain what is ambiguous.")
    extracted_slots: Optional[TravelSlots] = Field(
        default=None,
        description="Only populate fields explicitly mentioned or updated in the current user message; leave unmentioned fields as null."
    )
    new_constraints: List[str] = Field(
        default_factory=list,
        description="Short travel constraints or preferences newly stated by the user (e.g., 'không thích đi thác', 'có người lớn tuổi')."
    )

class TaskItem(BaseModel):
    id: int = Field(description="Unique incremental ID for the task.")
    description: str = Field(description="Clear, actionable description of the sub-task.")

class PlannerOutput(BaseModel):
    tasks: List[TaskItem] = Field(description="List of sequential tasks required to fulfill the user's travel request.")

class Finding(BaseModel):
    statement: str = Field(description="A concise factual statement.")
    evidence: Optional[str] = Field(default=None, description="Evidence or citation supporting this statement.")
    confidence: float = Field(description="Confidence level in this finding (0.0 to 1.0).")

class ExecutorOutput(BaseModel):
    """
    Schema used exclusively by node_finding_extractor (not by executor nodes directly).
    Executor nodes now produce free-form Markdown; this schema is applied in a
    dedicated downstream extraction step to avoid JSON formatting failures.
    """
    result_summary: str = Field(description="A concise 1-3 sentence summary of the main answer or result.")
    findings: List[Finding] = Field(description="Key factual findings extracted from the executor's response.")

class EvaluatorOutput(BaseModel):
    objective_met: bool = Field(description="Assess if the executor fully achieved the initial objective.")
    tool_quality_score: int = Field(description="Score (1-10) evaluating the appropriate use of tools and context.")
    evidence_quality_score: int = Field(description="Score (1-10) evaluating the strength of evidence supporting the findings.")
    citation_quality_score: int = Field(description="Score (1-10) evaluating proper source citations.")
    freshness_score: int = Field(description="Score (1-10) evaluating the recency/freshness of the information.")
    feedback: str = Field(description="Detailed feedback synthesizing the evaluations into a final verdict.")
    needs_rework: bool = Field(description="Determine if the executor needs to rerun based on the critic's severity.")
    actionable_advice: str = Field(description="Strict, actionable instructions for the executor or synthesis notes if passing.")

class FactCheckResult(BaseModel):
    is_consistent: Optional[bool] = Field(default=None, description="True if the extracted findings are fully consistent with the raw tool observations. False if contradictions exist. None if verification was not possible.")
    consistency_score: Optional[float] = Field(default=None, description="0.0 = completely contradictory, 1.0 = completely consistent. None if no tool data was available to verify against.")
    contradictions: List[str] = Field(default_factory=list, description="List of factual contradictions discovered, if any.")
    ungrounded_claims: List[str] = Field(default_factory=list, description="List of claims that are not grounded in the tool observations.")
    verification_status: str = Field(default="verified", description="'verified' = LLM ran check | 'no_tool_data' = no tool observations to check against | 'failed' = LLM error during check")
