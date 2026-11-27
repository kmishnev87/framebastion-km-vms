export default function FramePriorityButton({ name, selected, onToggle, t }) {
  const action = t(selected ? "liveWorkspace.framePriorityClear" : "liveWorkspace.framePrioritySet");
  return (
    <button
      type="button"
      className="workspaceFrameFlag"
      data-workspace-frame-priority="true"
      aria-label={`${t("liveWorkspace.framePriority")}: ${name}`}
      aria-pressed={selected}
      title={selected ? `${action}. ${t("liveWorkspace.framePriorityHint")}` : action}
      onPointerDown={event => event.stopPropagation()}
      onDoubleClick={event => event.stopPropagation()}
      onClick={onToggle}
    >
      <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.35"
        strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
        <path d="M3.5 14V2.25" />
        <path className="workspaceFrameFlagCloth" d="M3.5 3c3-2.1 5.5 2.1 9-.2v6.1c-3.5 2.3-6-.9-9 1.2z" />
      </svg>
    </button>
  );
}
