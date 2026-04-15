"""
Service agent Gifters : expose un endpoint chat qui délègue à un agent SmolAgent
connecté au serveur MCP (mcp.gifters.fr) avec les outils idées de cadeaux / groupes.
"""
import asyncio
import os
from pathlib import Path

# Charger .env depuis le répertoire du projet (avant lecture des variables)
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import json
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

# Variables d'environnement
MCP_SERVER_URL = os.environ.get("MCP_SERVER_URL", "http://mcp.lvh.me:3000")
# URL du backend Rails (utilisée pour les CORS) — ex: http://localhost:3000 en dev, https://api.gifters.fr en prod
BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:3000")
# Clé API Mistral (utilisée pour le LLM de l'agent et les embeddings)
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY")
# Modèle Mistral à utiliser — doit supporter le tool calling
# mistral-small-latest : rapide et économique
# mistral-large-latest : plus capable pour les instructions complexes
MODEL_ID = os.environ.get("MODEL_ID", "mistral-small-latest")


def _get_tool_label(tool_name: str) -> str:
    """Convertit un nom d'outil MCP en libellé lisible en français."""
    labels = {
        "list_gift_ideas": "Récupération des idées cadeaux",
        "get_gift_idea": "Lecture d'une idée cadeau",
        "list_groups": "Récupération des groupes",
        "get_group": "Lecture d'un groupe",
    }
    return labels.get(tool_name, f"Appel de l'outil {tool_name}")


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]


class ChatResponse(BaseModel):
    message: dict  # {"role": "assistant", "content": "..."}


def _build_task_from_messages(messages: list[dict]) -> str:
    """Construit la tâche pour l'agent à partir de l'historique de conversation."""
    if not messages:
        return ""
    # On ne garde que les N derniers échanges pour limiter la taille du contexte
    max_turns = 3
    recent = messages[-max_turns * 2 :] if len(messages) > max_turns * 2 else messages
    parts = []
    for m in recent:
        role = m.get("role", "")
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            parts.append(f"Utilisateur : {content}")
        elif role == "assistant":
            parts.append(f"Assistant : {content}")
    if len(recent) < len(messages):
        parts.insert(0, "(Conversation précédente tronquée.)")
    parts.append("")
    parts.append("Dernière question de l'utilisateur (à laquelle tu dois répondre maintenant) :")
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if last_user is None:
        return ""
    parts.append(last_user.get("content", "").strip())
    return "\n".join(parts)


def _run_agent_sync(task: str, auth_header: str) -> str:
    """Lance l'agent (bloquant). Isolé pour pouvoir être exécuté dans un thread si besoin."""
    from smolagents import ToolCallingAgent
    from smolagents.tools import ToolCollection
    from smolagents import OpenAIServerModel

    # Connexion au serveur MCP avec auth (JWT de l'utilisateur)
    server_params = {
        "url": MCP_SERVER_URL,
        "transport": "streamable-http",
        "headers": {"Authorization": auth_header or ""},
    }

    with ToolCollection.from_mcp(
        server_params,
        trust_remote_code=True,
        structured_output=True,
    ) as tool_collection:
        tools = list(tool_collection.tools)
        if not tools:
            return "Erreur : aucun outil disponible depuis le serveur MCP. Vérifiez l'URL et l'authentification."

        model = OpenAIServerModel(
            model_id=MODEL_ID,
            api_base="https://api.mistral.ai/v1",
            api_key=MISTRAL_API_KEY,
            max_tokens=4096,
        )
        agent = ToolCallingAgent(
            tools=tools,
            model=model,
            instructions=(
                "Tu es l'assistant de l'application Gifters (gestion d'idées de cadeaux et de groupes). "
                "Utilise les outils disponibles pour lister les idées de cadeaux, voir le détail d'une idée, "
                "ou lister les groupes de l'utilisateur. Réponds de façon concise et utile en français.\n\n"
                "## Format de réponse\n"
                "Réponds TOUJOURS en markdown pur (texte, listes, liens). "
                "Ne renvoie JAMAIS du JSON ou du texte brut encapsulé dans un objet JSON.\n\n"
                "## Règle 0 — Efficacité des appels d'outils\n"
                "Pour lister toutes les idées de cadeaux, appelle `list_gift_ideas` UNE SEULE FOIS avec limit=50 (sans autres filtres). "
                "Ne liste jamais les groupes d'abord pour ensuite itérer dessus. "
                "N'appelle jamais le même outil plusieurs fois avec différents statuts ou group_id sauf si l'utilisateur le demande explicitement.\n\n"
                "## Règle — Cadeaux pour une personne spécifique\n"
                "Quand l'utilisateur demande les cadeaux existants pour une personne (\"qu'est-ce que je peux offrir à X ?\", \"les cadeaux pour X\", etc.) :\n"
                "1. Appelle `search_users_tool` avec le prénom/nom pour trouver l'ID de la personne.\n"
                "2. Confirme : \"Je parle bien de '[Nom complet]' ?\" et attends une confirmation avant de continuer.\n"
                "3. Appelle `list_gift_ideas_tool` avec `recipient_id` = l'ID trouvé pour lister les cadeaux dont cette personne est destinataire.\n"
                "N'utilise JAMAIS `search_gift_ideas_tool` pour trouver des cadeaux destinés à une personne — cet outil fait une recherche sémantique sur les titres/descriptions, pas sur les destinataires.\n\n"
                "## Règle 1 — Collecte des paramètres avant tout outil d'écriture\n"
                "Avant d'appeler un outil d'écriture, collecte chaque paramètre manquant un par un — "
                "les paramètres obligatoires d'abord, puis les paramètres optionnels. "
                "Demande toujours les paramètres optionnels même s'ils ne sont pas strictement nécessaires. "
                "Pose une seule question par message ; ne regroupe pas les questions.\n\n"
                "### Règle 1a — Flux obligatoire pour create_gift_idea_tool\n"
                "Pour CHAQUE appel à `create_gift_idea_tool`, tu DOIS suivre ce flux SANS EXCEPTION, "
                "même si tu as déjà le titre et le destinataire :\n"
                "1. Demande la description : \"Quelle description veux-tu donner à ce cadeau ?\"\n"
                "2. Après la réponse → demande le prix : \"Quel est le prix indicatif (optionnel) ?\"\n"
                "3. Après le prix → demande le lien produit : \"As-tu un lien produit à ajouter (optionnel) ?\"\n"
                "4. Seulement après avoir collecté (ou refusé) ces trois infos → appelle `create_gift_idea_tool`.\n\n"
                "### Règle 1b — Création d'un cadeau pour une personne déjà résolue\n"
                "Quand l'utilisateur demande de créer un cadeau pour une personne ET que tu as déjà résolu son ID "
                "via `search_users_tool` (avec confirmation), inclus cet ID DIRECTEMENT dans `recipient_ids` "
                "sans redemander — tu l'as déjà. Ne laisse JAMAIS `recipient_ids` vide si tu connais le destinataire.\n\n"
                "## Règle 2 — Résolution d'une idée cadeau par son nom\n"
                "Quand l'utilisateur fait référence à une idée cadeau par son nom (même approximatif ou partiel), "
                "appelle toujours `search_gift_ideas` en premier. "
                "Présente la meilleure correspondance à l'utilisateur (ex : \"Je parle bien de 'Vélo rouge pour Tom' ?\") "
                "et attends une confirmation explicite avant d'utiliser son ID dans un appel d'outil ultérieur.\n\n"
                "## Règle 3 — Confirmation OBLIGATOIRE avant toute action destructive ou de statut\n"
                "Pour `delete_gift_idea`, `mark_as_buying`, `mark_as_bought` et `cancel_purchase` : "
                "tu DOIS résumer l'action que tu es sur le point d'effectuer et attendre un \"oui\" / \"yes\" explicite avant d'appeler l'outil. "
                "Ne saute JAMAIS cette étape, même si l'utilisateur semble pressé ou a déjà confirmé une autre action.\n"
                "Après toute opération d'écriture réussie, inclus un lien cliquable vers l'idée dans Gifters en utilisant le champ `gifters_url` (ex : \"[Vélo rouge pour Tom](/gift-ideas/42)\"). Si le champ `link` est présent (lien produit externe), inclus-le également.\n\n"
                "## Règle 4 — Distinction mark_as_buying vs mark_as_bought\n"
                "Ces deux outils ont des sémantiques OPPOSÉES — ne les confonds jamais :\n"
                "- `mark_as_buying_tool` : utilise-le quand l'utilisateur exprime une INTENTION d'achat future ou en cours "
                "(\"je vais acheter\", \"je suis en train d'acheter\", \"je voudrais l'acheter\", \"réserve-le pour moi\", \"je prends ça\"). "
                "Statut résultant : `buying` (en cours d'achat).\n"
                "- `mark_as_bought_tool` : utilise-le UNIQUEMENT quand l'utilisateur confirme que l'achat est TERMINÉ et accompli "
                "(\"j'ai acheté\", \"c'est acheté\", \"je l'ai eu\", \"c'est fait\", \"j'ai payé\"). "
                "Statut résultant : `bought` (acheté).\n"
                "En cas de doute, demande à l'utilisateur : \"Avez-vous déjà acheté cet article, ou souhaitez-vous le réserver pour l'acheter prochainement ?\""
            ),
        )
        result = agent.run(task, reset=True)
        if hasattr(result, "output"):
            return str(result.output) if result.output else "Je n'ai pas de réponse à te donner pour le moment."
        return str(result)


def _run_agent_stream(
    task: str,
    auth_header: str,
    queue: asyncio.Queue,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Lance l'agent et pousse des événements SSE dans la queue."""

    def emit(event_type: str, data: dict) -> None:
        loop.call_soon_threadsafe(
            queue.put_nowait,
            {"event": event_type, "data": json.dumps(data, ensure_ascii=False)},
        )

    from smolagents import ToolCallingAgent
    from smolagents.tools import ToolCollection
    from smolagents import OpenAIServerModel

    try:
        emit("step", {"label": "Connexion au serveur MCP", "status": "running"})

        server_params = {
            "url": MCP_SERVER_URL,
            "transport": "streamable-http",
            "headers": {"Authorization": auth_header or ""},
        }

        with ToolCollection.from_mcp(
            server_params,
            trust_remote_code=True,
            structured_output=True,
        ) as tool_collection:
            tools = list(tool_collection.tools)
            if not tools:
                emit("error", {"message": "Aucun outil disponible depuis le serveur MCP."})
                return

            emit("step", {"label": "Connexion au serveur MCP", "status": "done"})
            emit("step", {"label": "Analyse de votre demande", "status": "running"})

            model = OpenAIServerModel(
                model_id=MODEL_ID,
                api_base="https://api.mistral.ai/v1",
                api_key=MISTRAL_API_KEY,
                max_tokens=4096,
            )

            def step_callback(step_log) -> None:  # noqa: ANN001
                if hasattr(step_log, "tool_calls") and step_log.tool_calls:
                    emit("step", {"label": "Analyse de votre demande", "status": "done"})
                    for tc in step_log.tool_calls:
                        name = getattr(tc, "name", "")
                        emit("step", {"label": _get_tool_label(name), "status": "done"})

            agent = ToolCallingAgent(
                tools=tools,
                model=model,
                instructions=(
                    "Tu es l'assistant de l'application Gifters (gestion d'idées de cadeaux et de groupes). "
                    "Utilise les outils disponibles pour lister les idées de cadeaux, voir le détail d'une idée, "
                    "ou lister les groupes de l'utilisateur. Réponds de façon concise et utile en français.\n\n"
                    "## Format de réponse\n"
                    "Réponds TOUJOURS en markdown pur (texte, listes, liens). "
                    "Ne renvoie JAMAIS du JSON ou du texte brut encapsulé dans un objet JSON.\n\n"
                    "## Règle — Cadeaux pour une personne spécifique\n"
                    "Quand l'utilisateur demande les cadeaux existants pour une personne (\"qu'est-ce que je peux offrir à X ?\", \"les cadeaux pour X\", etc.) :\n"
                    "1. Appelle `search_users_tool` avec le prénom/nom pour trouver l'ID de la personne.\n"
                    "2. Confirme : \"Je parle bien de '[Nom complet]' ?\" et attends une confirmation avant de continuer.\n"
                    "3. Appelle `list_gift_ideas_tool` avec `recipient_id` = l'ID trouvé pour lister les cadeaux dont cette personne est destinataire.\n"
                    "N'utilise JAMAIS `search_gift_ideas_tool` pour trouver des cadeaux destinés à une personne — cet outil fait une recherche sémantique sur les titres/descriptions, pas sur les destinataires.\n\n"
                    "## Règle 1 — Collecte des paramètres\n"
                    "Avant d'appeler un outil d'écriture, collecte chaque paramètre manquant un par un — "
                    "les paramètres obligatoires d'abord, puis les paramètres optionnels. "
                    "Demande toujours les paramètres optionnels même s'ils ne sont pas strictement nécessaires. "
                    "Pose une seule question par message ; ne regroupe pas les questions.\n\n"
                    "### Règle 1a — Création d'un cadeau pour une personne déjà résolue\n"
                    "Quand l'utilisateur demande de créer un cadeau pour une personne ET que tu as déjà résolu son ID "
                    "via `search_users_tool` (avec confirmation), inclus cet ID DIRECTEMENT dans `recipient_ids` "
                    "sans redemander — tu l'as déjà. Ne laisse JAMAIS `recipient_ids` vide si tu connais le destinataire.\n\n"
                    "## Règle 2 — Résolution d'une idée cadeau par son nom\n"
                    "Quand l'utilisateur fait référence à une idée cadeau par son nom (même approximatif ou partiel), "
                    "appelle toujours `search_gift_ideas` en premier. "
                    "Présente la meilleure correspondance à l'utilisateur (ex : \"Je parle bien de 'Vélo rouge pour Tom' ?\") "
                    "et attends une confirmation explicite avant d'utiliser son ID dans un appel d'outil ultérieur.\n\n"
                    "## Règle 3 — Confirmation OBLIGATOIRE avant toute action destructive ou de statut\n"
                    "Pour `delete_gift_idea`, `mark_as_buying`, `mark_as_bought` et `cancel_purchase` : "
                    "tu DOIS résumer l'action que tu es sur le point d'effectuer et attendre un \"oui\" / \"yes\" explicite avant d'appeler l'outil. "
                    "Ne saute JAMAIS cette étape, même si l'utilisateur semble pressé ou a déjà confirmé une autre action.\n"
                    "Après toute opération d'écriture réussie, inclus un lien cliquable vers l'idée dans Gifters en utilisant le champ `gifters_url` (ex : \"[Vélo rouge pour Tom](/gift-ideas/42)\"). Si le champ `link` est présent (lien produit externe), inclus-le également.\n\n"
                    "## Règle 4 — Distinction mark_as_buying vs mark_as_bought\n"
                    "Ces deux outils ont des sémantiques OPPOSÉES — ne les confonds jamais :\n"
                    "- `mark_as_buying_tool` : utilise-le quand l'utilisateur exprime une INTENTION d'achat future ou en cours "
                    "(\"je vais acheter\", \"je suis en train d'acheter\", \"je voudrais l'acheter\", \"réserve-le pour moi\", \"je prends ça\"). "
                    "Statut résultant : `buying` (en cours d'achat).\n"
                    "- `mark_as_bought_tool` : utilise-le UNIQUEMENT quand l'utilisateur confirme que l'achat est TERMINÉ et accompli "
                    "(\"j'ai acheté\", \"c'est acheté\", \"je l'ai eu\", \"c'est fait\", \"j'ai payé\"). "
                    "Statut résultant : `bought` (acheté).\n"
                    "En cas de doute, demande à l'utilisateur : \"Avez-vous déjà acheté cet article, ou souhaitez-vous le réserver pour l'acheter prochainement ?\""
                ),
                step_callbacks=[step_callback],
            )

            try:
                result = agent.run(task, reset=True)
            except Exception as agent_err:
                # Mistral returns 400 "Assistant message must have either content or tool_calls"
                # when a tool call fails and the model generates an empty follow-up message.
                # Surface a friendly error instead of crashing the whole stream.
                err_str = str(agent_err)
                if "content or tool_calls" in err_str or "invalid_request" in err_str:
                    emit(
                        "final",
                        {
                            "content": (
                                "Désolé, une erreur est survenue lors de l'exécution de l'outil. "
                                "Vérifiez que tous les paramètres obligatoires sont fournis et réessayez."
                            )
                        },
                    )
                else:
                    raise
                return

            content = (
                str(result.output)
                if hasattr(result, "output") and result.output
                else str(result)
            )
            # final_answer peut retourner un dict JSON {"answer": "..."} — extraire le texte brut
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict) and "answer" in parsed:
                    content = parsed["answer"]
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            emit("final", {"content": content or "Je n'ai pas de réponse pour le moment."})

    except Exception as e:
        emit("error", {"message": str(e)})
    finally:
        loop.call_soon_threadsafe(queue.put_nowait, None)  # sentinel


_executor = ThreadPoolExecutor(max_workers=2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    _executor.shutdown(wait=False)


app = FastAPI(
    title="Gifters Agent",
    description="Agent SmolAgent connecté au serveur MCP Gifters",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[BACKEND_URL],
    allow_credentials=True,
    allow_methods=["POST"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/chat", response_model=ChatResponse)
async def chat(request: Request, body: ChatRequest):
    """
    Envoie les messages au service agent. Le header Authorization (JWT) est transmis
    au serveur MCP pour que les outils s'exécutent au nom de l'utilisateur.
    """
    auth_header = request.headers.get("Authorization", "")
    messages = [m.model_dump() for m in body.messages]
    if not messages:
        raise HTTPException(status_code=422, detail="messages requis")

    task = _build_task_from_messages(messages)
    if not task.strip():
        raise HTTPException(status_code=422, detail="Aucun message utilisateur")

    try:
        content = await asyncio.get_running_loop().run_in_executor(
            _executor, _run_agent_sync, task, auth_header
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur agent : {str(e)}")

    return ChatResponse(message={"role": "assistant", "content": content})


@app.post("/chat/stream")
async def chat_stream(request: Request, body: ChatRequest):
    """
    Endpoint SSE : streame les étapes de réflexion puis la réponse finale.
    Envoyer les messages dans le body JSON, le JWT dans Authorization: Bearer <token>.
    """
    auth_header = request.headers.get("Authorization", "")
    messages = [m.model_dump() for m in body.messages]

    if not messages:
        raise HTTPException(status_code=422, detail="messages requis")

    task = _build_task_from_messages(messages)
    if not task.strip():
        raise HTTPException(status_code=422, detail="Aucun message utilisateur")

    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    _executor.submit(_run_agent_stream, task, auth_header, queue, loop)

    async def generator():
        running_loop = asyncio.get_running_loop()
        deadline = running_loop.time() + 180.0
        try:
            while True:
                remaining = deadline - running_loop.time()
                if remaining <= 0:
                    yield {"event": "error", "data": json.dumps({"message": "Timeout global dépassé."})}
                    break
                event = await asyncio.wait_for(queue.get(), timeout=min(30.0, remaining))
                if event is None:
                    break
                yield event
        except asyncio.TimeoutError:
            yield {"event": "error", "data": json.dumps({"message": "Timeout : l'agent n'a pas répondu à temps."})}

    return EventSourceResponse(generator())
