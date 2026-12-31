---
name: checkpoint-recovery
description: Triage an interrupted coding-agent task with saved state. Use when deciding whether a checkpoint permits resume, when tool side effects may already have happened, or when verifying the result after recovery.
---

# Checkpoint recovery

1. Identify the task, its workspace, and the last durable checkpoint or recorded tool outcome. Check that the record belongs to the interrupted task. Keep the saved state intact throughout diagnosis.
2. Determine which actions are confirmed, pending, or uncertain. If a tool call might already have run, stop automatic resume. A missing result does not establish that a write, test, or external call never happened. Reconcile observed effects before considering any new action.
3. With a confirmed safe checkpoint and a compatible workspace and runtime, use the host's supported resume operation. Let the runtime validate identity, permissions, and policy. In CodePilot, use `resume_task(task_id)` with a fresh compatible runtime. Keep a rejected checkpoint for diagnosis and report the reason.
4. After recovery, inspect the actual changes and run the smallest relevant independent check. Report which effects were confirmed, which verification ran, and what remains unresolved.

If the host has no supported resume operation, use the available records to explain the last confirmed state and where work can safely restart.
