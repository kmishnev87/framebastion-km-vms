import { readProductSourceFile } from "./helpers/readProductSources.mjs";
import { readI18nSource } from "./helpers/readI18nSources.mjs";
import assert from "node:assert/strict";
import fs from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const read = (file) => readProductSourceFile(resolve(__dirname, "..", file), "utf8");

const page = read("app/storage/page.js");
const i18n = readI18nSource();
const css = read("app/styles/40-storage-records-shared.css");
const removal = read("components/storage/ArchiveRootRemovalDialog.js");

assert.match(page, /\/storage\/archive-roots\/discovery/, "archive root add flow must use NAS/root discovery");
assert.doesNotMatch(page, /\/storage\/archive-roots\/preview|\/storage\/archive-roots\/validate/, "archive root add flow must not expose separate preview/validate actions");
assert.match(page, /archiveRootChoiceId/, "archive root volume/root selection must be controlled UI state");
assert.match(page, /archiveRootFolderName/, "archive root folder name must be controlled UI state");
assert.doesNotMatch(page, /archiveRootManualPath|\brootPath\b|storageManualOption/, "archive root add flow must not expose manual path fallback");
assert.match(page, /archiveRootDialogText/, "archive root add errors must be mapped to user-facing dialog text");

assert.match(page, /migrationTargetRootId/, "migration target must be explicitly selected by the operator");
assert.match(page, /target_root_id: migrationTargetRootId/, "migration preview/apply must send the selected target_root_id");
assert.doesNotMatch(page, /target_root_id: null/, "migration preview must not silently ask backend to choose target");

const operations = page.slice(
  page.indexOf("const archiveManagementGroups"),
  page.indexOf("const historyDialog")
);
assert.match(operations, /title: copy\.archiveManagementRetentionTitle/, "retention policy/status remains visible");
const retentionRow = operations.slice(operations.indexOf('id: "retention"'), operations.indexOf('id: "auto-free"'));
assert.doesNotMatch(retentionRow, /retentionPlanShort|retentionConfirmed|retentionDeleteShort|dry-run/, "manual retention controls must not be primary operations");

assert.match(operations, /title: copy\.archiveManagementIntegrityTitle/, "archive integrity must be a visible product row");
assert.match(operations, /onClick=\{\(\) => openIntegrityDialog\(\)\}/, "archive findings must open the complete integrity flow");
assert.match(page, /\/storage\/integrity\/scans\/\$\{encodeURIComponent\(scanId\)\}\/findings\?\$\{query\}/, "integrity findings are loaded through the bounded filtered endpoint");
assert.match(page, /limit: "50"/);
assert.match(page, /archiveIntegrityFindingPresentation/, "problem findings use sanitized presentation fields");
assert.match(page, /archiveIntegrityActionContract/, "problem findings expose only typed executable actions");
assert.match(page, /copy\[row\.noActionLabelKey\] \|\| copy\.integrityNoActionUnavailable/, "problem viewer must show a localized reason when no action is available");
assert.equal((i18n.match(/integrityNoActionUnavailable:/g) || []).length, 3, "problem no-action reasons support all three locales");
assert.doesNotMatch(operations, /statusLabel\((reconciliationScenario|retentionScenario|migrationScenario)\.status/, "primary rows must not use legacy generic preview-ready statuses");

assert.match(page, /rootProblemLabel\(root, copy, language\)/);
assert.match(page, /root\.recording_access \|\| \(root\.write_access_state === "available" \? "ready" : "unavailable"\)/);
assert.match(page, /onClick=\{\(\) => showRootProblems\(root\)\}/, "root problem status opens a details dialog");
assert.match(page, /root\.segments_count \?\? "—"/, "root row preserves a real zero and does not invent a count when it is unknown");
assert.doesNotMatch(page, /if \(root\.is_available === true\) return copy\.available/, "problem column must not show green availability as no-problem state");
const rootProblemCode = page.slice(page.indexOf("function rootHasProblems"), page.indexOf("function compactAccessLabel"));
assert.doesNotMatch(rootProblemCode, /missing_file_count/, "root health must not treat archive content missing files as archive root access problems");
assert.doesNotMatch(page, /className="storageOpsRootActivateButton"/, "a writable archive folder requires no manual activation");
assert.match(page, /storageOpsRootDeleteButton/, "archive folders have the same compact remove action");
assert.match(page, /function TrashIcon\(\)/, "archive root delete action must use the same trash icon pattern as Recordings");
assert.match(page, /storageOpsRootDeleteCell/, "archive root delete action must live in its own root-row column");
assert.match(page, /disabled=\{readiness === "removing" \|\| awaitingAttachment \|\| !!rootAction[\s\S]*?!manageCamerasPermission\.allowed\}/);
assert.match(page, /<ArchiveRootRemovalDialog rootId=\{rootRemoval\}/, "normal removal opens the choose/move/confirm workflow");
assert.match(removal, /if \(!move && recordingCount && !confirming\) \{\s*setConfirming\(true\);\s*return;/);
assert.match(removal, /request_id: requestId\.current, scope_hash: preview\.scope_hash/);
assert.match(removal, /target_root_id: needsTarget \? target : null,\s*mode: move \? "move" : "delete", confirm_delete: confirming/);
assert.match(removal, /copy\.warning\(formatCount\(recordingCount\)\)/);
assert.doesNotMatch(removal, /window\.confirm/);
assert.match(page, /deleteRoot\(root\.id, newStorageOperationId\("archive-root-delete"\)\)/, "partial cleanup retry keeps its own idempotent flow");
assert.match(page, /operation_id: operationId \|\| null/, "archive root delete must send its stable operation identity");
assert.match(page, /<Badge label=\{archiveCopy\[readiness\]\}/, "root row shows its recording readiness instead of active/inactive");
assert.doesNotMatch(page, /<span>\{copy\.active\}<\/span>/);
assert.doesNotMatch(page, /storageOpsDeleteIcon|>×<\/span>/, "archive root delete action must not use a raw x icon");
const rootActionFlow = page.slice(page.indexOf("function requestDeleteRoot"), page.indexOf("async function deleteRoot"));
assert.doesNotMatch(rootActionFlow, /window\.confirm/, "storage root destructive/switch actions must use product dialogs, not browser confirm");
assert.doesNotMatch(page, /storageOpsRootManageList|storageOpsRootManageRow/, "duplicate archive root management list must not remain under the add section");
assert.match(page, /<summary>[\s\S]*\{copy\.addArchiveRoot\}[\s\S]*storageOpsDiscoveryStatus[\s\S]*<\/summary>/, "advanced section header must remain dedicated to add-root and its discovery status");
assert.doesNotMatch(page, /<table className="storageOpsTable storageOpsTable-compact">[\s\S]*copy\.archiveLocation/, "archive root management must not render the old cramped table");

assert.doesNotMatch(
  page,
  /storageOpsArchiveSummary|copy\.archiveRootLocation|copy\.accessRights/,
  "primary archive block must not duplicate root location or access summary rows"
);

assert.match(i18n, /segments: "Файлы"/, "RU storage label must be Files, not Segments");
assert.match(i18n, /segments: "Files"/, "EN storage label must be Files");
assert.doesNotMatch(i18n, /segments: "Сегменты"/, "RU UI must not expose Segments on storage page");
assert.match(i18n, /noReasons: "Нет"/, "empty root problem state must be short");
assert.doesNotMatch(i18n, /Нет активных причин или блокеров/, "empty problem state must not expose blocker jargon");
assert.match(i18n, /остановит активные записи/, "root switch copy must explain that active recordings are stopped first");
assert.match(i18n, /автоматически запустит остановленные камеры обратно/, "root switch copy must promise automatic recording restore");
assert.match(i18n, /Вы точно желаете удалить пустой корень архива/, "empty root delete confirmation must be explicit");
assert.match(i18n, /Вы точно желаете удалить корень архива и все его записи/, "non-empty root delete confirmation must mention recordings");
assert.match(i18n, /archiveProblemsFound: "Найдено: \{count\}"/);
assert.match(i18n, /problemManualReview: "Требуется ручная проверка"/);
assert.match(i18n, /retentionAutomaticStatus: "Применяется автоматически"/);

assert.match(css, /storageOpsRootForm-product/, "root selection form must have compact product styling");
assert.match(css, /storageOpsRootActionsCell/, "root actions must be a compact icon cell");
assert.match(css, /storageOpsRootDeleteCell/, "root delete action must have a separate compact column");
assert.match(page, /storageOpsRootPath[\s\S]*storageOpsRootDeleteCell[\s\S]*archiveCopy\.stateTitle/, "remove icon occupies a compact cell between archive path and readiness");
assert.match(css, /\.storageOpsRootListRow\s*\{[\s\S]*grid-template-columns:\s*minmax\([^;]+\)\s+36px/, "root grid must reserve a compact delete icon column after archive path");
assert.match(css, /storageOpsTrashIcon/, "root delete action must style the trash SVG icon");
assert.match(css, /storageOpsBadgeButton/, "problem yes badge must be clickable without becoming a large button");
assert.match(css, /storageOpsProblemList/, "problem categories must have dedicated compact styling");
