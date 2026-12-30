// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest"
import { clearDrafts, installDrafts, restoreDrafts, stashDrafts } from "./drafts"

vi.mock("@/lib/toast", () => ({ toast: vi.fn() }))

const ME = 7
const kept = () => JSON.parse(sessionStorage.getItem("odin.drafts")!)

describe("drafts", () => {
  // installDrafts on an empty page with no stash: it only says who is signed in
  beforeEach(() => { sessionStorage.clear(); document.body.innerHTML = ""; installDrafts(ME) })

  it("stashes typed words on a sign-out and gives them back to the same fields, through an input event", () => {
    document.body.innerHTML = `<form><textarea name="note">half a note</textarea><input type="text" id="title" value="Site B"><input aria-label="Add a note" value="untyped input"><input type="password" value="secret"><input type="text" name="code" autocomplete="one-time-code" value="123456"><input type="text" name="empty" value=""></form>`
    stashDrafts()
    expect(kept().values).toEqual({ note: "half a note", title: "Site B", "Add a note": "untyped input" })   // never the password or a one-time code, never an empty field
    expect(kept().user).toBe(ME)

    document.body.innerHTML = `<form><textarea name="note"></textarea><input type="text" id="title"><input aria-label="Add a note"></form>`
    const seen: string[] = []
    document.addEventListener("input", (e) => seen.push((e.target as HTMLTextAreaElement).value))
    expect(restoreDrafts()).toBe(true)
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("half a note")
    expect(seen).toEqual(["half a note", "Site B", "untyped input"])
    expect(sessionStorage.getItem("odin.drafts")).toBeNull()   // used up
  })

  it("keeps the stash for fields that have not rendered yet and across the sign-in page, and drops it after an hour", () => {
    document.body.innerHTML = `<textarea name="a">A</textarea><textarea name="b">B</textarea>`
    stashDrafts()
    document.body.innerHTML = `<textarea name="a"></textarea>`
    expect(restoreDrafts()).toBe(false)
    expect(kept().values).toEqual({ b: "B" })
    const here = location.pathname
    history.pushState({}, "", "/login")   // the way back passes through the sign-in page
    document.body.innerHTML = `<textarea name="b"></textarea>`
    expect(restoreDrafts()).toBe(true)
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("")   // not this page's words
    expect(kept().values).toEqual({ b: "B" })
    history.pushState({}, "", here)

    sessionStorage.setItem("odin.drafts", JSON.stringify({ ...kept(), at: Date.now() - 2 * 60 * 60 * 1000 }))
    document.body.innerHTML = `<textarea name="b"></textarea>`
    expect(restoreDrafts()).toBe(true)
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("")
    expect(sessionStorage.getItem("odin.drafts")).toBeNull()
  })

  it("installDrafts waits for the field to appear", async () => {
    sessionStorage.setItem("odin.drafts", JSON.stringify({ at: Date.now(), path: location.pathname, user: ME, values: { note: "later" } }))
    installDrafts(ME)
    document.body.innerHTML = `<textarea name="note"></textarea>`
    await new Promise((r) => setTimeout(r, 0))   // the observer runs as a microtask
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("later")
  })

  it("the words go back only to the person who typed them (security audit, 9 Nov 2026)", async () => {
    document.body.innerHTML = `<textarea name="note">mine alone</textarea>`
    stashDrafts()
    document.body.innerHTML = `<textarea name="note"></textarea>`
    installDrafts(ME + 1)   // someone else signs in on this tab, on this page
    await new Promise((r) => setTimeout(r, 0))
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("")
    expect(sessionStorage.getItem("odin.drafts")).toBeNull()   // deleted, not kept for later

    sessionStorage.setItem("odin.drafts", JSON.stringify({ at: Date.now(), path: location.pathname, values: { note: "from before the fix" } }))
    installDrafts(ME)   // a stash with no owner (written by 2.1.0) is nobody's
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("")
    expect(sessionStorage.getItem("odin.drafts")).toBeNull()
  })

  it("a chosen sign-out clears the stash", () => {
    document.body.innerHTML = `<textarea name="note">typed</textarea>`
    stashDrafts()
    expect(sessionStorage.getItem("odin.drafts")).not.toBeNull()
    clearDrafts()
    expect(sessionStorage.getItem("odin.drafts")).toBeNull()
  })
})
