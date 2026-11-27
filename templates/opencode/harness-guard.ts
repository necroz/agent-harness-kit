// harness-kit: сторож перед вызовом инструмента (OpenCode V2). Ставит `harness-kit install --agent opencode`.
// Событие уходит в `harness-kit guard --agent opencode`; запрет — исключение, вызов не выполняется.
import { Plugin } from "@opencode/plugin"
import { spawnSync } from "node:child_process"

const KIT = "{kit}/bin/harness-kit"

export default Plugin.define({
  id: "harness-kit.guard",
  async setup(ctx) {
    ctx.tool.hook("execute.before", async (event) => {
      const input = JSON.stringify({
        tool: event.tool,
        args: event.input,
        directory: ctx.location.directory,
      })
      const done = spawnSync("python3", ["-I", KIT, "guard", "--agent", "opencode"], { input, encoding: "utf8", timeout: 10000 })
      if (done.error || done.status !== 0) {
        throw new Error(`[harness-kit] сторож не ответил (${done.error?.message ?? done.status}); вызов отклонён`)
      }
      if (done.stdout.trim()) {
        const reason = JSON.parse(done.stdout).hookSpecificOutput?.permissionDecisionReason
        throw new Error(reason ?? "[harness-kit] вызов отклонён")
      }
    })
  },
})
