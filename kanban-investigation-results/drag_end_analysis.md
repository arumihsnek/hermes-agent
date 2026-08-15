# Investigation of Kanban Card Drag Deadlock

## Symptom
Kanban cards get stuck in a pending drag state when users attempt to move them. The UI shows the drag operation as incomplete and the card cannot be dropped.

## Expected behavior
Dragging a card should complete the drag operation, updating the card's position and clearing the drag state.

## Reproduction steps
1. Open the Kanban board.
2. Click and drag a card to another column.
3. Release the mouse button.
4. Observe that the card remains in a pending drag state and cannot be dropped.

## Evidence
- The file `node_modules/@nous-research/kanban-utils/drag_utils.js` contains a minimal `dragEnd` implementation that only logs a warning and returns a resolved promise, preventing proper cleanup of drag state.
- Earlier patches (`kanban-investigation-results/vite.config.patch`) mention restoring the `drag_end` helper that was omitted by a tightened regex in the bundler configuration.
- The `plugin_api.py` references a comment about a WebSocket upgrade to keep drag-handler listeners alive.

## Root cause hypothesis
The minimal `dragEnd` implementation fails to perform the necessary cleanup actions and does not properly resolve the drag promise, causing the drag state to remain pending. Bundler configurations may inadvertently omit the drag utilities, exacerbating the issue.

## Recommendation
Restore the full `drag_end` helper implementation that properly cleans up drag state and resolves the promise. Ensure that the drag utilities are included in the bundle and not excluded by configuration changes. Verify that WebSocket upgrade logic accommodates drag handlers.

## Files implicated
- `node_modules/@nous-research/kanban-utils/drag_utils.js`
- `plugins/kanban/dashboard/dist/index.js`
- `plugins/kanban/dashboard/dist/style.css`
- `kanban-investigation-results/vite.config.patch`

## Next steps
- Reproduce the drag operation in a test environment.
- Confirm that the drag state clears after implementing the proper `dragEnd` logic.
- Apply the recommended fix to restore the missing functionality.