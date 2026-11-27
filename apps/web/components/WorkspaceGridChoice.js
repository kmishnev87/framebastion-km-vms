"use client";

import { OperationDialog } from "./OperationFeedback";
import { useI18n } from "../lib/i18n";
import { MAX_WORKSPACE_CAMERAS } from "../lib/workspaceEqualGrid";

export function workspaceLayoutNotice(t, reason) {
  const key = reason === "limit" ? "workspaceLimit" : reason === "error" ? "frameSolveError" : "frameSolveTimeout";
  return { id: `workspace-layout-${reason}-${Date.now()}`,
    title: t("liveWorkspace." + key, { count: MAX_WORKSPACE_CAMERAS }), tone: "warning" };
}

export default function WorkspaceGridChoice({ choice, dismiss }) {
  const { t } = useI18n();
  return <OperationDialog onClose={dismiss} dialog={choice ? {
    id: "workspace-grid-choice",
    presentation: "compact-confirmation",
    tone: "info",
    title: t("liveWorkspace.gridChoiceTitle"),
    message: choice.kind === "all" ? t("liveWorkspace.gridChoiceAll")
      : t("liveWorkspace.gridChoiceTimeout", { count: choice.count }),
    confirmLabel: t("liveWorkspace.gridChoiceConfirm"),
    cancelLabel: t("liveWorkspace.gridChoiceCancel"),
    onConfirm: choice.accept,
  } : null} />;
}
