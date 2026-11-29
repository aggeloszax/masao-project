import json
from types import SimpleNamespace

import pytest

from api.services.llm_service import (
    LlmChatService,
    LlmUnavailableError,
    build_menu_prompt,
    build_persona_prompt,
)
from api.services.menu_service import MenuCandidate


def make_item(item_id: int, name: str, available: bool = True) -> MenuCandidate:
    return MenuCandidate(
        id=item_id,
        external_id=f"X{item_id:03d}",
        category="Sushi",
        name=name,
        description=f"{name} description",
        price=9.5,
        tags=["fresh"],
        is_available=available,
        language_code="en",
    )


class FakeMessages:
    def __init__(self, response) -> None:
        self.response = response
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def make_service(response) -> tuple[LlmChatService, FakeMessages]:
    service = LlmChatService()
    fake_messages = FakeMessages(response)
    service._client = SimpleNamespace(messages=fake_messages)
    return service, fake_messages


def make_response(payload: dict, stop_reason: str = "end_turn"):
    payload = {"add_to_selection_item_ids": [], **payload}
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
    )


def test_build_menu_prompt_lists_available_items_with_ids() -> None:
    prompt = build_menu_prompt([make_item(1, "Salmon Roll"), make_item(2, "Hidden Roll", available=False)])

    assert "id=1 | Salmon Roll | 9.50€" in prompt
    assert "Hidden Roll" not in prompt


def test_build_persona_prompt_targets_guest_language() -> None:
    prompt = build_persona_prompt("de")

    assert "German" in prompt
    assert "Never invent items" in prompt
    assert "confirm directly with restaurant staff" in prompt


@pytest.mark.asyncio
async def test_answer_returns_reply_and_valid_recommendations() -> None:
    items = [make_item(1, "Salmon Roll"), make_item(2, "Tuna Roll")]
    service, fake = make_service(
        make_response({"reply": "Try the Salmon Roll!", "recommended_item_ids": [1, 99]})
    )

    answer = await service.answer(
        history=[("user", "what do you recommend?")],
        menu_items=items,
        language_code="en",
    )

    assert answer.reply == "Try the Salmon Roll!"
    assert answer.recommended_item_ids == [1]
    sent = fake.calls[0]
    assert sent["messages"] == [{"role": "user", "content": "what do you recommend?"}]
    assert "Salmon Roll" in sent["system"][1]["text"]


@pytest.mark.asyncio
async def test_answer_returns_only_valid_explicit_selection_items() -> None:
    items = [make_item(1, "Salmon Roll"), make_item(2, "Hidden Roll", available=False)]
    service, _ = make_service(
        make_response(
            {
                "reply": "Salmon Roll was added to your selection.",
                "recommended_item_ids": [1],
                "add_to_selection_item_ids": [1, 2, 999],
            }
        )
    )

    answer = await service.answer(
        history=[("user", "Add the Salmon Roll")], menu_items=items, language_code="en"
    )

    assert answer.add_to_selection_item_ids == [1]


@pytest.mark.asyncio
async def test_answer_rejects_internal_format_correction_leak() -> None:
    service, _ = make_service(
        make_response(
            {
                "reply": ", let me correct format }}}} Sorry.",
                "recommended_item_ids": [],
            }
        )
    )

    with pytest.raises(LlmUnavailableError, match="format-leaking"):
        await service.answer(
            history=[("user", "hello")],
            menu_items=[make_item(1, "Salmon Roll")],
            language_code="en",
        )


@pytest.mark.asyncio
async def test_answer_raises_on_refusal() -> None:
    service, _ = make_service(make_response({"reply": "x", "recommended_item_ids": []}, stop_reason="refusal"))

    with pytest.raises(LlmUnavailableError):
        await service.answer(
            history=[("user", "hello")],
            menu_items=[make_item(1, "Salmon Roll")],
            language_code="en",
        )


@pytest.mark.asyncio
async def test_answer_raises_on_malformed_json() -> None:
    response = SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text="not json")],
    )
    service, _ = make_service(response)

    with pytest.raises(LlmUnavailableError):
        await service.answer(
            history=[("user", "hello")],
            menu_items=[make_item(1, "Salmon Roll")],
            language_code="en",
        )


@pytest.mark.asyncio
async def test_answer_requires_history_ending_with_user_message() -> None:
    service, _ = make_service(make_response({"reply": "x", "recommended_item_ids": []}))

    with pytest.raises(LlmUnavailableError):
        await service.answer(history=[], menu_items=[], language_code="en")


class FakeSequenceMessages:
    """Returns the given responses in order, one per API call."""

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses[len(self.calls) - 1]


def make_sequence_service(responses: list) -> tuple[LlmChatService, FakeSequenceMessages]:
    service = LlmChatService()
    fake_messages = FakeSequenceMessages(responses)
    service._client = SimpleNamespace(messages=fake_messages)
    return service, fake_messages


GREEK_REPLY = {"reply": "Η Emperor Salad κοστίζει 9,50€.", "recommended_item_ids": [1]}
ENGLISH_REPLY = {"reply": "The Emperor Salad is 9.50€.", "recommended_item_ids": [1]}


def test_build_persona_prompt_greek_spelling_rules_only_for_greek() -> None:
    assert "τόνος" not in build_persona_prompt("en")
    assert "Spelling must be flawless. Re-read the reply" in build_persona_prompt("en")
    assert "τόνος" in build_persona_prompt("el")


@pytest.mark.asyncio
async def test_answer_retries_once_when_english_guest_gets_greek_reply() -> None:
    service, fake = make_sequence_service([make_response(GREEK_REPLY), make_response(ENGLISH_REPLY)])

    answer = await service.answer(
        history=[("user", "How much is the Emperor Salad?")],
        menu_items=[make_item(1, "Emperor Salad")],
        language_code="en",
    )

    assert answer.reply == "The Emperor Salad is 9.50€."
    assert len(fake.calls) == 2
    assert len(fake.calls[0]["system"]) == 2
    assert "never in Greek" in fake.calls[1]["system"][-1]["text"]


@pytest.mark.asyncio
async def test_answer_raises_when_retry_is_still_greek() -> None:
    service, fake = make_sequence_service([make_response(GREEK_REPLY), make_response(GREEK_REPLY)])

    with pytest.raises(LlmUnavailableError):
        await service.answer(
            history=[("user", "How much is the Emperor Salad?")],
            menu_items=[make_item(1, "Emperor Salad")],
            language_code="en",
        )

    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_answer_does_not_retry_greek_reply_for_greek_guest() -> None:
    service, fake = make_sequence_service([make_response(GREEK_REPLY)])

    answer = await service.answer(
        history=[("user", "Posa kanei i Emperor Salad?")],
        menu_items=[make_item(1, "Emperor Salad")],
        language_code="el",
    )

    assert answer.reply == GREEK_REPLY["reply"]
    assert len(fake.calls) == 1
