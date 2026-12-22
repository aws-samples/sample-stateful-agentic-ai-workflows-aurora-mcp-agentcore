import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { useDialogA11y } from '../useDialogA11y';

function DialogJourney({ removeTrigger }: { removeTrigger: boolean }) {
  const [open, setOpen] = useState(false);
  const [opened, setOpened] = useState(false);
  const ref = useDialogA11y(open, () => setOpen(false));
  return <>
    <div tabIndex={0} data-dialog-focus-fallback aria-label="Workspace" />
    {(!opened || !removeTrigger) && <button onClick={() => {
      setOpened(true);
      setOpen(true);
    }}>Open details</button>}
    {open && <section ref={ref} role="dialog" tabIndex={-1}>
      <button onClick={() => setOpen(false)}>Close</button>
    </section>}
  </>;
}

describe('dialog return focus', () => {
  it('returns to the original trigger when it is still present', () => {
    render(<DialogJourney removeTrigger={false} />);
    const trigger = screen.getByRole('button', { name: 'Open details' });
    trigger.focus();
    fireEvent.click(trigger);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(document.activeElement).toBe(trigger);
  });

  it('returns to the workspace after navigation removes the trigger', () => {
    render(<DialogJourney removeTrigger />);
    const trigger = screen.getByRole('button', { name: 'Open details' });
    trigger.focus();
    fireEvent.click(trigger);
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close' }));
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(screen.getByLabelText('Workspace'));
  });
});

it('brings Tab back into the dialog after the focused control disappears', () => {
  render(<DialogJourney removeTrigger={false} />);
  fireEvent.click(screen.getByRole('button', { name: 'Open details' }));
  (document.activeElement as HTMLElement).blur();
  expect(document.activeElement).toBe(document.body);
  fireEvent.keyDown(document, { key: 'Tab' });
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close' }));
});


function StackedDialogs() {
  const [lower, setLower] = useState(true);
  const [upper, setUpper] = useState(false);
  const lowerRef = useDialogA11y(lower, () => setLower(false));
  const upperRef = useDialogA11y(upper, () => setUpper(false));
  return <>
    {lower && <section ref={lowerRef} role="dialog" aria-label="Lower" tabIndex={-1}>
      <button onClick={() => setUpper(true)}>Compare</button>
    </section>}
    {upper && <section ref={upperRef} role="dialog" aria-label="Upper" tabIndex={-1}>
      <button>First</button><button>Second</button><button>Third</button>
    </section>}
    <button onClick={() => { setLower(false); setUpper(false); }}>Close both</button>
  </>;
}

describe('a dialog opened over another', () => {
  it('leaves Tab to the top dialog', () => {
    render(<StackedDialogs />);
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    const second = screen.getByRole('button', { name: 'Second' });
    second.focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(second);
  });

  it('closes one dialog per Escape', () => {
    render(<StackedDialogs />);
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog', { name: 'Upper' })).toBeNull();
    expect(screen.getByRole('dialog', { name: 'Lower' })).toBeTruthy();
    expect(document.body.style.overflow).toBe('hidden');
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.body.style.overflow).toBe('');
  });

  it('lets the page scroll again when both close at once', () => {
    render(<StackedDialogs />);
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    fireEvent.click(screen.getByRole('button', { name: 'Close both' }));
    expect(document.body.style.overflow).toBe('');
  });
});
