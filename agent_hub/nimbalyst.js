async (input) => {
  // TASK-047. Shared by route-tasks.zsh and route-tasks.ps1, evaluated in the Nimbalyst main window.
  // It touches only the selected session's own queue and returns facts about that one item.
  const api = window.electronAPI
  const view = await api.getInitialState()
  const open = !!view && view.mode === 'workspace' &&
    [view.workspacePath, view.activeWorkspacePath, ...(view.openProjectPaths || [])].includes(input.workspace)
  if (input.op !== 'queue' || !open) return { window: open }
  // Marked as a message from an agent, the same way Nimbalyst marks prompts between its own sessions.
  // It never counts as a human reply or consent.
  const context = { promptProvenance: { actor: 'agent', origin: 'session-orchestration', messageKind: 'instruction' } }
  const created = await api.invoke('ai:createQueuedPrompt', input.nid, input.prompt, [], context)
  const qid = created && typeof created.id === 'string' ? created.id : ''
  const pending = await api.invoke('ai:listPendingPrompts', input.nid)
  const index = Array.isArray(pending) ? pending.findIndex((item) => item.id === qid) : -1
  // Check the live state again right before waking. Unknown never counts as free.
  const live = await api.sessionState.getSessionState(input.nid)
  const active = await api.sessionState.isSessionActive(input.nid)
  const known = !!live && live.success === true && !!active && active.success === true
  const state = known ? live.state : undefined
  const free = known && (state
    ? state.status === 'idle' && !state.isStreaming
    : active.isActive === false && input.stored === 'idle')
  let triggered = false
  // A busy session or an open question keeps the item queued. Nimbalyst runs it after that turn.
  if (index >= 0 && free) {
    const run = await api.invoke('ai:triggerQueueProcessing', input.nid, input.workspace, 'meta-agent')
    triggered = !!run && run.processed === true
  }
  return { window: true, queued: !!qid, qid, first: index === 0, idle: free, triggered }
}
