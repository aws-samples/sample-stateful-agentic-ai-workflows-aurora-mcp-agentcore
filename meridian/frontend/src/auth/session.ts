import type { AuthConfig } from './config';
import { travelerFromTokens, type SignedInTraveler } from './claims';
import { createPkce, randomToken } from './pkce';
import {
  AuthError, exchangeCode, isRefusal, refreshTokens, revokeRefreshToken, type TokenSet,
} from './tokenClient';
import {
  passwordSignIn, refreshPasswordTokens, revokePasswordTokens, UNLINKED_ACCOUNT,
  VerificationRequiredError,
} from './passwordClient';

export type SessionStatus = 'signed-out' | 'signing-in' | 'signed-in';

export interface SessionState {
  status: SessionStatus;
  traveler: SignedInTraveler | null;
  /** Why the person is signed out, when it was not their choice. */
  message: string | null;
  /** The account needs a step only the hosted page can complete, such as MFA. */
  hostedSignInRequired: boolean;
}

export interface SessionDeps {
  config: AuthConfig;
  fetchFn: typeof fetch;
  now: () => number;
  /** sessionStorage: it holds only the one-time PKCE values across the redirect, never a token. */
  storage: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;
  navigate: (url: string) => void;
  schedule: (callback: () => void, delayMs: number) => unknown;
  cancel: (handle: unknown) => void;
}

const PKCE_KEY = 'meridian:auth:pkce';
const SCOPES = 'openid email profile';
const REFRESH_MARGIN_MS = 60_000;
const MIN_REFRESH_DELAY_MS = 5_000;
/** The longest delay setTimeout honors; a larger one fires at once. */
const MAX_TIMER_DELAY_MS = 2 ** 31 - 1;

export const MESSAGES = {
  refused: 'Sign-in was not completed. Try again, or ask whoever runs this deployment to check your access.',
  unverified: 'Sign-in could not be verified. Try again.',
  failed: 'We could not complete sign-in. Try again.',
  unlinked: UNLINKED_ACCOUNT,
  ended: 'Your session ended. Sign in again.',
} as const;

const SIGNED_OUT: SessionState = {
  status: 'signed-out', traveler: null, message: null, hostedSignInRequired: false,
};

/**
 * Browser sign-in through Cognito's API, with hosted authorization-code PKCE as a fallback.
 *
 * Tokens live only in this object's memory. Reloading requires sign-in again; a hosted-page
 * session can reuse its own cookie. The access token is refreshed a minute before it expires.
 */
export class AuthSession {
  private state: SessionState = SIGNED_OUT;
  private tokens: TokenSet | null = null;
  private timer: unknown = null;
  private inflightRefresh: Promise<void> | null = null;
  /** An inline password request is awaiting its answer, so there are no tokens to tell. */
  private inlinePending = false;
  /** A refresh keeps this generation. Sign-out or another sign-in cancels its requests. */
  private generation = new AbortController();
  private readonly listeners = new Set<() => void>();
  private readonly callbacks = new Map<string, Promise<boolean>>();

  constructor(private readonly deps: SessionDeps) {}

  getState = (): SessionState => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  getAccessToken = (): string | null => this.tokens?.accessToken ?? null;
  getSessionSignal = (): AbortSignal => this.generation.signal;

  /** Authenticate in place. A challenge never grants a session or bypasses verification. */
  async passwordSignIn(username: string, password: string): Promise<void> {
    if (this.state.status === 'signing-in') return;
    this.invalidate();
    this.deps.storage.removeItem(PKCE_KEY);
    const generation = this.generation;
    this.setState({ ...SIGNED_OUT, status: 'signing-in' });
    this.inlinePending = true;
    try {
      const tokens = await passwordSignIn(
        this.deps.config, username, password, this.deps.fetchFn, this.deps.now,
      );
      if (generation === this.generation) this.applyTokens(tokens);
    } catch (error) {
      if (generation === this.generation) {
        this.signedOut(error instanceof AuthError ? error.message : MESSAGES.failed,
          error instanceof VerificationRequiredError);
      }
    }
  }

  /** Send the browser to the hosted sign-in page. */
  async startSignIn(): Promise<void> {
    const { config } = this.deps;
    try {
      const { verifier, challenge } = await createPkce();
      const state = randomToken(16);
      this.deps.storage.setItem(PKCE_KEY, JSON.stringify({ state, verifier }));
      const query = new URLSearchParams({
        response_type: 'code', client_id: config.clientId, redirect_uri: config.redirectUri,
        scope: SCOPES, state, code_challenge: challenge, code_challenge_method: 'S256',
      });
      this.deps.navigate(`https://${config.domain}/oauth2/authorize?${query}`);
    } catch {
      this.signedOut(MESSAGES.failed);
    }
  }

  /**
   * Finish sign-in when the browser comes back from the hosted page.
   *
   * @returns true when the address carried a sign-in result, whether it worked or not. The same
   * code is exchanged once however many times this is called, because React may run the effect
   * twice.
   */
  handleCallback(search: string): Promise<boolean> {
    const params = new URLSearchParams(search);
    const code = params.get('code');
    if (params.get('error')) {
      this.discardPkceFor(params.get('state'));
      this.signedOut(MESSAGES.refused);
      return Promise.resolve(true);
    }
    if (!code) return Promise.resolve(false);
    const pending = this.callbacks.get(code) ?? this.completeSignIn(code, params.get('state'));
    this.callbacks.set(code, pending);
    return pending;
  }

  /** Refresh now when the access token is within a minute of expiring. */
  async refreshIfDue(): Promise<void> {
    if (this.tokens && this.tokens.expiresAt - this.deps.now() <= REFRESH_MARGIN_MS) {
      await this.refreshNow();
    }
  }

  /**
   * Refresh the tokens. Callers that arrive while a refresh is running share it, so one expiry
   * never sends two requests.
   */
  refreshNow(): Promise<void> {
    if (!this.tokens) return Promise.resolve();
    if (!this.inflightRefresh) {
      const running = this.runRefresh().finally(() => {
        if (this.inflightRefresh === running) this.inflightRefresh = null;
      });
      this.inflightRefresh = running;
    }
    return this.inflightRefresh;
  }

  /**
   * Forget the tokens and end the hosted page's session too.
   *
   * The refresh token is revoked first with a best-effort request: its failure is ignored and
   * never delays or blocks sign-out.
   */
  signOut(): void {
    const { config } = this.deps;
    const inline = this.inlinePending || this.tokens?.source === 'cognito-api';
    this.revokeQuietly(this.tokens?.refreshToken ?? null, inline);
    this.signedOut(null);
    if (inline) return;
    const query = new URLSearchParams({ client_id: config.clientId, logout_uri: config.logoutUri });
    this.deps.navigate(`https://${config.domain}/logout?${query}`);
  }

  private revokeQuietly(refreshToken: string | null, inline: boolean): void {
    if (!refreshToken) return;
    try {
      const revoke = inline ? revokePasswordTokens : revokeRefreshToken;
      void Promise.resolve(revoke(this.deps.config, refreshToken, this.deps.fetchFn))
        .catch(() => undefined);
    } catch {
      // Best effort: a failed revoke must not stop the person from signing out.
    }
  }

  private async runRefresh(): Promise<void> {
    const generation = this.generation;
    const refreshToken = this.tokens?.refreshToken;
    if (!refreshToken) {
      this.signedOut(MESSAGES.ended);
      return;
    }
    try {
      const refresh = this.tokens?.source === 'cognito-api' ? refreshPasswordTokens : refreshTokens;
      const tokens = await refresh(
        this.deps.config, refreshToken, this.deps.fetchFn, this.deps.now,
      );
      if (generation === this.generation) this.applyTokens(tokens);
    } catch (error) {
      if (generation === this.generation) this.handleRefreshFailure(error);
    }
  }

  /** A refusal ends the session; a hiccup retries until the access token has really expired. */
  private handleRefreshFailure(error: unknown): void {
    const expired = !this.tokens || this.tokens.expiresAt <= this.deps.now();
    if (isRefusal(error) || expired) {
      this.signedOut(MESSAGES.ended);
      return;
    }
    this.cancelTimer();
    this.timer = this.deps.schedule(() => { void this.refreshNow(); }, MIN_REFRESH_DELAY_MS);
  }

  private async completeSignIn(code: string, returnedState: string | null): Promise<boolean> {
    const saved = this.readPkce();
    if (!saved || !returnedState || saved.state !== returnedState) {
      this.signedOut(MESSAGES.unverified);
      return true;
    }
    this.deps.storage.removeItem(PKCE_KEY);
    if (this.tokens) this.signedOut(null);
    else this.invalidate();
    const generation = this.generation;
    this.setState({ ...SIGNED_OUT, status: 'signing-in' });
    try {
      const tokens = await exchangeCode(
        this.deps.config, code, saved.verifier, this.deps.fetchFn, this.deps.now,
      );
      if (generation === this.generation) this.applyTokens(tokens);
    } catch {
      if (generation === this.generation) this.signedOut(MESSAGES.failed);
    }
    return true;
  }

  private discardPkceFor(returnedState: string | null): void {
    const saved = this.readPkce();
    if (saved && saved.state === returnedState) this.deps.storage.removeItem(PKCE_KEY);
  }

  private readPkce(): { state: string; verifier: string } | null {
    try {
      const parsed = JSON.parse(this.deps.storage.getItem(PKCE_KEY) ?? 'null');
      return typeof parsed?.state === 'string' && typeof parsed?.verifier === 'string'
        ? parsed : null;
    } catch {
      return null;
    }
  }

  private applyTokens(tokens: TokenSet): void {
    const traveler = travelerFromTokens(tokens.accessToken, tokens.idToken);
    if (!traveler) {
      this.signedOut(MESSAGES.unlinked);
      return;
    }
    if (this.tokens && this.state.traveler?.travelerId !== traveler.travelerId) {
      this.signedOut(MESSAGES.ended);
      return;
    }
    this.tokens = tokens;
    this.inlinePending = false;
    this.setState({ status: 'signed-in', traveler, message: null, hostedSignInRequired: false });
    this.scheduleRefresh(tokens);
  }

  private scheduleRefresh(tokens: TokenSet): void {
    this.cancelTimer();
    const wanted = tokens.expiresAt - this.deps.now() - REFRESH_MARGIN_MS;
    const delay = Math.min(Math.max(wanted, MIN_REFRESH_DELAY_MS), MAX_TIMER_DELAY_MS);
    this.timer = this.deps.schedule(() => { void this.refreshNow(); }, delay);
  }

  private cancelTimer(): void {
    if (this.timer !== null) this.deps.cancel(this.timer);
    this.timer = null;
  }

  private invalidate(): void {
    const previous = this.generation;
    this.generation = new AbortController();
    this.inlinePending = false;
    this.tokens = null;
    this.inflightRefresh = null;
    this.cancelTimer();
    previous.abort();
  }

  private signedOut(message: string | null, hostedSignInRequired = false): void {
    this.invalidate();
    this.setState({ ...SIGNED_OUT, message, hostedSignInRequired });
  }

  private setState(next: SessionState): void {
    this.state = next;
    this.listeners.forEach(listener => listener());
  }
}

/** A session wired to the real browser. */
export function createBrowserSession(config: AuthConfig): AuthSession {
  return new AuthSession({
    config,
    fetchFn: (input, init) => fetch(input, init),
    now: () => Date.now(),
    storage: window.sessionStorage,
    navigate: url => window.location.assign(url),
    schedule: (callback, delayMs) => window.setTimeout(callback, delayMs),
    cancel: handle => window.clearTimeout(handle as number),
  });
}
