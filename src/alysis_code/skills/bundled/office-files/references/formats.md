# Office files

Use document_operation with these actions: describe (format), inspect (source), edit (source, spec, output) and create (format, spec, output). spec is the path of a JSON file written with fs_write.

Without that tool, the same operations are commands. Use capability_status.office.command, then describe --format docx|xlsx|pptx for the exact JSON schema.
Inspect: <command> inspect --source "original.docx"
Edit: <command> edit --source "original.docx" --spec "edits.json" --output "revision.docx"
Create: <command> create --format docx --spec "request.json" --output "new.docx"
Substitute xlsx or pptx as required. Paths stay in the workspace. Every revision needs a new output name; no overwrite. Keep expected_source_sha256 and the exact selection hashes/locators returned by inspect. Reopen the produced file with inspect.

DOCX: bounded main-body paragraphs/tables, supported inline edits, and adding or removing paragraphs and table rows; not complete headers, footers, notes, drawings, or Word layout.
XLSX: inspect cells/formulas/tables and edit only supported structures. Workbooks saved by Excel keep their charts, tables and formats when cells change. An edit recalculates formulas when a calculator is configured, and says whether it did. Do not treat cached values as current results or claim recalculation otherwise.
PPTX: inspect slide/shape identifiers and use exact supported text/table/image operations, and add, move or remove slides. Unsupported complex edits fail; never flatten them silently.

No macros. Package validation, source hashes, and reopening prove structural checks, not arbitrary Office fidelity.
Only when capability_status.office.preview reports configured: render --source "revision.docx" --preview-dir "scratch/office-review-new"; inspect returned pages with asset_view.
No renderer searching or installation. If the task needs visual fidelity and no renderer/vision is available, state what could and could not be verified.
