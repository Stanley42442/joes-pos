import json
import logging
import os
import unittest
from unittest.mock import patch

import httpx

from pipeline_architecture import AI_PROVIDERS, extract_pos_data_with_fallback, send_admin_alert


class PipelineRegressionTests(unittest.TestCase):
    def test_groq_uses_a_current_supported_fallback_model(self):
        groq = next(provider for provider in AI_PROVIDERS if provider["env_key"] == "GROQ_API_KEY")
        self.assertEqual(groq["model"], "openai/gpt-oss-120b")

    def test_falls_back_to_groq_after_gemini_unavailable(self):
        email = {"body": "A settlement email", "subject": "Settlement"}
        gemini_error = httpx.HTTPStatusError(
            "unavailable",
            request=httpx.Request("POST", "https://example.test"),
            response=httpx.Response(503, request=httpx.Request("POST", "https://example.test")),
        )
        response = json.dumps({
            "transactions": [{"type": "WITHDRAWAL", "amount": 100, "status": "SUCCESS"}]
        })
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini", "GROQ_API_KEY": "test-groq", "CEREBRAS_API_KEY": ""}):
            with patch("pipeline_architecture.call_gemini", side_effect=gemini_error):
                with patch("pipeline_architecture.call_openai_compat", return_value=response) as groq_call:
                    result = extract_pos_data_with_fallback(email, "extract")
        self.assertEqual(len(result["transactions"]), 1)
        self.assertEqual(result["_meta"]["extracted_by"], "Groq (GPT OSS 120B)")
        groq_call.assert_called_once()

    def test_telegram_delivery_failure_never_logs_bot_token(self):
        token = "test-secret-token"
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": "123"}):
            with self.assertLogs("pipeline_architecture", level=logging.ERROR) as captured:
                with patch(
                    "pipeline_architecture.httpx.post",
                    side_effect=RuntimeError(f"https://api.telegram.org/bot{token}/sendMessage"),
                ):
                    send_admin_alert("test alert")
        self.assertNotIn(token, "\n".join(captured.output))
        self.assertIn("request details redacted", "\n".join(captured.output))

    def test_multipart_dependency_is_available(self):
        import python_multipart  # noqa: F401


if __name__ == "__main__":
    unittest.main()
