import { AuroraIcon } from './ServiceMark';
import { parseDatabaseTime as timestamp } from '../journey/evidence';
import { useHoldClock } from '../hooks/useHoldClock';

function utcTime(value?: string | null): string {
  const time = timestamp(value);
  return Number.isFinite(time) ? new Date(time).toISOString().replace('T', ' ').replace(/\.\d{3}Z$/, ' UTC') : 'Not recorded';
}

/** The persisted booking is the receipt; the countdown only visualizes its TTL. */
export function HoldReceipt({
  holdId, createdAt, expiresAt, observedAt, receivedAt, confirmedAt, status, kind = 'workflow', compact = false,
}: {
  holdId: string;
  createdAt?: string | null;
  expiresAt?: string | null;
  observedAt?: string | null;
  /** Aurora's confirmation time once the traveler confirmed the booking. */
  confirmedAt?: string | null;
  status?: string;
  /** Client time captured when this database response arrived, not on mount. */
  receivedAt?: number;
  kind?: 'workflow' | 'direct';
  compact?: boolean;
}) {
  const { remaining, expired, knownExpiry, hasServerClock } = useHoldClock(expiresAt, observedAt, receivedAt);
  // The row is written a moment after its clock starts, so the recorded window is a little short.
  const windowMs = timestamp(expiresAt) - timestamp(createdAt);
  const knownWindow = Number.isFinite(windowMs) && windowMs > 0;
  const windowMinutes = Math.max(1, Math.round(windowMs / 60000));
  const held = status === 'held';
  const confirmed = status === 'confirmed';
  const showHours = kind === 'direct' || windowMinutes >= 60 || remaining >= 3600000;
  const seconds = Math.ceil(remaining / 1000);
  const minutes = Math.floor(seconds / 60);
  const clock = `${showHours ? `${String(Math.floor(minutes / 60)).padStart(2, '0')}:` : ''}${showHours ? String(minutes % 60).padStart(2, '0') : minutes}:${String(seconds % 60).padStart(2, '0')}`;
  const windowLabel = knownWindow
    ? windowMinutes % 60 === 0 ? `${windowMinutes / 60}-hour` : `${windowMinutes}-minute`
    : kind === 'direct' ? '12-hour' : null;
  const dates = <dl>
    {createdAt && <div><dt>Created in Aurora</dt><dd>{utcTime(createdAt)}</dd></div>}
    {confirmed
      ? <div><dt>Confirmed in Aurora</dt><dd>{utcTime(confirmedAt)}</dd></div>
      : <div><dt>Expires in Aurora</dt><dd>{utcTime(expiresAt)}</dd></div>}
  </dl>;
  const tone = confirmed ? ' is-confirmed' : expired || !held ? ' is-inactive' : '';

  return (
    <section className={`mc-hold-receipt${tone}${compact ? ' is-compact' : ''}`} aria-label={confirmed ? 'Aurora booking receipt' : 'Aurora hold receipt'}>
      <header>
        <strong><AuroraIcon size={20} aria-hidden="true" />
          {confirmed ? 'Confirmed booking' : windowLabel ? `${windowLabel} package hold` : 'Package hold receipt'}
        </strong>
        <span role="timer" aria-live="off">
          {confirmed ? 'Confirmed' : status && !held ? `Status: ${status}` : expired ? 'Expired' : held && knownExpiry ? <><span>{clock}</span> <small>remaining</small></> : 'Status not verified'}
        </span>
      </header>
      {!compact && dates}
      <p>{confirmed
        ? 'Catalog inventory is booked in Meridian’s database. No supplier was contacted and no payment was taken.'
        : held && expired ? 'This hold no longer counts against package capacity.' : 'Package inventory only. Flight seats are not reserved.'}</p>
      <details>
        <summary>{confirmed ? 'Booking record' : compact ? 'Expiry and receipt' : 'How to verify this hold'}</summary>
        {compact && dates}
        {confirmed
          ? <p>The hold became this booking in place: same <code>bookings</code> row, status <code>confirmed</code>. A retried confirmation returns the original record and changes nothing.</p>
          : <p>{kind === 'direct' ? 'The hold service returns the saved expiry. This clock continues when you close the receipt or switch views.' : <>The window is expiry minus creation time, read from <code>bookings</code>. A retry uses the same request and original expiry; it does not restart the clock.</>}</p>}
        {!confirmed && <p>At expiry, inventory queries exclude this hold. The booking row remains as evidence.</p>}
        <p>Booking <code>{holdId}</code></p>
        {!confirmed && <p>{hasServerClock ? `Database read: ${utcTime(observedAt)}. Countdown estimated from that read.` : 'Countdown uses this device’s clock and the expiry on the saved receipt.'}</p>}
      </details>
    </section>
  );
}
