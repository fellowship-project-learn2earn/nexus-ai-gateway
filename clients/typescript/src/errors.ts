/**
 * Error hierarchy, the same as the Python SDK's:
 *
 *     BaalebosError
 *     ├── BaalebosConfigError            bad configuration (a malformed URL, an unknown apiStyle, ...)
 *     ├── BaalebosStructuredOutputError  chatJson() could not get a valid JSON object
 *     └── BaalebosAPIError               the gateway answered with an error status (.status)
 *         ├── BaalebosConnectionError      the request never got an answer (DNS, refused, timeout); .status is 0
 *         ├── BaalebosAuthError            401: bad or missing key
 *         ├── BaalebosRateLimitError       429: a daily limit was reached
 *         ├── BaalebosRequestError         400/404/413/422: the request itself was invalid (e.g. an unknown model)
 *         └── BaalebosUnavailableError     404/5xx: the gateway is down or every provider failed
 *
 * One difference from Python, kept for 1.0 compatibility: network failures are a BaalebosAPIError with
 * status 0 (1.0 threw exactly that), so existing `catch (e) { if (e instanceof BaalebosAPIError) ... }` code
 * still catches them.
 */

export class BaalebosError extends Error {
  constructor(message: string) {
    super(message);
    this.name = new.target.name;
    Object.setPrototypeOf(this, new.target.prototype); // instanceof works even when compiled to ES5
  }
}

export class BaalebosConfigError extends BaalebosError {}

export class BaalebosStructuredOutputError extends BaalebosError {}

export class BaalebosAPIError extends BaalebosError {
  /** The HTTP status, or 0 when no response arrived at all. */
  readonly status: number;
  /** The machine-readable code from a /v1 error object (e.g. 'unsupported_feature', 'model_not_found'), if any. */
  readonly code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.status = status;
    if (code) this.code = code;
  }
  /** The same value as `status`, under the Python SDK's name. */
  get statusCode(): number {
    return this.status;
  }
}

export class BaalebosConnectionError extends BaalebosAPIError {
  constructor(message: string) {
    super(message, 0);
  }
}

export class BaalebosAuthError extends BaalebosAPIError {}

export class BaalebosRateLimitError extends BaalebosAPIError {}

export class BaalebosRequestError extends BaalebosAPIError {}

export class BaalebosUnavailableError extends BaalebosAPIError {}

/** A short, human reason for a fetch failure (the raw error chain is noisy). */
export function describeNetworkError(err: unknown): string {
  const e = err as { name?: string; message?: string; cause?: { code?: string; message?: string } } | undefined;
  const code = e?.cause?.code ?? '';
  if (/TIMEDOUT/i.test(code) || e?.name === 'TimeoutError') return 'the request timed out';
  if (/^(ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ECONNRESET|EHOSTUNREACH|ENETUNREACH)$/.test(code) || /CERT|TLS|SSL/.test(code)) {
    return 'could not connect (is the URL right and the service up?)';
  }
  return String(e?.cause?.message || e?.message || err).slice(0, 120);
}
