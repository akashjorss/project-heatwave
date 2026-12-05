import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mistralai.client.models import TextChunk, ThinkChunk

import heatwave_agent


class HeatwaveAgentTests(unittest.TestCase):
    @patch("heatwave_agent.load_dotenv")
    def test_missing_configuration_stops_before_api_call(self, _load_dotenv):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(SystemExit, "MISTRAL_API_KEY"):
                heatwave_agent.main()

    @patch("heatwave_agent.load_dotenv")
    @patch("heatwave_agent.Mistral")
    @patch("heatwave_agent.Langfuse")
    def test_records_response_and_usage(self, langfuse_class, mistral_class, _load_dotenv):
        langfuse = langfuse_class.return_value
        langfuse.auth_check.return_value = True
        agent = MagicMock()
        generation = MagicMock()
        langfuse.start_as_current_observation.side_effect = [
            MagicMock(__enter__=MagicMock(return_value=agent)),
            MagicMock(__enter__=MagicMock(return_value=generation)),
        ]
        mistral_class.return_value.chat.complete.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Note fictive"), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
        )
        env = {
            "MISTRAL_API_KEY": "test",
            "LANGFUSE_PUBLIC_KEY": "test",
            "LANGFUSE_SECRET_KEY": "test",
            "LANGFUSE_BASE_URL": "https://example.invalid",
        }
        with patch.dict(os.environ, env, clear=True), patch("builtins.print"):
            heatwave_agent.main()

        mistral_class.return_value.chat.complete.assert_called_once()
        self.assertEqual(
            mistral_class.return_value.chat.complete.call_args.kwargs["max_tokens"], 500
        )
        self.assertEqual(mistral_class.return_value.chat.complete.call_args.kwargs["reasoning_effort"], "low")
        generation.update.assert_any_call(usage_details={"input": 20, "output": 10})
        generation.update.assert_any_call(output="Note fictive", metadata={"finish_reason": "stop"})
        agent.update.assert_called_once_with(output="Note fictive")
        langfuse.flush.assert_called_once()

    @patch("heatwave_agent.load_dotenv")
    @patch("heatwave_agent.Mistral")
    @patch("heatwave_agent.Langfuse")
    def test_extracts_final_text_from_reasoning_response(self, langfuse_class, mistral_class, _load_dotenv):
        langfuse = langfuse_class.return_value
        langfuse.auth_check.return_value = True
        mistral_class.return_value.chat.complete.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=[
                    ThinkChunk(thinking=[TextChunk(text="Raisonnement")]),
                    TextChunk(text="Note "),
                    TextChunk(text="fictive"),
                ]),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
        )
        env = {
            "MISTRAL_API_KEY": "test",
            "LANGFUSE_PUBLIC_KEY": "test",
            "LANGFUSE_SECRET_KEY": "test",
            "LANGFUSE_BASE_URL": "https://example.invalid",
        }
        with patch.dict(os.environ, env, clear=True), patch("builtins.print") as output:
            heatwave_agent.main()
        output.assert_called_once_with("Note fictive")

    @patch("heatwave_agent.load_dotenv")
    @patch("heatwave_agent.Mistral")
    @patch("heatwave_agent.Langfuse")
    def test_truncated_response_reports_error_and_flushes(self, langfuse_class, mistral_class, _load_dotenv):
        langfuse = langfuse_class.return_value
        langfuse.auth_check.return_value = True
        mistral_class.return_value.chat.complete.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=[ThinkChunk(thinking=[TextChunk(text="Raisonnement")])]),
                finish_reason="length",
            )],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=500),
        )
        env = {
            "MISTRAL_API_KEY": "test",
            "LANGFUSE_PUBLIC_KEY": "test",
            "LANGFUSE_SECRET_KEY": "test",
            "LANGFUSE_BASE_URL": "https://example.invalid",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "tronquée"):
                heatwave_agent.main()
        langfuse.flush.assert_called_once()

    @patch("heatwave_agent.load_dotenv")
    @patch("heatwave_agent.Mistral")
    @patch("heatwave_agent.Langfuse")
    def test_model_error_still_flushes_trace(self, langfuse_class, mistral_class, _load_dotenv):
        langfuse = langfuse_class.return_value
        langfuse.auth_check.return_value = True
        mistral_class.return_value.chat.complete.side_effect = RuntimeError("model error")
        env = {
            "MISTRAL_API_KEY": "test",
            "LANGFUSE_PUBLIC_KEY": "test",
            "LANGFUSE_SECRET_KEY": "test",
            "LANGFUSE_BASE_URL": "https://example.invalid",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "model error"):
                heatwave_agent.main()
        langfuse.flush.assert_called_once()


if __name__ == "__main__":
    unittest.main()
