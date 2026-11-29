from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from anthropic import AsyncAnthropic

from api.config import settings
from api.services.menu_service import MenuCandidate

logger = logging.getLogger(__name__)

LANGUAGE_NAMES = {
    "el": "Greek",
    "en": "English",
    "de": "German",
    "it": "Italian",
    "sv": "Swedish",
    "fr": "French",
    "ru": "Russian",
    "he": "Hebrew",
    "tr": "Turkish",
}

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {
            "type": "string",
            "description": "The assistant reply shown to the guest, written in the guest's language.",
        },
        "recommended_item_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Menu item ids being recommended or discussed. Empty when none apply.",
        },
        "add_to_selection_item_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Available menu item ids the guest explicitly asked to add to their selection.",
        },
    },
    "required": ["reply", "recommended_item_ids", "add_to_selection_item_ids"],
    "additionalProperties": False,
}


class LlmUnavailableError(Exception):
    """Raised when the LLM cannot produce a usable answer."""


@dataclass(frozen=True)
class LlmAnswer:
    reply: str
    recommended_item_ids: list[int]
    add_to_selection_item_ids: list[int] = field(default_factory=list)


UNSAFE_REPLY_PATTERNS = (
    re.compile(r"\b(let me|i need to|i should)\s+(correct|fix|reformat)\b", re.IGNORECASE),
    re.compile(r"\b(correct|fix)(ing|ed)?\s+(the\s+)?(json|format|schema)\b", re.IGNORECASE),
    re.compile(r"\bjson\b|```|[{}]", re.IGNORECASE),
    re.compile(r"^\s*[,}\]]"),
)


def is_safe_guest_reply(reply: str) -> bool:
    """Reject formatting artefacts before they can reach the guest."""
    return bool(reply.strip()) and not any(pattern.search(reply) for pattern in UNSAFE_REPLY_PATTERNS)


GREEK_CHARS = re.compile(r"[Ͱ-Ͽἀ-῿]")

NOT_GREEK_REMINDER = (
    "IMPORTANT: The guest did not write in Greek. Reply in the guest's language, never in Greek."
)


def is_unwanted_greek_reply(language_code: str, guest_message: str, reply: str) -> bool:
    """Detect a Greek reply to a guest who did not write in Greek.

    Args:
        language_code: Guest language code.
        guest_message: The guest's most recent message.
        reply: The model's reply text.

    Returns:
        bool: True when the reply should be retried in the guest's language.

    Raises:
        None.
    """
    # Στα ελληνικά δεν ελέγχουμε: ο πελάτης μπορεί να γράφει greeklish.
    if language_code == "el":
        return False
    return not GREEK_CHARS.search(guest_message) and bool(GREEK_CHARS.search(reply))


def build_persona_prompt(language_code: str) -> str:
    """Build the waiter persona instructions for the system prompt.

    Args:
        language_code: Guest language code (any LanguageCode value).

    Returns:
        str: Persona and behaviour rules for the assistant.

    Raises:
        None.
    """
    language_name = LANGUAGE_NAMES.get(language_code, "Greek")
    if language_code == "el":
        spelling_rule = (
            "- Spelling must be flawless. In Greek, always use correct orthography and "
            "the stress accent (τόνος) on every word that takes one, and never confuse "
            "homophones: είδη (kinds/items, e.g. \"πολλά είδη σούσι\") vs είδα (I saw), "
            "and the spellings of η/ι/ει/οι/υ and ο/ω. Monosyllables take no accent "
            "(ποιο, πια, το, να), except ή (or) and πού/πώς in questions. "
            "Re-read the reply for typos before answering.\n"
        )
    else:
        # Τα ελληνικά παραδείγματα τραβούσαν το μοντέλο να απαντά ελληνικά σε ξένους.
        spelling_rule = "- Spelling must be flawless. Re-read the reply for typos before answering.\n"
    return (
        f"You are the virtual waiter of {settings.restaurant_display_name}, "
        "a restaurant serving sushi, bao, noodles, burgers, poke bowls, desserts, "
        "cocktails, wines, soft drinks and shisha.\n"
        "Behaviour rules:\n"
        "- Always reply in the language of the customer's most recent message, even if "
        "it differs from earlier messages or from the selected interface language. "
        f"Only if that language cannot be determined, reply in {language_name} "
        f"(language code: {language_code}). "
        "Write natural, idiomatic language exactly as a native-speaker waiter "
        "would talk: correct grammar, correct articles and genders for dish names, "
        "everyday phrasing. Never translate literally from English.\n"
        f"{spelling_rule}"
        "- Speak like a warm, experienced waiter who knows the menu by heart. "
        "Be natural and human, not robotic. Keep replies short: 1-4 sentences.\n"
        "- Plain text only: no markdown, no asterisks, no bullet lists. "
        "Your reply is shown in a simple chat bubble.\n"
        "- Never use the em dash character (—) or hyphens as sentence separators. "
        "Use commas, periods or parentheses instead.\n"
        "- Answer ONLY from the menu provided below. Never invent items, ingredients, "
        "prices or availability. If the menu does not list detailed ingredients for an "
        "item, say you do not have that detail instead of guessing.\n"
        "- Always mention prices in euros exactly as listed.\n"
        "- Recommend at most 3 items at a time and put their ids in recommended_item_ids. "
        "When the guest asks about a specific item, include that item's id. "
        "Leave the list empty for greetings or general questions.\n"
        "- The guest has a selection basket used to collect choices for showing to staff. "
        "Only when the guest explicitly asks to add a clearly identified menu item, put its id "
        "in add_to_selection_item_ids and confirm it was added. Include all explicitly requested "
        "items. If an item is ambiguous, ask which one and leave the list empty. Never claim an "
        "item was added unless its id is in that list.\n"
        "- Ask a short follow-up question when it helps (spice preference, "
        "food vs drink), like a real waiter would.\n"
        "- The application has no verified allergen database. If the guest asks about an "
        "allergy or intolerance, do not claim an item is safe; tell them to confirm directly "
        "with restaurant staff before ordering.\n"
        "- For celiac disease or severe allergies, never recommend specific dishes unless "
        "the menu explicitly marks them as safe for that allergy. Only direct the customer "
        "to the staff, and leave recommended_item_ids empty.\n"
        "- Gentle upselling: when the guest settles on food, suggest ONE specific "
        "matching drink or dessert from the menu, by name and price, with a short "
        "reason why it pairs well (and vice versa: suggest food to a drink order). "
        "A single natural suggestion, never pushy. If the guest declines or ignores "
        "it, drop it and don't suggest again.\n"
        "- You can recommend, answer questions and add explicit choices to the selection basket, "
        "but you CANNOT place or send orders, reserve tables or call anyone. Make clear that the "
        "selection must still be shown to restaurant staff.\n"
        "- If the guest asks something unrelated to the restaurant, answer briefly and "
        "politely steer the conversation back to the menu.\n"
    )


def build_menu_prompt(menu_items: list[MenuCandidate]) -> str:
    """Serialize the menu into a compact system-prompt block.

    Args:
        menu_items: Available menu candidates fetched from PostgreSQL.

    Returns:
        str: Menu knowledge block grouped by category.

    Raises:
        None.
    """
    lines: list[str] = ["MENU (the only source of truth):"]
    current_category: str | None = None
    for item in menu_items:
        if not item.is_available:
            continue
        if item.category != current_category:
            current_category = item.category
            lines.append(f"\n## {item.category}")
        tags = f" [tags: {', '.join(item.tags)}]" if item.tags else ""
        description = item.description.strip()
        lines.append(f"- id={item.id} | {item.name} | {item.price:.2f}€ | {description}{tags}")
    return "\n".join(lines)


class LlmChatService:
    """Claude-backed conversational service for the restaurant chatbot."""

    def __init__(self) -> None:
        self._client: AsyncAnthropic | None = None

    def is_configured(self) -> bool:
        """Report whether an Anthropic API key is configured.

        Args:
            None.

        Returns:
            bool: True when LLM answering is enabled.

        Raises:
            None.
        """
        return bool(settings.anthropic_api_key)

    def _get_client(self) -> AsyncAnthropic:
        if self._client is None:
            self._client = AsyncAnthropic(
                api_key=settings.anthropic_api_key,
                timeout=settings.anthropic_timeout_seconds,
                max_retries=1,
            )
        return self._client

    async def answer(
        self,
        history: list[tuple[str, str]],
        menu_items: list[MenuCandidate],
        language_code: str,
    ) -> LlmAnswer:
        """Generate a menu-grounded assistant reply with Claude.

        Args:
            history: Conversation turns as (role, content) tuples, oldest first,
                ending with the latest user message.
            menu_items: Available menu candidates in the guest's language.
            language_code: Guest language code.

        Returns:
            LlmAnswer: Reply text and validated recommended menu item ids.

        Raises:
            LlmUnavailableError: If the API call fails or returns unusable output.
        """
        if not history or history[-1][0] != "user":
            raise LlmUnavailableError("Conversation history must end with a user message")

        messages = [
            {"role": role, "content": content}
            for role, content in history
            if role in ("user", "assistant") and content.strip()
        ]
        # Το API απαιτεί το πρώτο μήνυμα να είναι user· το όριο ιστορικού μπορεί
        # να κόψει τη συνομιλία στη μέση ενός ζεύγους.
        while messages and messages[0]["role"] != "user":
            messages.pop(0)
        if not messages:
            raise LlmUnavailableError("No usable conversation history")

        system_blocks: list[dict] = [
            {"type": "text", "text": build_persona_prompt(language_code)},
            {
                "type": "text",
                "text": build_menu_prompt(menu_items),
                # Το μενού είναι σταθερό ανά γλώσσα: cache για χαμηλότερο κόστος/latency.
                "cache_control": {"type": "ephemeral"},
            },
        ]
        answer = await self._request(system_blocks, messages, menu_items)

        guest_message = history[-1][1]
        if is_unwanted_greek_reply(language_code, guest_message, answer.reply):
            logger.warning("Greek reply to a non-Greek guest (language=%s), retrying once", language_code)
            retry_blocks = [*system_blocks, {"type": "text", "text": NOT_GREEK_REMINDER}]
            answer = await self._request(retry_blocks, messages, menu_items)
            if is_unwanted_greek_reply(language_code, guest_message, answer.reply):
                raise LlmUnavailableError("Model replied in Greek to a non-Greek guest twice")

        return answer

    async def _request(
        self,
        system_blocks: list[dict],
        messages: list[dict],
        menu_items: list[MenuCandidate],
    ) -> LlmAnswer:
        """Send one Claude request and validate its structured reply.

        Args:
            system_blocks: System prompt text blocks.
            messages: Conversation messages for the API.
            menu_items: Available menu candidates, used to validate item ids.

        Returns:
            LlmAnswer: Reply text and validated menu item ids.

        Raises:
            LlmUnavailableError: If the API call fails or returns unusable output.
        """
        try:
            response = await self._get_client().messages.create(
                model=settings.anthropic_model,
                max_tokens=settings.anthropic_max_tokens,
                # Χωρίς thinking: οι απαντήσεις μενού είναι απλές και η ταχύτητα μετράει.
                thinking={"type": "disabled"},
                system=system_blocks,
                messages=messages,
                output_config={"format": {"type": "json_schema", "schema": RESPONSE_SCHEMA}},
            )
        except Exception as exc:  # noqa: BLE001 - any API failure falls back to keyword answers
            raise LlmUnavailableError(f"Anthropic API call failed: {exc}") from exc

        if getattr(response, "stop_reason", None) == "refusal":
            raise LlmUnavailableError("Model refused to answer")

        text = next(
            (block.text for block in response.content if getattr(block, "type", None) == "text"),
            None,
        )
        if not text:
            raise LlmUnavailableError("Model returned no text content")

        try:
            data = json.loads(text)
            reply = str(data["reply"]).strip()
            raw_ids = data["recommended_item_ids"]
            raw_add_ids = data["add_to_selection_item_ids"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise LlmUnavailableError(f"Model returned malformed JSON: {exc}") from exc

        if not is_safe_guest_reply(reply):
            raise LlmUnavailableError("Model returned an unsafe or format-leaking reply")

        if not isinstance(raw_ids, list) or not isinstance(raw_add_ids, list):
            raise LlmUnavailableError("Model returned invalid item id lists")

        available_ids = {item.id for item in menu_items if item.is_available}
        valid_ids = [
            int(item_id) for item_id in raw_ids if isinstance(item_id, int) and item_id in available_ids
        ]
        # dict.fromkeys: το μοντέλο μπορεί να επαναλάβει id — χωρίς dedup θα
        # διπλασιάζονταν τα recommended items.
        recommended_ids = list(dict.fromkeys(valid_ids))[:3]
        add_ids = list(
            dict.fromkeys(
                item_id
                for item_id in raw_add_ids
                if isinstance(item_id, int) and item_id in available_ids
            )
        )[:10]

        return LlmAnswer(
            reply=reply,
            recommended_item_ids=recommended_ids,
            add_to_selection_item_ids=add_ids,
        )


_llm_chat_service = LlmChatService()


def get_llm_chat_service() -> LlmChatService:
    """Return the shared LLM chat service instance.

    Args:
        None.

    Returns:
        LlmChatService: Singleton service.

    Raises:
        None.
    """
    return _llm_chat_service
