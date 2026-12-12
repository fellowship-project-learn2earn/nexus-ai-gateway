/**
 * Where the auto-registered key and the "this gateway has no /v1" note are kept.
 *
 * In Node.js both live in the same files as the Python SDK's, so one machine has one key whichever SDK
 * registered it:
 *   <config>/credentials.json   {"api_key": "..."}   (mode 0600)
 *   <config>/endpoints.json     {"<base url>": {"style": "legacy", "checked": <unix seconds>}}
 * where <config> is $BAALEBOS_CONFIG_DIR, or ~/.config/baalebos_ai.
 *
 * In browsers (no file system) both are kept in memory for the page's lifetime. Pass your own KeyStore to
 * keep the key elsewhere, e.g. localStorage.
 */

/** Keeps the auto-registered key. Called synchronously; failures to save are not fatal. */
export interface KeyStore {
  load(): string | undefined;
  save(apiKey: string): void;
  forget(): void;
}

/** Remembers gateways that turned out to have no /v1 route, so later runs skip the probe. */
export interface EndpointCache {
  isLegacy(base: string): boolean;
  rememberLegacy(base: string): void;
}

export const ENDPOINT_CACHE_TTL_S = 24 * 3600;

type Fs = typeof import('fs');
type Path = typeof import('path');
type Os = typeof import('os');

/** A Node built-in module, or undefined outside Node. Bundlers for the browser see no static import. */
function nodeModule<T>(name: string): T | undefined {
  const proc = (globalThis as { process?: { versions?: { node?: string }; getBuiltinModule?: (n: string) => unknown } })
    .process;
  if (!proc?.versions?.node) return undefined;
  try {
    if (typeof proc.getBuiltinModule === 'function') return proc.getBuiltinModule(name) as T;
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    return typeof require === 'function' ? (require(name) as T) : undefined;
  } catch {
    return undefined;
  }
}

export function readEnv(name: string): string | undefined {
  const proc = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process;
  const value = proc?.env?.[name];
  return value ? value : undefined;
}

/** The config directory, or undefined outside Node. */
export function configDir(): string | undefined {
  const path = nodeModule<Path>('path');
  const os = nodeModule<Os>('os');
  if (!path || !os) return undefined;
  return readEnv('BAALEBOS_CONFIG_DIR') ?? path.join(os.homedir(), '.config', 'baalebos_ai');
}

function readJson(file: string): unknown {
  const fs = nodeModule<Fs>('fs');
  try {
    return fs ? JSON.parse(fs.readFileSync(file, 'utf8')) : undefined;
  } catch {
    return undefined;
  }
}

function writeJson(file: string, value: unknown, mode?: number): void {
  const fs = nodeModule<Fs>('fs');
  const path = nodeModule<Path>('path');
  if (!fs || !path) return;
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(value), mode === undefined ? undefined : { mode });
  if (mode !== undefined) {
    try {
      fs.chmodSync(file, mode); // writeFileSync's mode only applies to a new file
    } catch {
      /* best effort on platforms with other permission models */
    }
  }
}

export class MemoryKeyStore implements KeyStore {
  private key?: string;
  load(): string | undefined {
    return this.key;
  }
  save(apiKey: string): void {
    this.key = apiKey;
  }
  forget(): void {
    this.key = undefined;
  }
}

/** credentials.json in the config directory, shared with the Python SDK. */
export class FileKeyStore implements KeyStore {
  constructor(readonly file: string) {}
  load(): string | undefined {
    const data = readJson(this.file) as { api_key?: unknown } | undefined;
    return typeof data?.api_key === 'string' && data.api_key ? data.api_key : undefined;
  }
  save(apiKey: string): void {
    writeJson(this.file, { api_key: apiKey }, 0o600); // holds a real credential: owner-only
  }
  forget(): void {
    try {
      nodeModule<Fs>('fs')?.unlinkSync(this.file);
    } catch {
      /* already gone */
    }
  }
}

export class MemoryEndpointCache implements EndpointCache {
  private legacy = new Map<string, number>();
  isLegacy(base: string): boolean {
    const at = this.legacy.get(base);
    return at !== undefined && Date.now() / 1000 - at < ENDPOINT_CACHE_TTL_S;
  }
  rememberLegacy(base: string): void {
    this.legacy.set(base, Date.now() / 1000);
  }
}

/** endpoints.json in the config directory, shared with the Python SDK. */
export class FileEndpointCache implements EndpointCache {
  constructor(readonly file: string) {}
  isLegacy(base: string): boolean {
    const entry = (readJson(this.file) as Record<string, { style?: string; checked?: number }> | undefined)?.[base];
    return entry?.style === 'legacy' && Date.now() / 1000 - Number(entry.checked ?? 0) < ENDPOINT_CACHE_TTL_S;
  }
  rememberLegacy(base: string): void {
    try {
      const current = readJson(this.file);
      const cache = current && typeof current === 'object' && !Array.isArray(current) ? current : {};
      writeJson(this.file, { ...(cache as object), [base]: { style: 'legacy', checked: Date.now() / 1000 } });
    } catch {
      /* only an optimisation: the next run probes /v1 again */
    }
  }
}

// One of each per page in browsers, so several clients share a registered key.
const pageKeys = new MemoryKeyStore();
const pageEndpoints = new MemoryEndpointCache();

export function defaultKeyStore(): KeyStore {
  const dir = configDir();
  const path = nodeModule<Path>('path');
  return dir && path ? new FileKeyStore(path.join(dir, 'credentials.json')) : pageKeys;
}

export function defaultEndpointCache(): EndpointCache {
  const dir = configDir();
  const path = nodeModule<Path>('path');
  return dir && path ? new FileEndpointCache(path.join(dir, 'endpoints.json')) : pageEndpoints;
}
