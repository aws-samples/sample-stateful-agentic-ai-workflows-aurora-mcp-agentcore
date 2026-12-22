function budgetText(totalDollars: number, travelers: number, perTravelerCents?: number | null) {
  if (perTravelerCents == null || !Number.isFinite(perTravelerCents) || perTravelerCents <= 0) return null;
  const budget = (perTravelerCents / 100) * travelers;
  const left = budget - totalDollars;
  const amount = (value: number) => `$${Math.abs(value).toLocaleString('en-US', { maximumFractionDigits: 0 })}`;
  return { budget, over: left < 0, headline: `${amount(left)} ${left < 0 ? 'over' : 'under'} budget`, of: amount(budget) };
}

interface BudgetProps { totalDollars: number; travelers: number; perTravelerCents?: number | null }

/** How a party's total compares with its saved budget, in words. */
export function BudgetNote(props: BudgetProps) {
  const text = budgetText(props.totalDollars, props.travelers, props.perTravelerCents);
  return text && <span className={`mc-budget-note${text.over ? ' is-over' : ''}`}>{text.headline}</span>;
}

/** The party's total against its saved budget; nothing when no budget is saved. */
export function BudgetBar(props: BudgetProps) {
  const text = budgetText(props.totalDollars, props.travelers, props.perTravelerCents);
  if (!text) return null;
  return (
    <div className={`mc-budget${text.over ? ' is-over' : ''}`}>
      <span className="mc-budget-track" aria-hidden="true">
        <i style={{ width: `${Math.min(100, (props.totalDollars / text.budget) * 100)}%` }} />
      </span>
      <span><b>{text.headline}</b> of {text.of}</span>
    </div>
  );
}
