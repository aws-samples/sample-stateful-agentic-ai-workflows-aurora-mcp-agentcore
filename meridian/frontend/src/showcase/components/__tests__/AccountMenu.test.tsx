import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { SessionContext } from '../../../auth/SessionContext';
import type { TravelerIdentity } from '../../lib/travelerIdentity';
import { AccountMenu } from '../AccountMenu';

const traveler: TravelerIdentity = {
  id: 'trv_fixture', idVerified: true, name: 'Alex Rivera', initials: 'AR', avatarUrl: null,
};

function open(signOut?: () => void) {
  const onOpen = vi.fn();
  const menu = <AccountMenu traveler={traveler} messageCount={2} onOpen={onOpen} />;
  const { container } = render(signOut
    ? <SessionContext.Provider value={{ traveler: null, source: 'cognito', signOut }}>{menu}</SessionContext.Provider>
    : menu);
  const details = container.querySelector('details')!;
  details.open = true;
  return { onOpen, details };
}

describe('AccountMenu', () => {
  it('opens a place and closes itself', () => {
    const { onOpen, details } = open();
    fireEvent.click(screen.getByRole('button', { name: 'Open Alex Rivera travel brief' }));
    expect(onOpen).toHaveBeenCalledExactlyOnceWith('profile');
    expect(details.open).toBe(false);
  });

  it('closes on Escape and returns focus, and on a press outside', () => {
    const { details } = open();
    fireEvent.keyDown(screen.getByRole('button', { name: 'Trips' }), { key: 'Escape' });
    expect(details.open).toBe(false);
    expect(details.querySelector('summary')).toHaveFocus();
    details.open = true;
    fireEvent.pointerDown(document.body);
    expect(details.open).toBe(false);
  });

  it('offers sign out only in a build with its own sign-in', () => {
    const signOut = vi.fn();
    open(signOut);
    fireEvent.click(screen.getByRole('button', { name: 'Sign out' }));
    expect(signOut).toHaveBeenCalledTimes(1);
  });

  it('has no sign out without one', () => {
    open();
    expect(screen.queryByRole('button', { name: 'Sign out' })).not.toBeInTheDocument();
  });
});
