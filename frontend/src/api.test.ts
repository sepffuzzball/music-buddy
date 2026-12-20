import { describe, expect, it, vi } from "vitest"

import { ApiError, createApiClient, type Session, type Transport } from "@/api"
import { createFakeTransport, type KeyValueStore } from "@/demo"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

const session = (over: Partial<Session> = {}): Session => ({
  user: null,
  csrf: "token-123",
  demo: false,
  bootstrap: false,
  ...over,
})

const jsonResponse = (status: number, body?: unknown) =>
  new Response(body === undefined ? null : JSON.stringify(body), { status })

describe("api client", () => {
  it("sends the CSRF token on mutations only, after the session is loaded", async () => {
    const transport = vi.fn<Transport>(async (path) =>
      path === "/api/session" ? jsonResponse(200, session()) : jsonResponse(204)
    )
    const api = createApiClient(transport)

    await api.session()
    await api.setTheme("light")
    await api.logout()

    const [getCall, patchCall, postCall] = transport.mock.calls
    expect(new Headers(getCall![1].headers).get("X-CSRF-Token")).toBeNull()
    expect(patchCall![0]).toBe("/api/me/theme")
    expect(patchCall![1].method).toBe("PATCH")
    expect(new Headers(patchCall![1].headers).get("X-CSRF-Token")).toBe(
      "token-123"
    )
    expect(JSON.parse(String(patchCall![1].body))).toEqual({ theme: "light" })
    expect(postCall![1].method).toBe("POST")
    expect(new Headers(postCall![1].headers).get("X-CSRF-Token")).toBe(
      "token-123"
    )
    expect(getCall![1].credentials).toBe("same-origin")
  })

  it("raises ApiError with the server's detail message", async () => {
    const api = createApiClient(async () =>
      jsonResponse(403, { detail: "Admins only" })
    )
    await expect(api.users()).rejects.toEqual(new ApiError(403, "Admins only"))
  })

  it("falls back to the status when the error body is not JSON", async () => {
    const api = createApiClient(
      async () =>
        new Response("<html>", { status: 502, statusText: "Bad Gateway" })
    )
    await expect(api.version()).rejects.toMatchObject({
      status: 502,
      message: "Bad Gateway",
    })
  })

  it("posts bootstrap credentials as JSON", async () => {
    const transport = vi.fn<Transport>(async () => jsonResponse(204))
    await createApiClient(transport).bootstrapLogin("admin", "pw")
    const [path, init] = transport.mock.calls[0]!
    expect(path).toBe("/api/auth/bootstrap")
    expect(JSON.parse(String(init.body))).toEqual({
      username: "admin",
      password: "pw",
    })
  })
})

describe("fake API (dev demo)", () => {
  const make = (scenario: "demo" | "empty" = "demo") => {
    const store = memoryStore()
    return {
      store,
      api: createApiClient(
        createFakeTransport({ store, scenario, latencyMs: 0 })
      ),
    }
  }

  it("starts signed in as the demo admin with demo content", async () => {
    const { api } = make()
    const s = await api.session()
    expect(s.demo).toBe(true)
    expect(s.user).toMatchObject({ role: "admin", theme: "dark" })
    expect((await api.version()).version).toMatch(/^\d+\.\d+\.\d+/)
    // Three people who sign in plus three Plex listening profiles.
    expect(await api.users()).toHaveLength(6)
  })

  it("can preview production empty states", async () => {
    const { api } = make("empty")
    expect((await api.session()).demo).toBe(false)
  })

  it("rejects mutations without the CSRF token", async () => {
    const transport = createFakeTransport({
      store: memoryStore(),
      latencyMs: 0,
    })
    const res = await transport("/api/auth/logout", { method: "POST" })
    expect(res.status).toBe(403)
  })

  it("signs out, rejects bad bootstrap credentials, then signs back in", async () => {
    const { api } = make()
    await api.session()
    await api.logout()
    expect((await api.session()).user).toBeNull()
    await expect(api.users()).rejects.toMatchObject({ status: 401 })
    await expect(api.bootstrapLogin("root", "x")).rejects.toMatchObject({
      status: 401,
    })
    await api.bootstrapLogin("admin", "secret")
    expect((await api.session()).user?.name).toBe("Alex Morgan")
  })

  it("returns a redirect URL for Plex sign-in", async () => {
    const { api } = make()
    await api.session()
    await api.logout()
    await api.session()
    expect(await api.plexLogin()).toEqual({ url: "/" })
    expect((await api.session()).user).not.toBeNull()
  })

  it("persists the theme per user and validates it", async () => {
    const { api } = make()
    await api.session()
    await api.setTheme("light")
    expect((await api.session()).user?.theme).toBe("light")
    await expect(
      api.setTheme("sepia" as unknown as "light")
    ).rejects.toMatchObject({ status: 422 })
  })
})
