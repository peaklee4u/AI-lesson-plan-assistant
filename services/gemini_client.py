import os
from google import genai
from google.genai import types
from typing import List, Dict, Any, Optional
import json

class GeminiService:
    VERSION = 3

    def __init__(self, api_key: str):
        self.client = genai.Client(api_key=api_key)
        self.pro_model = "gemini-3.8-flash"
        self.flash_model = "gemini-3.8-flash"
        self.reference_context = ""
        self.last_usage = {}

    def load_prompt(self, filename: str) -> str:
        with open(f"prompts/{filename}", "r", encoding="utf-8") as f:
            return f.read()

    def build_reference_context(
        self,
        checklist_path: str,
        pedagogy_path: Optional[str] = None,
        plan_text: Optional[str] = None
    ) -> str:
        with open(checklist_path, "r", encoding="utf-8") as f:
            checklist_content = f.read()

        if pedagogy_path:
            with open(pedagogy_path, "r", encoding="utf-8") as f:
                pedagogy_content = f.read()
        else:
            pedagogy_content = "특정 교수학습모형이 선택되지 않았습니다. 일반 교수설계 원리를 적용하세요."

        reference_text = f"# 평가 체크리스트\n{checklist_content}\n\n# 교수학습모형\n{pedagogy_content}"
        if plan_text:
            reference_text += f"\n\n# 학생이 업로드한 1차 수업지도안\n{plan_text}"
        self.reference_context = reference_text
        return reference_text

    def create_context_cache(
        self,
        model_name: str,
        checklist_path: str,
        pedagogy_path: Optional[str] = None,
        plan_text: Optional[str] = None
    ):
        """
        Creates an explicit Context Cache for the specified model with the rubric, pedagogy docs,
        and the student's uploaded lesson plan.
        Falls back gracefully to implicit caching (returning None) if explicit caching is unavailable
        or if the content does not meet the minimum token threshold.
        """
        reference_text = self.build_reference_context(checklist_path, pedagogy_path, plan_text=plan_text)

        cached_content = [
            types.Content(role="user", parts=[
                types.Part(text=reference_text)
            ])
        ]

        try:
            cache = self.client.caches.create(
                model=model_name,
                config=types.CreateCachedContentConfig(
                    contents=cached_content,
                    ttl="3600s"
                )
            )
            return cache
        except Exception as e:
            print(f"DEBUG: Explicit context caching unavailable for {model_name} (falling back to implicit caching): {e}")
            return None

    def _record_usage(self, response) -> None:
        usage = getattr(response, "usage_metadata", None)
        if usage:
            self.last_usage = {
                "input_tokens": getattr(usage, "prompt_token_count", 0) or 0,
                "output_tokens": getattr(usage, "candidates_token_count", 0) or 0,
                "cached_tokens": getattr(usage, "cached_content_token_count", 0) or 0
            }
        else:
            self.last_usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}

    def _generate_with_context(self, model_name: str, contents: Any, cache_name: Optional[str], **config_kwargs):
        """
        Calls generate_content using explicit cached_content if available,
        and automatically falls back to system_instruction (implicit caching) if no cache is set
        or if the explicit cache has expired/failed.
        """
        if cache_name:
            try:
                config = types.GenerateContentConfig(
                    cached_content=cache_name,
                    **config_kwargs
                )
                return self.client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config
                )
            except Exception as e:
                print(f"DEBUG: Cached content call failed, retrying with implicit caching: {e}")

        fallback_kwargs = dict(config_kwargs)
        if self.reference_context:
            fallback_kwargs["system_instruction"] = self.reference_context

        config = types.GenerateContentConfig(**fallback_kwargs)
        return self.client.models.generate_content(
            model=model_name,
            contents=contents,
            config=config
        )

    def generate_feedback_stage2(self, plan_text: str, cache_name: Optional[str] = None) -> Dict[str, Any]:
        """
        Stage 2: Feedback using Gemini 3.8 Flash with Context Cache (explicit or implicit).
        """
        instruction = self.load_prompt("stage2_feedback.txt")
        combined_prompt = f"[SYSTEM INSTRUCTION]\n{instruction}\n\n[TASK]\n다음 1차 수업지도안을 분석하세요:\n\n{plan_text}"

        try:
            response = self._generate_with_context(
                model_name=self.pro_model,
                contents=[combined_prompt],
                cache_name=cache_name,
                response_mime_type="application/json"
            )

            self._record_usage(response)
            return json.loads(response.text)
        except Exception as e:
            error_msg = str(e)
            print(f"DEBUG: Stage 2 Gemini Error: {error_msg}")
            return {"error": f"AI 분석 중 오류가 발생했습니다: {error_msg}", "raw": error_msg}

    def _format_feedback_context(self, feedback: Optional[Any]) -> str:
        if not feedback:
            return ""
        if isinstance(feedback, str):
            return feedback
        try:
            clean_feedback = {k: v for k, v in feedback.items() if k != "generatedAt"} if isinstance(feedback, dict) else feedback
            return json.dumps(clean_feedback, ensure_ascii=False, indent=2)
        except Exception:
            return str(feedback)

    def chat_stage3(
        self,
        message: str,
        history: List[types.Content],
        cache_name: Optional[str] = None,
        plan_text: Optional[str] = None,
        feedback: Optional[Any] = None
    ) -> str:
        """
        Stage 3: Student-led chat using Gemini 3.8 Flash.
        """
        instruction = self.load_prompt("stage3_student_led.txt")
        context_sections = []
        if plan_text and (not cache_name and plan_text not in self.reference_context):
            context_sections.append(f"[학생이 업로드한 1차 수업지도안]\n{plan_text}")
        feedback_str = self._format_feedback_context(feedback)
        if feedback_str:
            context_sections.append(f"[2단계 AI 분석 피드백]\n{feedback_str}")
        context_block = ("\n\n".join(context_sections) + "\n\n") if context_sections else ""

        # Injects instruction & session context to the current turn's message for Cache compatibility
        combined_message = (
            f"[SYSTEM PROTOCOL: PASSIVE Q&A]\n{instruction}\n"
            f"반드시 학생이 업로드한 1차 수업지도안의 실제 내용과 2단계 AI 분석 피드백을 구체적으로 근거 삼아 질문에 답변하세요.\n\n"
            f"{context_block}"
            f"[STUDENT QUESTION]\n{message}"
        )

        # Build contents
        contents = history + [types.Content(role="user", parts=[types.Part(text=combined_message)])]

        try:
            response = self._generate_with_context(
                model_name=self.flash_model,
                contents=contents,
                cache_name=cache_name
            )

            self._record_usage(response)
            return response.text
        except Exception as e:
            error_msg = str(e)
            print(f"DEBUG: Stage 3 Gemini Error: {error_msg}")
            return f"죄송합니다. 대화 중 오류가 발생했습니다: {error_msg}"

    def generate_topic_queue(self, plan_text: str, feedback: str, logs: str, cache_name: Optional[str] = None) -> Dict[str, Any]:
        """
        Stage 4: Topic Queue generation using Gemini 3.8 Flash.
        """
        instruction = self.load_prompt("stage4_topic_queue.txt")
        combined_prompt = f"[SYSTEM INSTRUCTION]\n{instruction}\n\n[CONTEXT]\n[1차 지도안]\n{plan_text}\n\n[2단계 피드백]\n{feedback}\n\n[3단계 대화 로그]\n{logs}"

        try:
            response = self._generate_with_context(
                model_name=self.flash_model,
                contents=[combined_prompt],
                cache_name=cache_name,
                response_mime_type="application/json"
            )
            return json.loads(response.text)
        except Exception as e:
            error_msg = str(e)
            print(f"DEBUG: Stage 4 Topic Queue Error: {error_msg}")
            return {"untreated_elements": [{"element": "분석 오류", "rationale": f"쟁점을 추출하는 중 오류가 발생했습니다: {error_msg}"}]}

    def socratic_chat_stage4(
        self,
        message: str,
        history: List[types.Content],
        cache_name: Optional[str] = None,
        plan_text: Optional[str] = None,
        feedback: Optional[Any] = None,
        current_topic: Optional[Dict[str, Any]] = None,
        opening_question: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Stage 4: Socratic chat using Gemini 3.8 Flash.
        Returns a JSON with:
        - "question": AI's response or next question
        - "is_finished": Boolean, true if the topic is sufficiently discussed
        - "pedagogical_rationale": Why AI chose this response
        """
        instruction = self.load_prompt("stage4_socratic.txt")
        context_sections = []
        if plan_text and (not cache_name and plan_text not in self.reference_context):
            context_sections.append(f"[학생이 업로드한 1차 수업지도안]\n{plan_text}")
        feedback_str = self._format_feedback_context(feedback)
        if feedback_str:
            context_sections.append(f"[2단계 AI 분석 피드백]\n{feedback_str}")
        if current_topic:
            topic_element = current_topic.get("element", "")
            topic_rationale = current_topic.get("rationale", "")
            context_sections.append(f"[현재 성찰 쟁점]\n- 항목: {topic_element}\n- 분석 근거: {topic_rationale}")
        if opening_question:
            context_sections.append(f"[이 쟁점에서 AI가 처음 던진 질문]\n{opening_question}")
        context_block = ("\n\n".join(context_sections) + "\n\n") if context_sections else ""

        combined_message = (
            f"[SYSTEM PROTOCOL: SOCRATIC COACHING]\n{instruction}\n"
            f"반드시 학생이 업로드한 1차 수업지도안의 실제 내용과 현재 성찰 쟁점을 바탕으로 구체적으로 대화하세요.\n\n"
            f"{context_block}"
            f"[STUDENT INPUT]\n{message}"
        )

        contents = history + [types.Content(role="user", parts=[types.Part(text=combined_message)])]

        try:
            response = self._generate_with_context(
                model_name=self.flash_model,
                contents=contents,
                cache_name=cache_name,
                response_mime_type="application/json",
                response_schema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "is_finished": {"type": "boolean"},
                        "pedagogical_rationale": {"type": "string"}
                    },
                    "required": ["question", "is_finished"]
                }
            )

            self._record_usage(response)
            return json.loads(response.text)
        except Exception as e:
            error_msg = str(e)
            print(f"DEBUG: Stage 4 Socratic Error: {error_msg}")
            return {
                "question": f"시스템 오류가 발생했습니다: {error_msg}",
                "is_finished": True,
                "pedagogical_rationale": "Error handling"
            }

