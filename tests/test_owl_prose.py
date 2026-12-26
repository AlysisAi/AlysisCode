"""Authored answers can contain data and code without exposing actual private values."""

import pytest

from alysis_code.acp.owl_text import screened_prose


@pytest.mark.parametrize(
    "reply",
    [
        "# Short\nYes.",
        "A worker bee collects pollen.",
        "Η εργάτρια μέλισσα συλλέγει γύρη.",
        "Step 1: Stir.",
        "Great question. Here is what I found.",
        "Use a connector.",
        "The sandbox is full of toys.",
        "The genre is terror.",
        "I advise against trial and error: start with a sample.",
        "Tu margen de error: 5%.",
        "Speed is an exception: limits apply.",
        "HTTP 404 means the page was not found.",
        "[Memory](https://example.test/guide) is a chapter.",
        "[1](https://example.test/report)",
        "[1](https://example.test/home/έρευνα)",
        "请看https://例子.test/指南/users/资料",
        "https://example.test/किताब/users/page",
        "https://example.test/🦉/home/page",
        "https://example.test:8080/a/var/効率",
        "https://example.test/tmp/",
        "https://example.test/guide/usr/item",
        "Δείτε [2].\n\n[2]: https://example.test/έρευνα",
        "Quelle\n  [8] Veröffentlichung des Ergebnisses.",
        "[3, 5]補足資料\n[7]第二版",
        "[4] — نتيجة الدراسة",
        "TODO: test the plugin.",
        'Ejemplo: `costes = {"bus": 1, "tren": 2}`',
        "### Τιμές\n\n| Είδος | Τιμή |\n| :--- | ---: |\n| Νερό | 1 |",
        '## 例\n\n```python\nvalues = {"a": {"b": 1}}\nprint(values)\n```',
        "### Liste\n\n~~~js\nconst nombres = [1, 2];\n~~~",
        '~~~js\nfunction cost() {\n  return [{"bus": 1}];\n}\n~~~',
        '```json\n{"name": "raw"}\n```',
        'Payload: `{"name": "raw"}`',
        '```python\n{"name": "raw"}\n```',
        'Dump: {"name": "raw"}',
        'Dump: data = {"name": "raw"}',
        'Return: return {"name": "raw"}',
        '~~~python\ndef cost():\n    return {"turnId": "example"}\n~~~',
        'Sample: `data = {"turnId": "example"}`',
        "Owl mail lives at owls.alysis.ai, so write to me there.",
        "Move the helper to common.utils.dates and import it from there.",
        'Το σφάλμα σου είναι στο `File "app.py", line 7`: λείπει μια παρένθεση.',
        "它停在 at render (app.js:10:5)，因为列表是空的。",
        "ENOENT: no such file. Schreib den Pfad ohne Leerzeichen.",
        "HTTP 404: η σελίδα δεν υπάρχει πια.",
        "Tu programa dice:\n\n```\nTraceback (most recent call last):\n"
        '  File "app.py", line 7, in <module>\n    main()\nValueError: bad day\n```',
        '{"note": "Traceback (most recent call last): is how Python begins a report"}',
        "[1]",
        "[1, 2]  \nNext line",
        '[1] ["raw"]',
        "[1], [2]",
        '[1] [{"id": 2}]',
        '[{"data": 42}] report',
        '["private"] report',
        "[1] https://example.test/\n[2]\n[3] report",
        "[1] " + '{"data": "raw"}',
        "[" * 1100 + "]" * 1100,
        "read_file, write_file, web_search, run_command, tool_call_opaque",
        "说明 turnId 和 request_id 的区别。",
        "Η παράμετρος είναι `stepId`.",
        "Use `mcp__test__example` in the sample.",
        "[MEMORY] is the name of the section.",
        '{"error": null, "workers": 2, "message": "Done."}',
        "The report is at /home/owl/Reports/june.pdf.",
        "Αποθήκευσα το αρχείο στο ~/Έγγραφα/αναφορά.txt, δίπλα στο /tmp/πρόχειρο/α.txt.",
        "文件在 /Users/li/桌面/报告.pdf。",
        r"El archivo está en C:\Users\ana\informe.docx.",
        "file:///home/person/notes.txt",
        '{"note": "/var/data/today.csv"}',
        "https://example.test/?path=/var/data",
    ],
)
def test_preserve_compact_formatted_replies(reply: str) -> None:
    from alysis_code.bots.owl_language import language_violations

    assert not language_violations(reply, reply=True)
    assert screened_prose(reply, private_values=set(), questions=[]) == reply


@pytest.mark.parametrize(
    "reply",
    [
        '~~~python\ndef cost():\n    return {"ref": "private.value"}\n~~~',
        '```python\nmessage = {"ref": "private.value"}\n```',
        "[1] private.value",
        "https://example.test/home/private.value",
        '{"ref": "private.value"}',
        r'{"ref": "private\u002evalue"}',
        r'["private\u002evalue"]',
        '{"password": "synthetic"}',
        r'{"api\u005fkey": "synthetic"}',
        '```json\n{"key": "private.value"}\n```',
    ],
)
def test_screen_private_values_inside_examples(reply: str) -> None:
    assert not screened_prose(reply, private_values={"private.value"}, questions=[])


def test_numbered_citation_preserves_the_complete_guarded_reply():
    from alysis_code.acp.owl_turn import OwlTurnStream

    events = []
    turn = OwlTurnStream(
        ("first", "owl"), lambda frame: events.append(frame["event"]), guarded=True
    )
    for fragment in ("[12]", "(https://example.test/guide)", " 第三章"):
        turn.answer_chunk(fragment)
    assert not events
    turn.finish("completed", {})
    assert "".join(e["text"] for e in events if e["type"] == "message.delta") == (
        "[12](https://example.test/guide) 第三章"
    )
    assert sum(e["type"] == "message.done" for e in events) == 1


@pytest.mark.parametrize("text", ["Done.", "Έγινε.", "Terminé.", "完成。"])
@pytest.mark.parametrize("success", [True, False])
def test_completion_words_cannot_verify_a_write(text, success):
    from alysis_code.acp.owl_turn import OwlTurnStream

    frames = []
    stream = OwlTurnStream(("test-turn", "owl"), frames.append, guarded=True)
    stream.start_step({"call_id": "write-target", "name": "fs_write"})
    stream.finish_step({"call_id": "write-target", "success": success})
    stream.answer_chunk(text)
    stream.finish("completed", {})
    assert frames[-1]["event"]["type"] in {"turn.blocked", "turn.failed"}
    assert not any(row["event"]["type"] == "message.delta" for row in frames)


@pytest.mark.parametrize("query", ["Paris", "北京", "Αθήνα", "João", "PRIVATE"])
def test_worker_search_status_uses_tool_identity_not_display_title(query):
    from alysis_code.acp.owl_activity import Presence

    presence = Presence()
    search = {"kind": "search", "title": "Αναζήτηση", "rawInput": {"query": query}}
    assert presence.tool_started(search, tool_name="web_search")["code"] == "web_search"
    assert (
        presence.tool_started({**search, "title": "Search the web"}, tool_name="fs_search")["code"]
        == "search"
    )


@pytest.mark.parametrize(
    "text, allowed",
    [
        ("A worker bee.", True),
        ("[23](https://example.test/report) 手順", True),
        ("[23](https://example.test/users/6) 手順", True),
        ("[23](https://example.test/users/6) /tmp/報告/手順.txt", True),
        ("[3] mcp__test__private", False),
        ("内部ＴｕｒｎＩｄ値", True),
        ('{"turnId": "job-id"}', False),
        ('{"turnId": "example"}', True),
        ("Traceback (most recent call last):", False),
        ("mcp__test__private", False),
    ],
)
def test_worker_result_screen_waits_for_the_complete_answer(text, allowed):
    from types import SimpleNamespace

    from alysis_code.acp.owl_activity import OwlActivity, Worker

    parent = SimpleNamespace(choice=None, stopping_workers=False)
    activity = OwlActivity(
        SimpleNamespace(
            _session_or_none=lambda sid: parent if sid == "chat-id" else None,
            _events=SimpleNamespace(put=lambda _: None),
        )
    )
    worker = Worker("job-id", "owl", "chat-id", "Read", state="running")
    worker.private_values.add("mcp__test__private")
    activity.workers[worker.id] = worker
    activity.slots = SimpleNamespace(release=lambda _: True)
    events = []
    activity.worker_event = lambda worker, kind, **data: events.append((kind, data))
    for fragment in (text[:5], text[5:]):
        activity.update(
            worker, {"sessionUpdate": "agent_message_chunk", "content": {"text": fragment}}
        )
    assert not events
    activity.prompt_ended(worker, {"status": "completed"})
    if allowed:
        assert events[0][0] == "worker.done" and events[0][1]["text"] == text
    else:
        assert events[0][0] == "worker.failed" and text not in repr(events)


@pytest.mark.parametrize(
    "note",
    ["Dr. Lee is checking the records.", "Βήμα 1. Ελέγχω τα στοιχεία.", "已开始。正在查看表格。"],
)
def test_acknowledgement_is_one_authored_event(note):
    from alysis_code.acp.owl_turn import OwlTurnStream

    events = []
    turn = OwlTurnStream(
        ("first", "owl"), lambda frame: events.append(frame["event"]), guarded=True
    )
    turn.progress_note({"kind": "milestone", "text": note})
    turn.progress_note({"kind": "ack", "text": note})
    turn.progress_note({"kind": "ack", "text": note})
    assert [event["type"] for event in events] == ["message.delta", "message.done"]
    assert events[0]["kind"] == "ack" and events[0]["text"] == note
    assert events[0]["messageId"] == events[1]["messageId"]
    turn.finish("completed", {})
    assert events[-1]["type"] == "turn.blocked"


@pytest.mark.parametrize(
    "name,answer",
    [
        ("Routine maintenance", "Routine maintenance is scheduled."),
        ("Created routine reports", "I scheduled the daily report."),
        ("Rutina de la tarde", "Quedó programada para las cuatro."),
        ("Τακτική άσκηση", "Η υπενθύμιση μπήκε για τις τέσσερις."),
        ("例行检查", "已安排在下午四点。"),
    ],
)
def test_schedule_receipts_preserve_names_and_the_authored_confirmation(name, answer):
    from alysis_code.acp.owl_turn import OwlTurnStream

    events = []
    turn = OwlTurnStream(
        ("first", "owl"), lambda frame: events.append(frame["event"]), guarded=True
    )
    turn.start_step({"call_id": "create", "name": "mcp__agents__trigger"})
    turn.host_receipts["create"] = {
        "kind": "schedule",
        "id": "future",
        "name": name,
        "nextRun": "16:00",
        "timeZone": "UTC",
    }
    turn.finish_step({"call_id": "create", "success": True})
    turn.answer_chunk(answer)
    turn.finish("completed", {})
    assert [e["text"] for e in events if e.get("kind") == "routine"] == [f"{name} · 16:00"]
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [answer]
    assert events[-1]["summary"] == answer
    assert events[-1]["proof"] == [{"kind": "schedule", "ref": "future"}]


@pytest.mark.parametrize("preview", ["Done.", "Έγινε.", "Terminé.", "完成。", "Error: no result"])
@pytest.mark.parametrize("ok", [True, False])
def test_preview_is_neither_a_receipt_nor_a_failure(preview, ok):
    from alysis_code.acp.owl_turn import OwlTurnStream

    events = []
    turn = OwlTurnStream(
        ("first", "owl"), lambda frame: events.append(frame["event"]), guarded=True
    )
    turn.start_step({"call_id": "read", "name": "fs_read"})
    turn.finish_step({"call_id": "read", "success": ok, "result_preview": preview})
    turn.answer_chunk("Είδα δύο άτομα.")
    turn.finish("completed", {})
    assert preview not in repr(events)
    assert next(e for e in events if e["type"] == "step.finished")["ok"] is ok
    if ok:
        assert events[-1]["proof"][0]["kind"] == "observedRead"
    else:
        assert events[-1]["type"] == "turn.failed"


@pytest.mark.parametrize(
    ("field", "preference", "answer"),
    [
        ("text", "Use the blue notebook.", "Done."),
        ("content", "Να κρατάς σύντομες σημειώσεις.", "Έγινε."),
        ("text", "每周四总结。", "已保存。"),
    ],
)
def test_saved_preference_keeps_its_proof_without_republishing_the_note(field, preference, answer):
    from alysis_code.acp.owl_turn import OwlTurnStream

    events = []
    turn = OwlTurnStream(
        ("first", "owl"), lambda frame: events.append(frame["event"]), guarded=True
    )
    turn.start_step({"call_id": "save", "name": "mcp__agents__memory_update"})
    turn.host_receipts["save"] = {"kind": "memory", field: preference}
    turn.finish_step({"call_id": "save", "success": True})
    turn.answer_chunk(answer)
    turn.finish("completed", {})
    assert events[-1]["type"] == "turn.done"
    assert events[-1]["summary"] == answer
    assert [record["kind"] for record in events[-1]["proof"]] == ["preferenceSaved"]
    assert [event["text"] for event in events if event["type"] == "message.delta"] == [answer]
    assert not any(event.get("kind") == "memory" for event in events)
    assert preference not in str(events)
