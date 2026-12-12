import { getAccessToken, withBearer } from '../auth/accessToken';
import type { HoldQuote } from '../types';

/** Browser deadlines end the wait, not a server-side transaction. */
export const REQUEST_TIMEOUT_MS = 55_000;

/**
 * A streamed call ends when nothing arrives for this long. The backend sends a keepalive every
 * 10 s, so a silent stream means the connection or the server is gone.
 */
export const STREAM_IDLE_TIMEOUT_MS = 30_000;

/** The longest a streamed call waits: under App Runner's 120 s limit on a whole request. */
export const STREAM_HARD_CAP_MS = 110_000;

interface Limits {
  /** Ends the wait after this long without `touch()`; unset means no idle timer. */
  idleMs?: number;
  capMs?: number;
}

function runWithLimits<T>(
  operation: (signal: AbortSignal, touch: () => void) => Promise<T>,
  signal: AbortSignal | undefined,
  { idleMs, capMs }: Limits,
  sessionSignal?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  return new Promise<T>((resolve, reject) => {
    const abort = () => controller.abort(signal?.reason);
    const end = () => controller.abort(sessionSignal?.reason);
    let idleTimer: ReturnType<typeof setTimeout> | undefined;
    const stop = (message: string) => () => controller.abort(new DOMException(message, 'TimeoutError'));
    const touch = () => {
      if (idleMs === undefined) return;
      clearTimeout(idleTimer);
      idleTimer = setTimeout(stop('The response went quiet.'), idleMs);
    };
    const finish = () => {
      clearTimeout(capTimer);
      clearTimeout(idleTimer);
      signal?.removeEventListener('abort', abort);
      sessionSignal?.removeEventListener('abort', end);
    };
    const capTimer = capMs === undefined ? undefined : setTimeout(stop('The response took too long.'), capMs);
    touch();
    controller.signal.addEventListener('abort', () => {
      finish();
      reject(controller.signal.reason ?? new DOMException('Stopped waiting.', 'AbortError'));
    }, { once: true });
    signal?.addEventListener('abort', abort, { once: true });
    sessionSignal?.addEventListener('abort', end, { once: true });
    if (sessionSignal?.aborted) { end(); return; }
    if (signal?.aborted) { abort(); return; }
    try {
      operation(controller.signal, touch).then(resolve, reject).finally(finish);
    } catch (error) {
      finish();
      reject(error);
    }
  });
}

export function runWithDeadline<T>(
  operation: (signal: AbortSignal) => Promise<T>,
  signal?: AbortSignal,
  timeoutMs = REQUEST_TIMEOUT_MS,
): Promise<T> {
  return runWithLimits(operation, signal, { capMs: timeoutMs });
}

/**
 * Waits for a call that streams. `touch` restarts the idle timer; the caller invokes it for
 * every chunk that arrives, keepalives included. The wait ends at the idle limit or the hard
 * cap, whichever comes first, with a TimeoutError.
 */
export function runWithStreamDeadline<T>(
  operation: (signal: AbortSignal, touch: () => void) => Promise<T>,
  signal?: AbortSignal,
  limits: Partial<Limits> = {},
): Promise<T> {
  return runWithLimits(operation, signal, {
    idleMs: limits.idleMs ?? STREAM_IDLE_TIMEOUT_MS,
    capMs: limits.capMs ?? STREAM_HARD_CAP_MS,
  });
}

/** What the page does when the API says the access token is no longer good. */
export interface UnauthorizedHandler {
  /** Stable for one sign-in, including its token refreshes. */
  getSessionSignal: () => AbortSignal;
  /** Gets a fresh access token; the session ends itself when the refresh is refused. */
  refresh: () => Promise<void>;
  /** Ends the session for good. */
  signOut: () => void;
}

export const SESSION_ENDED_MESSAGE = 'Your session ended. Sign in again.';

/** The body code of a 5xx the route itself worded (a hold or booking outcome). */
export const GOVERNED_WRITE_CODE = 'governed_write';

/**
 * The API answered with an error status. `worded` is true only for a well-formed server error
 * reply: a JSON object with a string `error` (and a string `code` when it has one), carrying a
 * 4xx status or, for a 5xx, the `governed_write` code. A proxy page, an empty body, JSON of any
 * other shape and a 5xx without that code leave it false; the message is then only a status.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly worded: boolean;
  /** The server's machine-readable error code, when the reply carried one. */
  readonly code?: string;

  constructor(message: string, status: number, worded = true, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.worded = worded;
    this.code = code;
  }
}

/** The `code` string of a server error body, or undefined when it has none. */
export function readErrorCode(body: unknown): string | undefined {
  const code = (body as { code?: unknown } | null)?.code;
  return typeof code === 'string' ? code : undefined;
}

export type QuoteReviewCode = 'price_changed' | 'quote_required';

/**
 * The backend refused a hold with 409 because the traveler has not approved its current terms.
 * No hold exists; `quote` carries the terms to show and approve.
 */
export class QuoteReviewRequired extends ApiError {
  readonly code: QuoteReviewCode;
  readonly quote: HoldQuote;

  constructor(message: string, code: QuoteReviewCode, quote: HoldQuote) {
    super(message, 409, true);
    this.name = 'QuoteReviewRequired';
    this.code = code;
    this.quote = quote;
  }
}

/** The quote a 409 event carries, or null when it is not a well-formed quote. */
export function readHoldQuote(value: unknown): HoldQuote | null {
  if (typeof value !== 'object' || value === null) return null;
  const quote = value as Record<string, unknown>;
  const isCount = (field: unknown): field is number =>
    typeof field === 'number' && Number.isInteger(field) && field > 0;
  if (!isCount(quote.unit_price_cents) || !isCount(quote.total_cents) || !isCount(quote.quantity)
    || quote.currency !== 'USD' || typeof quote.size !== 'string' || !quote.size) return null;
  return {
    unit_price_cents: quote.unit_price_cents, total_cents: quote.total_cents,
    currency: 'USD', size: quote.size, quantity: quote.quantity,
  };
}

/** A failure raised here before any request was sent, so its text is true as written. */
export class NotSentError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'NotSentError';
  }
}

export function isServerReply(body: unknown, status: number): boolean {
  if (typeof body !== 'object' || body === null) return false;
  const { error, code } = body as { error?: unknown; code?: unknown };
  if (typeof error !== 'string') return false;
  if (code !== undefined && typeof code !== 'string') return false;
  return status < 500 || code === GOVERNED_WRITE_CODE;
}

interface RequestSession {
  handler: UnauthorizedHandler;
  signal: AbortSignal;
  refreshing: Promise<boolean> | null;
  signedOut: boolean;
}

let unauthorized: UnauthorizedHandler | null = null;
let active: RequestSession | null = null;

export const STREAM_REFRESHED_MESSAGE = 'Your sign-in was refreshed. Send that again to continue.';

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  unauthorized = handler;
  active = null;
}

/** Only requests carrying the page's own bearer token participate in recovery. */
function captureSession(headers?: HeadersInit, sent?: HeadersInit): RequestSession | null {
  if (!unauthorized || new Headers(headers).has('Authorization')
    || !new Headers(sent).has('Authorization')) return null;
  const signal = unauthorized.getSessionSignal();
  if (active?.signal !== signal) {
    active = { handler: unauthorized, signal, refreshing: null, signedOut: false };
  }
  return active;
}

function isCurrent(session: RequestSession): boolean {
  return session === active && !session.signal.aborted && !session.signedOut;
}

function endSession(session: RequestSession | null): void {
  if (!session || !isCurrent(session)) return;
  session.signedOut = true;
  session.handler.signOut();
}

/** Only a token rotated within this sign-in can satisfy a late refusal. */
function refreshOnce(session: RequestSession | null, sent: string | null): Promise<boolean> {
  if (!session || !sent || !isCurrent(session)) return Promise.resolve(false);
  const current = getAccessToken();
  if (!current) return Promise.resolve(false);
  if (`Bearer ${current}` !== sent) return Promise.resolve(true);
  if (!session.refreshing) {
    session.refreshing = session.handler.refresh().then(
      () => isCurrent(session) && getAccessToken() !== null,
      () => { endSession(session); return false; },
    ).finally(() => { session.refreshing = null; });
  }
  return session.refreshing;
}

/** The backend sends code sign_in_required when no usable token reached it; a refresh cannot fix that. */
async function saysSignInRequired(response: Response): Promise<boolean> {
  try {
    const body = await response.clone().json();
    return body?.code === 'sign_in_required';
  } catch {
    return false;
  }
}

interface AuthorizedRequest {
  signal: AbortSignal;
  send: () => Promise<Response>;
  refresh: () => Promise<boolean>;
  signOut: () => void;
}

/** Keep one sign-in through HTTP retries, body reads and any stream replay. */
export function withAuthorizedRequest<T>(
  url: string, init: RequestInit, operation: (request: AuthorizedRequest) => Promise<T>,
  limits: Limits = {},
): Promise<T> {
  const first = withBearer(url, init.headers);
  const session = captureSession(init.headers, first);
  return runWithLimits(async signal => {
    let sent: string | null = null;
    const check = () => {
      signal.throwIfAborted();
      if (session && !isCurrent(session)) throw new NotSentError(SESSION_ENDED_MESSAGE);
    };
    const send = async () => {
      check();
      const headers = sent ? withBearer(url, init.headers) : first;
      sent = new Headers(headers).get('Authorization');
      if (session && !sent) throw new NotSentError(SESSION_ENDED_MESSAGE);
      const response = await fetch(url, { ...init, signal, headers });
      check();
      return response;
    };
    const refresh = () => {
      check();
      return refreshOnce(session, sent);
    };
    const signOut = () => { if (!signal.aborted) endSession(session); };
    const sendWithRetry = async () => {
      const response = await send();
      if (response.status !== 401 || !session) return response;
      const signInRequired = await saysSignInRequired(response);
      const refreshed = await refresh();
      if (signInRequired) signOut();
      if (signInRequired || !refreshed) throw new NotSentError(SESSION_ENDED_MESSAGE);
      const retry = await send();
      if (retry.status === 401) {
        signOut();
        throw new NotSentError(SESSION_ENDED_MESSAGE);
      }
      return retry;
    };
    return operation({ signal, send: sendWithRetry, refresh, signOut });
  }, init.signal ?? undefined, limits, session?.signal);
}

export function authorizedFetch(url: string, init: RequestInit = {}): Promise<Response> {
  return withAuthorizedRequest(url, init, request => request.send());
}

export async function requestJson<T>(url: string, init: RequestInit = {}): Promise<T> {
  return withAuthorizedRequest(url, { cache: 'no-store', ...init }, async request => {
    const response = await request.send();
    if (!response.ok) {
      let detail = `Request failed (${response.status}).`;
      let worded = false;
      let code: string | undefined;
      try {
        const body = await response.json();
        code = readErrorCode(body);
        if (typeof body.error === 'string') detail = body.error;
        else if (typeof body.detail === 'string') detail = body.detail;
        worded = isServerReply(body, response.status);
      } catch { /* Non-JSON proxy failures still have a useful HTTP status. */ }
      throw new ApiError(detail, response.status, worded, code);
    }
    // DELETE endpoints legitimately return no JSON body.
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }, { capMs: REQUEST_TIMEOUT_MS });
}
