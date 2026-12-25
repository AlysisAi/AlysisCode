from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent_loop import create_session
from alysis_code.compaction.conversation_compactor import MEMORY_MARKER
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse

_SUMMARY = {
    "goal": "Οργάνωση του κήπου",
    "constraints": ["Μόνο βιολογικά προϊόντα"],
    "decisions": [],
    "work_done": [],
    "open_threads": [],
    "next_steps": [],
}
_REPLY = json.dumps(_SUMMARY, ensure_ascii=False)


class _Compactor:
    model = "small-model"
    temperature = 0.2

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    def chat(self, **_kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(content=self.reply, tool_calls=[], raw={})


def _compact(tmp_path: Path, reply: str) -> tuple[list[dict[str, Any]], bool, _Compactor]:
    cfg = AppConfig(model="small-model", routing_mode="code_only")
    cfg.extra_fields = {
        "model_metadata_overrides": {
            "models": {"small-model": {"context_window_tokens": 40_000, "max_output_tokens": 4096}}
        },
        "compaction": {"recent_user_turns_to_keep": 1},
    }
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=False,
        api_key_override="x",
        session_log_dir_override=tmp_path / "sessions",
    )
    try:
        compactor = session.conversation_compactor
        assert compactor is not None
        client = _Compactor(reply)
        compactor.compactor_client = client  # type: ignore[assignment]
        for index in range(6):
            session.messages.extend(
                [
                    {"role": "user", "content": f"Ερώτηση {index} " + "κήπος " * 400},
                    {"role": "assistant", "content": f"Απάντηση {index} " + "φυτό " * 400},
                ]
            )
        messages, changed = compactor.compact_now(
            messages=session.messages, tool_list=None, main_model="small-model"
        )
        return messages, changed, client
    finally:
        session.close()


@pytest.mark.parametrize(
    "reply",
    [
        _REPLY,
        f"```json\n{_REPLY}\n```",
        f"<think>The person wants {{a garden}} plan.</think>\n{_REPLY}",
        f'Σκέψη: {{"goal": "πρόχειρο"}} δεν αρκεί.\n{_REPLY}',
        f"[{_REPLY}]",
        f"{_REPLY}\nI kept the {{important}} parts.",
        f"An unclosed {{ brace first.\n{_REPLY}",
    ],
)
def test_a_summary_is_read_whatever_the_model_writes_around_it(tmp_path: Path, reply: str) -> None:
    messages, changed, client = _compact(tmp_path, reply)
    assert changed
    memory = [m for m in messages if str(m.get("content")).startswith(MEMORY_MARKER)]
    assert len(memory) == 1
    assert _SUMMARY["goal"] in memory[0]["content"]
    assert _SUMMARY["constraints"][0] in memory[0]["content"]
    assert client.calls >= 1


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "{}",
        '{"error": "δεν γίνεται"}',
        '{"goal": null, "constraints": null}',
        "Μιλήσαμε για κήπους.",
        _REPLY[:-20],
    ],
)
def test_a_reply_without_a_summary_never_replaces_the_conversation(
    tmp_path: Path, reply: str
) -> None:
    messages, changed, client = _compact(tmp_path, reply)
    assert not changed
    assert client.calls == 2  # asked once more, with less text
    assert any(str(m.get("content")).startswith("Ερώτηση 0") for m in messages)
