/**
 * Adapter registry, the single place a chat platform is wired in. Adding an
 * integration is one entry here plus its switch in the config's `adapters`,
 * the turn handler and webhook mounting are generic.
 */

import { createTeamsAdapter } from "@chat-adapter/teams";
import type { Adapter } from "chat";

import { type BridgeConfig, isLoopback } from "./config.js";

interface AdapterSpec {
  /** Construct the adapter; may be async (e.g. a dynamic import). */
  create(cfg: BridgeConfig): Adapter | Promise<Adapter>;
  /** Whether the bot answers a message, given its platform payload, asked only of one the adapter has authenticated. */
  readonly admits: (cfg: BridgeConfig, raw: unknown) => boolean;
  /** Whether the webhook takes a request at all, before the adapter reads it, every request if absent. */
  readonly accepts?: (request: Request) => boolean;
}

/** Whether a URL, or a Host header prefixed with a scheme, names a loopback host. */
function loopbackUrl(value: string): boolean {
  return URL.canParse(value) && isLoopback(new URL(value).hostname);
}

/**
 * Whether a request comes from a browser or client on this machine: its Host is a loopback name,
 * which DNS rebinding cannot forge, and its Origin, if any, too, which another site's page cannot forge.
 */
export function fromLoopback(request: Request): boolean {
  const host = request.headers.get("host");
  const origin = request.headers.get("origin");

  return host !== null && loopbackUrl(`http://${host}`) && (origin === null || loopbackUrl(origin));
}

interface TeamsActivity {
  conversation?: { tenantId?: unknown };
  channelData?: { tenant?: { id?: unknown } };
}

/** The tenant a Teams activity comes from, where the Teams adapter reads it too. */
export function teamsTenant(raw: unknown): string | undefined {
  const activity = (typeof raw === "object" && raw !== null ? raw : {}) as TeamsActivity;
  const tenant = activity.conversation?.tenantId ?? activity.channelData?.tenant?.id;

  return typeof tenant === "string" ? tenant : undefined;
}

export const ADAPTER_REGISTRY: Record<keyof BridgeConfig["adapters"], AdapterSpec> = {
  teams: {
    create: ({ oidc, teams, botUserName }) => {
      // Teams users must reach hivegent as the service principal and only from the operator's tenants.
      if (!oidc) {
        throw new Error("The Teams adapter needs `oidc`, the service client of hivegent");
      }

      if (!teams) {
        throw new Error("The Teams adapter needs `teams`, its app and the tenant ids it answers");
      }

      return createTeamsAdapter({
        appType: "SingleTenant",
        appId: teams.appId,
        appPassword: teams.appPassword,
        appTenantId: teams.tenantId,
        userName: botUserName,
      });
    },
    admits: (cfg, raw) => {
      const tenant = teamsTenant(raw);

      return tenant !== undefined && (cfg.teams?.allowedTenants.includes(tenant) ?? false);
    },
  },
  web: {
    // Dev-only browser debug adapter, the dynamic import keeps its client-framework
    // peers out of the production dependency graph.
    // Unauthenticated, so the config allows it only without `oidc`, where the bot holds no credentials.
    create: async (cfg) => {
      const { createWebAdapter } = await import("@chat-adapter/web");
      return createWebAdapter({ userName: cfg.botUserName, getUser: () => ({ id: "dev" }) });
    },
    admits: () => true,
    accepts: fromLoopback,
  },
};

const SPECS = new Map<string, AdapterSpec>(Object.entries(ADAPTER_REGISTRY));

/** Whether the webhook of the adapter named *adapter* takes *request*, none of an unknown adapter. */
export function accepts(adapter: string, request: Request): boolean {
  const spec = SPECS.get(adapter);

  return spec !== undefined && (spec.accepts?.(request) ?? true);
}

/** Whether the bot answers *raw*, a message the adapter named *adapter* received, none of an unknown adapter. */
export function admits(cfg: BridgeConfig, adapter: string, raw: unknown): boolean {
  return SPECS.get(adapter)?.admits(cfg, raw) ?? false;
}

export async function buildAdapters(cfg: BridgeConfig): Promise<Record<string, Adapter>> {
  const enabled: Partial<Record<string, boolean>> = cfg.adapters;
  const built = await Promise.all(
    Object.entries(ADAPTER_REGISTRY)
      .filter(([name]) => enabled[name])
      .map(async ([name, spec]) => [name, await spec.create(cfg)] as const),
  );

  return Object.fromEntries(built);
}
