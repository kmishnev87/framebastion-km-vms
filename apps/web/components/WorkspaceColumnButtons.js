"use client";

import { isWorkspaceGridMode } from "../lib/workspaceEqualGrid";
import { useI18n } from "../lib/i18n";

const COLUMN_MODES = ["grid-2", "grid-3"];

export default function WorkspaceColumnButtons({ mode, onSelect, buttonClass, disabled }) {
  const { t } = useI18n();
  if (!isWorkspaceGridMode(mode)) return null;
  return COLUMN_MODES.map((value, index) => {
    const columns = index + 2;
    const label = t("liveWorkspace.gridColumns" + columns);
    return <button key={value} type="button" className={`${buttonClass} workspaceColumnButton`}
      data-workspace-column-choice={columns} title={label} aria-label={label}
      aria-pressed={mode === value} disabled={disabled} onClick={() => onSelect(value)}>
      <span aria-hidden="true">{columns}×Х</span>
    </button>;
  });
}
