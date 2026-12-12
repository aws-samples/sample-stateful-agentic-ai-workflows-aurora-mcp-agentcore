import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { setAccessTokenProvider } from '../auth/accessToken';
import { sendChatMessage } from './client';
import { SESSION_ENDED_MESSAGE, STREAM_REFRESHED_MESSAGE, setUnauthorizedHandler } from './request';

const encoder = new TextEncoder();
const frame = (value: unknown) => `data: ${JSON.stringify(value)}\n\n`;
const expired = frame({ type: 'error', code: 'token_expired', message: 'eyJ.leaked.jwt' });
const signInRequired = frame({ type: 'error', code: 'sign_in_required', message: 'eyJ.leaked.jwt' });
const complete = frame({ type: 'complete', response: { message: 'Done', activities: [] } });
const stream = (...frames: string[]) => new Response(encoder.encode(frames.join('')), {
  headers: { 'Content-Type': 'text/event-stream' },
});
const request = { message: 'hi', phase: 4 } as const;
let token: string;
let session: AbortController;
const getSessionSignal = () => session.signal;

function handler() {
  const hooks = { getSessionSignal, refresh: vi.fn(async () => { token = 'new.jwt'; }), signOut: vi.fn() };
  setUnauthorizedHandler(hooks);
  return hooks;
}

beforeEach(() => {
  session = new AbortController();
  token = 'old.jwt';
  setAccessTokenProvider(() => token);
});
afterEach(() => {
  setUnauthorizedHandler(null);
  setAccessTokenProvider(null);
  vi.unstubAllGlobals();
});

describe('a token that expires during a streamed turn', () => {
  it.each([['expiry', expired], ['sign-in refusal', signInRequired]])(
    'ignores a late %s from a previous session', async (_label, event) => {
      let answer!: (response: Response) => void;
      const send = vi.fn().mockReturnValueOnce(new Promise(resolve => { answer = resolve; }))
        .mockResolvedValueOnce(stream(complete));
      vi.stubGlobal('fetch', send);
      const hooks = handler();
      const turn = sendChatMessage(request, undefined, vi.fn()).catch(error => error);
      session.abort();
      session = new AbortController();
      token = 'second.jwt';
      answer(stream(event));
      expect(await turn).toMatchObject({ name: 'AbortError' });
      expect(send).toHaveBeenCalledOnce();
      expect(hooks.refresh).not.toHaveBeenCalled();
      expect(hooks.signOut).not.toHaveBeenCalled();
    },
  );

  it('cancels an open stream when the traveler signs out', async () => {
    const cancel = vi.fn();
    const body = new ReadableStream({
      start(controller) { controller.enqueue(encoder.encode(frame({ type: 'status', text: 'Starting' }))); },
      cancel,
    });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, {
      headers: { 'Content-Type': 'text/event-stream' },
    })));
    handler();
    const onEvent = vi.fn();
    const turn = sendChatMessage(request, undefined, onEvent).catch(error => error);
    await vi.waitFor(() => expect(onEvent).toHaveBeenCalledOnce());
    session.abort();
    await vi.waitFor(() => expect(cancel).toHaveBeenCalledOnce());
    expect(await turn).toMatchObject({ name: 'AbortError' });
  });

  it('uses the token actually sent when a refresh precedes the response headers', async () => {
    const send = vi.fn().mockImplementationOnce(async () => {
      token = 'already-renewed.jwt';
      return stream(expired);
    }).mockResolvedValueOnce(stream(complete));
    vi.stubGlobal('fetch', send);
    const hooks = handler();
    await sendChatMessage(request, undefined, vi.fn());
    expect(send).toHaveBeenCalledTimes(2);
    expect(hooks.refresh).not.toHaveBeenCalled();
  });

  it('retries once with the new token when nothing was delivered yet', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(stream(expired)).mockResolvedValueOnce(stream(complete));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    const result = await sendChatMessage(request, undefined, vi.fn());
    expect(result.message).toBe('Done');
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(hooks.refresh).toHaveBeenCalledOnce();
    expect(new Headers(fetchMock.mock.calls[1][1].headers).get('Authorization')).toBe('Bearer new.jwt');
  });

  it('resends exactly once when the stream opened with a status frame and then expired', async () => {
    const opening = frame({ type: 'status', text: 'Connecting' });
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(stream(opening, expired)).mockResolvedValueOnce(stream(opening, complete));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    const result = await sendChatMessage(request, undefined, vi.fn());
    expect(result.message).toBe('Done');
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(hooks.refresh).toHaveBeenCalledOnce();
  });

  it('retries once after an HTTP 401 before the stream starts', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response('{}', { status: 401 })).mockResolvedValueOnce(stream(complete));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    await sendChatMessage(request, undefined, vi.fn());
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(hooks.refresh).toHaveBeenCalledOnce();
  });

  it('does not resend after content, refreshes, and asks the person to send again', async () => {
    const fetchMock = vi.fn().mockResolvedValue(stream(frame({ type: 'delta', text: 'Booking' }), expired));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    const error = await sendChatMessage(request, undefined, vi.fn()).catch(e => e);
    expect(error.message).toBe(STREAM_REFRESHED_MESSAGE);
    await vi.waitFor(() => expect(hooks.refresh).toHaveBeenCalledOnce());
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(hooks.signOut).not.toHaveBeenCalled();
  });

  it('signs out when the refresh is refused', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(stream(expired)));
    const hooks = { getSessionSignal, refresh: vi.fn().mockRejectedValue(new Error('refused')), signOut: vi.fn() };
    setUnauthorizedHandler(hooks);
    const error = await sendChatMessage(request, undefined, vi.fn()).catch(e => e);
    expect(error.message).toBe(SESSION_ENDED_MESSAGE);
    expect(hooks.signOut).toHaveBeenCalledOnce();
  });

  it('signs out and stops when the retried stream expires again', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => stream(expired));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    const error = await sendChatMessage(request, undefined, vi.fn()).catch(e => e);
    expect(error.message).toBe(SESSION_ENDED_MESSAGE);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(hooks.signOut).toHaveBeenCalledOnce();
  });

  it('never shows token or event text in any message', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => stream(expired)));
    handler();
    const error = await sendChatMessage(request, undefined, vi.fn()).catch(e => e);
    expect(error.message).not.toMatch(/eyJ|leaked|old\.jwt|new\.jwt/);
    expect(STREAM_REFRESHED_MESSAGE).not.toMatch(/[·–—]|demo/i);
  });

  it('ends the session without a retry when the stream says sign-in is required', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => stream(signInRequired));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    const error = await sendChatMessage(request, undefined, vi.fn()).catch(e => e);
    expect(error.message).toBe(SESSION_ENDED_MESSAGE);
    expect(error.message).not.toMatch(/eyJ|leaked/);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(hooks.refresh).toHaveBeenCalledOnce();
    expect(hooks.signOut).toHaveBeenCalledOnce();
  });

  it('ends the session after content too, with the plain sign-in message', async () => {
    const fetchMock = vi.fn().mockResolvedValue(stream(frame({ type: 'delta', text: 'Booking' }), signInRequired));
    vi.stubGlobal('fetch', fetchMock);
    const hooks = handler();
    const error = await sendChatMessage(request, undefined, vi.fn()).catch(e => e);
    expect(error.message).toBe(SESSION_ENDED_MESSAGE);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(hooks.signOut).toHaveBeenCalledOnce();
  });
});
