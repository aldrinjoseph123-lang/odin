// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest"
import { cleanup, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter } from "react-router-dom"
import * as api from "@/lib/api"
import { GenerativeBlocks } from "./GenerativeBlocks"

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  addTask: vi.fn(async () => ({ ok: true as const, id: 1 })),
  saveRaid: vi.fn(async () => ({ ok: true as const, id: 2 })),
}))

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe("GenerativeBlocks", () => {
  it("renders KPI strip, rollout table, risk list, CTA link, and executes action cards only on click", async () => {
    render(
      <MemoryRouter>
        <GenerativeBlocks
          blocks={[
            { kind: "kpi_strip", title: "Snapshot", kpis: [{ label: "Off track", value: "1", tone: "bad" }] },
            { kind: "rollout_table", title: "Rollouts", rows: [{ n: 1, id: 10, name: "Firewall refresh", client: "Acme", rag: "red", stage: "Deployment", owner: "Sam", target: "10 Oct 2026", days_late: 12, open_tasks: 4, href: "/projects/10" }] },
            { kind: "risk_list", title: "Risks", items: [{ text: "Waiting on shipment", name: "Firewall refresh", href: "/projects/10#raid" }] },
            { kind: "cta_link", title: "", label: "View all rollouts", href: "/projects" },
          ]}
          actions={[
            { kind: "add_task", project_id: 10, project_name: "Firewall refresh", href: "/projects/10", title: "Confirm ETA", stage: "Deployment", raid_kind: "risk", impact: "medium", detail: "Check carrier" },
            { kind: "add_raid", project_id: 10, project_name: "Firewall refresh", href: "/projects/10", title: "Late hardware", stage: "Deployment", raid_kind: "blocker", impact: "high", detail: "Carrier delay" },
          ]}
        />
      </MemoryRouter>,
    )
    expect(screen.getByText("Off track")).toBeInTheDocument()
    expect(screen.getByText("Waiting on shipment")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "View all rollouts" })).toHaveAttribute("href", "/projects")
    expect(api.addTask).not.toHaveBeenCalled()
    expect(api.saveRaid).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole("button", { name: "Create task" }))
    expect(api.addTask).toHaveBeenCalledWith(10, { title: "Confirm ETA", stage: "Deployment" })
    expect(await screen.findByText("Task created")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Log RAID item" }))
    expect(api.saveRaid).toHaveBeenCalledWith(10, { kind: "blocker", title: "Late hardware", impact: "high", detail: "Carrier delay" })
    expect(await screen.findByText("RAID item logged")).toBeInTheDocument()
  })
})
