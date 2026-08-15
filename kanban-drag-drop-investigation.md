# Drag‑and‑Drop Investigation for Kanban Task t_899197cc

## Overview
This document records the findings from investigating the drag‑and‑drop functionality in the Kanban dashboard plugin, focusing on the `draggingTaskId` variable and related handlers.

## Key State Variable
```javascript
const [draggingTaskId, setDraggingTaskId] = useState(null);
```
- Tracks the ID of the task currently being dragged.
- Initialized to `null` when no drag is active.

## Drag‑End Handler
```javascript
const handleDragEnd = useCallback(function () { setDraggingTaskId(null); }, []);
```
- Resets `draggingTaskId` to `null` when a drag operation finishes.
- Used as the `onDragEnd` prop for column components to clear drag state.

## Integration Points
- The `draggingTaskId` value is passed as a prop to columns that render the drop zones, enabling conditional styling (e.g., `hermes-kanban-trash--active` class).
- A derived `draggingSource` boolean checks whether the drag originates from a multi‑selected set of tasks:
  ```javascript
  draggingSource: props.draggingTaskId && 
                  props.selectedIds.has(props.draggingTaskId) && 
                  props.selectedIds.size > 1
  ```
- Columns listen for the custom event `hermes-kanban:drop` to move tasks between status columns; after the drop, `handleDragEnd` is automatically invoked to clean up state.

## Flow Summary
1. **DragStart** (provided by parent) → `setDraggingTaskId(taskId)` stores the source ID.  
2. **DragOver/Drop** → target column updates board state, moving the task to a new status.  
3. **DragEnd** → `handleDragEnd` resets `draggingTaskId`, clears UI highlights, and prepares for subsequent drags.

## Relevant Code Excerpts
| Line | Content |
|------|---------|
| ~539 | `const [draggingTaskId, setDraggingTaskId] = useState(null);` |
| 540 | `const handleDragEnd = useCallback(function () { setDraggingTaskId(null); }, []);` |
| 1105 | `onDragEnd: handleDragEnd,` |
| ~2528 | Secondary component defines identical `handleDragEnd` handler. |
| ~539‑544 | Conditional class binding: `draggingTaskId ? "hermes-kanban-trash--active" : ""`. |
| ~2528‑2535 | `draggingSource` calculation logic. |

## Recommendations
- **Documentation** – Keep this file as the canonical reference for future maintenance of drag‑and‑drop behavior.
- **Styling** – Any UI changes that depend on drag feedback should continue to use `draggingTaskId` to apply the `hermes-kanban-trash--active` class.
- **Multi‑selection** – The `draggingSource` flag can be reused to enable bulk‑move features.

*Prepared by the Hermes kanban worker for task t_899197cc.*