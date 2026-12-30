## Keep the Vibe workspace branch attached

In a Vibe Kanban task with `VK_WORKSPACE_ID` set, check the current branch of each managed repository before changing Git state. Keep that branch attached to its workspace checkout so the next chat message can resume there. Commit the task there when appropriate. For integration, promotion or a separate feature branch, use a separate worktree within the task’s authorized scope and storage rules. Leave the managed checkout and its Git registration in place.

If the operator explicitly requests a workspace branch change, use Vibe’s branch controls where applicable and verify the recorded branch matches Git before handing back. Preserve uncommitted files, drafts and other owners. If the branch was already mismatched, report the mismatch and use Vibe’s verified recovery path. Never reset, clean, stash, force-move a ref or edit the Vibe database to make a checkout check pass.
