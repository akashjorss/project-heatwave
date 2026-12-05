"""Connections to the model, tracing, and ClickHouse services."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

import clickhouse_connect
from dotenv import load_dotenv
from langfuse import Langfuse
from mistralai.client import Mistral
from mistralai.client.models import TextChunk

ROOT = Path(__file__).resolve().parents[1]
MODEL = "mistral-large-4"
MAX_TOKENS = 1000


def load_environment() -> None:
    load_dotenv(ROOT / ".env")


def _require_environment(names: tuple[str, ...]) -> dict[str, str]:
    missing = [name for name in names if not os.getenv(name, "").strip()]
    if missing:
        raise RuntimeError(f"Variables manquantes dans l'environnement ou .env : {', '.join(missing)}")
    return {name: os.environ[name].strip() for name in names}


@dataclass
class AgentConnections:
    """Shared Mistral and Langfuse clients for one agent run."""

    mistral: Mistral
    langfuse: Langfuse
    model: str = MODEL
    max_tokens: int = MAX_TOKENS

    @classmethod
    def connect(cls) -> AgentConnections:
        load_environment()
        config = _require_environment((
            "MISTRAL_API_KEY",
            "LANGFUSE_PUBLIC_KEY",
            "LANGFUSE_SECRET_KEY",
            "LANGFUSE_BASE_URL",
        ))
        langfuse = Langfuse()
        if not langfuse.auth_check():
            langfuse.flush()
            raise RuntimeError("Connexion à Langfuse impossible : vérifiez les clés et l'URL.")
        return cls(
            mistral=Mistral(api_key=config["MISTRAL_API_KEY"]),
            langfuse=langfuse,
        )

    def complete(self, name: str, system_prompt: str, user_input: str) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_input},
        ]
        with self.langfuse.start_as_current_observation(
            name=name,
            as_type="generation",
            model=self.model,
            model_parameters={"max_tokens": self.max_tokens, "reasoning_effort": "low"},
            input=messages,
        ) as generation:
            response = self.mistral.chat.complete(
                model=self.model,
                messages=messages,
                max_tokens=self.max_tokens,
                reasoning_effort="low",
            )
            if not response.choices:
                raise ValueError("Mistral n'a renvoyé aucune réponse.")

            choice = response.choices[0]
            content = choice.message.content
            if isinstance(content, str):
                answer = content
            elif isinstance(content, list):
                answer = "".join(
                    chunk.text for chunk in content if isinstance(chunk, TextChunk)
                )
            else:
                answer = ""

            usage = getattr(response, "usage", None)
            if usage is not None:
                usage_details = {
                    key: value
                    for key, value in {
                        "input": getattr(usage, "prompt_tokens", None),
                        "output": getattr(usage, "completion_tokens", None),
                    }.items()
                    if value is not None
                }
                generation.update(usage_details=usage_details)
            generation.update(
                output=answer,
                metadata={"finish_reason": choice.finish_reason},
            )

            if choice.finish_reason in ("length", "model_length"):
                raise ValueError(
                    f"Réponse Mistral tronquée (finish_reason={choice.finish_reason}). "
                    "Augmentez MAX_TOKENS pour réessayer ; cela peut augmenter le coût."
                )
            if choice.finish_reason != "stop":
                raise ValueError(
                    f"Réponse Mistral incomplète (finish_reason={choice.finish_reason})."
                )
            if not answer.strip():
                raise ValueError("Mistral n'a pas renvoyé de réponse finale textuelle.")
            return answer

    def close(self) -> None:
        self.langfuse.flush()


def connect_clickhouse() -> Any:
    """Create a ClickHouse client when an agent needs to load its own context."""
    load_environment()
    config = _require_environment((
        "CLICKHOUSE_HOST",
        "CLICKHOUSE_DATABASE",
        "CLICKHOUSE_USER",
        "CLICKHOUSE_PASSWORD",
    ))
    return clickhouse_connect.get_client(
        host=config["CLICKHOUSE_HOST"],
        port=int(os.getenv("CLICKHOUSE_PORT", "8443")),
        database=config["CLICKHOUSE_DATABASE"],
        username=config["CLICKHOUSE_USER"],
        password=config["CLICKHOUSE_PASSWORD"],
        secure=os.getenv("CLICKHOUSE_SECURE", "true").lower() == "true",
        connect_timeout=15,
        send_receive_timeout=160,
    )
