import { Eye, GitCompareArrows } from 'lucide-react';
import type { Product } from '../../types';
import { availabilityLabel, durationLabel, money } from '../lib/recoveryPlan';
import { TripVisual } from './TripVisual';

/** The workflow checks places for the three top-ranked packages and holds one of them. */
export const REVIEW_SHORTLIST = 3;

function badgeFor(product: Product, rank: number, products: Product[]): string {
  if (rank === 1) return 'Top catalog match';
  const lowest = Math.min(...products.map(item => item.price).filter(Number.isFinite));
  return product.price === lowest ? 'Lowest package price' : `Ranked option ${rank}`;
}

/** The ranked trips. While the recovery waits for review, the shortlist is a choice. */
export function RecoveryOptions({
  products, selectedId, travelers, availabilityObserved, choosing, disabled, onSelect, onView, onCompare,
}: {
  products: Product[];
  selectedId: string | null;
  travelers: number;
  availabilityObserved: boolean;
  choosing: boolean;
  disabled: boolean;
  onSelect: (product: Product) => void;
  onView: (product: Product) => void;
  onCompare: (product: Product) => void;
}) {
  return (
    <fieldset className="mc-options">
      <legend>{choosing ? 'Choose a replacement trip' : 'Replacement trips'}</legend>
      {products.map((product, index) => {
        const rank = index + 1;
        const selected = product.product_id === selectedId;
        const choosable = choosing && rank <= REVIEW_SHORTLIST;
        const body = <>
          {choosable && <input
            type="radio" name="recovery-option" checked={selected} disabled={disabled}
            onChange={() => onSelect(product)}
          />}
          <span className="mc-option-photo"><TripVisual product={product} compact /></span>
          <span className="mc-option-copy">
            <strong>{product.name}</strong>
            <small>{durationLabel(product)}, {product.brand || 'Meridian partner'}</small>
            <small>
              {badgeFor(product, rank, products)}. {availabilityLabel(
                product, availabilityObserved && rank <= REVIEW_SHORTLIST)}
            </small>
          </span>
          <span className="mc-option-price">
            <b>{money(product.price * travelers)}</b>
            <small>for {travelers} {travelers === 1 ? 'traveler' : 'travelers'}</small>
          </span>
        </>;
        return (
          <article
            key={product.product_id} aria-label={`Recovery option ${rank}`}
            className={`mc-option${selected ? ' is-selected' : ''}`}
          >
            {choosable ? <label className="mc-option-main">{body}</label>
              : <div className="mc-option-main">{body}</div>}
            <div className="mc-option-actions">
              <button type="button" disabled={disabled} onClick={() => onView(product)}
                aria-label={`View option ${rank}`} title="View trip"><Eye size={18} aria-hidden="true" /></button>
              <button type="button" disabled={disabled} onClick={() => onCompare(product)}
                aria-label={`Compare option ${rank}`} title="Compare"><GitCompareArrows size={18} aria-hidden="true" /></button>
            </div>
          </article>
        );
      })}
    </fieldset>
  );
}
