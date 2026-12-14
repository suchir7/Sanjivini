import base64, io, json, os, tempfile, mimetypes, re
from typing import Any
from groq import Groq
from PIL import Image
from app.core.config import settings
from app.ai.prompts import SYSTEM_PROMPT, TRIAGE_PROMPT, LAB_PROMPT, VISION_PROMPT

SUPPORTED_LANGUAGES = {"en":"English","te":"Telugu","hi":"Hindi","ta":"Tamil","ml":"Malayalam","mr":"Marathi"}

class GroqService:
    def __init__(self):
        self.client = (
            Groq(api_key=settings.groq_api_key, timeout=25.0, max_retries=1)
            if settings.groq_api_key else None
        )

    def enabled(self): return self.client is not None

    def _chat(self, model: str, messages: list[dict], temperature: float = 0.2, json_mode: bool = False):
        if not self.client: raise RuntimeError("GROQ_API_KEY is not configured")
        kwargs = dict(model=model, messages=messages, temperature=temperature, max_completion_tokens=1600 if json_mode else 700)
        if json_mode: kwargs["response_format"] = {"type":"json_object"}
        response=self.client.chat.completions.create(**kwargs)
        return response.choices[0].message.content or ""

    def fast_response(self, message: str, patient_context: dict | None = None, language: str = "en", nearby_context: list[dict] | None = None, history: list[dict] | None = None) -> dict[str, Any]:
        """Single fast model call for normal interactions.
        It returns both routing metadata and the patient-facing response, avoiding the
        previous sequential safety-LLM + chat-LLM latency on every message.
        """
        prompt = f"""Preferred language: {SUPPORTED_LANGUAGES.get(language, 'English')} ({language}).
Patient context: {json.dumps(patient_context or {}, ensure_ascii=False)}
Recent conversation (newest last): {json.dumps(history or [], ensure_ascii=False)}
Nearby facilities (only use these facts): {json.dumps(nearby_context or [], ensure_ascii=False)}
User message: {message}

General health education rule: Users may ask about health topics without describing a personal problem. For general_health, medication_info, child_health, maternal_health, chronic_disease, prevention or nutrition questions, answer the question directly in simple language; do not force a symptom-triage flow. Distinguish general education from individualized medical advice.
Clinical conversation rule: If this is a symptom discussion, use the recent conversation and patient context. Do not restart the history. Once the key details are sufficient (main symptom, duration/onset, severity, important associated symptoms and red flags), give a direct, human assessment of the most likely possibilities and the next sensible action instead of asking another generic question. You may say “this sounds most consistent with…” but never claim a definitive diagnosis. If one critical detail is missing, ask exactly one targeted question. Be warm and straightforward, not robotic. Avoid long disclaimers.

Return ONLY JSON:
{{
  "intent":"symptom_check|appointment|referral|lab_report|medication_info|followup|emergency|general_health|profile|maternal_health|child_health|chronic_disease|facility|location|unknown",
  "risk_level":"LOW|MEDIUM|HIGH|EMERGENCY",
  "emergency":false,
  "language":"en|te|hi|ta|ml|mr",
  "summary":"short routing summary",
  "possible_concerns":["..."],
  "reply":"short, warm, direct patient-facing response"
}}"""
        raw = self._chat(settings.groq_text_model, [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ], temperature=0.2, json_mode=True)
        try:
            result = json.loads(raw)
            if result.get("risk_level") not in {"LOW", "MEDIUM", "HIGH", "EMERGENCY"}:
                result["risk_level"] = "LOW"
            if result.get("language") not in SUPPORTED_LANGUAGES:
                result["language"] = language if language in SUPPORTED_LANGUAGES else "en"
            if not result.get("reply"):
                result["reply"] = "I’m here to help. Could you tell me a little more about what you’re experiencing?"
            return result
        except Exception:
            return {"intent": "unknown", "risk_level": "LOW", "emergency": False, "language": language, "summary": "", "reply": raw}

    def triage(self, message: str, patient_context: dict | None=None) -> dict[str,Any]:
        raw=self._chat(settings.groq_safety_model,[
            {"role":"system","content":TRIAGE_PROMPT},
            {"role":"user","content":f"Patient context: {json.dumps(patient_context or {},ensure_ascii=False)}\nMessage: {message}"}
        ],temperature=0,json_mode=True)
        try:
            result=json.loads(raw)
            if result.get("risk_level") not in {"LOW","MEDIUM","HIGH","EMERGENCY"}: result["risk_level"]="MEDIUM"
            return result
        except Exception:
            return {"intent":"unknown","risk_level":"MEDIUM","emergency":False,"questions":[],"summary":raw,"possible_concerns":[],"requires_human_review":True}

    def chat(self, message: str, patient_context: dict|None, triage: dict, language: str="en", nearby_context: list[dict]|None=None) -> str:
        language=language if language in SUPPORTED_LANGUAGES else "en"
        context=json.dumps(patient_context or {},ensure_ascii=False)
        nearby=json.dumps(nearby_context or [],ensure_ascii=False)
        prompt=f"""Preferred response language: {SUPPORTED_LANGUAGES[language]} ({language}).\nPatient context: {context}\nSafety/triage result: {json.dumps(triage,ensure_ascii=False)}\nNearby facility data (use only if present): {nearby}\nUser message: {message}\n\nRespond naturally in the preferred language. Do not mention this internal context."""
        return self._chat(settings.groq_text_model,[{"role":"system","content":SYSTEM_PROMPT},{"role":"user","content":prompt}],temperature=0.35)

    def _normalize_image(self, image_bytes: bytes, mime_type: str) -> tuple[bytes, str]:
        """Normalize Telegram/WhatsApp images to a model-safe JPEG."""
        try:
            image = Image.open(io.BytesIO(image_bytes))
            if image.mode not in {"RGB", "L"}:
                image = image.convert("RGB")
            elif image.mode == "L":
                image = image.convert("RGB")
            # Keep reports readable while avoiding oversized base64 requests.
            image.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=92, optimize=True)
            return out.getvalue(), "image/jpeg"
        except Exception:
            return image_bytes, mime_type or "image/jpeg"

    def vision(self, image_bytes: bytes, prompt: str, mime_type: str = "image/jpeg") -> str:
        if not self.client:
            raise RuntimeError("GROQ_API_KEY is not configured")
        normalized, normalized_mime = self._normalize_image(image_bytes, mime_type)
        b64 = base64.b64encode(normalized).decode("ascii")
        data_url = f"data:{normalized_mime};base64,{b64}"
        return self._chat(
            settings.groq_vision_model,
            [{"role": "system", "content": VISION_PROMPT}, {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}],
            temperature=0.1, json_mode=False,
        )

    def extract_lab(self, image_bytes: bytes, filename: str, mime_type: str | None = None) -> dict[str, Any]:
        raw = self.vision(image_bytes, LAB_PROMPT, mime_type or mimetypes.guess_type(filename)[0] or "image/jpeg")
        cleaned = raw.strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            return json.loads(cleaned)
        except Exception:
            match = re.search(r"\{.*\}", cleaned, flags=re.S)
            if match:
                try:
                    return json.loads(match.group(0))
                except Exception:
                    pass
            return {"document_type":"UNKNOWN","tests":[],"medications":[],"important_observations":[],"uncertainty_notes":[raw]}

    def analyze_pdf_pages(self, pages: list[bytes], filename: str) -> dict[str, Any]:
        merged={"document_type":"MEDICAL_DOCUMENT","patient_name":"","report_date":"","tests":[],"medications":[],"important_observations":[],"uncertainty_notes":[]}
        for i,page in enumerate(pages[:5],1):
            result=self.extract_lab(page,f"{filename}-page-{i}.jpg","image/jpeg")
            if result.get("document_type") not in {None,"UNKNOWN"}: merged["document_type"]=result.get("document_type")
            for key in ("tests","medications","important_observations","uncertainty_notes"):
                merged[key].extend(result.get(key) or [])
            if not merged["patient_name"]: merged["patient_name"]=result.get("patient_name","")
            if not merged["report_date"]: merged["report_date"]=result.get("report_date","")
        return merged

    def transcribe(self,audio_bytes:bytes,filename:str,language:str|None=None)->str:
        if not self.client: raise RuntimeError("GROQ_API_KEY is not configured")
        suffix=os.path.splitext(filename)[1] or ".ogg"
        with tempfile.NamedTemporaryFile(delete=False,suffix=suffix) as f: f.write(audio_bytes); path=f.name
        try:
            with open(path,"rb") as audio:
                result=self.client.audio.transcriptions.create(file=(filename,audio.read()),model=settings.groq_stt_model,language=language if language in SUPPORTED_LANGUAGES else None,response_format="json",temperature=0)
            return result.text
        finally:
            try: os.remove(path)
            except OSError: pass

    def list_models(self):
        return [m.id for m in self.client.models.list().data] if self.client else []

groq_service=GroqService()
