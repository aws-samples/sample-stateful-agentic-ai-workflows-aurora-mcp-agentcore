import { useEffect, useRef } from 'react';
import {
  ChevronDown, Compass, LogOut, MessageSquare, SlidersHorizontal, Ticket, UserRound,
} from 'lucide-react';
import { useSession } from '../../auth/SessionContext';
import { travelBriefLabel, type TravelerIdentity } from '../lib/travelerIdentity';
import { TravelerAvatar } from './TravelerAvatar';
import './accountMenu.css';

export type AccountMenuItem = 'profile' | 'trips' | 'discover' | 'preferences' | 'messages';

const ITEMS: { id: AccountMenuItem; label: string; icon: typeof Ticket }[] = [
  { id: 'trips', label: 'Trips', icon: Ticket },
  { id: 'discover', label: 'Discover', icon: Compass },
  { id: 'preferences', label: 'Preferences', icon: SlidersHorizontal },
  { id: 'messages', label: 'Messages', icon: MessageSquare },
];

/** The traveler, once, in the header of every surface, and the places that belong to them. */
export function AccountMenu({ traveler, messageCount, onOpen }: {
  traveler: TravelerIdentity;
  messageCount: number;
  onOpen: (item: AccountMenuItem) => void;
}) {
  const { signOut } = useSession();
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      if (menu.current && !menu.current.contains(event.target as Node)) menu.current.open = false;
    };
    document.addEventListener('pointerdown', dismiss);
    return () => document.removeEventListener('pointerdown', dismiss);
  }, []);
  const open = (item: AccountMenuItem) => {
    if (menu.current) menu.current.open = false;
    onOpen(item);
  };
  return (
    <details
      className="mc-account" ref={menu}
      onKeyDown={event => {
        if (event.key !== 'Escape' || !menu.current?.open) return;
        menu.current.open = false;
        menu.current.querySelector('summary')?.focus();
        event.stopPropagation();
      }}
    >
      <summary aria-label={`${traveler.name}, account menu`}>
        <span className="mc-account-avatar" aria-hidden="true">
          <TravelerAvatar traveler={traveler} width={36} height={36} />
        </span>
        <span className="mc-account-name">{traveler.name}</span>
        <ChevronDown size={15} aria-hidden="true" />
      </summary>
      <div className="mc-account-panel" role="group" aria-label="Account">
        <button type="button" onClick={() => open('profile')} aria-label={travelBriefLabel(traveler)}>
          <UserRound size={18} aria-hidden="true" />Travel brief
        </button>
        {ITEMS.map(({ id, label, icon: Icon }) => (
          <button type="button" key={id} onClick={() => open(id)}>
            <Icon size={18} aria-hidden="true" />{label}
            {id === 'messages' && messageCount > 0 && <b>{messageCount}</b>}
          </button>
        ))}
        {signOut && (
          <button type="button" className="mc-account-signout" onClick={signOut}>
            <LogOut size={18} aria-hidden="true" />Sign out
          </button>
        )}
      </div>
    </details>
  );
}
