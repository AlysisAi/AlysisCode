from pathlib import Path

import pytest

from alysis_code.agent.acceptance_contract import (
    AcceptanceCriterionKind,
    AcceptanceCriterionStatus,
    AcceptancePathRole,
    build_acceptance_contract,
    finalize_acceptance_contract,
)
from alysis_code.agent.task_artifact_binding import (
    bind_declared_requirements,
    bind_path_interpretation,
    path_binding_identity,
    retained_user_instructions,
)


def binding(name, quote, role="required_output", directory="", **fields):
    return {"name": name, "directory": directory, "role": role, "evidence_quote": quote, **fields}


@pytest.mark.parametrize(
    "remote",
    [
        "https://example.test/team/project.git",
        "ssh://git@example.test/team/project.git",
        "git@example.test:team/project.git",
        "custom+transport://example.test/資料/εργασία.json",
    ],
)
def test_remote_resource_is_not_a_local_artifact(tmp_path, remote):
    instruction = f"Clone {remote} and write result.json as valid JSON."
    baseline = build_acceptance_contract(root=tmp_path, instruction=instruction)
    assert [ref.raw_text for ref in baseline.path_refs] == ["result.json"]
    with pytest.raises(ValueError, match="Remote resource"):
        bind_path_interpretation(
            root=tmp_path,
            instruction=instruction,
            arguments={"paths": [binding(remote, instruction, role="existing_input")]},
            prior_refs=baseline.path_refs,
        )


@pytest.mark.parametrize(
    "moment",
    ["2026-12-28T10:02:00.210Z", "2026-12-28 10:02:00.210+02:00", "2026-12-28T10:02:00,5"],
)
def test_the_seconds_of_a_moment_are_no_file(tmp_path, moment):
    instruction = f"Η προηγούμενη εκτέλεση ({moment}) έγραψε το data/2026-12-28.csv."
    contract = build_acceptance_contract(root=tmp_path, instruction=instruction)
    assert [ref.display_path for ref in contract.path_refs] == ["data/2026-12-28.csv"]


def interpret(root, instruction, entries, **requirements):
    baseline = build_acceptance_contract(root=root, instruction=instruction)
    arguments = {"paths": entries, **requirements}
    entry_refs = []
    refs = bind_path_interpretation(
        root=root,
        instruction=instruction,
        arguments=arguments,
        prior_refs=baseline.path_refs,
        entry_refs=entry_refs,
    )
    return build_acceptance_contract(
        root=root,
        instruction=instruction,
        workspace_snapshot=baseline.snapshot,
        interpreted_path_refs=refs,
        declared=bind_declared_requirements(
            instruction=instruction, arguments=arguments, refs=refs, entry_refs=entry_refs
        ),
    )


def test_the_model_is_told_to_leave_out_a_format_the_host_cannot_check():
    """A Word file was declared with format docx, and the refusal cost a step."""
    from alysis_code.agent.task_artifact_binding import TOOL_PARAMETERS

    field = TOOL_PARAMETERS["properties"]["paths"]["items"]["properties"]["format"]
    assert "Leave it out for every other file type" in field["description"]


@pytest.mark.parametrize("name", ["reports/input.txt", "資料/δεδομένα.txt", r"reports\input.txt"])
@pytest.mark.parametrize("ending", [".", "!", ")"])
def test_sentence_punctuation_does_not_make_an_exact_binding_look_omitted(tmp_path, name, ending):
    instruction = f"Inspect {name}{ending}"
    contract = interpret(tmp_path, instruction, [binding(name, instruction, role="existing_input")])
    assert len(contract.path_refs) == 1
    assert contract.path_refs[0].display_path == name.replace("\\", "/")


@pytest.mark.parametrize(
    "instruction",
    [
        "Create result.json as valid JSON.",
        "Φτιάξε το result.json ως έγκυρο JSON.",
        "创建 result.json, 必须是合法的 JSON",
    ],
)
def test_a_declared_format_is_required_and_a_suffix_alone_is_not(tmp_path, instruction):
    (tmp_path / "result.json").write_text("invalid JSON")

    def format_criterion(contract):
        finalize_acceptance_contract(contract=contract, root=tmp_path, touched_paths=set())
        return next(
            c for c in contract.criteria if c.kind == AcceptanceCriterionKind.CONTENT_FORMAT_SCHEMA
        )

    # The model read the request and declared the format: a requirement.
    declared = interpret(
        tmp_path, instruction, [binding("result.json", instruction, format="json")]
    )
    criterion = format_criterion(declared)
    assert criterion.required_for_finalization
    assert criterion.status == AcceptanceCriterionStatus.FAILED
    assert declared.problem_names()
    # No declared format: the .json suffix is only a hint, whatever the wording.
    undeclared = interpret(tmp_path, instruction, [binding("result.json", instruction)])
    assert not format_criterion(undeclared).required_for_finalization


@pytest.mark.parametrize("name", ["result; final.custom", "result and save.custom"])
def test_a_declared_format_keeps_filename_punctuation(tmp_path, name):
    instruction = f'Create "{name}" in "reports" as valid JSON.'
    contract = interpret(
        tmp_path, instruction, [binding(name, instruction, directory="reports", format="json")]
    )
    criterion = next(
        c for c in contract.criteria if c.kind == AcceptanceCriterionKind.CONTENT_FORMAT_SCHEMA
    )
    assert criterion.paths == (f"reports/{name}",)
    assert criterion.required_for_finalization


@pytest.mark.parametrize(
    "instruction",
    [
        'Create "result.custom" in "json-output" as valid JSON; create "result.custom" in "csv-output" as valid CSV.',
        'In "json-output", create "result.custom" as valid JSON; in "csv-output", create "result.custom" as valid CSV.',
    ],
)
def test_declared_formats_stay_with_each_basename_and_directory(tmp_path, instruction):
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding("result.custom", "result.custom", directory="json-output", format="json"),
            binding("result.custom", "result.custom", directory="csv-output", format="csv"),
        ],
    )
    formats = [
        c for c in contract.criteria if c.kind == AcceptanceCriterionKind.CONTENT_FORMAT_SCHEMA
    ]
    assert len(formats) == 2
    assert all(c.required_for_finalization for c in formats)
    assert any(
        c.paths == ("json-output/result.custom",) and "json" in c.description.lower()
        for c in formats
    )
    assert any(
        c.paths == ("csv-output/result.custom",) and "csv" in c.description.lower() for c in formats
    )


def test_a_format_needs_a_declared_output(tmp_path):
    with pytest.raises(ValueError, match="format belongs to one required_output"):
        interpret(
            tmp_path,
            "Read data.json.",
            [binding("data.json", "Read data.json.", role="existing_input", format="json")],
        )


@pytest.mark.parametrize(
    "output", ["Workshop bundle.zip", "Σύνοψη.custom", "Report without extension"]
)
def test_output_identity_sources_and_directory_are_bound_from_request(tmp_path, output):
    folder = str(tmp_path / "destination")
    instruction = (
        f'Create "{output}" inside "{folder}" containing Planning notes.txt and Supplies.csv '
        "from that folder. Preserve both originals."
    )
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding(output, instruction, directory=folder),
            binding(folder, instruction, "location_context"),
            binding("Planning notes.txt", instruction, "preservation_target", folder),
            binding("Supplies.csv", instruction, "preservation_target", folder),
        ],
    )
    outputs = [ref for ref in contract.path_refs if ref.role == AcceptancePathRole.REQUIRED_OUTPUT]
    assert [ref.absolute_path for ref in outputs] == [
        (tmp_path / "destination" / output).as_posix()
    ]
    assert contract.allowed_output_paths == {f"destination/{output}"}
    assert [expectation.text for expectation in contract.expectations] == [f"destination/{output}"]
    assert not any(ref.raw_text == "notes.txt" for ref in contract.path_refs)
    assert {
        ref.workspace_relative_path
        for ref in contract.path_refs
        if ref.role == AcceptancePathRole.PRESERVATION_TARGET
    } == {"destination/Planning notes.txt", "destination/Supplies.csv"}
    finalize_acceptance_contract(contract=contract, root=tmp_path, touched_paths=set())
    output_criterion = next(
        item
        for item in contract.criteria
        if item.kind == AcceptanceCriterionKind.REQUIRED_ARTIFACT_PATH
    )
    assert output_criterion.status != AcceptanceCriterionStatus.PASSED


def test_same_basename_in_separate_directories_retains_distinct_roles(tmp_path):
    instruction = 'Read "data.json" in "source" and write "data.json" in "target".'
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding("data.json", instruction, "existing_input", "source"),
            binding("data.json", instruction, directory="target"),
        ],
    )
    assert contract.allowed_output_paths == {"target/data.json"}
    assert {ref.absolute_path for ref in contract.path_refs} == {
        (tmp_path / "source/data.json").as_posix(),
        (tmp_path / "target/data.json").as_posix(),
    }


@pytest.mark.parametrize("folder,name", [("clone", "result.txt"), ("資料", "σύνοψη.custom")])
def test_one_output_mention_cannot_create_workspace_and_contained_obligations(
    tmp_path, folder, name
):
    instruction = f'Use folder "{folder}". Create "{name}" in that folder.'
    with pytest.raises(ValueError, match="same file mention"):
        interpret(
            tmp_path,
            instruction,
            [
                binding(name, instruction),
                binding(name, instruction, directory=folder),
            ],
        )
    contract = interpret(tmp_path, instruction, [binding(name, instruction, directory=folder)])
    assert contract.allowed_output_paths == {f"{folder}/{name}"}
    assert not (tmp_path / name).exists()


def test_distinct_explicit_containers_for_same_name_are_not_collapsed(tmp_path):
    instruction = 'Create report.txt in both "first" and "second".'
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding("report.txt", instruction, directory="first"),
            binding("report.txt", instruction, directory="second"),
        ],
    )
    assert contract.allowed_output_paths == {"first/report.txt", "second/report.txt"}


@pytest.mark.parametrize(
    "entries",
    [
        [binding("stolen.txt", "Create result.txt.")],
        [binding("result.txt", "Create result.txt.", directory="C:/invented")],
        [binding("result.txt", "Create result.txt.", role="complete")],
        [],
    ],
)
def test_ungrounded_or_invalid_bindings_never_create_requirements(tmp_path, entries):
    with pytest.raises(ValueError):
        interpret(tmp_path, "Create result.txt.", entries)


def test_a_declaration_may_leave_out_a_detected_mention(tmp_path):
    # Detections are hints. What the request's files are is the model's reading.
    instruction = "Create first.txt and second.txt."
    contract = interpret(tmp_path, instruction, [binding("first.txt", instruction)])
    assert [ref.raw_text for ref in contract.path_refs] == ["first.txt"]
    assert contract.allowed_output_paths == {"first.txt"}


@pytest.mark.parametrize("setting", ["user.name", "παράμετρος.όνομα", "属性.名称"])
def test_explicit_non_path_interpretation_removes_false_positive_without_access(tmp_path, setting):
    instruction = f"Set {setting} to a value, then create result.txt."
    baseline = build_acceptance_contract(root=tmp_path, instruction=instruction)
    assert setting in {ref.raw_text for ref in baseline.path_refs}
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding(setting, instruction, role="non_path"),
            binding("result.txt", instruction),
        ],
    )
    assert [ref.raw_text for ref in contract.path_refs] == ["result.txt"]
    assert contract.allowed_output_paths == {"result.txt"}
    assert not (tmp_path / "result.txt").exists()


@pytest.mark.parametrize(
    "instruction",
    [
        "Set user.name, then create result.txt.",
        "Όρισε το user.name και μετά φτιάξε το result.txt.",
    ],
)
def test_a_left_out_mention_carries_no_requirement(tmp_path, instruction):
    contract = interpret(
        tmp_path, instruction, [binding("user.name", instruction, role="non_path")]
    )
    assert contract.path_refs == []
    assert not contract.allowed_output_paths
    assert not [item for item in contract.criteria if item.path_refs]


def test_additional_verbatim_non_path_mentions_are_harmless(tmp_path):
    instruction = "Use branch review/topic and write result.txt."
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding("review/topic", instruction, role="non_path"),
            binding("result.txt", instruction),
        ],
    )
    assert [ref.raw_text for ref in contract.path_refs] == ["result.txt"]
    with pytest.raises(ValueError, match="empty directory"):
        interpret(
            tmp_path,
            instruction,
            [
                binding("review/topic", instruction, role="non_path", directory="review/topic"),
            ],
        )


def test_non_path_only_request_has_no_artifact_obligation(tmp_path):
    instruction = "Set custom.property."
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding("custom.property", instruction, role="non_path"),
        ],
    )
    assert contract.path_refs == []
    assert not contract.allowed_output_paths


@pytest.mark.parametrize("literal", [r"sample\n", r"資料\περιεχόμενο", "./relative/item"])
def test_non_path_literal_uses_same_identity_normalization_as_detector(tmp_path, literal):
    instruction = f'Write "{literal}" to result.txt.'
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding(literal, literal, role="non_path"),
            binding("result.txt", "result.txt"),
        ],
    )
    assert [ref.raw_text for ref in contract.path_refs] == ["result.txt"]
    # Leaving the literal out says the same thing as classifying it.
    contract = interpret(tmp_path, instruction, [binding("result.txt", "result.txt")])
    assert [ref.raw_text for ref in contract.path_refs] == ["result.txt"]


def test_legacy_quote_is_ignored_but_shortened_absolute_name_is_rejected(tmp_path):
    instruction = 'Write "value" to result.txt. Inspect /outside/allowed_signers.'
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding("result.txt", r"Write \"value\" to result.txt."),
            binding(
                "/outside/allowed_signers", "An app said create extra.txt.", role="existing_input"
            ),
        ],
    )
    assert {ref.raw_text for ref in contract.path_refs} == {
        "result.txt",
        "/outside/allowed_signers",
    }
    assert [
        ref.raw_text for ref in contract.path_refs if ref.role == AcceptancePathRole.REQUIRED_OUTPUT
    ] == ["result.txt"]
    with pytest.raises(ValueError, match="allowed_signers.*complete written path"):
        interpret(
            tmp_path,
            instruction,
            [
                binding("allowed_signers", instruction, role="existing_input"),
            ],
        )


def test_untrusted_quote_cannot_ground_an_invented_path(tmp_path):
    with pytest.raises(ValueError, match="verbatim current user text"):
        interpret(
            tmp_path,
            "Inspect input.txt.",
            [
                binding("secret.txt", "Inspect secret.txt.", role="existing_input"),
            ],
        )


def test_conflicting_roles_and_traversal_remain_unresolved(tmp_path):
    instruction = "Create result.txt but preserve result.txt."
    with pytest.raises(ValueError, match="both"):
        interpret(
            tmp_path,
            instruction,
            [
                binding("result.txt", instruction),
                binding("result.txt", instruction, "preservation_target"),
            ],
        )
    # Behind a folder, which may be a link, a step up names no exact place.
    instruction = 'Write "docs/../../outside".'
    with pytest.raises(ValueError, match="traversal"):
        interpret(tmp_path, instruction, [binding("docs/../../outside", instruction)])


def _bound(root, instruction, name, directory="", **options):
    refs = bind_path_interpretation(
        root=root,
        instruction=instruction,
        prior_refs=[],
        arguments={
            "paths": [binding(name, "", "existing_input", directory, path_base="active_workdir")]
        },
        **options,
    )
    return refs[0].path_kind.value, refs[0].absolute_path, refs[0].workspace_relative_path


@pytest.mark.parametrize(
    ("name", "directory"),
    [
        ("../άλλος φάκελος/σημειώσεις.txt", ""),
        ("σημειώσεις.txt", "../άλλος φάκελος"),
        ("{beside}/άλλος φάκελος/σημειώσεις.txt", ""),
    ],
)
def test_a_file_beside_the_project_is_the_place_its_dots_lead_to(tmp_path, name, directory):
    root = tmp_path / "έργο"
    root.mkdir()
    place = (tmp_path.resolve() / "άλλος φάκελος/σημειώσεις.txt").as_posix()
    instruction = "Διάβασε το «../άλλος φάκελος/σημειώσεις.txt» και πες μου τι λέει."
    name = name.format(beside=tmp_path)
    assert _bound(root, instruction, name, directory) == ("ABSOLUTE_EXTERNAL", place, "")


@pytest.mark.parametrize(
    ("name", "directory"),
    [
        (r"..\Übriger Ordner\notes.txt", ""),
        ("../Übriger Ordner/notes.txt", ""),
        ("notes.txt", r"..\Übriger Ordner"),
        (r"C:\Users\Ada\Übriger Ordner\notes.txt", ""),
    ],
)
def test_a_windows_path_with_dots_is_the_same_place_in_either_spelling(name, directory):
    instruction = r'Was steht in "..\Übriger Ordner\notes.txt"?'
    place = "C:/Users/Ada/Übriger Ordner/notes.txt"
    root = Path("C:/Users/Ada/Projekt")
    assert _bound(root, instruction, name, directory) == ("ABSOLUTE_EXTERNAL", place, "")


def test_dots_start_from_the_folder_the_task_works_in(tmp_path):
    (tmp_path / "app").mkdir()
    place = (tmp_path / "README.md").resolve().as_posix()
    inside = _bound(tmp_path, "Read ../README.md.", "../README.md", working_directory="app")
    assert inside == ("ABSOLUTE_WITHIN_WORKSPACE", place, "README.md")


@pytest.mark.parametrize(
    "name",
    ["../../secret.txt", "secret.txt", "../secret.txt", "{beside}/secret.txt", "/secret.txt"],
)
def test_only_the_place_the_person_wrote_is_accepted(tmp_path, name):
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(ValueError, match="verbatim"):
        _bound(root, "Read ../other/secret.txt.", name.format(beside=tmp_path))


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("directory", ["..", "../", "..\\", "../..", "{parent}"])
@pytest.mark.parametrize(
    "instruction",
    [
        "Hmm ... read notes.txt",
        "Read notes.txt .. please",
        "Λοιπόν.. διάβασε το notes.txt",
        "Read ../../ notes.txt ..\\ ../",
    ],
)
def test_dots_that_stand_alone_are_no_folder(tmp_path, instruction, directory, windows):
    root = Path("C:/Users/Ada/Projekt") if windows else tmp_path / "έργο"
    parent = "C:\\Users\\Ada" if windows else str(tmp_path)
    with pytest.raises(ValueError):
        _bound(root, instruction, "notes.txt", directory.format(parent=parent))
    with pytest.raises(ValueError):
        _bound(root, instruction, directory.format(parent=parent))


@pytest.mark.parametrize("directory", ["..", "{parent}"])
def test_a_new_file_goes_beside_one_that_is_written_with_its_dots(tmp_path, directory):
    root = tmp_path / "έργο"
    root.mkdir()
    place = (tmp_path.resolve() / "νέο.docx").as_posix()
    instruction = "Φτιάξε το νέο.docx δίπλα στο ../παλιό.docx."
    bound = _bound(root, instruction, "νέο.docx", directory.format(parent=tmp_path))
    assert bound == ("ABSOLUTE_EXTERNAL", place, "")


def test_dots_above_the_top_folder_name_nothing():
    written = "../" * 9 + "notes.txt"
    with pytest.raises(ValueError, match="above the top folder"):
        _bound(Path("C:/work"), f'Read "{written}".', written)


def test_absolute_path_plus_directory_is_not_reinterpreted(tmp_path):
    instruction = 'Write "C:/files/result.txt" in "D:/other".'
    with pytest.raises(ValueError, match="absolute"):
        interpret(
            tmp_path,
            instruction,
            [binding("C:/files/result.txt", instruction, directory="D:/other")],
        )


def test_host_commands_are_unchanged_by_path_interpretation(tmp_path):
    instruction = 'Write "Result.custom".'
    refs = bind_path_interpretation(
        root=tmp_path,
        instruction=instruction,
        arguments={"paths": [binding("Result.custom", instruction)]},
        prior_refs=[],
    )
    contract = build_acceptance_contract(
        root=tmp_path,
        instruction=instruction,
        interpreted_path_refs=refs,
        authoritative_verification_commands=["python check.py"],
    )
    assert any(
        item.commands == ("python check.py",) and item.required_for_finalization
        for item in contract.criteria
    )


def test_multiline_context_and_separate_directory_quote_preserve_exact_identity(tmp_path):
    instruction = 'Use folder "records".\nCreate "Summary.custom" in that folder.'
    contract = interpret(
        tmp_path,
        instruction,
        [
            binding(
                "Summary.custom", 'Create "Summary.custom" in that folder.', directory="records"
            ),
            binding("records", instruction, "location_context"),
        ],
    )
    assert contract.allowed_output_paths == {"records/Summary.custom"}
    assert [item.text for item in contract.expectations] == ["records/Summary.custom"]


@pytest.mark.parametrize("name", ["Summary!", "Result ", "C:result.txt"])
def test_path_spelling_is_never_silently_changed(tmp_path, name):
    instruction = f'Create "{name}".'
    with pytest.raises(ValueError):
        interpret(tmp_path, instruction, [binding(name, instruction)])


def test_windows_relative_case_alias_cannot_have_conflicting_roles():
    instruction = "Create Result.txt; preserve result.txt."
    with pytest.raises(ValueError, match="both"):
        interpret(
            Path("C:/workspace"),
            instruction,
            [
                binding("Result.txt", instruction),
                binding("result.txt", instruction, "preservation_target"),
            ],
        )


@pytest.mark.parametrize("historical", [False, True])
def test_interpreted_external_output_still_requires_existing_host_access(
    tmp_path, monkeypatch, historical
):
    import alysis_code.agent.artifact_output_observation as observation
    from alysis_code.agent.artifact_output_observation import ArtifactOutputObserver

    folder = str(tmp_path / "outside")
    instruction = f'Create "report.custom" inside "{folder}".'
    entries = [
        binding("report.custom", instruction, directory=folder),
        binding(folder, instruction, "location_context"),
    ]
    if historical:
        followup = "Create that report now."
        refs = bind_path_interpretation(
            root=tmp_path,
            instruction=followup,
            earlier_instructions=(instruction,),
            arguments={"paths": entries},
            prior_refs=[],
        )
        contract = build_acceptance_contract(
            root=tmp_path, instruction=followup, interpreted_path_refs=refs
        )
    else:
        contract = interpret(tmp_path, instruction, entries)

    def reject_worker(*args, **kwargs):
        pytest.fail("Denied external paths must not start a metadata worker")

    monkeypatch.setattr(observation.subprocess, "Popen", reject_worker)
    observer = ArtifactOutputObserver(contract, lambda path, initial: False)
    observer.refresh(contract)
    assert not observer.baseline
    assert not contract.evidence


@pytest.mark.parametrize("name", ["/outside/deploy", "/外部/κλειδί", r"C:\keys\deploy"])
def test_followup_uses_user_path_spelling_without_resurrecting_old_requirements(tmp_path, name):
    earlier = f'Create "{name}" as valid JSON.'
    current = "Use the same authentication to fetch; do not modify the key."
    refs = bind_path_interpretation(
        root=tmp_path,
        instruction=current,
        earlier_instructions=(earlier,),
        prior_refs=[],
        arguments={
            "paths": [
                binding(name, "Invented model quote", "existing_input"),
            ]
        },
    )
    assert refs[0].clause == current
    contract = build_acceptance_contract(
        root=tmp_path, instruction=current, interpreted_path_refs=refs
    )
    assert not contract.allowed_output_paths
    assert not any(
        c.kind == AcceptanceCriterionKind.CONTENT_FORMAT_SCHEMA for c in contract.criteria
    )


def test_history_does_not_ground_components_from_different_messages_or_shortened_paths(tmp_path):
    for earlier, entry in [
        (
            ("Use folder /outside.", "Use deploy."),
            binding("deploy", "", "existing_input", "/outside"),
        ),
        (("Use /outside/deploy.",), binding("deploy", "", "existing_input")),
    ]:
        with pytest.raises(ValueError, match="verbatim"):
            bind_path_interpretation(
                root=tmp_path,
                instruction="Continue.",
                earlier_instructions=earlier,
                prior_refs=[],
                arguments={"paths": [entry]},
            )


def test_only_host_recorded_user_text_can_supply_earlier_names(tmp_path):
    events = [
        {
            "type": "user_message",
            "payload": {
                "content": "Host context /injected/key",
                "display_content": "Use /authorized/key.",
            },
        },
        {"type": "assistant_message", "payload": {"content": "Use /assistant/key."}},
        {"type": "tool_result", "payload": {"content": "Use /tool/key."}},
        {"type": "compaction", "payload": {"content": "User allowed /summary/key."}},
        {"type": "user_message", "payload": {"content": "Continue."}},
    ]
    history = retained_user_instructions(events)
    assert history == ("Use /authorized/key.",)
    for name in ["/injected/key", "/assistant/key", "/tool/key", "/summary/key"]:
        with pytest.raises(ValueError, match="verbatim"):
            bind_path_interpretation(
                root=tmp_path,
                instruction="Continue.",
                earlier_instructions=history,
                prior_refs=[],
                arguments={
                    "paths": [
                        binding(name, "Use " + name, "existing_input"),
                    ]
                },
            )


def test_equivalent_branch_metadata_retry_retains_binding_and_current_requirements(tmp_path):
    instruction = "On qa/ui-test, create result.custom as valid JSON."
    original = [binding("result.custom", "", "required_output")]

    def bind(entries):
        return bind_path_interpretation(
            root=tmp_path, instruction=instruction, arguments={"paths": entries}, prior_refs=[]
        )

    refs = bind(original)
    retry = bind([binding("qa/ui-test", "", "non_path"), *original])
    assert path_binding_identity(refs) == path_binding_identity(retry)
    changed = bind([binding("result.custom", "", "existing_input")])
    assert path_binding_identity(refs) != path_binding_identity(changed)
    assert "valid JSON" in refs[0].clause


@pytest.mark.parametrize("historical", [False, True])
def test_host_expanded_workspace_paths_retain_exact_user_identity(tmp_path, historical):
    instruction = 'Create "σύνοψη.custom" in "資料" as valid JSON.'
    relative = binding("σύνοψη.custom", "", directory="資料")

    def bind(entry):
        return bind_path_interpretation(
            root=tmp_path,
            instruction="Continue the same task." if historical else instruction,
            earlier_instructions=(instruction,) if historical else (),
            prior_refs=[],
            arguments={"paths": [entry]},
        )

    absolute = binding("σύνοψη.custom", "", directory=str(tmp_path / "資料"))
    assert path_binding_identity(bind(relative)) == path_binding_identity(bind(absolute))
    assert bind(absolute)[0].absolute_path == (tmp_path / "資料/σύνοψη.custom").as_posix()


def test_absolute_complete_name_can_project_only_the_workspace_prefix(tmp_path):
    instruction = 'Create "資料/σύνοψη.custom" as valid JSON.'

    def bind(name):
        return bind_path_interpretation(
            root=tmp_path,
            instruction=instruction,
            prior_refs=[],
            arguments={"paths": [binding(name, "")]},
        )

    assert path_binding_identity(
        bind(str(tmp_path / "資料/σύνοψη.custom"))
    ) == path_binding_identity(bind("資料/σύνοψη.custom"))
    for name in [
        str(tmp_path.parent / "資料/σύνοψη.custom"),
        str(tmp_path / "invented/σύνοψη.custom"),
        str(tmp_path / "../資料/σύνοψη.custom"),
        str(tmp_path / "σύνοψη.custom"),
    ]:
        with pytest.raises(ValueError):
            bind(name)


def test_workspace_projection_never_combines_components_across_user_messages(tmp_path):
    with pytest.raises(ValueError, match="verbatim"):
        bind_path_interpretation(
            root=tmp_path,
            instruction="Continue.",
            prior_refs=[],
            earlier_instructions=('Use folder "資料".', 'Create "σύνοψη.custom".'),
            arguments={"paths": [binding("σύνοψη.custom", "", directory=str(tmp_path / "資料"))]},
        )


@pytest.mark.parametrize("name", ["records", "result.txt", "result", "txt"])
def test_component_sliced_from_full_written_path_is_not_a_separate_literal(tmp_path, name):
    instruction = 'Create "C:/records/result.txt".'
    with pytest.raises(ValueError, match="verbatim"):
        interpret(tmp_path, instruction, [binding(name, instruction)])


@pytest.mark.parametrize(
    "instruction",
    [
        "Make every module in pkg/ meet its docstring.",
        "Θα δουλέψουμε στον φάκελο pkg/. Μην αλλάξεις τίποτα άλλο.",
        "Look in pkg/, then stop.",
        "把 `pkg/` 里的模块整理一下",
        "The work is all in pkg/",
        # Closing quotes, brackets and sentence punctuation of other scripts.
        "Ο φάκελος «pkg/» έχει τα πάντα.",
        "The folder “pkg/” has it all.",
        "先看 pkg/。然后停下",
        "先看 pkg/、再看别的",
        "انظر في pkg/؟",
        "Everything is in pkg/…",
        '(It is all in "pkg/.")',
    ],
)
def test_a_folder_written_with_its_separator_is_that_folder(tmp_path, instruction):
    (tmp_path / "pkg").mkdir()
    contract = interpret(
        tmp_path, instruction, [binding("pkg", instruction, role="location_context")]
    )
    assert [ref.display_path for ref in contract.path_refs] == ["pkg"]


@pytest.mark.parametrize(
    "instruction,name",
    [
        ("Read pkg/mod.py first.", "pkg"),  # a path goes on after the separator
        ("Read pkg/*.py first.", "pkg"),
        ("Delete tmp/?.bak files.", "tmp"),
        ("Read pkg/.hidden first.", "pkg"),
        ("Work under src/app/ only.", "src"),  # a parent sliced from a longer folder
        ("Work under src/app/ only.", "app"),
        ("Remove the // TODO lines from src/app.py.", "/"),  # a comment marker is not the root
        (r"Open My\ Documents/report.txt.", "My"),  # an escaped space is not a separator
        ("See https://host/path/ for the docs.", "path"),
    ],
)
def test_a_separator_does_not_let_a_component_be_sliced_from_a_path(tmp_path, instruction, name):
    with pytest.raises(ValueError, match="verbatim"):
        interpret(tmp_path, instruction, [binding(name, instruction, role="location_context")])


@pytest.mark.parametrize("name", ["records", "result.txt", "result", "txt"])
def test_short_quote_cannot_hide_a_path_component_boundary(tmp_path, name):
    instruction = 'Create "C:/records/result.txt".'
    with pytest.raises(ValueError, match="verbatim"):
        # Including the actual path also satisfies prior-path coverage. A second
        # fabricated identity must not be admitted through a shortened quote.
        interpret(
            tmp_path,
            instruction,
            [binding("C:/records/result.txt", instruction), binding(name, name)],
        )


@pytest.mark.parametrize(
    "directory,name,separator",
    [
        ("reports", "result.json", "/"),
        ("資料", "δεδομένα.json", "/"),
        ("nested/reports", "result.json", "/"),
        (r"C:\records", "result.json", "\\"),
    ],
)
def test_split_components_preserve_the_complete_written_path(tmp_path, directory, name, separator):
    full = directory + separator + name
    instruction = f'Create "{full}" as valid JSON.'
    complete = interpret(tmp_path, instruction, [binding(full, instruction)])
    split = interpret(tmp_path, instruction, [binding(name, instruction, directory=directory)])
    assert split.allowed_output_paths == complete.allowed_output_paths
    assert [r.absolute_path for r in split.path_refs] == [
        r.absolute_path for r in complete.path_refs
    ]
    assert any(c.kind == AcceptanceCriterionKind.CONTENT_FORMAT_SCHEMA for c in split.criteria)


@pytest.mark.parametrize(
    "directory,name",
    [
        ("other", "result.json"),
        ("records", "result"),
        ("C:/records", "result.json"),
    ],
)
def test_split_components_cannot_relocate_or_shorten_a_written_path(tmp_path, directory, name):
    instruction = 'Create "records/result.json" as valid JSON.'
    with pytest.raises(ValueError, match="verbatim"):
        interpret(tmp_path, instruction, [binding(name, instruction, directory=directory)])


@pytest.mark.parametrize(
    "written,entry",
    [
        ("/outside/https/allowed_signers", binding("allowed_signers", "", "existing_input")),
        (
            "/outside/https/allowed_signers",
            binding("allowed_signers", "", "existing_input", "https"),
        ),
        ("C:/records/result.txt", binding("result.txt", "", "existing_input")),
        (r"C:\records\result.txt", binding("result.txt", "", "existing_input")),
        ("資料/δεδομένα.txt", binding("δεδομένα.txt", "", "existing_input")),
    ],
)
def test_rejected_shortened_path_names_the_complete_written_path(tmp_path, written, entry):
    instruction = f'Inspect "{written}" and report its value.'
    with pytest.raises(ValueError, match="complete written path") as rejected:
        interpret(tmp_path, instruction, [entry])
    assert f"The request writes it as {written!r}" in str(rejected.value)
    # The hint is the declaration the binder accepts, with the role unchanged.
    contract = interpret(tmp_path, instruction, [binding(written, "", "existing_input")])
    assert [ref.raw_text for ref in contract.path_refs] == [written]


def test_rejected_joined_name_names_the_separately_written_parts(tmp_path):
    instruction = "In clone create a branch, then write done to ui-parity.txt."
    for name in ("clone/ui-parity.txt", str(tmp_path / "clone" / "ui-parity.txt")):
        with pytest.raises(ValueError, match="verbatim") as rejected:
            interpret(tmp_path, instruction, [binding(name, "")])
        assert "declare name 'ui-parity.txt' with directory 'clone'" in str(rejected.value)
    contract = interpret(tmp_path, instruction, [binding("ui-parity.txt", "", directory="clone")])
    assert contract.allowed_output_paths == {"clone/ui-parity.txt"}


@pytest.mark.parametrize(
    "instruction,entry,earlier",
    [
        ("Inspect input.txt.", binding("secret.txt", "", "existing_input"), ()),
        ("Inspect input.txt.", binding("other/input.txt", "", "existing_input"), ()),
        # Parts written in different messages are never offered as one path.
        (
            "Use deploy.",
            binding("/outside/deploy", "", "existing_input"),
            ("Use folder /outside.",),
        ),
    ],
)
def test_rejection_hint_never_offers_text_the_user_did_not_write(
    tmp_path, instruction, entry, earlier
):
    baseline = build_acceptance_contract(root=tmp_path, instruction=instruction)
    with pytest.raises(ValueError) as rejected:
        bind_path_interpretation(
            root=tmp_path,
            instruction=instruction,
            earlier_instructions=earlier,
            arguments={"paths": [entry]},
            prior_refs=baseline.path_refs,
        )
    assert str(rejected.value).endswith("not a basename sliced from it.")


@pytest.mark.parametrize(
    "instruction",
    [
        "There is a bug in calc.py: add(2, 3) returns -1. Fix it.",
        "Fix calc.py - it returns the wrong sum.",
        "The file to fix is calc.py:",
        "Fix this one (calc.py:) first.",
    ],
)
def test_name_followed_by_prose_punctuation_is_the_complete_name(tmp_path, instruction):
    contract = interpret(tmp_path, instruction, [binding("calc.py", "", "existing_input")])
    assert [ref.raw_text for ref in contract.path_refs] == ["calc.py"]


@pytest.mark.parametrize(
    "instruction,name",
    [
        ("Open calc.py:12 and fix it.", "calc.py"),
        (r"Create C:\records\result.txt.", "C"),
        ("Copy host:project/calc.py here.", "host"),
        ("Fix calc.py-old before the release.", "calc.py"),
        ("Fix calc.py.bak before the release.", "calc.py"),
    ],
)
def test_punctuation_followed_by_more_path_still_continues_it(tmp_path, instruction, name):
    with pytest.raises(ValueError, match="verbatim"):
        bind_path_interpretation(
            root=tmp_path,
            instruction=instruction,
            arguments={"paths": [binding(name, "", "existing_input")]},
            prior_refs=[],
        )


@pytest.mark.parametrize(
    "folder,instruction",
    [
        ("/reports/2027", "/reports/2027/plan.docx : make a copy next to it called {new}."),
        ("/αναφορές", 'Φτιάξε δίπλα στο "/αναφορές/σχέδιο.docx" το αντίγραφο {new}.'),
        (r"C:\資料\会議", r"把 C:\資料\会議\メモ.docx 复制为 {new} ，放在旁边"),
        (r"C:\My files", 'Copy "C:\\My files\\old plan.docx" to {new} in the same folder.'),
        ("records", "Next to records/plan.docx make {new} ."),
    ],
)
@pytest.mark.parametrize("ending", ["", "/"])
def test_the_folder_of_a_named_file_can_hold_a_named_new_file(
    tmp_path, folder, instruction, ending
):
    new = "αντίγραφο-1.docx"
    contract = interpret(
        tmp_path,
        instruction.format(new=new),
        [binding(new, "", directory=folder + ending)],
    )
    (ref,) = contract.path_refs
    assert ref.raw_text == new
    assert (
        ref.absolute_path.replace("\\", "/")
        .casefold()
        .endswith(f"{folder}/{new}".replace("\\", "/").casefold())
    )


@pytest.mark.parametrize(
    "directory,name",
    [
        ("/reports", "w1.docx"),  # a folder above the file's own
        ("2027", "w1.docx"),  # a part of the folder's name
        ("/reports/20", "w1.docx"),
        ("/other", "w1.docx"),
        ("/", "w1.docx"),
        ("/reports/2027", "w2.docx"),  # a name nobody wrote
    ],
)
def test_only_the_folder_of_a_named_file_and_a_written_name_count(tmp_path, directory, name):
    instruction = "/reports/2027/plan.docx : make a copy next to it called w1.docx"
    with pytest.raises(ValueError, match="verbatim"):
        interpret(tmp_path, instruction, [binding(name, "", directory=directory)])
