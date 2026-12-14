from __future__ import annotations

import base64
import io
import json
import re
from typing import Any

import httpx
from PIL import Image

from app.ai.prompts import LAB_PROMPT, SYSTEM_PROMPT, VISION_PROMPT
from app.core.config import settings


class GeminiService:
    """Small, dependency-light Gemini REST client for Sanjivini.

    Uses the current REST field names (camelCase), normalizes Telegram images to JPEG,
    and falls back to the Gemini Files API for larger PDFs/audio/images.
    """

    def __init__(self) -> None:
        self.api_key = settings.gemini_api_key
        self.model = settings.gemini_multimodal_model
        self.base_url = "https://generativelanguage.googleapis.com/v1beta/models"
        self.files_url = "https://generativelanguage.googleapis.com/upload/v1beta/files"

    def enabled(self) -> bool:
        return bool(self.api_key)

    def _request(
        self,
        parts: list[dict[str, Any]],
        *,
        system: str = SYSTEM_PROMPT,
        json_mode: bool = False,
        temperature: float = 0.2,
        max_output_tokens: int = 900,
    ) -> str:
        if not self.enabled():
            raise RuntimeError("GEMINI_API_KEY is not configured")
        generation: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        }
        if json_mode:
            generation["responseMimeType"] = "application/json"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": generation,
        }
        url = f"{self.base_url}/{self.model}:generateContent"
        with httpx.Client(timeout=httpx.Timeout(75.0, connect=10.0)) as client:
            response = client.post(url, params={"key": self.api_key}, json=body)
            if response.status_code >= 400:
                raise RuntimeError(f"Gemini {response.status_code}: {response.text[:1200]}")
            data = response.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {json.dumps(data)[:900]}")
        text = "".join(
            p.get("text", "")
            for p in (candidates[0].get("content", {}).get("parts") or [])
            if isinstance(p, dict)
        ).strip()
        if not text:
            raise RuntimeError("Gemini returned an empty response")
        return text

    @staticmethod
    def _inline(data: bytes, mime_type: str) -> dict[str, Any]:
        return {
            "inlineData": {
                "mimeType": mime_type,
                "data": base64.b64encode(data).decode("ascii"),
            }
        }

    def _upload_file(self, data: bytes, mime_type: str, display_name: str) -> tuple[str, str]:
        if not self.enabled():
            raise RuntimeError("GEMINI_API_KEY is not configured")
        start_headers = {
            "x-goog-api-key": self.api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(data)),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
            start = client.post(
                self.files_url,
                headers=start_headers,
                json={"file": {"display_name": display_name}},
            )
            if start.status_code >= 400:
                raise RuntimeError(f"Gemini file upload start {start.status_code}: {start.text[:1000]}")
            upload_url = start.headers.get("x-goog-upload-url") or start.headers.get("X-Goog-Upload-URL")
            if not upload_url:
                raise RuntimeError("Gemini did not return an upload URL")
            upload_headers = {
                "Content-Length": str(len(data)),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            }
            final = client.post(upload_url, headers=upload_headers, content=data)
            if final.status_code >= 400:
                raise RuntimeError(f"Gemini file upload {final.status_code}: {final.text[:1000]}")
            file_obj = final.json().get("file") or {}
            uri = file_obj.get("uri")
            returned_mime = file_obj.get("mimeType") or mime_type
            if not uri:
                raise RuntimeError("Gemini file upload returned no URI")
            return uri, returned_mime

    def _from_file(self, data: bytes, mime_type: str, prompt: str, *, system: str,
                   json_mode: bool, display_name: str, max_output_tokens: int = 1600) -> str:
        uri, returned_mime = self._upload_file(data, mime_type, display_name)
        try:
            return self._request(
                [
                    {"text": prompt},
                    {"fileData": {"mimeType": returned_mime, "fileUri": uri}},
                ],
                system=system,
                json_mode=json_mode,
                temperature=0.1,
                max_output_tokens=max_output_tokens,
            )
        finally:
            try:
                file_name = uri.rsplit("/", 1)[-1]
                with httpx.Client(timeout=10.0) as client:
                    client.delete(
                        f"https://generativelanguage.googleapis.com/v1beta/files/{file_name}",
                        params={"key": self.api_key},
                    )
            except Exception:
                pass

    @staticmethod
    def _normalize_image(data: bytes, mime_type: str) -> tuple[bytes, str]:
        try:
            image = Image.open(io.BytesIO(data))
            if image.mode != "RGB":
                image = image.convert("RGB")
            image.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=93, optimize=True)
            return out.getvalue(), "image/jpeg"
        except Exception:
            return data, mime_type or "image/jpeg"

    def chat(self, message: str, context: dict | None = None, language: str = "en", history: list[dict] | None = None) -> str:
        prompt = (
            f"Preferred language: {language}.\n"
            f"Patient context: {json.dumps(context or {}, ensure_ascii=False)}\n"
            f"Recent conversation: {json.dumps(history or [], ensure_ascii=False)}\n"
            f"User message: {message}\n"
            "Respond briefly, naturally and directly. If enough symptom information is present, give a concise possible-cause assessment and next step rather than asking generic questions."
        )
        return self._request([{"text": prompt}], temperature=0.2, max_output_tokens=650)

    def analyze_image(self, data: bytes, mime_type: str = "image/jpeg") -> dict[str, Any]:
        normalized, normalized_mime = self._normalize_image(data, mime_type)
        if len(normalized) > 5 * 1024 * 1024:
            raw = self._from_file(normalized, normalized_mime, LAB_PROMPT, system=VISION_PROMPT,
                                  json_mode=True, display_name="sanjivini-medical-image")
        else:
            raw = self._request(
                [{"text": LAB_PROMPT}, self._inline(normalized, normalized_mime)],
                system=VISION_PROMPT,
                json_mode=True,
                temperature=0.1,
                max_output_tokens=1800,
            )
        return self._parse_document(raw)

    def analyze_document(self, data: bytes, mime_type: str, filename: str = "document") -> dict[str, Any]:
        prompt = f"Analyze this healthcare document: {filename}.\n{LAB_PROMPT}"
        if mime_type == "application/pdf" or len(data) > 5 * 1024 * 1024:
            raw = self._from_file(data, mime_type, prompt, system=LAB_PROMPT,
                                  json_mode=True, display_name=filename, max_output_tokens=2200)
        else:
            raw = self._request(
                [{"text": prompt}, self._inline(data, mime_type)],
                system=LAB_PROMPT,
                json_mode=True,
                temperature=0.1,
                max_output_tokens=2200,
            )
        return self._parse_document(raw)

    def transcribe_audio(self, data: bytes, mime_type: str = "audio/ogg") -> str:
        prompt = "Transcribe this audio accurately. Preserve the speaker's original language. Return only the transcript."
        if len(data) > 2 * 1024 * 1024:
            return self._from_file(data, mime_type, prompt,
                                   system="You are a multilingual speech transcription service. Do not summarize or translate unless asked.",
                                   json_mode=False, display_name="telegram-voice", max_output_tokens=1800).strip()
        return self._request(
            [{"text": prompt}, self._inline(data, mime_type)],
            system="You are a multilingual speech transcription service. Do not summarize or translate unless asked.",
            temperature=0.0,
            max_output_tokens=1800,
        ).strip()

    @staticmethod
    def _parse_document(raw: str) -> dict[str, Any]:
        text = raw.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
        try:
            value = json.loads(text)
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, flags=re.S)
            if match:
                try:
                    value = json.loads(match.group(0))
                    if isinstance(value, dict):
                        return value
                except json.JSONDecodeError:
                    pass
        return {
            "document_type": "MEDICAL_DOCUMENT",
            "patient_name": "",
            "report_date": "",
            "tests": [],
            "medications": [],
            "important_observations": [text],
            "uncertainty_notes": ["The multimodal response could not be parsed as structured JSON."],
        }


gemini_service = GeminiService()
