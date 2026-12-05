import os
from pathlib import Path

from dotenv import load_dotenv
from langfuse import Langfuse
from mistralai.client import Mistral
from mistralai.client.models import TextChunk

MODEL = "mistral-large-4"
MAX_TOKENS = 500

SYSTEM_PROMPT = """Tu es un assistant d'analyse des risques lors d'une canicule.
Les données fournies sont fictives, pas des observations ni des prévisions réelles.
Compare les scénarios q50 et q90 de demande et de température de rivière.
Signale les incertitudes et les informations manquantes, notamment les limites
thermiques et les avis EDF applicables. Ne suppose pas qu'un seuil réglementaire
est franchi sans preuve. Propose une mesure à étudier, sans ordre opérationnel :
une validation humaine est obligatoire avant toute action."""

SCENARIO = """Exemple fictif, horizon de 24 heures :
- Demande au pic : q10 55 000 MW, q50 59 000 MW, q90 63 000 MW.
- Température de rivière : q10 24 °C, q50 26 °C, q90 28 °C.
- Aucun avis EDF ni limite thermique propre au site n'est fourni.
Rédige une courte note pour l'opérateur : risque, incertitudes, données à vérifier
et proposition à soumettre à validation humaine."""


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    required = (
        "MISTRAL_API_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_BASE_URL",
    )
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise SystemExit(f"Variables manquantes dans l'environnement ou .env : {', '.join(missing)}")

    langfuse = Langfuse()
    if not langfuse.auth_check():
        raise SystemExit("Connexion à Langfuse impossible : vérifiez les clés et l'URL.")

    try:
        with langfuse.start_as_current_observation(
            name="heatwave-agent", as_type="agent", input=SCENARIO
        ) as agent:
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": SCENARIO},
            ]
            with langfuse.start_as_current_observation(
                name="mistral-analysis",
                as_type="generation",
                model=MODEL,
                model_parameters={"max_tokens": MAX_TOKENS, "reasoning_effort": "low"},
                input=messages,
            ) as generation:
                response = Mistral(api_key=os.environ["MISTRAL_API_KEY"]).chat.complete(
                    model=MODEL,
                    messages=messages,
                    max_tokens=MAX_TOKENS,
                    reasoning_effort="low",
                )
                usage = {
                    "input": response.usage.prompt_tokens,
                    "output": response.usage.completion_tokens,
                }
                generation.update(
                    usage_details={key: value for key, value in usage.items() if value is not None}
                )
                if not response.choices:
                    raise ValueError("Mistral n'a renvoyé aucune réponse.")
                choice = response.choices[0]
                content = choice.message.content
                if isinstance(content, str):
                    answer = content
                elif isinstance(content, list):
                    answer = "".join(chunk.text for chunk in content if isinstance(chunk, TextChunk))
                else:
                    answer = ""
                generation.update(output=answer, metadata={"finish_reason": choice.finish_reason})
                if choice.finish_reason in ("length", "model_length"):
                    raise ValueError(
                        f"Réponse Mistral tronquée (finish_reason={choice.finish_reason}). "
                        "Augmentez MAX_TOKENS pour réessayer ; cela peut augmenter le coût."
                    )
                if choice.finish_reason != "stop":
                    raise ValueError(f"Réponse Mistral incomplète (finish_reason={choice.finish_reason}).")
                if not answer.strip():
                    raise ValueError("Mistral n'a pas renvoyé de réponse finale textuelle.")
            agent.update(output=answer)
            print(answer)
    finally:
        langfuse.flush()


if __name__ == "__main__":
    main()
